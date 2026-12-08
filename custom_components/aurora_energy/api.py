"""Aurora Energy API client.

Handles authentication (Azure B2C id_token exchange) and all API calls.
Uses aiohttp (already part of Home Assistant) — no external dependencies.
"""
from __future__ import annotations

import asyncio
import base64
import datetime
import email.utils
import json
import logging
from typing import Any, Optional

import aiohttp

from .const import (
    AURORA_RELOGIN_AFTER_S,
    POLL_INTERVAL_S,
    B2C_CLIENT_ID,
    B2C_DEFAULT_REFRESH_LIFETIME_S,
    B2C_SCOPE,
    B2C_TOKEN_URL,
    BASE_URL,
    CONF_ACCESS_TOKEN,
    CONF_B2C_REFRESH_EXPIRES,
    CONF_B2C_REFRESH_TOKEN,
    CONF_B2C_REFRESHED,
    CONF_REFRESH_COOKIE,
    CONF_REFRESH_TOKEN,
    CONF_SESSION_STARTED,
    ENDPOINT_CUSTOMERS,
    ENDPOINT_LOGIN,
    ENDPOINT_PAYMENT_ACTIVE,
    ENDPOINT_POWERHOUR_ALL,
    ENDPOINT_POWERHOUR_UPCOMING,
    ENDPOINT_REFRESH,
    ENDPOINT_USAGE,
    ENDPOINT_USAGE_BILLING_PERIOD,
)

