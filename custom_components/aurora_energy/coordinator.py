"""Data coordinator for Aurora Energy integration.

Fetches billing and usage data from the Aurora+ API on a schedule, parses
it into a flat dict for sensor consumption, and injects historical hourly
statistics into the HA recorder for the Energy Dashboard.
"""
from __future__ import annotations

import datetime
import logging
from collections.abc import Iterable
from typing import Any, Optional

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
    valid_statistic_id,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util, slugify

from .api import AuroraApiClient, TokenRefreshError
from .const import (
    BACKFILL_DAYS,
    DOMAIN,
    EVENT_POWERHOUR_OFFERED,
    EVENT_POWERHOUR_SAVINGS,
    EVENT_STATISTICS_UPDATED,
    SENSOR_ACTUAL_BALANCE,
    SENSOR_AUTO_PAYMENT,
    SENSOR_BALANCE_UPDATED,
    SENSOR_BILL_DUE,
    SENSOR_BP_COST,
    SENSOR_BP_KWH,
    SENSOR_BP_SOLAR_EARNINGS,
    SENSOR_BP_SOLAR_KWH,
    SENSOR_DIRECT_DEBIT,
    SENSOR_NEXT_BILL_DATE,
    SENSOR_OVERDUE_AMOUNT,
    SENSOR_PH_END,
    SENSOR_PH_EVENT_NAME,
    SENSOR_PH_EVENTS,
    SENSOR_PH_FIRST_SLOT_START,
    SENSOR_PH_SLOTS,
    SENSOR_PH_SELECTION_DEADLINE,
    SENSOR_PH_START,
    SENSOR_PH_STATUS,
    SENSOR_PH_TOTAL_SAVINGS,
    SENSOR_TARIFF_PERIOD_END,
    SENSOR_UNPAID_BILLS,
    SENSOR_UNREAD_NOTIFS,
    STAT_ID_SOLAR_DOLLARS,
    STAT_ID_SOLAR_KWH,
    STAT_ID_T31_DOLLARS,
    STAT_ID_T31_KWH,
    STAT_ID_T41_DOLLARS,
    STAT_ID_T41_KWH,
    STAT_ID_T93OFFPEAK_DOLLARS,
    STAT_ID_T93OFFPEAK_KWH,
    STAT_ID_T93PEAK_DOLLARS,
    STAT_ID_T93PEAK_KWH,
    STAT_ID_TOTAL_DOLLARS,
    STAT_ID_TOTAL_KWH,
    TARIFF_OTHER,
    TARIFF_T31,
    TARIFF_T41,
    TARIFF_T140,
    TARIFF_T93OFFPEAK,
    TARIFF_T93PEAK,
    TARIFF_TOTAL,
)

_LOGGER = logging.getLogger(__name__)


def _parse_date_field(dt_str: Optional[str]) -> Optional[datetime.datetime]:
    """Parse a date or datetime string from the Aurora API to a UTC-aware datetime.

    Handles full ISO datetimes ("2026-05-15T00:00:00") and date-only strings
    ("2026-05-15"). Date-only values are treated as midnight UTC. Anything
    else (a non-string, an impossible date) gives None, so one malformed
    field reads unknown instead of failing the whole update.
    """
    if not dt_str or not isinstance(dt_str, str):
        return None
    try:
        dt = dt_util.parse_datetime(dt_str)
    except ValueError:
        dt = None
    if dt:
        return dt_util.as_utc(dt)
    try:
        d = datetime.date.fromisoformat(dt_str[:10])
        return datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc)
    except (ValueError, TypeError):
        return None


def _hobart_date(
    date_key: Optional[str], tz: datetime.tzinfo
) -> Optional[datetime.date]:
    """Hobart-local date of a usage StartDate (a UTC timestamp of local midnight)."""
    start_dt = dt_util.parse_datetime(date_key) if date_key else None
    if start_dt is None:
        return None
    return dt_util.as_utc(start_dt).astimezone(tz).date()


def _iso(value: Optional[datetime.datetime]) -> Optional[str]:
    """ISO string of an aware datetime for bus event data, or None."""
    return value.isoformat() if value is not None else None


def _parse_hobart_naive(
    dt_str: Optional[str], tz: datetime.tzinfo
) -> Optional[datetime.datetime]:
    """Parse a naive ISO datetime string as Australia/Hobart and return a UTC-aware datetime.

    Aurora Power Hours datetimes have no timezone suffix (e.g. "2026-04-24T16:00:00").
    """
    if not dt_str:
        return None
    naive = dt_util.parse_datetime(dt_str)
    if naive is None:
        return None
    return dt_util.as_utc(naive.replace(tzinfo=tz))


# Power Hour relevance ranks — lower sorts first when choosing which of the
# events returned by /powerhour/upcoming-active drives the sensors (issue #16).
_PH_RANK_ACTIVE    = 0
_PH_RANK_CONFIRMED = 1
_PH_RANK_PENDING   = 2


def _summarise_powerhour_event(
    event: dict[str, Any],
    now_utc: datetime.datetime,
    tz: datetime.tzinfo,
) -> Optional[dict[str, Any]]:
    """Reduce one Power Hour event to the fields the sensors need.

    Returns None when the event is spent — its offer has closed and any
    accepted slot has already finished — so callers can drop it from
    consideration. Otherwise returns a dict carrying a ``rank``/``sort_key``
    pair used to choose the most relevant event, plus the parsed datetimes.
    """
    offer_expiry = _parse_hobart_naive(event.get("OfferExpiryDateTime"), tz)

    # Parse all offered timeslots once — used for the first-bookable-slot
    # sensor and the selection_pending Start/End fallback. Each slot lapses
    # individually at its own ExpiryDateTime (~5 min before the slot starts),
    # so "first slot" means the earliest still-bookable one.
    slot_starts: list[datetime.datetime] = []
    slot_ends: list[datetime.datetime] = []
    first_bookable: Optional[datetime.datetime] = None
    slots: list[dict[str, Any]] = []
    for offered in event.get("TimeslotAll") or []:
        s_start = _parse_hobart_naive(offered.get("StartDateTime"), tz)
        if s_start is None:
            continue
        s_end = _parse_hobart_naive(offered.get("EndDateTime"), tz)
        s_expiry = _parse_hobart_naive(offered.get("ExpiryDateTime"), tz)
        slot_starts.append(s_start)
        if s_end:
            slot_ends.append(s_end)
        bookable = s_expiry > now_utc if s_expiry else s_start > now_utc
        if bookable and (first_bookable is None or s_start < first_bookable):
            first_bookable = s_start
        slots.append({
            "start": s_start.isoformat(),
            "end": s_end.isoformat() if s_end else None,
            "expiry": s_expiry.isoformat() if s_expiry else None,
            "bookable": bool(bookable),
            "booked": False,
            "id": offered.get("PowerHourTimeSlotId"),
        })

    summary: dict[str, Any] = {
        "id": event.get("PowerHourEventId"),
        "name": event.get("EventName"),
        "offer_expiry": offer_expiry,
        "first_bookable": first_bookable,
        "slots": sorted(slots, key=lambda x: x["start"]),
    }

    accepted = event.get("TimeslotAccepted")
    if accepted:
        start_dt = _parse_hobart_naive(accepted.get("StartDateTime"), tz)
        end_dt   = _parse_hobart_naive(accepted.get("EndDateTime"), tz)
        # The booked slot is marked `booked`. Aurora+ lets you change your
        # slot until 5 minutes before the new one starts, so the other slots
        # stay bookable on their own ExpiryDateTime while the booked slot has
        # not started. Once it starts, the booking can no longer be changed.
        booked_iso = start_dt.isoformat() if start_dt else None
        started = start_dt is not None and start_dt <= now_utc
        for slot in summary["slots"]:
            slot["booked"] = slot["start"] == booked_iso
            if slot["booked"] or started:
                slot["bookable"] = False
        summary["start"] = start_dt
        summary["end"]   = end_dt
        if start_dt and end_dt and start_dt <= now_utc <= end_dt:
            summary["status"]   = "active"
            summary["rank"]     = _PH_RANK_ACTIVE
            summary["sort_key"] = start_dt
            return summary
        # A booked slot that has not run yet still outranks any open offer.
        if end_dt is not None and end_dt > now_utc:
            summary["status"]   = "confirmed"
            summary["rank"]     = _PH_RANK_CONFIRMED
            summary["sort_key"] = start_dt or end_dt
            return summary
        # Slot already finished — the event is spent.
        return None

    # No slot confirmed yet — show the bookable window (earliest slot start →
    # latest slot end). The event-level StartDateTime is the announcement
    # time, not a power window (issue #11), so it is only a last resort when
    # the API returns no timeslots.
    if slot_starts:
        summary["start"] = min(slot_starts)
        summary["end"]   = max(slot_ends) if slot_ends else None
    else:
        summary["start"] = _parse_hobart_naive(event.get("StartDateTime"), tz)
        summary["end"]   = offer_expiry

    if offer_expiry is None or now_utc >= offer_expiry:
        # Offer closed without a selection — the event is spent.
        return None

    summary["status"]   = "selection_pending"
    summary["rank"]     = _PH_RANK_PENDING
    summary["sort_key"] = first_bookable or offer_expiry
    return summary


