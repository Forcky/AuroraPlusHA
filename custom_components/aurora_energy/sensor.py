"""Sensor platform for Aurora Energy integration."""
from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    SENSOR_ACTUAL_BALANCE,
    SENSOR_AMOUNT_OWED,
    SENSOR_AUTO_PAYMENT,
    SENSOR_AVG_DAILY_USAGE,
    SENSOR_BALANCE_UPDATED,
    SENSOR_BILL_DUE,
    SENSOR_BILL_TOTAL,
    SENSOR_BP_COST,
    SENSOR_BP_KWH,
    SENSOR_BP_SOLAR_EARNINGS,
    SENSOR_BP_SOLAR_KWH,
    SENSOR_DAYS_REMAINING,
    SENSOR_DIRECT_DEBIT,
    SENSOR_ESTIMATED_BALANCE,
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
    SENSOR_SOLAR_DOLLARS,
    SENSOR_SOLAR_KWH,
    SENSOR_T31_DOLLARS,
    SENSOR_T31_KWH,
    SENSOR_T41_DOLLARS,
    SENSOR_T41_KWH,
    SENSOR_T93OFFPEAK_DOLLARS,
    SENSOR_T93OFFPEAK_KWH,
    SENSOR_T93PEAK_DOLLARS,
    SENSOR_T93PEAK_KWH,
    SENSOR_TOTAL_DOLLARS,
    SENSOR_TOTAL_KWH,
    SENSOR_UNBILLED_AMOUNT,
    SENSOR_UNPAID_BILLS,
    SENSOR_UNREAD_NOTIFS,
)
from .coordinator import AuroraCoordinator


@dataclass(frozen=True, kw_only=True)
class AuroraSensorEntityDescription(SensorEntityDescription):
    """Sensor description extended with a coordinator data key."""

    data_key: str = ""
    # Coordinator data key holding the start of the period this value covers.
    # Set on TOTAL sensors whose value resets each day / billing cycle so the
    # recorder treats the drop as a reset rather than a decreasing total (#15).
    last_reset_key: Optional[str] = None