_LOGGER = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "python/auroraplus"}


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _parse_utc(value: Any) -> Optional[datetime.datetime]:
    """A stored UTC ISO string back to an aware datetime, or None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def _iso(value: Optional[datetime.datetime]) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _jwt_expiry(token: Any) -> Optional[datetime.datetime]:
    """The ``exp`` claim of a JWT, without verifying it; None if not a JWT.

    Only the expiry is read, for diagnostics. The token is never logged.
    """
    if not isinstance(token, str) or token.count(".") != 2:
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        if isinstance(exp, (int, float)):
            return datetime.datetime.fromtimestamp(exp, datetime.timezone.utc)
    except (ValueError, TypeError, AttributeError):
        pass
    return None


def _cookie_expiry(morsel: Any) -> Optional[datetime.datetime]:
    """When a response cookie expires, from Max-Age or Expires; None if unset."""
    try:
        max_age = morsel["max-age"]
        if isinstance(max_age, (str, int)) and str(max_age).strip():
            return _utcnow() + datetime.timedelta(seconds=int(max_age))
        expires = morsel["expires"]
        if isinstance(expires, str) and expires:
            parsed = email.utils.parsedate_to_datetime(expires)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)
    except (KeyError, TypeError, ValueError):
        pass
    return None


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
        # Azure B2C sign-in, used to start a new Aurora session on its own (#35).
        self._b2c_refresh_token: Optional[str] = None
        self._b2c_refresh_expires: Optional[datetime.datetime] = None
        self._b2c_refreshed: Optional[datetime.datetime] = None
        self._session_started: Optional[datetime.datetime] = None
        # Expiry times seen in responses, for diagnostics only (not persisted).
        self._expiries: dict[str, Optional[str]] = {}
        self._last_cookie_expiry: Optional[datetime.datetime] = None
        self._last_renewal: Optional[dict[str, Any]] = None

        # Restore persisted tokens from config entry if available
        if entry is not None:
            self._access_token = entry.data.get(CONF_ACCESS_TOKEN)
            self._refresh_token = entry.data.get(CONF_REFRESH_TOKEN)
            self._refresh_cookie = entry.data.get(CONF_REFRESH_COOKIE)
            self._b2c_refresh_token = entry.data.get(CONF_B2C_REFRESH_TOKEN)
            self._b2c_refresh_expires = _parse_utc(entry.data.get(CONF_B2C_REFRESH_EXPIRES))
            self._b2c_refreshed = _parse_utc(entry.data.get(CONF_B2C_REFRESHED))
            self._session_started = _parse_utc(entry.data.get(CONF_SESSION_STARTED))

        self._refresh_lock = asyncio.Lock()
        # Aurora returns hour-shifted /usage/day values when requests overlap
        # (observed 2026-10-07): identical StartTimes, values from 1-2 hours
        # earlier. HA's startup runs the poll and the history reconcile
        # concurrently, so every request is serialised through this lock.
        self._request_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public auth methods
    # ------------------------------------------------------------------

    def set_b2c_refresh_token(
        self, refresh_token: Optional[str], expires_in: Any = None
    ) -> None:
        """Hold the B2C refresh token from a sign-in (None clears it).

        ``expires_in`` is B2C's ``refresh_token_expires_in``, in seconds.
        """
        now = _utcnow()
        self._b2c_refresh_token = refresh_token or None
        self._b2c_refreshed = now if refresh_token else None
        self._b2c_refresh_expires = None
        if refresh_token:
            try:
                self._b2c_refresh_expires = now + datetime.timedelta(
                    seconds=int(expires_in)
                )
            except (TypeError, ValueError):
                pass

    async def async_login(self, id_token: str) -> None:
        """Exchange an id_token for an access_token via /identity/LoginToken.

        For the config flow: any failure raises AuthenticationError.
        """
        try:
            await self._login(id_token)
        except TokenRefreshError as err:
            _LOGGER.warning("Aurora login rejected — id_token likely expired")
            raise AuthenticationError(str(err)) from err
        except AuroraApiError as err:
            raise AuthenticationError(f"Error during login: {err}") from err

    async def _login(self, id_token: str) -> None:
        """POST /identity/LoginToken and keep the session it starts.

        Raises TokenRefreshError if Aurora rejects the id_token (401/403) and
        AuroraApiError for anything else. Token state is only replaced, and
        persisted, once a response carries an access token.
        """
        url = BASE_URL + ENDPOINT_LOGIN
        try:
            async with self._session.post(
                url, json={"token": id_token}, headers=_HEADERS
            ) as resp:
                if resp.status in (401, 403):
                    raise TokenRefreshError(
                        f"id_token rejected by Aurora API (HTTP {resp.status})"
                    )
                resp.raise_for_status()
                data = await resp.json(content_type=None)
                refresh_cookie = self._extract_refresh_cookie(resp.cookies)
        except TokenRefreshError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            detail = f": {err}" if str(err) else ""
            raise AuroraApiError(f"Login failed ({type(err).__name__}){detail}") from err

        access_token, refresh_token = self._parse_token_response(data)
        if not access_token:
            raise AuroraApiError("Login succeeded but no access_token found in response")

        self._id_token = id_token
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._refresh_cookie = refresh_cookie
        self._session_started = _utcnow()
        self._note_expiries()

        _LOGGER.debug("Aurora login successful, access_token obtained")
        await self._persist_tokens()

    async def async_renew_session_if_due(self) -> None:
        """Keep the saved B2C sign-in alive, and start a new Aurora session weekly.

        Called before each poll. Nothing happens without a B2C refresh token
        (installs that last signed in before 1.6.0, or with a pasted id_token).
        A failure here never asks for re-authentication: the current Aurora
        session carries on, and only a rejected Aurora refresh with no working
        B2C sign-in does that.
        """
        if not self._b2c_refresh_token:
            return
        now = _utcnow()
        relogin = (
            self._session_started is None
            or now - self._session_started
            >= datetime.timedelta(seconds=AURORA_RELOGIN_AFTER_S)
        )
        # Polls are hourly: renew at the last poll before the due time, not
        # the first one after it, so a renewal never runs up to an hour late.
        if not relogin and now + datetime.timedelta(seconds=POLL_INTERVAL_S) < self.b2c_renewal_due():
            return
        async with self._request_lock:
            async with self._refresh_lock:
                try:
                    await self._renew_session(relogin=relogin)
                except TokenRefreshError:
                    _LOGGER.warning(
                        "Aurora+: the saved sign-in was rejected, so the session can "
                        "no longer be renewed automatically. It keeps working until "
                        "it expires, then Home Assistant asks you to re-authenticate"
                    )
                except AuroraApiError as err:
                    _LOGGER.debug("Aurora+: session renewal failed, will retry: %s", err)

    def b2c_renewal_due(self) -> datetime.datetime:
        """When the B2C refresh token should next be redeemed: half its lifetime."""
        issued = self._b2c_refreshed or _utcnow()
        expires = self._b2c_refresh_expires or issued + datetime.timedelta(
            seconds=B2C_DEFAULT_REFRESH_LIFETIME_S
        )
        return issued + (expires - issued) / 2

    async def _renew_session(self, *, relogin: bool) -> None:
        """Redeem the B2C refresh token; with ``relogin``, start a new Aurora session.

        The caller holds ``_request_lock`` and ``_refresh_lock``. Raises
        TokenRefreshError when B2C or Aurora rejects the sign-in (any 4xx from
        B2C clears the B2C token) and AuroraApiError for anything else.
        """
        if not self._b2c_refresh_token:
            raise TokenRefreshError("No saved sign-in to renew the session with")
        try:
            async with self._session.post(
                B2C_TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "client_id": B2C_CLIENT_ID,
                    "refresh_token": self._b2c_refresh_token,
                    "scope": B2C_SCOPE,
                },
                headers={"Accept": "application/json"},
            ) as resp:
                if 400 <= resp.status < 500:
                    error = ""
                    try:
                        body = await resp.json(content_type=None)
                        if isinstance(body, dict):
                            error = str(body.get("error") or "")
                    except ValueError:
                        pass
                    self._record_renewal(False, f"B2C HTTP {resp.status} {error}".strip())
                    self.set_b2c_refresh_token(None)
                    await self._persist_tokens()
                    raise TokenRefreshError(
                        f"Saved sign-in rejected by Azure B2C (HTTP {resp.status} {error})"
                    )
                resp.raise_for_status()
                data = await resp.json(content_type=None)
        except TokenRefreshError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            self._record_renewal(False, type(err).__name__)
            detail = f": {err}" if str(err) else ""
            raise AuroraApiError(f"B2C renewal failed ({type(err).__name__}){detail}") from err

        id_token = data.get("id_token") if isinstance(data, dict) else None
        if not id_token:
            self._record_renewal(False, "no id_token")
            raise AuroraApiError("B2C renewal response had no id_token")
        self.set_b2c_refresh_token(
            data.get("refresh_token") or self._b2c_refresh_token,
            data.get("refresh_token_expires_in"),
        )
        self._expiries["b2c_id_token"] = _iso(_jwt_expiry(id_token))
        if relogin:
            try:
                await self._login(id_token)
            except (TokenRefreshError, AuroraApiError) as err:
                self._record_renewal(False, f"LoginToken: {type(err).__name__}")
                await self._persist_tokens()
                raise
        else:
            await self._persist_tokens()
        self._record_renewal(True, "new Aurora session" if relogin else "sign-in kept alive")
        _LOGGER.debug(
            "Aurora+: renewed the saved sign-in%s; next renewal due %s",
            " and started a new Aurora session" if relogin else "",
            self.b2c_renewal_due().isoformat(),
        )

    def _record_renewal(self, ok: bool, detail: str) -> None:
        self._last_renewal = {"at": _iso(_utcnow()), "ok": ok, "detail": detail}

    def _note_expiries(self) -> None:
        """Record when the current tokens expire, for diagnostics and debug logs."""
        self._expiries["access_token"] = _iso(_jwt_expiry(self._access_token))
        self._expiries["refresh_token"] = _iso(_jwt_expiry(self._refresh_token))
        self._expiries["refresh_cookie"] = _iso(self._last_cookie_expiry)
        _LOGGER.debug(
            "Aurora+ token expiries: access token %s, refresh token %s, "
            "refresh cookie %s, session started %s",
            self._expiries["access_token"] or "unknown",
            self._expiries["refresh_token"] or "unknown (not a JWT)",
            self._expiries["refresh_cookie"] or "unknown",
            _iso(self._session_started) or "unknown",
        )

    def auth_info(self) -> dict[str, Any]:
        """Token state for diagnostics: times and flags only, never token values."""
        return {
            "session_started": _iso(self._session_started),
            "aurora_relogin_due": _iso(
                self._session_started
                + datetime.timedelta(seconds=AURORA_RELOGIN_AFTER_S)
            ) if self._session_started and self._b2c_refresh_token else None,
            "has_refresh_token": bool(self._refresh_token),
            "has_refresh_cookie": bool(self._refresh_cookie),
            "has_saved_sign_in": bool(self._b2c_refresh_token),
            "saved_sign_in_refreshed": _iso(self._b2c_refreshed),
            "saved_sign_in_expires": _iso(self._b2c_refresh_expires),
            "saved_sign_in_renewal_due": (
                _iso(self.b2c_renewal_due()) if self._b2c_refresh_token else None
            ),
            "expiries_seen": dict(self._expiries),
            "last_renewal": self._last_renewal,
        }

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
                # Aurora+ Android app sends. LoginToken and refresh responses seen
                # on 9 Dec 2026 carried no body refresh token, so in practice the
                # RefreshToken cookie does the work; it is always sent too.
                async with self._session.post(
                    url,
                    json={"RefreshToken": self._refresh_token},
                    cookies=cookies,
                    headers=_HEADERS,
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
                # The Aurora session has ended (#35: sessions end about monthly
                # however often they are refreshed). Start a new one with the
                # saved B2C sign-in before asking the user to log in again.
                if not self._b2c_refresh_token:
                    raise
                _LOGGER.info(
                    "Aurora+: the session has expired; starting a new one with the "
                    "saved sign-in"
                )
                await self._renew_session(relogin=True)
                return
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
            self._note_expiries()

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
        elif self._b2c_refresh_token:
            async with self._refresh_lock:
                await self._renew_session(relogin=True)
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
        """Extract the RefreshToken cookie value from a response, noting its expiry."""
        for name in cookies:
            if name.lower() == "refreshtoken":
                morsel = cookies[name]
                self._last_cookie_expiry = _cookie_expiry(morsel)
                return morsel.value if hasattr(morsel, "value") else str(morsel)
        return None

    async def _persist_tokens(self) -> None:
        """Write updated tokens back to the config entry for persistence across restarts."""
        if self._entry is None or self._hass is None:
            return
        new_data = {**self._entry.data, **self.token_data()}
        self._hass.config_entries.async_update_entry(self._entry, data=new_data)

    def token_data(self) -> dict[str, Any]:
        """Every token field the config entry stores, as saved there."""
        return {
            CONF_ACCESS_TOKEN: self._access_token,
            CONF_REFRESH_TOKEN: self._refresh_token,
            CONF_REFRESH_COOKIE: self._refresh_cookie,
            CONF_B2C_REFRESH_TOKEN: self._b2c_refresh_token,
            CONF_B2C_REFRESH_EXPIRES: _iso(self._b2c_refresh_expires),
            CONF_B2C_REFRESHED: _iso(self._b2c_refreshed),
            CONF_SESSION_STARTED: _iso(self._session_started),
        }