# StatisticMetaData for each external statistic registered with the recorder.
# source must equal DOMAIN for external statistics.
_STAT_METADATA: dict[str, StatisticMetaData] = {
    STAT_ID_TOTAL_KWH: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora Total Energy",
        source=DOMAIN,
        statistic_id=STAT_ID_TOTAL_KWH,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
    ),
    STAT_ID_T41_KWH: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora T41 Heating Energy",
        source=DOMAIN,
        statistic_id=STAT_ID_T41_KWH,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
    ),
    STAT_ID_T31_KWH: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora T31 General Energy",
        source=DOMAIN,
        statistic_id=STAT_ID_T31_KWH,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
    ),
    STAT_ID_SOLAR_KWH: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora Solar Feed-in Energy",
        source=DOMAIN,
        statistic_id=STAT_ID_SOLAR_KWH,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
    ),
    STAT_ID_TOTAL_DOLLARS: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora Total Cost",
        source=DOMAIN,
        statistic_id=STAT_ID_TOTAL_DOLLARS,
        unit_of_measurement="AUD",
        unit_class=None,
    ),
    STAT_ID_T41_DOLLARS: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora T41 Heating Cost",
        source=DOMAIN,
        statistic_id=STAT_ID_T41_DOLLARS,
        unit_of_measurement="AUD",
        unit_class=None,
    ),
    STAT_ID_T31_DOLLARS: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora T31 General Cost",
        source=DOMAIN,
        statistic_id=STAT_ID_T31_DOLLARS,
        unit_of_measurement="AUD",
        unit_class=None,
    ),
    STAT_ID_SOLAR_DOLLARS: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora Solar Feed-in Earnings",
        source=DOMAIN,
        statistic_id=STAT_ID_SOLAR_DOLLARS,
        unit_of_measurement="AUD",
        unit_class=None,
    ),
    STAT_ID_T93PEAK_KWH: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora T93 Peak Energy",
        source=DOMAIN,
        statistic_id=STAT_ID_T93PEAK_KWH,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
    ),
    STAT_ID_T93OFFPEAK_KWH: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora T93 Off-Peak Energy",
        source=DOMAIN,
        statistic_id=STAT_ID_T93OFFPEAK_KWH,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
    ),
    STAT_ID_T93PEAK_DOLLARS: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora T93 Peak Cost",
        source=DOMAIN,
        statistic_id=STAT_ID_T93PEAK_DOLLARS,
        unit_of_measurement="AUD",
        unit_class=None,
    ),
    STAT_ID_T93OFFPEAK_DOLLARS: StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Aurora T93 Off-Peak Cost",
        source=DOMAIN,
        statistic_id=STAT_ID_T93OFFPEAK_DOLLARS,
        unit_of_measurement="AUD",
        unit_class=None,
    ),
}

# Tariffs with a named statistic above. Any other tariff key in the hourly
# KilowattHourUsage gets a generated pair of statistics (_tariff_metadata).
_FIXED_TARIFFS = frozenset(
    {TARIFF_T31, TARIFF_T41, TARIFF_T93PEAK, TARIFF_T93OFFPEAK, TARIFF_T140}
)
# Keys that are not tariffs: the day total, and the supply charge (which only
# ever appears in dollars).
_NOT_TARIFFS = frozenset({TARIFF_TOTAL, TARIFF_OTHER})


def _tariff_metadata(
    tariff: str,
) -> Optional[tuple[StatisticMetaData, StatisticMetaData]]:
    """Energy and cost metadata for a tariff that has no named statistic.

    The IDs are ``aurora_energy:<tariff>_kwh`` and ``aurora_energy:<tariff>_dollars``
    with the tariff key slugified: lowercased, and any run of other characters
    replaced by "_". Returns None when either ID would fail the recorder's
    statistic-ID check or would clash with a named statistic.
    """
    slug = slugify(tariff)
    kwh_id = f"{DOMAIN}:{slug}_kwh"
    dollars_id = f"{DOMAIN}:{slug}_dollars"
    if (
        not valid_statistic_id(kwh_id)
        or not valid_statistic_id(dollars_id)
        or kwh_id in _STAT_METADATA
        or dollars_id in _STAT_METADATA
    ):
        return None
    return (
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"Aurora {tariff} Energy",
            source=DOMAIN,
            statistic_id=kwh_id,
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            unit_class="energy",
        ),
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"Aurora {tariff} Cost",
            source=DOMAIN,
            statistic_id=dollars_id,
            unit_of_measurement="AUD",
            unit_class=None,
        ),
    )


def _hour_values(
    kwh_by_tariff: dict[str, Any],
    dollars_for_hour: dict[str, float],
    extras: dict[str, tuple[str, str]],
) -> list[tuple[str, float]]:
    """Each statistic's value for one hour: the named ones, then ``extras``.

    ``extras`` maps a tariff without a named statistic to its (kWh, dollars)
    statistic IDs. Its values are reported as Aurora gives them, with dollars
    distributed by kWh share like the named tariffs.
    """
    t41_kwh        = float(kwh_by_tariff.get(TARIFF_T41)        or 0.0)
    t31_kwh        = float(kwh_by_tariff.get(TARIFF_T31)        or 0.0)
    t93peak_kwh    = float(kwh_by_tariff.get(TARIFF_T93PEAK)    or 0.0)
    t93offpeak_kwh = float(kwh_by_tariff.get(TARIFF_T93OFFPEAK) or 0.0)
    solar_kwh      = abs(float(kwh_by_tariff.get(TARIFF_T140)   or 0.0))
    t41_dollars        = float(dollars_for_hour.get(TARIFF_T41)        or 0.0)
    t31_dollars        = float(dollars_for_hour.get(TARIFF_T31)        or 0.0)
    t93peak_dollars    = float(dollars_for_hour.get(TARIFF_T93PEAK)    or 0.0)
    t93offpeak_dollars = float(dollars_for_hour.get(TARIFF_T93OFFPEAK) or 0.0)
    solar_dollars      = abs(float(dollars_for_hour.get(TARIFF_T140)   or 0.0))
    # Total consumption = all kWh except solar (T140)
    total_kwh = float(sum(
        float(v or 0.0)
        for k, v in kwh_by_tariff.items()
        if k not in (TARIFF_T140, TARIFF_TOTAL)
    ))
    # Total cost = all distributed dollar charges except solar credit
    # (T140) and supply charge ("Other"). Aurora's "Total" key is a
    # summary, also excluded.
    total_dollars = float(sum(
        float(v or 0.0)
        for k, v in dollars_for_hour.items()
        if k not in (TARIFF_T140, TARIFF_OTHER, TARIFF_TOTAL)
    ))

    values = [
        (STAT_ID_TOTAL_KWH,          total_kwh),
        (STAT_ID_T41_KWH,            t41_kwh),
        (STAT_ID_T31_KWH,            t31_kwh),
        (STAT_ID_T93PEAK_KWH,        t93peak_kwh),
        (STAT_ID_T93OFFPEAK_KWH,     t93offpeak_kwh),
        (STAT_ID_SOLAR_KWH,          solar_kwh),
        (STAT_ID_TOTAL_DOLLARS,      total_dollars),
        (STAT_ID_T41_DOLLARS,        t41_dollars),
        (STAT_ID_T31_DOLLARS,        t31_dollars),
        (STAT_ID_T93PEAK_DOLLARS,    t93peak_dollars),
        (STAT_ID_T93OFFPEAK_DOLLARS, t93offpeak_dollars),
        (STAT_ID_SOLAR_DOLLARS,      solar_dollars),
    ]
    for tariff, (kwh_id, dollars_id) in extras.items():
        values.append((kwh_id, float(kwh_by_tariff.get(tariff) or 0.0)))
        values.append((dollars_id, float(dollars_for_hour.get(tariff) or 0.0)))
    return values


