"""Aurora Energy API client.

Handles authentication (Azure B2C id_token exchange) and all API calls.
Uses aiohttp (already part of Home Assistant) — no external dependencies.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import aiohttp

from .const import (
    BASE_URL,
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_COOKIE,
    CONF_REFRESH_TOKEN,
    ENDPOINT_CUSTOMERS,
    ENDPOINT_LOGIN,
    ENDPOINT_PAYMENT_ACTIVE,
    ENDPOINT_POWERHOUR_ACCEPT,
    ENDPOINT_POWERHOUR_ALL,
    ENDPOINT_POWERHOUR_CHANGE,
    ENDPOINT_POWERHOUR_UPCOMING,
    ENDPOINT_REFRESH,
    ENDPOINT_USAGE,
    ENDPOINT_USAGE_BILLING_PERIOD,
)

_LOGGER = logging.getLogger(__name__)


class AuthenticationError(Exception):
    """Raised when the id_token is rejected by the Aurora API."""


class TokenRefreshError(Exception):
    """Raised when re-authentication is required.

    Either Aurora rejected the refresh token (HTTP 401/403), or no token is
    stored to get a new access token with.
    """


class AuroraApiError(Exception):
    """Raised for an Aurora API failure that is not an authentication problem.

    For example a network error, a timeout, a 5xx, a non-JSON body such as a
    maintenance page, or a response without the expected token. None of these
    says the stored tokens are bad, so callers should retry later rather than
    ask the user to log in again.
    """


class AuroraApiClient:
    """Client for the Aurora Energy (Aurora+) REST API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        id_token: str,
        service_agreement_id: str,
        customer_id: str,
        hass: Any = None,
        entry: Any = None,
    ) -> None:
        self._session = session
        self._id_token = id_token
        self._service_agreement_id = service_agreement_id
        self._customer_id = customer_id
        self._hass = hass
        self._entry = entry

        self._access_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._refresh_cookie: Optional[str] = None

        # Restore persisted tokens from config entry if available
        if entry is not None:
            self._access_token = entry.data.get(CONF_ACCESS_TOKEN)
            self._refresh_token = entry.data.get(CONF_REFRESH_TOKEN)
            self._refresh_cookie = entry.data.get(CONF_REFRESH_COOKIE)

        self._refresh_lock = asyncio.Lock()
        # Aurora returns hour-shifted /usage/day values when requests overlap
        # (observed 2026-10-07): identical StartTimes, values from 1-2 hours
        # earlier. HA's startup runs the poll and the history reconcile
        # concurrently, so every request is serialised through this lock.
        self._request_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public auth methods
    # ------------------------------------------------------------------

    async def async_login(self, id_token: str) -> None:
        """Exchange an id_token for an access_token via /identity/LoginToken."""
        url = BASE_URL + ENDPOINT_LOGIN
        try:
            async with self._session.post(url, json={"token": id_token}, headers={"Accept": "application/json", "User-Agent": "python/auroraplus"}) as resp:
                if resp.status in (401, 403):
                    _LOGGER.warning(
                        "Aurora login rejected (HTTP %s) — id_token likely expired",
                        resp.status,
                    )
                    raise AuthenticationError(
                        f"id_token rejected by Aurora API (HTTP {resp.status})"
                    )
                resp.raise_for_status()
                data = await resp.json(content_type=None)
                refresh_cookie = self._extract_refresh_cookie(resp.cookies)

        except AuthenticationError:
            raise
        except aiohttp.ClientError as err:
            raise AuthenticationError(f"Network error during login: {err}") from err

        access_token, refresh_token = self._parse_token_response(data)
        if not access_token:
            # Keep the current token state, as a failed refresh does.
            raise AuthenticationError(
                "Login succeeded but no access_token found in response"
            )

        self._id_token = id_token
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._refresh_cookie = refresh_cookie

        _LOGGER.debug("Aurora login successful, access_token obtained")
        await self._persist_tokens()

    async def async_refresh_token(self) -> None:
        """Refresh the access token using the refresh token / cookie.

        Protected by a lock so concurrent 401 responses only trigger one refresh.
        Raises TokenRefreshError only when Aurora rejects the refresh token
        (HTTP 401/403), which needs a new login. Any other failure raises
        AuroraApiError. Either way the token state is left untouched: it is
        replaced and persisted only once a response carries an access token.
        """
        async with self._refresh_lock:
            url = BASE_URL + ENDPOINT_REFRESH
            cookies: dict[str, str] = {}
            if self._refresh_cookie:
                cookies["RefreshToken"] = self._refresh_cookie

            try:
                # Body key must be "RefreshToken" (PascalCase) — this is what the
                # Aurora+ Android app sends. A body of {"token": ...} binds to null
                # server-side and silently falls back to the RefreshToken cookie,
                # which carries a fixed ~30-day expiry that rotation does not extend.
                # The cookie is still sent as a fallback.
                async with self._session.post(
                    url,
                    json={"RefreshToken": self._refresh_token},
                    cookies=cookies,
                    headers={"Accept": "application/json", "User-Agent": "python/auroraplus"},
                ) as resp:
                    if resp.status in (401, 403):
                        raise TokenRefreshError(
                            f"Refresh token rejected (HTTP {resp.status}) — "
                            "re-authentication required"
                        )
                    resp.raise_for_status()
                    data = await resp.json(content_type=None)
                    new_cookie = self._extract_refresh_cookie(resp.cookies)

            except TokenRefreshError:
                raise
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                # A network error, a timeout (aiohttp's ServerTimeoutError or a
                # bare TimeoutError), a 5xx, or a body that is not JSON, e.g. a
                # maintenance page (ValueError). None of these says the refresh
                # token is bad, so they must not start a re-auth flow.
                detail = f": {err}" if str(err) else ""
                raise AuroraApiError(
                    f"Token refresh failed ({type(err).__name__}){detail}"
                ) from err

            access_token, refresh_token = self._parse_token_response(data)
            if not access_token:
                # Keep the stored tokens: persisting None here would leave the
                # next poll with no access token at all.
                raise AuroraApiError("Token refresh response had no access token")

            self._access_token = access_token
            self._refresh_token = refresh_token or self._refresh_token
            if new_cookie:
                self._refresh_cookie = new_cookie

            _LOGGER.debug("Aurora token refresh successful")
            await self._persist_tokens()

    async def async_validate_and_login(self, id_token: str) -> tuple[str, str]:
        """Validate an id_token and return (service_agreement_id, customer_id).

        Used by the config flow to verify credentials before creating the entry.
        """
        await self.async_login(id_token)
        raw = await self.async_get_customer_data()
        data = raw[0] if isinstance(raw, list) else raw
        customer_id = data.get("CustomerID", "")
        # ServiceAgreementID is nested inside Premises
        premises = data.get("Premises") or []
        active_premise = next(
            (p for p in premises if p.get("IsActive")),
            premises[0] if premises else {},
        )
        service_agreement_id = (
            active_premise.get("ServiceAgreementID")
            or active_premise.get("serviceAgreementId")
            or ""
        )
        if not service_agreement_id or not customer_id:
            raise AuthenticationError(
                "Could not retrieve ServiceAgreementID or CustomerID from API"
            )
        return service_agreement_id, customer_id

    # ------------------------------------------------------------------
    # Public data methods
    # ------------------------------------------------------------------

    async def async_get_customer_data(self) -> dict[str, Any]:
        """GET /customers/current — billing and account info."""
        url = BASE_URL + ENDPOINT_CUSTOMERS
        return await self._get_with_retry(url)

    async def async_get_usage(
        self, timespan: str = "day", index: int = -1, nmi: Optional[str] = None
    ) -> dict[str, Any]:
        """GET /usage/{timespan} — metered usage records.

        Args:
            timespan: "day", "week", "month", "quarter", or "year"
            index: -1 = most recent, -9 = oldest available
            nmi: National Metering Identifier (unlocks per-interval data)
        """
        url = BASE_URL + ENDPOINT_USAGE.format(timespan=timespan)
        params: dict[str, str] = {
            "serviceAgreementID": self._service_agreement_id,
            "customerId": self._customer_id,
            "index": str(index),
        }
        if nmi:
            params["nmi"] = nmi
        return await self._get_with_retry(url, params)

    async def async_get_powerhour_upcoming(self) -> list[dict[str, Any]]:
        """GET /powerhour/upcoming-active — current and upcoming Power Hour events."""
        url = BASE_URL + ENDPOINT_POWERHOUR_UPCOMING
        result = await self._get_with_retry(url)
        if isinstance(result, list):
            return result
        return result.get("value") or result.get("items") or []

    async def async_book_powerhour(
        self,
        event_id: Any,
        slot_id: Any,
        account_id: Any,
        previous_slot_id: Any = None,
        previous_account_id: Any = None,
    ) -> dict[str, Any]:
        """Book a Power Hour time slot, or move an existing booking to it.

        POST /PowerHour/accept books a slot (aurora+ "Lock in time slot").
        With ``previous_slot_id`` set, POST /PowerHour/change moves the booked
        slot instead (aurora+ "Change time slot"). Aurora+ allows a change until
        5 minutes before the slot starts; there is no way to cancel a booking.
        """
        payload: dict[str, Any] = {
            "PowerHourEventId": event_id,
            "PowerHourTimeSlotId": slot_id,
            "AccountId": account_id,
        }
        if previous_slot_id is not None:
            endpoint = ENDPOINT_POWERHOUR_CHANGE
            payload["PowerHourTimeSlotPreviousId"] = previous_slot_id
            payload["AccountPreviousId"] = (
                previous_account_id if previous_account_id is not None else account_id
            )
        else:
            endpoint = ENDPOINT_POWERHOUR_ACCEPT
        return await self._post_with_retry(BASE_URL + endpoint, payload)

    async def async_get_billing_period(
        self, service_agreement_id: str, customer_id: str
    ) -> dict[str, Any]:
        """GET /usage/billing-period — totals for the entire current billing cycle."""
        url = BASE_URL + ENDPOINT_USAGE_BILLING_PERIOD
        params = {
            "serviceAgreementID": service_agreement_id,
            "customerId": customer_id,
        }
        return await self._get_with_retry(url, params)

    async def async_get_payment_status(self, account_number: str) -> dict[str, Any]:
        """GET /payment/activepayment/{accountNumber} — direct debit / auto-payment flags."""
        url = BASE_URL + ENDPOINT_PAYMENT_ACTIVE.format(account_number=account_number)
        return await self._get_with_retry(url)

    async def async_get_powerhour_all(self) -> list[dict[str, Any]]:
        """GET /powerhour/all — all Power Hour events including historical (for savings)."""
        url = BASE_URL + ENDPOINT_POWERHOUR_ALL
        result = await self._get_with_retry(url)
        if isinstance(result, list):
            return result
        return result.get("value") or result.get("items") or []

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _get_with_retry(
        self, url: str, params: Optional[dict] = None
    ) -> dict[str, Any]:
        """GET with a single automatic token-refresh retry on 401.

        Requests are serialised: Aurora's API returns wrong data for
        overlapping requests (see ``_request_lock``). Getting a missing access
        token happens under the same lock, so its POST never overlaps a GET.
        """
        async with self._request_lock:
            await self._ensure_access_token()
            for attempt in range(2):
                async with self._session.get(
                    url,
                    headers={
                        "Authorization": f"Bearer {self._access_token}",
                        "Accept": "application/json",
                        "User-Agent": "python/auroraplus",
                    },
                    params=params,
                ) as resp:
                    if resp.status == 401:
                        if attempt == 0:
                            _LOGGER.debug(
                                "Aurora 401 from %s (access token length: %d) — refreshing token",
                                url,
                                len(self._access_token or ""),
                            )
                            await self.async_refresh_token()
                            continue
                        raise AuthenticationError(
                            f"Access token rejected by {url} after refresh (401)"
                        )
                    resp.raise_for_status()
                    return await resp.json(content_type=None)

            raise RuntimeError("Unexpected state after retry loop")

    async def _post_with_retry(
        self, url: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """POST JSON with a single automatic token-refresh retry on 401.

        Serialised through ``_request_lock`` like every GET.
        """
        async with self._request_lock:
            await self._ensure_access_token()
            for attempt in range(2):
                async with self._session.post(
                    url,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {self._access_token}",
                        "Accept": "application/json",
                        "User-Agent": "python/auroraplus",
                    },
                ) as resp:
                    if resp.status == 401:
                        if attempt == 0:
                            await self.async_refresh_token()
                            continue
                        raise AuthenticationError(
                            f"Access token rejected by {url} after refresh (401)"
                        )
                    body = await resp.text()
                    if resp.status >= 400:
                        raise AuroraApiError(
                            f"Aurora+ rejected {url} ({resp.status}): {body[:300]}"
                        )
                    return {"status": resp.status, "body": body[:500]}

        raise RuntimeError("Unexpected state after retry loop")

    async def _ensure_access_token(self) -> None:
        """Get an access token before a request if none is held.

        A runtime client normally restores one from the config entry. If it is
        missing (1.0.16 and earlier could persist None after a bad refresh
        response), renew it from the refresh token or cookie. Log in only with
        a real id_token: none is stored since 1.0.1, and posting an empty one
        can never succeed. With nothing to go on, ask the user to log in again.
        """
        if self._access_token:
            return
        if self._refresh_token or self._refresh_cookie:
            await self.async_refresh_token()
        elif self._id_token:
            await self.async_login(self._id_token)
        else:
            raise TokenRefreshError(
                "No Aurora+ tokens stored — re-authentication required"
            )

    @staticmethod
    def _parse_token_response(data: Any) -> tuple[Optional[str], Optional[str]]:
        """Return (access_token, refresh_token) from a LoginToken/refreshToken body.

        The access token has its "bearer " prefix stripped. Either value is
        None when absent; both are None when the body is not a JSON object
        (an empty body, or a JSON array).
        """
        if not isinstance(data, dict):
            return None, None
        raw_token = (
            data.get("accessToken")
            or data.get("access_token")
            or data.get("AccessToken")
        )
        access_token = (
            raw_token.removeprefix("bearer ").removeprefix("Bearer ")
            if isinstance(raw_token, str)
            else None
        )
        refresh_token = (
            data.get("refreshToken")
            or data.get("refresh_token")
            or data.get("RefreshToken")
        )
        return access_token or None, refresh_token

    def _extract_refresh_cookie(self, cookies: Any) -> Optional[str]:
        """Extract the RefreshToken cookie value from a response."""
        for name in cookies:
            if name.lower() == "refreshtoken":
                morsel = cookies[name]
                return morsel.value if hasattr(morsel, "value") else str(morsel)
        return None

    async def _persist_tokens(self) -> None:
        """Write updated tokens back to the config entry for persistence across restarts."""
        if self._entry is None or self._hass is None:
            return
        new_data = {
            **self._entry.data,
            CONF_ACCESS_TOKEN: self._access_token,
            CONF_REFRESH_TOKEN: self._refresh_token,
            CONF_REFRESH_COOKIE: self._refresh_cookie,
        }
        self._hass.config_entries.async_update_entry(self._entry, data=new_data)
