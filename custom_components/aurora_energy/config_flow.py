"""Config flow for Aurora Energy integration."""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import AuroraApiClient, AuthenticationError
from .const import (
    B2C_AUTHORIZE_URL as _B2C_AUTHORIZE,
    B2C_CLIENT_ID as _B2C_CLIENT_ID,
    B2C_REDIRECT_URI as _B2C_REDIRECT,
    B2C_SCOPE,
    B2C_TOKEN_URL as _B2C_TOKEN,
    CONF_CUSTOMER_ID,
    CONF_SERVICE_AGREEMENT_ID,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# Request-blocking pattern for the login instructions: the Aurora+ site moves
# on from the redirect before the user can copy the ?code= URL (#35 testing).
# Passed as a placeholder because hassfest rejects URLs in translation strings.
_REDIRECT_BLOCK = "my.auroraenergy.com.au/login/redirect*"

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required("redirect_url"): str,
    }
)


def _generate_pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) for a PKCE exchange."""
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode()).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return code_verifier, code_challenge


def _build_auth_url(code_challenge: str) -> str:
    """Build the Azure B2C PKCE authorization URL."""
    params = {
        "client_id": _B2C_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": _B2C_REDIRECT,
        "scope": B2C_SCOPE,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "nonce": secrets.token_urlsafe(16),
    }
    return f"{_B2C_AUTHORIZE}?{urlencode(params)}"


def _parse_auth_input(user_input: str) -> tuple[str, str]:
    """Parse what the user pasted and return (kind, value).

    Accepted forms:
      - Full redirect URL containing ?code=  → ("code", "<auth_code>")
      - Bare JWT (eyJ…, two dots)            → ("id_token", "<jwt>")

    Raises ValueError for anything else.
    """
    stripped = user_input.strip()

    # JWT id_token: three base64 segments separated by two dots
    if stripped.count(".") == 2 and stripped.startswith("eyJ"):
        return ("id_token", stripped)

    # Redirect URL containing an authorization code
    if "://" in stripped:
        params = parse_qs(urlparse(stripped).query)
        codes = params.get("code", [])
        if codes:
            return ("code", codes[0])

    raise ValueError("Input is neither a valid redirect URL nor a JWT id_token")


async def _exchange_code_for_id_token(
    hass: HomeAssistant, code: str, code_verifier: str
) -> tuple[str, str | None, Any]:
    """Exchange a PKCE authorization code for Azure B2C tokens.

    Returns (id_token, refresh_token, refresh_token_expires_in). The refresh
    token (from the offline_access scope) lets the integration start a new
    Aurora session later without the user (#35); it may be None.
    Raises AuthenticationError if the exchange fails.
    """
    session = async_get_clientsession(hass)
    data = {
        "grant_type": "authorization_code",
        "client_id": _B2C_CLIENT_ID,
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": _B2C_REDIRECT,
    }
    try:
        async with session.post(_B2C_TOKEN, data=data) as resp:
            if resp.status != 200:
                _LOGGER.debug("Azure B2C token exchange failed: HTTP %s", resp.status)
                raise AuthenticationError("Azure B2C token exchange failed")
            json_resp = await resp.json(content_type=None)
    except AuthenticationError:
        raise
    except Exception as err:
        raise AuthenticationError(f"Azure B2C token exchange error: {err}") from err

    id_token = json_resp.get("id_token")
    if not id_token:
        raise AuthenticationError("No id_token in Azure B2C response")
    refresh_token = json_resp.get("refresh_token")
    if not refresh_token:
        _LOGGER.warning(
            "Aurora+: the sign-in returned no refresh token, so the session can't "
            "be renewed automatically and will need re-authenticating when it expires"
        )
    return id_token, refresh_token, json_resp.get("refresh_token_expires_in")


async def _validate_token(
    hass: HomeAssistant,
    id_token: str,
    b2c_refresh_token: str | None = None,
    b2c_refresh_expires_in: Any = None,
) -> tuple[str, str, dict[str, Any]]:
    """Log in and return (service_agreement_id, customer_id, token data for the entry).

    The token data holds every token field, the B2C ones as None when the
    user pasted a bare id_token, so a re-auth never keeps a stale B2C token.
    """
    session = async_get_clientsession(hass)
    client = AuroraApiClient(
        session=session,
        id_token=id_token,
        service_agreement_id="",
        customer_id="",
        hass=hass,
        entry=None,
    )
    client.set_b2c_refresh_token(b2c_refresh_token, b2c_refresh_expires_in)
    sa_id, customer_id = await client.async_validate_and_login(id_token)
    return sa_id, customer_id, client.token_data()


async def _sign_in(
    hass: HomeAssistant, kind: str, value: str, code_verifier: str
) -> tuple[str, str, dict[str, Any]]:
    """Turn what the user pasted into a validated Aurora login."""
    if kind == "code":
        id_token, b2c_refresh, b2c_expires_in = await _exchange_code_for_id_token(
            hass, value, code_verifier
        )
        return await _validate_token(hass, id_token, b2c_refresh, b2c_expires_in)
    return await _validate_token(hass, value)


class AuroraConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the initial setup config flow."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Show the PKCE login link, then validate the pasted redirect URL."""
        # Generate PKCE pair once per flow instance.
        if not hasattr(self, "_pkce_verifier"):
            self._pkce_verifier, code_challenge = _generate_pkce_pair()
            self._auth_url = _build_auth_url(code_challenge)

        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                kind, value = _parse_auth_input(user_input["redirect_url"])
            except ValueError:
                errors["base"] = "invalid_redirect_url"
            else:
                try:
                    service_agreement_id, customer_id, token_data = await _sign_in(
                        self.hass, kind, value, self._pkce_verifier
                    )
                except AuthenticationError:
                    errors["base"] = "invalid_token"
                except Exception:
                    _LOGGER.exception("Unexpected error during Aurora+ config flow")
                    errors["base"] = "unknown"
                else:
                    await self.async_set_unique_id(service_agreement_id)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title="Aurora Energy Tasmania",
                        data={
                            CONF_SERVICE_AGREEMENT_ID: service_agreement_id,
                            CONF_CUSTOMER_ID: customer_id,
                            **token_data,
                        },
                    )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            description_placeholders={
                "auth_url": self._auth_url,
                # Kept out of strings.json as a literal: hassfest rejects
                # URLs in translation strings.
                "redirect_url": _B2C_REDIRECT,
                "redirect_block": _REDIRECT_BLOCK,
            },
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> config_entries.FlowResult:
        """Triggered by HA when ConfigEntryAuthFailed is raised in the coordinator."""
        self._reauth_entry: ConfigEntry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Show the reauth PKCE login link and validate the pasted redirect URL."""
        return await self._async_login_again("reauth_confirm", "reauth_successful", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Log in again on request (Reconfigure), e.g. to save the B2C sign-in (#35)."""
        self._reauth_entry = self._get_reconfigure_entry()
        return await self._async_login_again("reconfigure", "reconfigure_successful", user_input)

    async def _async_login_again(
        self, step_id: str, success_reason: str, user_input: dict[str, Any] | None
    ) -> config_entries.FlowResult:
        """Log in to the entry's own Aurora+ account again and save the new tokens."""
        if not hasattr(self, "_pkce_verifier"):
            self._pkce_verifier, code_challenge = _generate_pkce_pair()
            self._auth_url = _build_auth_url(code_challenge)

        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                kind, value = _parse_auth_input(user_input["redirect_url"])
            except ValueError:
                errors["base"] = "invalid_redirect_url"
            else:
                try:
                    service_agreement_id, customer_id, token_data = await _sign_in(
                        self.hass, kind, value, self._pkce_verifier
                    )
                except AuthenticationError:
                    errors["base"] = "invalid_token"
                except Exception:
                    _LOGGER.exception("Unexpected error during Aurora+ re-authentication")
                    errors["base"] = "unknown"
                else:
                    # Reject tokens for a different Aurora+ account — silently
                    # switching accounts would mix the new account's data into
                    # the existing entities and injected statistics.
                    #
                    # Account identity is the CustomerID, NOT the
                    # ServiceAgreementID. An SA ID belongs to a premise/contract
                    # and legitimately changes when the customer moves premises or
                    # re-contracts, and closed premises keep a stale SA ID
                    # (see API.md). The coordinator already overwrites the client's
                    # SA ID from the active premise on every poll, so an entry's
                    # unique_id can drift from the live SA ID on the very same
                    # account — comparing against it produced false "wrong account"
                    # aborts during re-auth.
                    existing_customer_id = self._reauth_entry.data.get(CONF_CUSTOMER_ID)
                    if existing_customer_id:
                        if str(customer_id) != str(existing_customer_id):
                            return self.async_abort(reason="wrong_account")
                    elif (
                        self._reauth_entry.unique_id
                        and service_agreement_id != self._reauth_entry.unique_id
                    ):
                        # No stored CustomerID to compare against — fall back to
                        # the old SA ID check rather than accepting anything.
                        return self.async_abort(reason="wrong_account")

                    if service_agreement_id != self._reauth_entry.unique_id:
                        # Debug level only — the SA ID is an account identifier
                        # and should not land in default-level logs.
                        _LOGGER.debug(
                            "Aurora+: ServiceAgreementID changed for this account "
                            "— updating the config entry"
                        )

                    self.hass.config_entries.async_update_entry(
                        self._reauth_entry,
                        unique_id=service_agreement_id,
                        data={
                            **self._reauth_entry.data,
                            CONF_SERVICE_AGREEMENT_ID: service_agreement_id,
                            CONF_CUSTOMER_ID: customer_id,
                            **token_data,
                        },
                    )
                    await self.hass.config_entries.async_reload(
                        self._reauth_entry.entry_id
                    )
                    return self.async_abort(reason=success_reason)

        return self.async_show_form(
            step_id=step_id,
            data_schema=STEP_USER_SCHEMA,
            description_placeholders={
                "auth_url": self._auth_url,
                # Kept out of strings.json as a literal: hassfest rejects
                # URLs in translation strings.
                "redirect_url": _B2C_REDIRECT,
                "redirect_block": _REDIRECT_BLOCK,
            },
            errors=errors,
        )