def _row_timestamp(row: dict[str, Any]) -> float:
    """Start of a recorder statistics row as a UTC timestamp."""
    start = row["start"]
    if isinstance(start, datetime.datetime):
        return start.timestamp()
    return float(start)


def _t93_component(summary: dict[str, Any], tariff: str) -> Any:
    """Return a T93 kWh component, treating a missing key as 0 when its sibling exists.

    Aurora omits the T93PEAK key from SummaryTotals on weekend days (no peak
    window exists Sat/Sun), which would otherwise surface as "unknown" instead
    of the correct 0 kWh (issue #14). The sibling check keeps genuinely missing
    data (empty summary, non-T93 account) as None. Applied to kWh values only —
    dollar values are reported exactly as Aurora returns them.
    """
    if tariff in summary:
        return summary[tariff]
    sibling = TARIFF_T93OFFPEAK if tariff == TARIFF_T93PEAK else TARIFF_T93PEAK
    return 0.0 if sibling in summary else None


def _consumption_kwh(kwh_by_tariff: dict[str, Any]) -> Optional[float]:
    """Total consumption in a KilowattHourUsage dict: every tariff except T140.

    Aurora's own "Total" is not used, because at the day level it includes
    T140 solar export (API.md's sample: 5.117 + 15.206 + 12.937 = 33.26).
    Summing the components is right however Aurora defines Total. With no
    components the result is None, not Total, which would count export again.
    """
    values = [
        float(v)
        for k, v in kwh_by_tariff.items()
        if k not in (TARIFF_T140, TARIFF_TOTAL) and v is not None
    ]
    return round(sum(values), 3) if values else None


def _distribute_day_dollars_by_kwh(
    hourly: list[dict[str, Any]],
    summary_totals: Optional[dict[str, Any]],
) -> dict[str, dict[str, float]]:
    """Allocate each tariff's day-level dollar value across hours by kWh share.

    Aurora's MeteredUsageRecords expose per-hour KilowattHourUsage but the
    matching DollarValueUsage dict is null at the hour level — dollar figures
    only appear at the day level via SummaryTotals. To produce useful hourly
    cost statistics we read each tariff's day total and weight it by that
    hour's share of the day's kWh for the same tariff.

    Returns a dict keyed by the record's StartTime string, mapping to a
    per-tariff dict of distributed dollar values for that hour. Tariffs
    absent from summary_totals contribute 0; tariffs with zero day-kWh also
    contribute 0 (avoids division by zero — any latent dollar value would
    have nothing to weight against).
    """
    day_dollars: dict[str, Any] = {}
    if summary_totals:
        day_dollars = summary_totals.get("DollarValueUsage") or {}

    day_kwh: dict[str, float] = {}
    for record in hourly:
        kwh = record.get("KilowattHourUsage") or {}
        for tariff, val in kwh.items():
            day_kwh[tariff] = day_kwh.get(tariff, 0.0) + float(val or 0.0)

    result: dict[str, dict[str, float]] = {}
    for record in hourly:
        start = record.get("StartTime") or ""
        kwh = record.get("KilowattHourUsage") or {}
        per_tariff: dict[str, float] = {}
        for tariff, day_dol in day_dollars.items():
            day_total = day_kwh.get(tariff, 0.0)
            hour_val = float(kwh.get(tariff) or 0.0)
            if day_total != 0.0:
                per_tariff[tariff] = float(day_dol or 0.0) * (hour_val / day_total)
            else:
                per_tariff[tariff] = 0.0
        result[start] = per_tariff
    return result


class AuroraCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that polls the Aurora+ API and manages statistics injection."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AuroraApiClient,
        entry: ConfigEntry,
        tz: datetime.tzinfo,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=None,
        )
        self.client = client
        self.entry = entry
        # Australia/Hobart, resolved off the event loop by async_setup_entry.
        # Use it instead of building a ZoneInfo anywhere in this module: the
        # first construction reads tzdata from disk and blocks the loop.
        self._tz = tz
        # Persistent store for tracking which dates have been injected into recorder
        self._store: Store = Store(
            hass, version=1, key=f"{DOMAIN}_{entry.entry_id}_backfill"
        )
        self._injected_dates: set[str] = set()
        self._store_loaded = False
        self._backfill_done = False
        self._nmi: Optional[str] = None
        self._last_powerhour_all_date: Optional[datetime.date] = None
        # Raw /powerhour/upcoming-active events and the active premise from the
        # last poll, for the book_power_hour action.
        self.powerhour_events: list[dict[str, Any]] = []
        self.active_premise: dict[str, Any] = {}
        self._powerhour_savings_cache: Optional[float] = None
        self._today_base_sums: dict[str, float] = {}
        self._today_base_date: Optional[datetime.date] = None
        self._reconcile_finished = False
        # Tariffs without a named statistic, seen since startup: tariff key ->
        # (kWh ID, dollars ID), or () for a key that cannot have statistics.
        self._extra_ids: dict[str, tuple[str, ...]] = {}
        self._extra_metadata: dict[str, StatisticMetaData] = {}
        # Last row this run queued for each statistic from a past day, as
        # (start, sum). The recorder may not have committed it yet.
        self._queued_rows: dict[str, tuple[datetime.datetime, float]] = {}
        # Days EVENT_STATISTICS_UPDATED has been fired for since startup, so the
        # startup reconcile and the first poll never both announce one day.
        self._announced_dates: set[str] = set()
        # PowerHourEventIds already announced as offered / as having savings,
        # persisted so a restart never re-announces them. None until the first
        # successful fetch seeds them silently (a fresh install, or an upgrade
        # from before 1.4.0), so events that already existed are not announced.
        self._offered_ph_ids: Optional[set[int]] = None
        self._credited_ph_ids: Optional[set[int]] = None
        # Bus events built during an update, fired once its sensors are written.
        self._pending_events: list[tuple[str, dict[str, Any]]] = []

    # ------------------------------------------------------------------
    # Core update method
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch fresh data from the Aurora+ API."""
        # Load backfill state from storage on first call
        if not self._store_loaded:
            stored = await self._store.async_load() or {}
            self._injected_dates = set(stored.get("injected_dates", []))
            self._today_base_sums = dict(stored.get("today_base_sums") or {})
            offered = stored.get("announced_powerhour_ids")
            self._offered_ph_ids = set(offered) if offered is not None else None
            credited = stored.get("credited_powerhour_ids")
            self._credited_ph_ids = set(credited) if credited is not None else None
            date_str = stored.get("today_base_date")
            if date_str:
                try:
                    self._today_base_date = datetime.date.fromisoformat(date_str)
                except (TypeError, ValueError):
                    self._today_base_date = None
            self._store_loaded = True

        try:
            customer_data = await self.client.async_get_customer_data()
            # Extract active premise for correct service agreement ID and NMI
            _customer = customer_data[0] if isinstance(customer_data, list) else customer_data
            _premises = _customer.get("Premises") or []
            _active = next((p for p in _premises if p.get("IsActive")), _premises[0] if _premises else {})
            _sa_id = _active.get("ServiceAgreementID") or self.client._service_agreement_id
            _meters = _active.get("Meters") or []
            _nmi = _meters[0].get("NMI") if _meters else None
            # Update client with correct service agreement ID (fixes stale config entries)
            self.client._service_agreement_id = _sa_id
            usage_data = await self.client.async_get_usage(timespan="day", index=-1, nmi=_nmi)
        except TokenRefreshError as err:
            # Only a 401/403 from the refresh endpoint, or no stored token at
            # all. A refresh that failed any other way (AuroraApiError:
            # network, timeout, 5xx, bad body) becomes UpdateFailed below and
            # is retried at the next poll.
            raise ConfigEntryAuthFailed(
                "Aurora+ authentication tokens expired — please re-authenticate"
            ) from err
        except Exception as err:
            raise UpdateFailed(f"Error communicating with Aurora+ API: {err}") from err

        # Fetch Power Hours data — isolated try/except so failures don't break main update
        powerhour_upcoming: list[dict] = []
        try:
            powerhour_upcoming = await self.client.async_get_powerhour_upcoming()
            self.powerhour_events = powerhour_upcoming or []
            await self._queue_powerhour_offers(powerhour_upcoming)
            today = dt_util.now().date()
            if self._last_powerhour_all_date != today:
                ph_all = await self.client.async_get_powerhour_all()
                self._last_powerhour_all_date = today
                self._powerhour_savings_cache = self._calculate_total_savings(ph_all)
                await self._queue_powerhour_savings(ph_all)
        except Exception as err:
            _LOGGER.warning("Aurora+: Power Hours fetch failed: %s", err)

        # Fetch billing period totals — isolated try/except
        billing_period: dict = {}
        try:
            billing_period = await self.client.async_get_billing_period(
                self.client._service_agreement_id, self.client._customer_id
            )
        except Exception as err:
            _LOGGER.warning("Aurora+: billing-period fetch failed: %s", err)

        # Fetch payment status — isolated try/except
        payment_status: dict = {}
        try:
            payment_status = await self.client.async_get_payment_status(
                self.client._service_agreement_id
            )
        except Exception as err:
            _LOGGER.warning("Aurora+: payment status fetch failed: %s", err)

        parsed = self._parse(customer_data, usage_data, powerhour_upcoming, billing_period, payment_status)
        parsed[SENSOR_PH_TOTAL_SAVINGS] = self._powerhour_savings_cache
        self._nmi = parsed.get("nmi")

        # Reconcile history once per HA startup in the background so it does not
        # block async_config_entry_first_refresh (which would trigger the HA
        # "waiting for integrations" bootstrap warning for 7+ sequential API calls).
        if not self._backfill_done:
            self._backfill_done = True
            self.entry.async_create_background_task(
                self.hass,
                self._reconcile_and_update_base(),
                "aurora_energy_reconcile",
            )

        # Inject completed days (yesterday, or the day before if Aurora
        # delivered it late)
        await self._inject_recent_days(usage_data, _nmi)

        # Fetch today's partial data and inject it on every poll
        await self._fetch_and_inject_today(_nmi)

        return parsed

    # ------------------------------------------------------------------
    # Data parsing
    # ------------------------------------------------------------------

    def _parse(
        self,
        customer: Any,
        usage: dict[str, Any],
        powerhour_upcoming: Optional[list] = None,
        billing_period: Optional[dict] = None,
        payment_status: Optional[dict] = None,
    ) -> dict[str, Any]:
        """Normalise raw API responses into a flat dict for sensors."""
        if isinstance(customer, list):
            customer = customer[0] if customer else {}
        premises = customer.get("Premises") or []
        # Use the active premise; fall back to first if none found
        premise = next(
            (p for p in premises if p.get("IsActive")),
            premises[0] if premises else {},
        )
        self.active_premise = premise
        meters = premise.get("Meters") or []
        data: dict[str, Any] = {}
        data["nmi"] = meters[0].get("NMI") if meters else None

        # Billing fields — nested inside first Premise
        data["estimated_balance"] = premise.get("EstimatedBalance")
        data["amount_owed"] = premise.get("AmountOwed")
        data["unbilled_amount"] = premise.get("UnbilledAmount")
        data["average_daily_usage"] = premise.get("AverageDailyUsage")
        data["usage_days_remaining"] = premise.get("UsageDaysRemaining")
        data["bill_total_amount"] = premise.get("BillTotalAmount")

        # Group A: extra fields from existing /customers/current response
        data[SENSOR_BILL_DUE]          = _parse_date_field(premise.get("BillDue"))
        data[SENSOR_OVERDUE_AMOUNT]    = premise.get("BillOverDueAmount")
        data[SENSOR_UNPAID_BILLS]      = premise.get("NumberOfUnpaidBills")
        data[SENSOR_TARIFF_PERIOD_END] = _parse_date_field(premise.get("CurrentTimeOfUsePeriodEndDate"))
        data[SENSOR_UNREAD_NOTIFS]     = customer.get("UnreadNotificationsCount")
        data[SENSOR_ACTUAL_BALANCE]    = premise.get("ActualBalance")
        data[SENSOR_NEXT_BILL_DATE]    = _parse_date_field(premise.get("BillNextRun"))
        data[SENSOR_BALANCE_UPDATED]   = _parse_date_field(premise.get("BalanceLastUpdatedDate"))

        # Usage summary totals
        summary = usage.get("SummaryTotals", {})
        kwh_summary: dict[str, Any] = summary.get("KilowattHourUsage") or {}
        dollar_summary: dict[str, Any] = summary.get("DollarValueUsage") or {}

        # Consumption excludes solar export, which Aurora's kWh "Total" counts.
        # The dollar Total is the net cost: supply charge in, solar credit out.
        data["total_kwh"] = _consumption_kwh(kwh_summary)
        data["total_dollars"] = dollar_summary.get(TARIFF_TOTAL)
        data["t41_kwh"] = kwh_summary.get(TARIFF_T41)
        data["t41_dollars"] = dollar_summary.get(TARIFF_T41)
        data["t31_kwh"] = kwh_summary.get(TARIFF_T31)
        data["t31_dollars"] = dollar_summary.get(TARIFF_T31)

        # T93 Time-of-Use tariff (peak / off-peak) — None for non-T93 accounts.
        # kWh components use _t93_component so weekend days (no peak window,
        # T93PEAK key omitted by Aurora) read 0 instead of unknown (#14).
        # Dollar fields intentionally stay as-reported (None when omitted).
        data["t93peak_kwh"]        = _t93_component(kwh_summary, TARIFF_T93PEAK)
        data["t93peak_dollars"]    = dollar_summary.get(TARIFF_T93PEAK)
        data["t93offpeak_kwh"]     = _t93_component(kwh_summary, TARIFF_T93OFFPEAK)
        data["t93offpeak_dollars"] = dollar_summary.get(TARIFF_T93OFFPEAK)

        # Solar feed-in — T140 tariff (negative dollars = earnings from export)
        t140_kwh = kwh_summary.get(TARIFF_T140)
        t140_dollars = dollar_summary.get(TARIFF_T140)
        data["solar_feedin_kwh"] = t140_kwh
        data["solar_feedin_dollars"] = abs(t140_dollars) if t140_dollars is not None else None

        # Group B: billing period totals (/usage/billing-period)
        bp_summary = (billing_period or {}).get("SummaryTotals") or {}
        bp_kwh = bp_summary.get("KilowattHourUsage") or {}
        bp_dollars = bp_summary.get("DollarValueUsage") or {}
        data[SENSOR_BP_KWH]  = _consumption_kwh(bp_kwh)
        data[SENSOR_BP_COST] = bp_dollars.get(TARIFF_TOTAL)
        t140_bp = bp_dollars.get(TARIFF_T140)
        data[SENSOR_BP_SOLAR_KWH]      = bp_kwh.get(TARIFF_T140)
        data[SENSOR_BP_SOLAR_EARNINGS] = abs(t140_bp) if t140_bp is not None else None
        # Anchor for the billing-period sensors' last_reset — these totals drop
        # back to zero when Aurora rolls the cycle over (issue #15).
        data["billing_period_start"] = (billing_period or {}).get("StartDate")

        # Group C: payment status (/payment/activepayment/{accountNumber})
        data[SENSOR_DIRECT_DEBIT]  = (payment_status or {}).get("IsDirectDebitActive")
        data[SENSOR_AUTO_PAYMENT]  = (payment_status or {}).get("IsAutoPaymentActive")

        # Raw records + metadata for statistics injection
        data["metered_records"] = usage.get("MeteredUsageRecords", [])
        data["no_data_flag"] = usage.get("NoDataFlag", False)
        data["start_date"] = usage.get("StartDate")

        # Power Hours
        now_utc = dt_util.utcnow()
        # /powerhour/upcoming-active is ordered by announcement time, so its
        # first element can be a stale open offer that outranks an event the
        # customer has already booked (issue #16). Rank every live event by
        # relevance and drive the sensors from the best one.
        candidates = [
            summary
            for summary in (
                _summarise_powerhour_event(e, now_utc, self._tz)
                for e in powerhour_upcoming or []
            )
            if summary is not None
        ]
        _epoch = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
        candidates.sort(key=lambda s: (s["rank"], s["sort_key"] or _epoch))
        # Every live event, most relevant first, so events[0] is the one the
        # sensors describe (#33: a booking in one event alongside another
        # event's open offer).
        data[SENSOR_PH_EVENTS] = [
            {
                "id": s["id"],
                "name": s["name"],
                "status": s["status"],
                "start": _iso(s.get("start")),
                "end": _iso(s.get("end")),
                "selection_deadline": _iso(s["offer_expiry"]),
                "first_slot_start": _iso(s["first_bookable"]),
                "slots": s["slots"],
            }
            for s in candidates
        ]
        if candidates:
            best = candidates[0]
            data[SENSOR_PH_STATUS]             = best["status"]
            data[SENSOR_PH_EVENT_NAME]         = best["name"]
            data[SENSOR_PH_START]              = best["start"]
            data[SENSOR_PH_END]                = best["end"]
            data[SENSOR_PH_SELECTION_DEADLINE] = best["offer_expiry"]
            data[SENSOR_PH_FIRST_SLOT_START]   = best["first_bookable"]
            data[SENSOR_PH_SLOTS]              = best.get("slots", [])
        else:
            data[SENSOR_PH_STATUS]             = "no_event"
            data[SENSOR_PH_EVENT_NAME]         = None
            data[SENSOR_PH_START]              = None
            data[SENSOR_PH_END]                = None
            data[SENSOR_PH_SELECTION_DEADLINE] = None
            data[SENSOR_PH_FIRST_SLOT_START]   = None
            data[SENSOR_PH_SLOTS]              = []

        return data

    # ------------------------------------------------------------------
    # Statistics injection
    # ------------------------------------------------------------------

    @staticmethod
    def _has_real_kwh_data(records: list[dict[str, Any]]) -> bool:
        """Return True if any hourly record contains non-zero kWh consumption.

        NoDataFlag from the API is unreliable — records can contain valid data
        even when the flag is True. This check uses the actual record values
        so that days with real usage are never skipped.
        """
        for record in records:
            if record.get("TimeMeasureUnit") != "Hour":
                continue
            kwh = record.get("KilowattHourUsage") or {}
            if any(float(v or 0) > 0 for v in kwh.values()):
                return True
        return False

    @staticmethod
    def _is_day_complete(records: list[dict[str, Any]]) -> bool:
        """Return True once Aurora has delivered every hour of the day.

        Hours Aurora has not delivered yet carry ``KilowattHourUsage: null``;
        delivered hours carry a dict, with explicit zeros when nothing was
        used. Aurora delivers meter data in fixed AEST (NEM) days, so during
        AEDT the first local hour (00:00-01:00, 13:00-14:00 UTC) arrives with
        the *previous* day's delivery and the rest a day later (#17).
        SummaryTotals cannot be used here: it is also summed over the AEST
        day, so it never matches the hourly records during AEDT.
        """
        hourly = [r for r in records if r.get("TimeMeasureUnit") == "Hour"]
        return bool(hourly) and all(
            r.get("KilowattHourUsage") is not None for r in hourly
        )

    def _extra_stat_ids(
        self, records: Iterable[dict[str, Any]]
    ) -> dict[str, tuple[str, str]]:
        """Statistic IDs of every tariff in ``records`` without a named statistic.

        Maps tariff key -> (kWh ID, dollars ID), sorted by key. Only Hour
        records are read: a tariff gets statistics on the days Aurora meters
        it. A key whose IDs would be invalid or already taken (by a named
        statistic, or another key that slugifies the same) is skipped with
        one warning per run.
        """
        found: set[str] = set()
        for record in records:
            if record.get("TimeMeasureUnit") == "Hour":
                found.update(record.get("KilowattHourUsage") or {})
        extras: dict[str, tuple[str, str]] = {}
        for tariff in sorted(found - _FIXED_TARIFFS - _NOT_TARIFFS):
            if tariff not in self._extra_ids:
                meta = _tariff_metadata(tariff)
                if meta is None or any(
                    m["statistic_id"] in self._extra_metadata for m in meta
                ):
                    _LOGGER.warning(
                        "Aurora+: no statistics for tariff %r: its statistic ID "
                        "is invalid or already used", tariff,
                    )
                    self._extra_ids[tariff] = ()
                else:
                    for m in meta:
                        self._extra_metadata[m["statistic_id"]] = m
                    self._extra_ids[tariff] = (
                        meta[0]["statistic_id"], meta[1]["statistic_id"])
                    _LOGGER.info(
                        "Aurora+: recording tariff %s as %s and %s",
                        tariff, *self._extra_ids[tariff],
                    )
            ids = self._extra_ids[tariff]
            if ids:
                extras[tariff] = (ids[0], ids[1])
        return extras

    def _extra_ids_in(self, records: Iterable[dict[str, Any]]) -> list[str]:
        """Flat list of the generated statistic IDs for ``records``."""
        return [
            stat_id
            for ids in self._extra_stat_ids(records).values()
            for stat_id in ids
        ]

    async def _get_sums_before(
        self,
        dt: datetime.datetime,
        extra_ids: Iterable[str] = (),
        *,
        named: bool = True,
    ) -> dict[str, float]:
        """Query the recorder for the last cumulative sum before a given datetime.

        Used as the starting baseline whenever a day is (re-)injected, so its
        rows continue monotonically from the day before it rather than from the
        recorder's high-water mark — which can be a later day's partial rows
        and would otherwise show up as a large negative delta in the dashboard.

        Searches the 48 hours before ``dt`` first, then widens to daily rows
        over 400 days, so a multi-day gap (e.g. expired tokens) does not reset
        a statistic's cumulative sum to zero. A tariff's generated statistics
        are covered the same way when passed in ``extra_ids``; ``named=False``
        queries only those.
        """
        sums: dict[str, float] = {}
        missing = set(_STAT_METADATA) if named else set()
        missing.update(extra_ids)
        for window, period in (
            (datetime.timedelta(hours=48), "hour"),
            (datetime.timedelta(days=400), "day"),
        ):
            result: dict = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass, dt - window, dt,
                set(missing),
                period, None, {"sum"},
            )
            for stat_id in list(missing):
                entries = result.get(stat_id) or []
                if entries:
                    last = max(entries, key=lambda e: e["start"])
                    sums[stat_id] = float(last.get("sum") or 0.0)
                    missing.discard(stat_id)
            if not missing:
                break
        for stat_id in missing:
            sums[stat_id] = 0.0
        return sums

    async def _closing_sums_before(
        self, dt: datetime.datetime, stat_ids: Iterable[str]
    ) -> dict[str, float]:
        """Each statistic's cumulative sum just before ``dt``, without a read race.

        A plain recorder read can miss rows this run queued moments ago (see
        _seed_today_base_if_yesterday). Any such row was queued by this run,
        and _queued_rows holds the last one per statistic, so a statistic's
        sum is the later of that row and the last row the recorder has
        committed before ``dt``. A committed row later than the queued one
        must come from an earlier run, so reading it cannot race. A statistic
        with no row before ``dt`` sums to 0.

        Only a queued row before ``dt`` is used. For today's base ``dt`` is
        midnight and every queued row is from a past day.
        """
        wanted = set(stat_ids)
        queued: dict[str, tuple[datetime.datetime, float]] = {}
        for stat_id in wanted:
            row = self._queued_rows.get(stat_id)
            if row is not None and row[0] < dt:
                queued[stat_id] = row
        sums: dict[str, float] = {}
        if queued:
            since = min(start for start, _ in queued.values())
            result: dict = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass, since, dt,
                set(queued),
                "hour", None, {"sum"},
            )
            for stat_id, (start, total) in queued.items():
                later = [
                    e for e in result.get(stat_id) or []
                    if _row_timestamp(e) > start.timestamp()
                ]
                if later:
                    last = max(later, key=_row_timestamp)
                    total = float(last.get("sum") or 0.0)
                sums[stat_id] = total
        rest = wanted - set(queued)
        if rest:
            sums.update(await self._get_sums_before(dt, rest, named=False))
        return sums

    def _injected_local_dates(self) -> set[datetime.date]:
        """Hobart-local dates of every injected day."""
        dates = set()
        for key in self._injected_dates:
            day = _hobart_date(key, self._tz)
            if day is not None:
                dates.add(day)
        return dates

    async def _inject_recent_days(
        self, yesterday_usage: dict[str, Any], nmi: Optional[str]
    ) -> None:
        """Inject yesterday, and the day before if Aurora delivered it late.

        A day is injected once Aurora has delivered every hour of it. During
        AEDT the first local hour arrives a day before the rest (#17), so "has
        some data" is not enough — a day marked injected early would never be
        revisited when the remaining hours land.

        Normally only yesterday (index=-1) is pending. If Aurora delivers a day
        more than a day late, it has already moved to index=-2 by the time it
        completes; it is fetched and injected here so it does not wait for an
        HA restart. Yesterday is then re-injected on top of it — completed or
        not — so the cumulative sums stay continuous across both days.
        """
        y_key = yesterday_usage.get("StartDate")
        y_records = yesterday_usage.get("MeteredUsageRecords", [])
        y_day = _hobart_date(y_key, self._tz)
        if not y_key or y_day is None:
            return
        y_ready = self._has_real_kwh_data(y_records) and self._is_day_complete(y_records)

        chain: list[tuple[str, list[dict], Optional[dict], bool]] = []
        # Only fetch index=-2 when it is missing — normally it was injected
        # yesterday, so this costs no extra request. Until the startup
        # reconcile has run, injected_dates is incomplete and the reconcile
        # covers index=-2 itself.
        if (
            self._reconcile_finished
            and y_day - datetime.timedelta(days=1) not in self._injected_local_dates()
        ):
            try:
                prev = await self.client.async_get_usage(
                    timespan="day", index=-2, nmi=nmi)
            except Exception as err:
                _LOGGER.debug("Aurora+: could not fetch index -2: %s", err)
                prev = {}
            p_key = prev.get("StartDate")
            p_records = prev.get("MeteredUsageRecords", [])
            if (
                p_key
                and self._has_real_kwh_data(p_records)
                and self._is_day_complete(p_records)
            ):
                _LOGGER.info("Aurora+: %s was delivered late, injecting it", p_key)
                chain.append((p_key, p_records, prev.get("SummaryTotals"), True))
                if self._has_real_kwh_data(y_records):
                    chain.append(
                        (y_key, y_records, yesterday_usage.get("SummaryTotals"), y_ready))
        if not chain and y_ready and y_key not in self._injected_dates:
            chain.append((y_key, y_records, yesterday_usage.get("SummaryTotals"), True))
        if not chain:
            return

        day_start = dt_util.parse_datetime(chain[0][0])
        if day_start is None:
            return
        # Complete days recorded for the first time. Yesterday re-injected on
        # top of a late day was already announced, so it is not announced again.
        new_days = [
            link[0] for link in chain
            if link[3] and link[0] not in self._injected_dates
        ]
        # Start every tariff seen anywhere in the chain from its sum before the
        # chain, so a tariff that only appears in its last day still continues.
        sums = await self._get_sums_before(
            dt_util.as_utc(day_start),
            self._extra_ids_in(r for link in chain for r in link[1]),
        )
        for date_key, records, summary_totals, complete in chain:
            sums = await self._inject_statistics(
                records, date_key, sums,
                summary_totals=summary_totals, mark_injected=complete)
        # An incomplete yesterday is no baseline for today: it is re-injected,
        # and re-seeds the base, once its remaining hours arrive.
        if chain[-1][3]:
            await self._seed_today_base_if_yesterday(chain[-1][0], sums)
        for date_key in new_days:
            self._announce_day(date_key)

    def _announce_day(self, date_key: str) -> None:
        """Fire EVENT_STATISTICS_UPDATED for a day recorded for the first time (#30).

        Fired once the day's rows are queued with the recorder, which commits
        them shortly after. Today's partial rows and re-injections of days
        already recorded are never announced.
        """
        if date_key in self._announced_dates:
            return
        day = _hobart_date(date_key, self._tz)
        if day is None:
            return
        self._announced_dates.add(date_key)
        self.hass.bus.async_fire(
            EVENT_STATISTICS_UPDATED,
            {"date": day.isoformat(), "config_entry_id": self.entry.entry_id},
        )
        _LOGGER.debug("Aurora+: fired %s for %s", EVENT_STATISTICS_UPDATED, day)

    async def _seed_today_base_if_yesterday(
        self, date_key: str, sums: dict[str, float]
    ) -> None:
        """Use a just-injected day's closing sums as today's base, if it was yesterday.

        Today's rows must continue from the end of yesterday. When yesterday is
        injected in the same poll as today's partial data (the normal case
        during AEDT, when both arrive in one Aurora delivery), its import is
        still queued in the recorder, so re-reading the recorder would race —
        the in-memory sums are the authoritative value. This overrides a base
        already captured today: it was derived before yesterday was complete.
        """
        today = dt_util.now(self._tz).date()
        if _hobart_date(date_key, self._tz) != today - datetime.timedelta(days=1):
            return
        self._today_base_sums = dict(sums)
        self._today_base_date = today
        await self._persist_state()
        _LOGGER.debug("Aurora+: seeded today's base sums from %s", date_key)

    async def _reconcile_and_update_base(self) -> None:
        """Background task: reconcile history (re-seeds today's base itself).

        Today's rows are then rewritten straight away rather than at the next
        hourly poll, so a repaired history does not leave today sitting on a
        stale base (a visible step at midnight) for up to an hour.
        """
        try:
            await self._reconcile_history()
        except Exception as err:
            _LOGGER.error("Aurora+: history reconciliation failed: %s", err)
        finally:
            self._reconcile_finished = True
        try:
            await self._fetch_and_inject_today(self._nmi)
        except Exception as err:
            _LOGGER.debug("Aurora+: post-reconcile today injection failed: %s", err)

    async def _reconcile_history(self) -> dict[str, float]:
        """Fetch the last BACKFILL_DAYS days and re-inject any that are missing.

        Unlike the old _backfill_history, this method queries the recorder for
        the cumulative sum *just before* the earliest available day so that
        re-injected rows continue monotonically from the correct baseline
        instead of from the current recorder high-water mark.
        """
        _LOGGER.info("Aurora+: reconciling last %d days of history", BACKFILL_DAYS)
        # Days recorded before this startup. A day missing from it is new (HA
        # was down when it arrived) and is announced; an empty set means a
        # fresh install, whose 7-day backfill is not announced.
        previously_injected = set(self._injected_dates)
        available: list[tuple[str, list[dict], dict]] = []
        for idx in range(-BACKFILL_DAYS, 0):
            try:
                usage = await self.client.async_get_usage(
                    timespan="day", index=idx, nmi=getattr(self, "_nmi", None))
                date_key = usage.get("StartDate")
                records = usage.get("MeteredUsageRecords", [])
                if idx == -1 and date_key and not self._is_day_complete(records):
                    # Yesterday is still partly undelivered (normal during AEDT
                    # until the morning delivery). Leave it for the regular poll,
                    # and un-mark it in case an older version marked it early.
                    self._injected_dates.discard(date_key)
                    _LOGGER.debug(
                        "Aurora+: %s not fully delivered yet, deferring", date_key
                    )
                    continue
                if date_key and self._has_real_kwh_data(records):
                    available.append((date_key, records, usage.get("SummaryTotals")))
            except Exception as err:
                _LOGGER.warning(
                    "Aurora+: could not fetch history index %d: %s", idx, err
                )
        if not available:
            return await self._get_last_sums()
        available.sort(key=lambda x: x[0])
        earliest_dt = dt_util.parse_datetime(available[0][0])
        if earliest_dt is None:
            return await self._get_last_sums()
        # Every tariff seen in any of the days is carried through the whole
        # chain, so the seeded base includes it even if yesterday lacked it.
        sums = await self._get_sums_before(
            dt_util.as_utc(earliest_dt),
            self._extra_ids_in(r for day in available for r in day[1]),
        )
        for date_key, records, summary_totals in available:
            self._injected_dates.discard(date_key)
            sums = await self._inject_statistics(
                records, date_key, sums, summary_totals=summary_totals)
        await self._seed_today_base_if_yesterday(available[-1][0], sums)
        if previously_injected:
            for date_key, _records, _totals in available:
                if date_key not in previously_injected:
                    self._announce_day(date_key)
        return sums

    async def _persist_state(self) -> None:
        """Persist backfill state and today's intraday baseline to storage."""
        await self._store.async_save(
            {
                # Sorted for readability only — the keys are UTC ISO strings,
                # so lexical order is chronological. Nothing depends on it.
                "injected_dates": sorted(self._injected_dates),
                "today_base_sums": dict(self._today_base_sums),
                "today_base_date": (
                    self._today_base_date.isoformat()
                    if self._today_base_date
                    else None
                ),
                # None (not yet seeded) is saved as None, so it stays unseeded.
                "announced_powerhour_ids": (
                    sorted(self._offered_ph_ids)
                    if self._offered_ph_ids is not None
                    else None
                ),
                "credited_powerhour_ids": (
                    sorted(self._credited_ph_ids)
                    if self._credited_ph_ids is not None
                    else None
                ),
            }
        )

    async def _get_last_sums(self, extra_ids: Iterable[str] = ()) -> dict[str, float]:
        """Retrieve the last cumulative sum for each statistic from the recorder.

        Covers the named statistics plus any generated ones in ``extra_ids``.
        The types argument must explicitly include "sum" — passing set() causes
        HA to return rows with only start/end, which would silently default the
        sum to 0 and reset cumulative totals on every call.
        """
        sums: dict[str, float] = {}
        for stat_id in [*_STAT_METADATA, *extra_ids]:
            last = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 1, stat_id, True, {"sum"}
            )
            if last and stat_id in last and last[stat_id]:
                sums[stat_id] = float(last[stat_id][0].get("sum") or 0.0)
            else:
                sums[stat_id] = 0.0
        return sums

    async def _inject_statistics(
        self,
        records: list[dict[str, Any]],
        date_key: str,
        sums: dict[str, float] | None = None,
        summary_totals: Optional[dict[str, Any]] = None,
        mark_injected: bool = True,
    ) -> dict[str, float]:
        """Inject hourly metered records as external statistics into the recorder.

        StatisticData.sum must be a monotonically increasing cumulative total.
        StatisticData.state holds the per-period (hourly) value.

        Args:
            sums: Starting cumulative sums. If None, reads them from the recorder.
            summary_totals: The day-level SummaryTotals block from the API
                response. Required for non-zero dollar values — Aurora only
                returns DollarValueUsage at the day level (per-hour records
                have a null DollarValueUsage). Day totals are then distributed
                across hours weighted by per-hour kWh share.
            mark_injected: False when re-chaining a day that is not complete
                yet, so it is injected again once its remaining hours arrive.

        Returns:
            The updated cumulative sums after all records have been processed.
        """
        # Process only hourly records — the Day-level record has null KilowattHourUsage
        hourly = [r for r in records if r.get("TimeMeasureUnit") == "Hour"]
        extras = self._extra_stat_ids(hourly)
        extra_ids = [stat_id for ids in extras.values() for stat_id in ids]
        if sums is None:
            sums = await self._get_last_sums(extra_ids)
        # Callers start each chain with every tariff in it, so this only guards
        # a tariff the incoming sums lack: it continues from before this day.
        missing = [stat_id for stat_id in extra_ids if stat_id not in sums]
        day_start = dt_util.parse_datetime(date_key) if missing else None
        if day_start is not None:
            sums.update(
                await self._closing_sums_before(dt_util.as_utc(day_start), missing))
        for stat_id in missing:
            sums.setdefault(stat_id, 0.0)

        stats = self._build_statistics(hourly, summary_totals, sums, extras)
        self._submit_statistics(stats, past_day=True)

        if mark_injected:
            self._injected_dates.add(date_key)
            await self._persist_state()
        _LOGGER.debug("Aurora+: injected statistics for %s", date_key)
        return sums

    async def _fetch_and_inject_today(self, nmi: Optional[str]) -> None:
        """Attempt to fetch today's partial data via index=0 and inject it.

        index=0 is undocumented — may return an error or yesterday's date.
        All failures are silent at DEBUG level so they don't disrupt the main update.
        """
        today = dt_util.now(self._tz).date()
        try:
            usage = await self.client.async_get_usage(timespan="day", index=0, nmi=nmi)
        except Exception as err:
            _LOGGER.debug("Aurora+: today's data (index=0) unavailable: %s", err)
            return

        date_key = usage.get("StartDate")
        records = usage.get("MeteredUsageRecords", [])

        # StartDate is UTC and represents the start of a Hobart-local day.
        # In AEST (UTC+10) the Hobart day boundary is 14:00 UTC the previous
        # calendar day; in AEDT (UTC+11) it is 13:00 UTC. Comparing the raw
        # YYYY-MM-DD prefix to today's Hobart date therefore always fails
        # during Hobart daylight hours — convert to Hobart-local first.
        returned_date = _hobart_date(date_key, self._tz)
        if returned_date != today:
            _LOGGER.debug(
                "Aurora+: index=0 returned Hobart date %s, not today (%s), skipping",
                returned_date,
                today,
            )
            return
        if not self._has_real_kwh_data(records):
            return
        if not self._reconcile_finished:
            # Startup reconcile may still be rewriting the days before today;
            # a base read now could be stale. The next poll picks today up.
            _LOGGER.debug("Aurora+: history reconcile still running, deferring today")
            return

        await self._inject_today_statistics(
            records,
            date_key,
            summary_totals=usage.get("SummaryTotals"),
        )

    async def _inject_today_statistics(
        self,
        records: list[dict[str, Any]],
        date_key: str,
        summary_totals: Optional[dict[str, Any]] = None,
    ) -> None:
        """Inject today's partial hourly records using a stable midnight base sum.

        Re-injecting the same start times via async_add_external_statistics replaces
        existing rows — so calling this on every poll is safe and keeps cumulative
        sums consistent. Unlike _inject_statistics, this method intentionally does
        NOT add date_key to _injected_dates so today is always re-injectable.

        summary_totals is the day-level SummaryTotals block from the API response;
        required for non-zero dollar values (Aurora returns hourly DollarValueUsage
        as null — see _distribute_day_dollars_by_kwh).
        """
        today = dt_util.now(self._tz).date()

        # Capture the base once per calendar day (persisted across restarts),
        # unless injecting yesterday already seeded it. It is the recorder's sum
        # just before today's midnight: the last row overall would be today's
        # own partial rows from earlier polls, inflating the base (#17).
        if self._today_base_date != today:
            day_start = dt_util.parse_datetime(date_key)
            if day_start is None:
                return
            self._today_base_sums = await self._get_sums_before(
                dt_util.as_utc(day_start)
            )
            self._today_base_date = today
            await self._persist_state()
            _LOGGER.debug("Aurora+: captured today's base sums for %s", today)

        hourly = [r for r in records if r.get("TimeMeasureUnit") == "Hour"]
        extras = self._extra_stat_ids(hourly)
        # A tariff the base lacks (first seen since the base was taken, absent
        # yesterday, or a base saved before generated statistics existed) must
        # continue from its own sum at midnight, not restart at 0. That sum
        # comes from _closing_sums_before, which uses the in-memory value for
        # rows this run queued, so it does not race the recorder either.
        missing = [
            stat_id
            for ids in extras.values()
            for stat_id in ids
            if stat_id not in self._today_base_sums
        ]
        if missing:
            day_start = dt_util.parse_datetime(date_key)
            if day_start is None:
                return
            closing = await self._closing_sums_before(
                dt_util.as_utc(day_start), missing)
            for stat_id, total in closing.items():
                self._today_base_sums.setdefault(stat_id, total)
            await self._persist_state()
            _LOGGER.debug("Aurora+: added %s to today's base sums", sorted(closing))

        sums = dict(self._today_base_sums)  # mutable copy — never mutate the cached base
        # New stat IDs added in a release won't appear in a persisted base captured
        # before the upgrade. Seed missing keys at 0 (correct: the stat had no rows
        # at midnight) without re-reading the recorder mid-day, which would race
        # against today's already-injected partial data.
        for stat_id in _STAT_METADATA:
            sums.setdefault(stat_id, 0.0)

        if not hourly:
            return

        stats = self._build_statistics(hourly, summary_totals, sums, extras)
        self._submit_statistics(stats, past_day=False)

        _LOGGER.debug("Aurora+: injected %d intraday hours for %s", len(hourly), date_key)

    def _build_statistics(
        self,
        hourly: list[dict[str, Any]],
        summary_totals: Optional[dict[str, Any]],
        sums: dict[str, float],
        extras: dict[str, tuple[str, str]],
    ) -> dict[str, list[StatisticData]]:
        """Build each statistic's hourly rows, advancing ``sums`` in place.

        ``sums`` must hold every named statistic and every ID in ``extras``.
        Named statistics get a row for every hour. A tariff in ``extras`` is
        only passed in for days its key appears in the records, so it gets rows
        (0 for hours it is absent) only on those days. A tariff dropped from
        the account stops getting rows rather than writing zeros forever.
        """
        stats: dict[str, list[StatisticData]] = {k: [] for k in sums}
        # Pre-compute per-hour dollar distribution from day-level summary
        hour_dollars = _distribute_day_dollars_by_kwh(hourly, summary_totals)
        for record in sorted(hourly, key=lambda r: r.get("StartTime", "")):
            start_str = record.get("StartTime")
            if not start_str:
                continue
            start_dt = dt_util.parse_datetime(start_str)
            if start_dt is None:
                continue
            start_dt = dt_util.as_utc(start_dt)

            kwh_by_tariff: dict[str, Any] = record.get("KilowattHourUsage") or {}
            dollars_for_hour: dict[str, float] = hour_dollars.get(start_str, {})

            for stat_id, period_val in _hour_values(
                kwh_by_tariff, dollars_for_hour, extras
            ):
                sums[stat_id] += period_val
                stats[stat_id].append(
                    StatisticData(start=start_dt, state=period_val, sum=sums[stat_id])
                )
        return stats

    def _submit_statistics(
        self, stats: dict[str, list[StatisticData]], *, past_day: bool
    ) -> None:
        """Queue rows with the recorder, which is idempotent per (id, start).

        Rows from a past day are remembered in _queued_rows (the latest per
        statistic), for _closing_sums_before. Today's rows are not: they are
        never a base for today.
        """
        for stat_id, data_points in stats.items():
            if not data_points:
                continue
            metadata = _STAT_METADATA.get(stat_id) or self._extra_metadata[stat_id]
            async_add_external_statistics(self.hass, metadata, data_points)
            if past_day:
                last = data_points[-1]
                queued = self._queued_rows.get(stat_id)
                if queued is None or last["start"] >= queued[0]:
                    self._queued_rows[stat_id] = (last["start"], last["sum"])

    # ------------------------------------------------------------------
    # Power Hour bus events (offered, savings)
    # ------------------------------------------------------------------

    @callback
    def async_update_listeners(self) -> None:
        """Write the sensors, then fire the bus events this update queued.

        Firing after the sensors means an automation triggered by one of these
        events reads the new sensor values, and queues behind any state-change
        triggers from the same update (the blueprint's "end" before "offer").
        """
        super().async_update_listeners()
        pending, self._pending_events = self._pending_events, []
        for event_type, data in pending:
            self.hass.bus.async_fire(event_type, data)

    async def _queue_powerhour_offers(self, events: list[dict[str, Any]]) -> None:
        """Queue EVENT_POWERHOUR_OFFERED for each Power Hour event seen for the first time.

        Aurora often has several events open at once, and the Power Hour
        sensors describe only the most relevant one, so a status change alone
        misses an offer announced while another is open or booked.
        """
        ids = {
            e["PowerHourEventId"] for e in events
            if e.get("PowerHourEventId") is not None
        }
        if self._offered_ph_ids is None:
            self._offered_ph_ids = ids
            await self._persist_state()
            return
        new = [
            e for e in events
            if e.get("PowerHourEventId") is not None
            and e["PowerHourEventId"] not in self._offered_ph_ids
        ]
        if not new:
            return
        now_utc = dt_util.utcnow()
        for event in new:
            self._offered_ph_ids.add(event["PowerHourEventId"])
            summary = _summarise_powerhour_event(event, now_utc, self._tz)
            if summary is None:
                continue  # Spent before this integration first saw it.
            self._pending_events.append((EVENT_POWERHOUR_OFFERED, {
                "power_hour_event_id": event["PowerHourEventId"],
                "name": summary["name"],
                "status": summary["status"],
                "start": _iso(summary.get("start")),
                "end": _iso(summary.get("end")),
                "first_slot_start": _iso(summary["first_bookable"]),
                "selection_deadline": _iso(summary["offer_expiry"]),
                "slots": summary["slots"],
                "config_entry_id": self.entry.entry_id,
            }))
        await self._persist_state()

    async def _queue_powerhour_savings(self, events: list[dict[str, Any]]) -> None:
        """Queue EVENT_POWERHOUR_SAVINGS for each event whose savings are newly posted.

        Aurora fills in Customer.Cost after the event, usually only once the
        next bill is issued, so this can be weeks after the Power Hour.
        /powerhour/all is fetched once a day, adding up to a day on top.
        """
        credited = {
            e["PowerHourEventId"]: e for e in events
            if e.get("PowerHourEventId") is not None
            and (e.get("Customer") or {}).get("Cost") is not None
        }
        if self._credited_ph_ids is None:
            self._credited_ph_ids = set(credited)
            await self._persist_state()
            return
        new = [eid for eid in credited if eid not in self._credited_ph_ids]
        if not new:
            return
        for eid in new:
            event = credited[eid]
            customer = event.get("Customer") or {}
            accepted = event.get("TimeslotAccepted") or {}
            usage = customer.get("Usage")
            self._credited_ph_ids.add(eid)
            self._pending_events.append((EVENT_POWERHOUR_SAVINGS, {
                "power_hour_event_id": eid,
                "name": event.get("EventName"),
                "savings": round(abs(float(customer["Cost"])), 2),
                "usage_kwh": float(usage) if usage is not None else None,
                "start": _iso(_parse_hobart_naive(accepted.get("StartDateTime"), self._tz)),
                "end": _iso(_parse_hobart_naive(accepted.get("EndDateTime"), self._tz)),
                "config_entry_id": self.entry.entry_id,
            }))
        await self._persist_state()

    def _calculate_total_savings(self, events: list[dict]) -> Optional[float]:
        """Sum abs(Customer.Cost) for all completed Power Hour events.

        Returns None if no completed events exist yet (avoids showing misleading 0.00).
        """
        total = 0.0
        found_any = False
        for event in events:
            cost = (event.get("Customer") or {}).get("Cost")
            if cost is not None:
                total += abs(float(cost))
                found_any = True
        return round(total, 2) if found_any else None