SENSOR_DESCRIPTIONS: tuple[AuroraSensorEntityDescription, ...] = (
    # --- Billing ---
    AuroraSensorEntityDescription(
        key=SENSOR_ESTIMATED_BALANCE,
        name="Estimated Balance",
        data_key="estimated_balance",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:currency-usd",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_ACTUAL_BALANCE,
        name="Actual Balance",
        data_key=SENSOR_ACTUAL_BALANCE,
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:currency-usd",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_AMOUNT_OWED,
        # Aurora's field is "AmountOwed", but it holds the billed balance with
        # credit positive, not an amount owed (#33). The key, and so the
        # unique_id and existing entity IDs, stay as they were.
        name="Billed Balance",
        data_key="amount_owed",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:cash-clock",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_UNBILLED_AMOUNT,
        name="Unbilled Amount",
        data_key="unbilled_amount",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:receipt-text-clock",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_AVG_DAILY_USAGE,
        name="Average Daily Usage",
        data_key="average_daily_usage",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=None,
        icon="mdi:currency-usd",
        suggested_display_precision=2,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_DAYS_REMAINING,
        name="Usage Days Remaining",
        data_key="usage_days_remaining",
        native_unit_of_measurement="d",
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:calendar-clock",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_BILL_TOTAL,
        name="Bill Total Amount",
        data_key="bill_total_amount",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:file-document-outline",
    ),
    # --- Daily usage totals ---
    AuroraSensorEntityDescription(
        key=SENSOR_TOTAL_KWH,
        name="Daily Total Usage",
        data_key="total_kwh",
        last_reset_key="start_date",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:meter-electric",
        suggested_display_precision=3,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_TOTAL_DOLLARS,
        name="Daily Total Cost",
        data_key="total_dollars",
        last_reset_key="start_date",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:currency-usd",
        suggested_display_precision=2,
    ),
    # --- T41 Heating tariff ---
    AuroraSensorEntityDescription(
        key=SENSOR_T41_KWH,
        name="T41 Heating Usage",
        data_key="t41_kwh",
        last_reset_key="start_date",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:radiator",
        suggested_display_precision=3,
        entity_registry_enabled_default=False,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_T41_DOLLARS,
        name="T41 Heating Cost",
        data_key="t41_dollars",
        last_reset_key="start_date",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:radiator",
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
    ),
    # --- T31 General Power tariff ---
    AuroraSensorEntityDescription(
        key=SENSOR_T31_KWH,
        name="T31 General Usage",
        data_key="t31_kwh",
        last_reset_key="start_date",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:power-plug",
        suggested_display_precision=3,
        entity_registry_enabled_default=False,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_T31_DOLLARS,
        name="T31 General Cost",
        data_key="t31_dollars",
        last_reset_key="start_date",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:power-plug",
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
    ),
    # --- T93 Time-of-Use tariff (disabled by default — account-type-dependent) ---
    AuroraSensorEntityDescription(
        key=SENSOR_T93PEAK_KWH,
        name="T93 Peak Usage",
        data_key="t93peak_kwh",
        last_reset_key="start_date",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:lightning-bolt",
        suggested_display_precision=3,
        entity_registry_enabled_default=False,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_T93PEAK_DOLLARS,
        name="T93 Peak Cost",
        data_key="t93peak_dollars",
        last_reset_key="start_date",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:lightning-bolt",
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_T93OFFPEAK_KWH,
        name="T93 Off-Peak Usage",
        data_key="t93offpeak_kwh",
        last_reset_key="start_date",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:lightning-bolt-outline",
        suggested_display_precision=3,
        entity_registry_enabled_default=False,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_T93OFFPEAK_DOLLARS,
        name="T93 Off-Peak Cost",
        data_key="t93offpeak_dollars",
        last_reset_key="start_date",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:lightning-bolt-outline",
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
    ),
    # --- Group A: extra billing fields (free — already in /customers/current) ---
    AuroraSensorEntityDescription(
        key=SENSOR_BILL_DUE,
        name="Bill Due Date",
        data_key=SENSOR_BILL_DUE,
        native_unit_of_measurement=None,
        device_class=SensorDeviceClass.TIMESTAMP,
        state_class=None,
        icon="mdi:calendar-alert",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_OVERDUE_AMOUNT,
        name="Overdue Amount",
        data_key=SENSOR_OVERDUE_AMOUNT,
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:alert-circle-outline",
        suggested_display_precision=2,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_UNPAID_BILLS,
        name="Unpaid Bills",
        data_key=SENSOR_UNPAID_BILLS,
        native_unit_of_measurement=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:file-document-alert",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_UNREAD_NOTIFS,
        name="Unread Notifications",
        data_key=SENSOR_UNREAD_NOTIFS,
        native_unit_of_measurement=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:bell-badge",
        entity_registry_enabled_default=False,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_NEXT_BILL_DATE,
        name="Next Bill Date",
        data_key=SENSOR_NEXT_BILL_DATE,
        native_unit_of_measurement=None,
        device_class=SensorDeviceClass.TIMESTAMP,
        state_class=None,
        icon="mdi:calendar-arrow-right",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_BALANCE_UPDATED,
        name="Balance Last Updated",
        data_key=SENSOR_BALANCE_UPDATED,
        native_unit_of_measurement=None,
        device_class=SensorDeviceClass.TIMESTAMP,
        state_class=None,
        icon="mdi:update",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # --- Group B: billing period totals (/usage/billing-period) ---
    AuroraSensorEntityDescription(
        key=SENSOR_BP_KWH,
        name="Billing Period Usage",
        data_key=SENSOR_BP_KWH,
        last_reset_key="billing_period_start",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:calendar-month",
        suggested_display_precision=3,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_BP_COST,
        name="Billing Period Cost",
        data_key=SENSOR_BP_COST,
        last_reset_key="billing_period_start",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:calendar-month",
        suggested_display_precision=2,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_BP_SOLAR_KWH,
        name="Billing Period Solar Feed-in",
        data_key=SENSOR_BP_SOLAR_KWH,
        last_reset_key="billing_period_start",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:solar-panel",
        suggested_display_precision=3,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_BP_SOLAR_EARNINGS,
        name="Billing Period Solar Earnings",
        data_key=SENSOR_BP_SOLAR_EARNINGS,
        last_reset_key="billing_period_start",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:solar-panel-large",
        suggested_display_precision=2,
    ),
    # --- Group C: payment status (/payment/activepayment) ---
    AuroraSensorEntityDescription(
        key=SENSOR_DIRECT_DEBIT,
        name="Direct Debit",
        data_key=SENSOR_DIRECT_DEBIT,
        native_unit_of_measurement=None,
        device_class=SensorDeviceClass.ENUM,
        state_class=None,
        icon="mdi:bank-transfer",
        options=["active", "inactive"],
        entity_registry_enabled_default=False,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_AUTO_PAYMENT,
        name="Auto Payment",
        data_key=SENSOR_AUTO_PAYMENT,
        native_unit_of_measurement=None,
        device_class=SensorDeviceClass.ENUM,
        state_class=None,
        icon="mdi:credit-card-clock",
        options=["active", "inactive"],
        entity_registry_enabled_default=False,
    ),
    # --- Power Hours demand-response program ---
    AuroraSensorEntityDescription(
        key=SENSOR_PH_STATUS,
        name="Power Hour Status",
        data_key="powerhour_status",
        native_unit_of_measurement=None,
        device_class=None,
        state_class=None,
        icon="mdi:clock-star-four-points",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_PH_EVENT_NAME,
        name="Power Hour Event",
        data_key="powerhour_event_name",
        native_unit_of_measurement=None,
        device_class=None,
        state_class=None,
        icon="mdi:calendar-star",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_PH_START,
        name="Power Hour Start",
        data_key="powerhour_start",
        native_unit_of_measurement=None,
        device_class=SensorDeviceClass.TIMESTAMP,
        state_class=None,
        icon="mdi:clock-start",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_PH_END,
        name="Power Hour End",
        data_key="powerhour_end",
        native_unit_of_measurement=None,
        device_class=SensorDeviceClass.TIMESTAMP,
        state_class=None,
        icon="mdi:clock-end",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_PH_SELECTION_DEADLINE,
        name="Power Hour Selection Deadline",
        data_key="powerhour_selection_deadline",
        native_unit_of_measurement=None,
        device_class=SensorDeviceClass.TIMESTAMP,
        state_class=None,
        icon="mdi:timer-sand",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_PH_FIRST_SLOT_START,
        name="Power Hour First Slot Start",
        data_key="powerhour_first_slot_start",
        native_unit_of_measurement=None,
        device_class=SensorDeviceClass.TIMESTAMP,
        state_class=None,
        icon="mdi:clock-plus-outline",
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_PH_TOTAL_SAVINGS,
        name="Power Hour Total Savings",
        data_key="powerhour_total_savings",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:piggy-bank",
        suggested_display_precision=2,
    ),
    # --- Solar feed-in ---
    AuroraSensorEntityDescription(
        key=SENSOR_SOLAR_KWH,
        name="Solar Feed-in",
        data_key="solar_feedin_kwh",
        last_reset_key="start_date",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:solar-panel",
        suggested_display_precision=3,
    ),
    AuroraSensorEntityDescription(
        key=SENSOR_SOLAR_DOLLARS,
        name="Solar Feed-in Earnings",
        data_key="solar_feedin_dollars",
        last_reset_key="start_date",
        native_unit_of_measurement="AUD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:solar-panel-large",
        suggested_display_precision=2,
    ),
)


def _device_info(entry: ConfigEntry, serial_number: Optional[str]) -> DeviceInfo:
    """Device shared by every Aurora entity.

    Keep the identifiers and name as they are: entity IDs are derived from the
    device name, so changing it would rename new entities on existing installs.
    """
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="Aurora Energy",
        manufacturer="Aurora Energy Tasmania",
        model="Aurora+",
        serial_number=serial_number,
        entry_type=DeviceEntryType.SERVICE,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Aurora Energy sensors from a config entry."""
    coordinator: AuroraCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    # The first refresh has already run, so the client holds the active
    # premise's service agreement ID; the config entry's copy can be stale.
    serial_number = coordinator.client._service_agreement_id or None
    entities: list[SensorEntity] = [
        AuroraSensor(coordinator, description, entry, serial_number)
        for description in SENSOR_DESCRIPTIONS
    ]
    entities.append(TariffPeriodSensor(entry, serial_number))
    entities.append(TariffPeriodEndSensor(entry, serial_number))
    async_add_entities(entities)


class AuroraSensor(CoordinatorEntity[AuroraCoordinator], SensorEntity):
    """Sensor entity that reads from the AuroraCoordinator."""

    entity_description: AuroraSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AuroraCoordinator,
        description: AuroraSensorEntityDescription,
        entry: ConfigEntry,
        serial_number: Optional[str] = None,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = _device_info(entry, serial_number)
        if description.key == SENSOR_AMOUNT_OWED:
            # Renamed to Billed Balance in 1.5.0 (#33). Suggest the old entity
            # ID so new installs match existing ones, the dashboard and the
            # docs. HA uses it only when the registry has no entry yet, and
            # adds _2 for a second account as before.
            self.entity_id = "sensor.aurora_energy_amount_owed"

    @property
    def native_value(self) -> Optional[Any]:
        if self.coordinator.data is None:
            return None
        val = self.coordinator.data.get(self.entity_description.data_key)
        # Convert booleans to ENUM-compatible strings for payment status sensors
        if isinstance(val, bool):
            return "active" if val else "inactive"
        return val

    @property
    def extra_state_attributes(self) -> Optional[dict[str, Any]]:
        """Power Hour Status carries ``slots`` (the event shown) and ``events`` (every live event)."""
        if self.entity_description.key != SENSOR_PH_STATUS or self.coordinator.data is None:
            return None
        return {
            "slots": self.coordinator.data.get(SENSOR_PH_SLOTS, []),
            "events": self.coordinator.data.get(SENSOR_PH_EVENTS, []),
        }

    @property
    def last_reset(self) -> Optional[datetime.datetime]:
        """Start of the period the current value covers.

        Aurora reports daily and billing-cycle totals, not running meters — the
        value drops back towards zero every time the period rolls over. Anchoring
        these TOTAL sensors to a last_reset lets the recorder treat that drop as
        a reset; without it the day rollover logs "state is not strictly
        increasing" whenever the new day starts lower than the last (issue #15).
        """
        key = self.entity_description.last_reset_key
        if not key or self.coordinator.data is None:
            return None
        raw = self.coordinator.data.get(key)
        parsed = dt_util.parse_datetime(raw) if raw else None
        return dt_util.as_utc(parsed) if parsed else None

    @property
    def available(self) -> bool:
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
        )


class TariffPeriodSensor(SensorEntity):
    """Sensor showing the current T93 tariff period: 'peak' or 'off_peak'.

    Value is computed from the current UTC time converted to fixed AEST (UTC+10).
    Updates are triggered by UTC time-change listeners at the fixed UTC hours
    that correspond to AEST tariff boundaries, so the state flips at the correct
    second regardless of whether Tasmania is in AEST or AEDT.

    Aurora T93 schedule (NEM clock, AEST UTC+10 — does NOT observe daylight saving):
      Peak:     07:00–10:00 AEST, Monday–Friday
      Peak:     16:00–21:00 AEST, Monday–Friday
      Off-peak: all other times (10:00–16:00, 21:00–07:00 weekdays, all weekend)

    During AEDT (Tasmania daylight saving, UTC+11) peak appears shifted by 1 hour
    in local time, but the underlying NEM boundaries remain fixed in AEST.
    This sensor always computes against fixed UTC+10, never local Hobart time.

    Note: public holidays are treated as weekdays by this implementation.
    """

    _attr_has_entity_name = True
    _attr_name = "T93 Tariff Period"
    _attr_icon = "mdi:clock-time-eight"
    _attr_should_poll = False

    # Fixed AEST offset — UTC+10 with no DST adjustment, matching the NEM clock
    _AEST = datetime.timezone(datetime.timedelta(hours=10))

    def __init__(self, entry: ConfigEntry, serial_number: Optional[str] = None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_t93_tariff_period"
        self._attr_device_info = _device_info(entry, serial_number)
        self._unsub_listeners: list = []

    @property
    def native_value(self) -> str:
        # Always compute against AEST (UTC+10). The NEM tariff clock does not
        # observe daylight saving.
        # Peak windows: 07:00–10:00 and 16:00–21:00, Monday–Friday only.
        now_aest = dt_util.utcnow().astimezone(self._AEST)
        if now_aest.weekday() < 5 and (
            7 <= now_aest.hour < 10 or 16 <= now_aest.hour < 21
        ):
            return "peak"
        return "off_peak"

    async def async_added_to_hass(self) -> None:
        """Register UTC time-change listeners for exact AEST tariff transitions.

        Listeners fire at the fixed UTC times that correspond to the AEST
        boundaries, so they remain correct regardless of DST:
          21:00 UTC = 07:00 AEST (morning peak start)
          00:00 UTC = 10:00 AEST (morning peak end → off-peak)
          06:00 UTC = 16:00 AEST (afternoon peak start)
          11:00 UTC = 21:00 AEST (afternoon peak end → off-peak)
          14:00 UTC = 00:00 AEST (midnight weekday/weekend boundary)
        """
        for hr in (0, 6, 11, 14, 21):
            self._unsub_listeners.append(
                async_track_utc_time_change(
                    self.hass,
                    self._handle_time_change,
                    hour=hr,
                    minute=0,
                    second=0,
                )
            )

    async def async_will_remove_from_hass(self) -> None:
        """Cancel time-change listeners on removal."""
        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()

    async def _handle_time_change(self, now: Any) -> None:
        """Recompute and push state at tariff transition times."""
        self.async_write_ha_state()


class TariffPeriodEndSensor(SensorEntity):
    """Sensor showing the UTC datetime when the current T93 tariff period ends.

    Computed from the current AEST (UTC+10) time against the fixed T93 schedule
    — identical rules to TariffPeriodSensor. Updates are triggered by the same
    5 UTC time-change listeners so the state flips at the correct second.

    Aurora T93 schedule (NEM clock, AEST UTC+10 — does NOT observe daylight saving):
      Peak:     07:00–10:00 AEST, Monday–Friday
      Peak:     16:00–21:00 AEST, Monday–Friday
      Off-peak: all other times

    Note: public holidays are treated as weekdays by this implementation.
    """

    _attr_has_entity_name = True
    _attr_name = "T93 Tariff Period End"
    _attr_icon = "mdi:calendar-end"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_should_poll = False
    _attr_entity_registry_enabled_default = False

    _AEST = datetime.timezone(datetime.timedelta(hours=10))

    def __init__(self, entry: ConfigEntry, serial_number: Optional[str] = None) -> None:
        self._entry = entry
        # Preserve the old unique_id so existing entity registrations survive the rename.
        self._attr_unique_id = f"{entry.entry_id}_tariff_period_end"
        self._attr_device_info = _device_info(entry, serial_number)
        self._unsub_listeners: list = []

    @property
    def native_value(self) -> datetime.datetime:
        """Return the UTC datetime of the next T93 tariff boundary."""
        now_aest = dt_util.utcnow().astimezone(self._AEST)
        hour = now_aest.hour
        weekday = now_aest.weekday()  # 0=Mon … 6=Sun
        today = now_aest.replace(hour=0, minute=0, second=0, microsecond=0)

        if weekday < 5:  # Monday–Friday
            if hour < 7:
                end_aest = today.replace(hour=7)
            elif hour < 10:
                end_aest = today.replace(hour=10)
            elif hour < 16:
                end_aest = today.replace(hour=16)
            elif hour < 21:
                end_aest = today.replace(hour=21)
            else:
                # Off-peak evening: next peak is 07:00 the next weekday.
                # Friday (weekday=4) wraps to Monday (+3 days).
                days_ahead = 3 if weekday == 4 else 1
                end_aest = (today + datetime.timedelta(days=days_ahead)).replace(hour=7)
        else:
            # Saturday (5) or Sunday (6): next peak is Monday 07:00.
            days_to_monday = 7 - weekday  # Sat→2, Sun→1
            end_aest = (today + datetime.timedelta(days=days_to_monday)).replace(hour=7)

        return end_aest.astimezone(datetime.timezone.utc)

    async def async_added_to_hass(self) -> None:
        """Register UTC time-change listeners for exact AEST tariff transitions."""
        for hr in (0, 6, 11, 14, 21):
            self._unsub_listeners.append(
                async_track_utc_time_change(
                    self.hass,
                    self._handle_time_change,
                    hour=hr,
                    minute=0,
                    second=0,
                )
            )

    async def async_will_remove_from_hass(self) -> None:
        """Cancel time-change listeners on removal."""
        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()

    async def _handle_time_change(self, now: Any) -> None:
        """Recompute and push state at tariff transition times."""
        self.async_write_ha_state()
