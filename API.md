# Aurora Energy Tasmania (Aurora+) — Unofficial API Reference

This document captures everything discovered about the Aurora Energy Tasmania REST API through reverse engineering the Aurora+ web portal. It is intended to help the community build on this work.

> **Disclaimer:** This is an unofficial, undocumented API. Aurora Energy may change it at any time without notice. Use at your own risk.

---

## Base URL

```
https://api.auroraenergy.com.au/api
```

---

## Authentication

Aurora+ uses a two-stage authentication flow:

1. Azure B2C OIDC (produces an `id_token`)
2. Aurora proprietary token exchange (produces a bearer `access_token` + refresh mechanism)

### Stage 1 — Azure B2C Login (manual step)

The `id_token` is obtained by logging into the Aurora+ web portal via Azure B2C:

- **Portal URL:** `https://my.auroraenergy.com.au`
- **OAuth2 PKCE flow:**
  - **Authorize URL:** `https://customers.auroraenergy.com.au/auroracustomers1p.onmicrosoft.com/b2c_1a_sign_in/oauth2/v2.0/authorize`
  - **Token URL:** `https://customers.auroraenergy.com.au/auroracustomers1p.onmicrosoft.com/b2c_1a_sign_in/oauth2/v2.0/token`
  - **Client ID:** `2ff9da64-8629-4a92-a4b6-850a3f02053d`
  - **Redirect URI:** `https://my.auroraenergy.com.au/login/redirect`
  - **Scopes:** `openid profile offline_access`

The `id_token` is a JWT (starts with `eyJ...`) and is **short-lived** (expires within a few minutes). It must be exchanged immediately.

> **Tip:** Tick **"Keep me logged in"** at login — this is required for the refresh token to remain valid long-term.

#### Renewing the B2C sign-in (refresh token grant)

Because the scope includes `offline_access`, the token response to the authorization-code exchange also carries a B2C `refresh_token` (and normally `refresh_token_expires_in`, in seconds). Redeeming it gives a new `id_token` and a rotated `refresh_token`, with no browser:

```
POST <Token URL>
Content-Type: application/x-www-form-urlencoded

grant_type=refresh_token&client_id=2ff9da64-8629-4a92-a4b6-850a3f02053d&refresh_token=<b2c_refresh_token>&scope=openid profile offline_access
```

- Azure B2C gives refresh tokens issued to a browser (single-page) app a **24-hour** lifetime, and each redemption issues a new one. Redeem well inside it; the integration does so at half the lifetime B2C reports. Unconfirmed for this tenant until `refresh_token_expires_in` is seen (#35).
- A 4xx (typically `400` with `"error": "invalid_grant"`) means the B2C refresh token is expired or revoked: a browser login is needed. A 5xx or network error says nothing about it.
- This is the only way to start a new Aurora session without the user. Aurora sessions have ended about monthly however often they're refreshed (see *Token Refresh*), and only a fresh `id_token` starts a new one.
- Seen live (#35, 8 Dec 2026): `refresh_token_expires_in` was 86400, i.e. 24 hours.

---

### Stage 2 — Token Exchange

#### `POST /api/identity/LoginToken`

Exchanges the Azure B2C `id_token` for an Aurora bearer `access_token`.

**Request headers:**
```
Content-Type: application/json
Accept: application/json
User-Agent: python/auroraplus
```

**Request body:**
```json
{
  "token": "<azure_b2c_id_token>"
}
```

**Response (200):**
```json
{
  "tokenType": "bearer",
  "accessToken": "bearer eyJ...<jwt>",
  "refreshToken": "<opaque_refresh_token>"
}
```

**Key notes:**
- The `accessToken` value includes the `"bearer "` prefix — **strip it** before use: `token.split(" ")[1]` or `token.removeprefix("bearer ")`
- A `RefreshToken` cookie is also set in the response — store this alongside the refresh token for later refresh calls
- A 401/403 response means the `id_token` was rejected (expired or invalid)

---

### Token Refresh

#### `POST /api/identity/refreshToken`

Obtains a new `access_token` using the stored refresh token and cookie.

**Request headers:**
```
Content-Type: application/json
Accept: application/json
User-Agent: python/auroraplus
```

**Request body:**
```json
{
  "RefreshToken": "<refresh_token>"
}
```

**Request cookie (optional fallback):**
```
RefreshToken=<refresh_cookie_value>
```

**Response (200):** Same structure as `/LoginToken`

**Notes:**
- The body key is `RefreshToken` (PascalCase). This is verified against the Aurora+
  Android app v4.0.4, which sends only this body with `Accept` + `Content-Type` headers —
  no `Authorization` header and no cookies at all.
- **Do not send `{"token": ...}`.** It binds to null server-side, and the request then
  succeeds only on the strength of the `RefreshToken` cookie.
- **What a live account shows (#35, 8–9 Dec 2026):**
  - Neither `LoginToken` nor `refreshToken` returned a body `refreshToken`, so the body key
    is sent as `null` and every refresh works off the `RefreshToken` cookie.
  - With **Keep me logged in**, that cookie's expiry is 30 days ahead and moves forward
    30 days on every refresh. So it is not a fixed expiry, as 1.0.10 assumed.
  - Sessions still ended about monthly before 1.6.0, for a reason the responses don't show.
  - The cure, whatever the cause, is a new `LoginToken` with an `id_token` from the B2C
    refresh token grant (see *Stage 1*), which 1.6.0 does weekly.
- A 401/403 response means the refresh token has expired: start a new session with a fresh `id_token` (from the B2C refresh token if one is held, otherwise a browser login)
- Every other failure says nothing about the refresh token: a connection error, a timeout, a 5xx or other status, a body that isn't JSON (such as a maintenance page), or a 200 without an `accessToken`. Keep the stored tokens as they are and retry later. In particular, never overwrite them with `null` from such a response. From 1.0.17 the integration does this, so only a 401/403 starts Home Assistant's re-authentication flow. Before that, any of these failures did.
- The response may include an updated `refreshToken` — always store the latest value
- The `RefreshToken` cookie in the response may also be updated — store the latest value

**Refresh cadence used by the native app:** on every cold start, and on every foreground
where more than 50 minutes (`3_000_000` ms) have elapsed since the last successful refresh.

---

### `POST /api/identity/biometricToggle`

Registers or de-registers the device as a biometric-login device. Re-issues a fresh
token pair as a side effect. Used by the Android app; not currently used by this
integration, but documented here since it is the only other identity endpoint the app calls.

**Request headers:**
```
Authorization: bearer <access_token>
Content-Type: application/json
```

**Request body:**
```json
{
  "DeviceInfo": { "IsBiometric": true },
  "RefreshToken": "<refresh_token>"
}
```

**Response (200):** `{ "accessToken": "...", "refreshToken": "..." }`

**Note:** Biometrics in the app is a *local* prompt gate only. The refresh token is stored
in the Android Keystore with `AES_GCM_NO_AUTH` (no user-authentication binding), so
enabling biometrics does not change token lifetime or bind the token to the TPM.

---

### Using the access token

All API calls require the bearer token in the `Authorization` header. The following headers should be sent with every request:

```
Authorization: Bearer <access_token>
Accept: application/json
User-Agent: python/auroraplus
```

> **Important:** Omitting `Accept: application/json` causes the usage endpoint to return null values for all metered records, even when data exists. Always include this header.

---

## Endpoints

### `GET /api/customers/current`

Returns account and billing information for the authenticated customer.

**Response:** A JSON **array** containing one or more customer objects. Always take index `[0]`.

**Example response:**
```json
[
  {
    "CustomerID": "100139032",
    "FirstName": "Jane",
    "LastName": "Smith",
    "EmailAddress": "jane.smith@example.com",
    "MobileNumber": "0400000000",
    "HasSolarProduct": true,
    "HasHadPAYGProduct": true,
    "HasPAYGProduct": false,
    "ProductLevel": "Standard",
    "Premises": [
      {
        "ServiceAgreementID": "100000001",
        "IsActive": false,
        "AccountStatus": "CLOST",
        "Address": "1 OLD ST SUBURB 7000 TAS",
        "EstimatedBalance": null,
        "AverageDailyUsage": 9.67,
        "Meters": []
      },
      {
        "ServiceAgreementID": "118004920",
        "IsActive": true,
        "AccountStatus": "ACTIVE",
        "Address": "1 NEW ST SUBURB 7000 TAS",
        "HasSolar": true,
        "EstimatedBalance": -114.12,
        "AmountOwed": 0.0,
        "UnbilledAmount": -106.79,
        "AverageDailyUsage": 9.05,
        "UsageDaysRemaining": 0,
        "BillTotalAmount": 0.0,
        "BillDue": null,
        "HasPAYGPlus": true,
        "CurrentTimeOfUse": "T93",
        "CurrentTimeOfUseType": "TIME_OF_USE",
        "LifeSupport": "N",
        "Meters": [
          {
            "MeterID": "8000000000",
            "NMI": "8000000000",
            "MeterType": "COMMS4D",
            "BadgeNumber": null,
            "NetworkTarriffs": null
          }
        ]
      }
    ]
  }
]
```

**Critical notes:**
- The `Premises` array may contain **multiple entries** including old, closed accounts (`AccountStatus: "CLOST"`, `IsActive: false`)
- Always select the **active premise** (`IsActive: true`) — closed premises may have a different (wrong) `ServiceAgreementID`
- Billing fields (`EstimatedBalance`, `AmountOwed`, `UnbilledAmount`, `AverageDailyUsage`, `BillTotalAmount`, etc.) are on the **premise object**, not the top-level customer object
- `EstimatedBalance` and `UsageDaysRemaining` may be `null` for standard billing accounts (non-PAYG)
- **Balance sign: positive is credit.** Confirmed on a user's account in credit (issue #33): `AmountOwed` 83.92 and `AccountBalance` 83.92 (their credit on the bill issued that day), `UnbilledAmount` -6.01, `ActualBalance` 77.91. So `ActualBalance` = `AmountOwed` + `UnbilledAmount`, and despite its name `AmountOwed` is the billed balance with credit positive, not an amount owed. The integration shows it as **Billed Balance**. The fixture below, whose `ActualBalance` equals its `UnbilledAmount`, fits the same rule with no billed balance. Not yet seen: `AmountOwed` on an account that owes money
- The `NMI` (National Metering Identifier) in `Meters[0]` is needed as a query parameter for the usage endpoint

**Additional premise fields (may be null depending on account state):**

Entries marked *(fixture)* come from another Aurora+ client's recorded responses: the test fixtures of [LeighCurran/AuroraPlus](https://github.com/LeighCurran/AuroraPlus) (`tests/conftest.py`, recorded December 2025). They have **not been checked against our own account**. Where a description says "presumably", it is inferred from the field name and the example value.

| Field | Type | Description |
|-------|------|-------------|
| `BillDue` | date string or null | Date the current bill is due for payment |
| `BillOverDueAmount` | float or null | Amount overdue (0 when not overdue) |
| `NumberOfUnpaidBills` | int or null | Count of unpaid bills |
| `CurrentTimeOfUse` | string or null | The current tariff. Our sample has the code `"T93"`. The fixture has a description of the current period instead, `"Peak - Residential Time of Use - Tariff 93"`. It is unconfirmed which form current accounts get. *(fixture)* |
| `CurrentTimeOfUseType` | string or null | Our sample has `"TIME_OF_USE"`. The fixture has the current period, `"PEAK"`. It is unconfirmed which form current accounts get. *(fixture)* |
| `CurrentTimeOfUsePeriodEndDate` | ISO 8601 UTC string or null | End of the **current peak/off-peak window**, not the end of a contract. The fixture has `"2025-12-26T11:00:01Z"`, which is 21:00:01 AEST (22:00 AEDT local), alongside `CurrentTimeOfUseType: "PEAK"`. That is the end of the weekday 4–9 pm AEST evening peak. The integration parses this field but doesn't show it: its *T93 Tariff Period End* sensor is computed from the fixed AEST schedule. *(fixture)* |
| `HasActivePaymentExtension` | bool | Whether a payment extension arrangement is active |
| `HasActivePaymentPlans` | bool | Whether a payment plan is active |
| `ActualBalance` | float or null | Fixture: `-73.71`, the same as its `UnbilledAmount`, while its `EstimatedBalance` is `-81.56`. Presumably the balance as at `BalanceLastUpdatedDate`, without the estimate that `EstimatedBalance` adds. Positive is credit, and it equals `AmountOwed` + `UnbilledAmount` (see the note above; issue #33). *(fixture)* |
| `BalanceLastUpdatedDate` | ISO 8601 string (`+00:00` offset) | Fixture: `"2025-12-23T13:00:00+00:00"` (midnight AEDT). Presumably when the balance figures were last updated. *(fixture)* |
| `UnbilledAmountAsAt` | ISO 8601 string (`+00:00` offset) | Fixture: `"2025-12-23T13:00:00+00:00"`, the same as `BalanceLastUpdatedDate`. Presumably when `UnbilledAmount` was calculated. *(fixture)* |
| `BillFrom` | unknown (null in fixture) | Fixture: `null`, on an account with no current bill (`BillTotalAmount: 0.0`). Presumably the start of the period the current bill covers. *(fixture)* |
| `BillTo` | unknown (null in fixture) | Fixture: `null`. Presumably the end of that period. *(fixture)* |
| `BillNextRun` | ISO 8601 string (`+00:00` offset) | Fixture: `"2026-01-09T13:00:00+00:00"`. Presumably when the next bill will be produced. *(fixture)* |
| `BillNextTo` | ISO 8601 string (`+00:00` offset) | Fixture: `"2026-01-06T13:00:00+00:00"`. Presumably the end of the period the next bill will cover. *(fixture)* |
| `LastMeterReadDate` | unknown (null in fixture) | Fixture: `null`. Presumably the date of the last meter read. *(fixture)* |
| `CurrentAppExperience` | string or null | Fixture: `"PAYG"`, on an account with `HasPAYGProduct: true`. It is `null` on both premises in the fixture's `/customers/premises` response. Presumably the Aurora+ app mode the premise gets. *(fixture)* |
| `ServiceAgreementStatus` | string | Fixture: `"Active"`. The fixture's `/customers/premises` response also has a `"Stopped"` agreement at the same address. *(fixture)* |
| `ServiceAgreementStartDate` | ISO 8601 string (`+00:00` offset) | Fixture: `"2023-05-18T14:00:00+00:00"` (midnight AEST). Presumably when the service agreement started. It has the same value as `ServiceAgreements[<id>].StartDate` in the usage response. *(fixture)* |
| `ServiceAgreementType` | string | Fixture: `"Residential"`. *(fixture)* |

The fixture's premise carries further fields that aren't listed here, such as `BillId`, `ServiceAgreementOfferNumber`, `ParentAccountNumber` and `HasOnProductStatus`.

**Additional customer root fields:**

| Field | Type | Description |
|-------|------|-------------|
| `UnreadNotificationsCount` | int | Number of unread in-app notifications |
| `HasSolarProduct` | bool | Whether the account has a solar product |

---

### `GET /api/customers/premises` (seen, undocumented)

Seen only in another Aurora+ client's test mocks (see the *(fixture)* note above). It has not been called against our own account, and this integration doesn't use it.

In the mock, the response is a **single customer object, not an array**. Its `Premises` array has two entries for the same address. One is a `"Stopped"` agreement (offer `TERST010`, started 2021). The other is the `"Active"` agreement (offer `TERAP010`, started 2023) that `/customers/current` also returns. Several fields that `/customers/current` populates are `null` here: `CurrentTimeOfUse`, `CurrentTimeOfUseType`, `CurrentTimeOfUsePeriodEndDate`, `CurrentAppExperience`, `ProductLevel` and `UnreadNotificationsCount`. Whether the endpoint takes any parameters is unknown.

---

### `GET /api/usage/{timespan}`

Returns metered usage records for the specified time period.

**Path parameter:**

| Value | Description |
|-------|-------------|
| `day` | One day of hourly records |
| `week` | Seven days of daily records |
| `month` | One month of daily records |
| `quarter` | One quarter of daily records |
| `year` | One year of monthly records |

**Query parameters:**

| Parameter | Required | Description |
|-----------|----------|-------------|
| `serviceAgreementID` | Yes | From the **active** premise (`IsActive: true`) |
| `customerId` | Yes | From the top-level customer object (`CustomerID`) |
| `index` | Yes | `-1` = most recent completed period, `-2` = previous, down to `-9`. `index=0` is undocumented — may return today's in-progress partial data on some accounts. During AEDT it reliably holds today's first hour (see *Meter data arrives in AEST days*). |
| `nmi` | Recommended | NMI from `Meters[0].NMI` — required to get non-null usage values |

**Example request:**
```
GET /api/usage/day?serviceAgreementID=118004920&customerId=100139032&index=-1&nmi=8000000000
```

**Example response:**
```json
{
  "StartDate": "2026-04-05T14:00:00Z",
  "EndDate": "2026-04-06T14:00:00Z",
  "NoDataFlag": false,
  "NoDataDayThresholdExceededFlag": false,
  "ServiceAgreementID": "118004920",
  "HasSolarTariff": true,
  "TimeMeasureCount": 1,
  "SummaryTotals": {
    "DayContainsSubstitutedUsage": false,
    "HasDailyBillSegments": false,
    "KilowattHourUsage": {
      "T140": 5.117,
      "T93OFFPEAK": 15.206,
      "T93PEAK": 12.937,
      "Total": 33.26
    },
    "DollarValueUsage": {
      "T140": -0.449,
      "T93OFFPEAK": 2.537,
      "T93PEAK": 4.590,
      "Other": 1.512,
      "Total": 8.190
    },
    "TariffTypes": ["T140", "T93OFFPEAK", "T93PEAK"]
  },
  "ServiceAgreements": {
    "118004920": {
      "Id": "118004920",
      "StartDate": "2026-02-24T13:00:00+00:00",
      "EndDate": "0001-01-01T00:00:00"
    }
  },
  "MeteredUsageRecords": [
    {
      "StartTime": "2026-04-05T14:00:00Z",
      "EndTime": "2026-04-06T14:00:00Z",
      "TimeMeasureUnit": "Day",
      "TimeMeasureCount": 1,
      "HasSubstitutedData": false,
      "KilowattHourUsage": null,
      "KilowattHourUsageAEST": null,
      "DollarValueUsage": {
        "T140": -0.449,
        "T93OFFPEAK": 2.537,
        "T93PEAK": 4.590
      }
    },
    {
      "StartTime": "2026-04-05T14:00:00Z",
      "EndTime": "2026-04-05T15:00:00Z",
      "TimeMeasureUnit": "Hour",
      "TimeMeasureCount": 1,
      "HasSubstitutedData": false,
      "KilowattHourUsage": {
        "T140": 0.0,
        "T93OFFPEAK": 1.161
      },
      "KilowattHourUsageAEST": null,
      "DollarValueUsage": null
    },
    {
      "StartTime": "2026-04-05T15:00:00Z",
      "EndTime": "2026-04-05T16:00:00Z",
      "TimeMeasureUnit": "Hour",
      "TimeMeasureCount": 1,
      "HasSubstitutedData": false,
      "KilowattHourUsage": {
        "T140": 0.153,
        "T93PEAK": 1.639
      },
      "KilowattHourUsageAEST": null,
      "DollarValueUsage": null
    }
  ],
  "NonMeteredUsageRecords": [
    {
      "Description": "Supply Charge - Residential Time of Use - Tariff 93",
      "DollarAmount": 1.512
    }
  ]
}
```

---

### `GET /api/powerhour/upcoming-active`

Returns current and upcoming Power Hour events for the authenticated account.

**No query parameters required** — account is determined from the bearer token.

**Response:** A JSON array of Power Hour event objects. Empty array if no upcoming events.

**Example response:**
```json
[
  {
    "EventName": "April Flash Event",
    "PowerHourEventId": 92,
    "StartDateTime": "2026-04-09T08:55:47",
    "OfferExpiryDateTime": "2026-04-26T15:55:00",
    "TimeslotAccepted": {
      "PowerHourTimeSlotId": 750,
      "StartDateTime": "2026-04-24T16:00:00",
      "EndDateTime": "2026-04-24T19:00:00",
      "ExpiryDateTime": "2026-04-24T15:55:00"
    },
    "TimeslotAll": [
      {
        "PowerHourTimeSlotId": 741,
        "StartDateTime": "2026-04-23T10:00:00",
        "EndDateTime": "2026-04-23T13:00:00",
        "ExpiryDateTime": "2026-04-23T09:55:00"
      }
    ],
    "Customer": {
      "AccountId": "118004920",
      "Nmi": "8000000000",
      "Usage": null,
      "Cost": null,
      "CalculatedDateTime": null,
      "ExportedDateTime": null,
      "AcceptedDateTime": null,
      "SPID": null,
      "Tariff": null,
      "DataQuality": null,
      "IsFlagged": false
    }
  }
]
```

**Field reference:**

| Field | Type | Description |
|-------|------|-------------|
| `EventName` | string | Human-readable event name |
| `PowerHourEventId` | int | Unique event identifier |
| `StartDateTime` | local datetime | When the event was announced (naive, Australia/Hobart) |
| `OfferExpiryDateTime` | local datetime | Deadline to select a timeslot (naive, Australia/Hobart) |
| `TimeslotAccepted` | object or null | The timeslot the customer has accepted; `null` if no selection made yet |
| `TimeslotAccepted.StartDateTime` | local datetime | When the customer's free-power window begins |
| `TimeslotAccepted.EndDateTime` | local datetime | When the customer's free-power window ends |
| `TimeslotAll` | array | All available timeslots to choose from |
| `Customer.Usage` | float or null | kWh used during the event — populated after the event completes |
| `Customer.Cost` | float or null | Savings earned during the event — populated after the event completes, usually only once the next bill is issued |

**Key notes:**
- All `StartDateTime`, `EndDateTime`, and `OfferExpiryDateTime` values are **naive local time** (Australia/Hobart) with **no timezone suffix** — must be interpreted as `Australia/Hobart` when converting to UTC
- `TimeslotAccepted` is `null` when the customer has not yet selected a timeslot
- `TimeslotAccepted.StartDateTime` and `TimeslotAccepted.EndDateTime` define the exact free-power window — these map to the `Power Hour Start` and `Power Hour End` HA sensors
- `OfferExpiryDateTime` is typically 5 minutes before the last available timeslot starts
- `TimeslotAll` offers multiple days and time windows to choose from; each slot has its own `ExpiryDateTime` (5 min before that slot starts) — a slot stops being bookable once its own `ExpiryDateTime` passes, independent of the event-level `OfferExpiryDateTime`
- A booked slot can be changed in the app ("Change time slot") until 5 minutes before the **new** slot starts; if that deadline is missed the original booking stays. So `TimeslotAccepted` being set does not close the other `TimeslotAll` slots — each still lapses on its own `ExpiryDateTime`, until the accepted slot starts
- The integration consumes `TimeslotAll` for the `Power Hour First Slot Start` sensor (earliest still-bookable slot, filtered by per-slot `ExpiryDateTime`) and, while no slot is accepted, for the `Power Hour Start`/`End` fallback (earliest slot start → latest slot end)
- The endpoint returns **every live event**, ordered by the event-level `StartDateTime` (announcement date) — **not** by relevance. A long-dated offer announced weeks ago sorts ahead of this weekend's event, so `[0]` can be a stale offer that masks an event the customer has already booked (issue #16). Rank the array instead: accepted slot in progress → accepted slot still upcoming → open offer with the earliest bookable slot, discarding events whose `OfferExpiryDateTime` has passed with no accepted slot and events whose accepted slot has already ended
- There is **no event-level `ExpiryDateTime`** — the event-level deadline field is `OfferExpiryDateTime`, and `ExpiryDateTime` only exists on individual timeslots
- The event-level `StartDateTime` is when the event was **announced**, not when free power starts — the timeslot `StartDateTime` is what matters for determining the free-power window. Do not surface it as a "start" to users (issue #11); it is only used as a last-resort fallback when `TimeslotAll` is empty

---

### `GET /api/powerhour/all`

Returns all Power Hour events including completed historical events. Structure is identical to `/upcoming-active`.

**No query parameters required.**

Used to calculate total lifetime Power Hour savings by summing `abs(Customer.Cost)` across all events where `Customer.Cost` is not null.

---

### `GET /api/usage/billing-period`

Returns metered usage totals for the entire current billing cycle (typically a quarter).

**Query parameters:**

| Parameter | Required | Description |
|-----------|----------|-------------|
| `serviceAgreementID` | Yes | From the active premise |
| `customerId` | Yes | From the top-level customer object |

**Response structure:** Same shape as `/api/usage/day` — `SummaryTotals`, `MeteredUsageRecords` (day-level), `NonMeteredUsageRecords`. The day-level `MeteredUsageRecords` contain `DollarValueUsage` only; `KilowattHourUsage` is null on day records.

**Most useful fields:**

```json
{
  "SummaryTotals": {
    "KilowattHourUsage": { "T140": 42.3, "T93OFFPEAK": 310.1, "T93PEAK": 220.5, "Total": 530.6 },
    "DollarValueUsage": { "T140": -3.71, "T93OFFPEAK": 51.69, "T93PEAK": 78.25, "Other": 45.00, "Total": 171.23 }
  }
}
```

**Note:** The example above is illustrative (round numbers), not a recorded response.
- **`KilowattHourUsage.Total` includes T140 (solar export) at the day level.** In the real `/usage/day` sample above, 5.117 (T140) + 15.206 + 12.937 = 33.26. Another client's recorded day agrees: 9.014 + 15.39 + 5.561 = 29.965. So does its recorded week summary: 85.587 + 91.008 + 34.838 = 211.433. *(fixture)*
- In the illustrative example, `Total` excludes T140 (310.1 + 220.5 = 530.6). It is unconfirmed which definition the real billing-period response uses.
- The integration therefore computes its kWh totals as the sum of the tariff components, excluding T140 and `Total`. That gives consumption either way.
- `Total` in `DollarValueUsage` is the **net cost**: energy, plus the supply charge (`Other`), plus the negative T140 credit. In the day sample, 2.537 + 4.590 + 1.512 − 0.449 = 8.190.

---

### `GET /api/payment/activepayment/{accountNumber}`

Returns which payment methods are currently active for an account.

**Path parameter:** `{accountNumber}` = `ServiceAgreementID` from the active premise.

**No query parameters required.**

**Response:**

```json
{
  "IsDirectDebitActive": true,
  "IsAutoPaymentActive": false
}
```

| Field | Type | Description |
|-------|------|-------------|
| `IsDirectDebitActive` | bool | Whether a direct debit arrangement is active |
| `IsAutoPaymentActive` | bool | Whether auto-payment (card) is configured |

---

## Usage response — detailed field reference

### Top-level fields

| Field | Type | Description |
|-------|------|-------------|
| `StartDate` | ISO 8601 UTC | Start of the period |
| `EndDate` | ISO 8601 UTC | End of the period |
| `NoDataFlag` | bool | `true` even when records exist and `SummaryTotals` is zeroed — **do not use this to skip processing**. Records may still contain valid hourly kWh data. |
| `HasSolarTariff` | bool | Whether a solar feed-in tariff is active |
| `ServiceAgreementID` | string | The service agreement ID used for this query |
| `SummaryTotals` | object | Aggregated totals for the period (reliable when correct `serviceAgreementID` is used) |
| `MeteredUsageRecords` | array | One record per time period — see below |
| `NonMeteredUsageRecords` | array | Fixed charges (supply charge, etc.) — see below |
| `ServiceAgreements` | object | Map of service agreement IDs to their details — see below |

### `SummaryTotals`

| Field | Type | Description |
|-------|------|-------------|
| `KilowattHourUsage` | object | kWh by tariff key + `Total`. At the day level, `Total` **includes** T140 export, so it is not consumption (see *`Total` kWh includes solar export* under Known quirks) |
| `DollarValueUsage` | object | Dollars by tariff key + `Other` (supply charge) + `Total` (net cost: includes `Other` and the negative T140 credit) |
| `TariffTypes` | array | List of active tariff keys for this account |
| `DayContainsSubstitutedUsage` | bool | Whether any interval used substituted (estimated) data |

### `MeteredUsageRecords` items

Each record covers one time period. For `timespan=day`, the array contains:
- **1 Day record** (`TimeMeasureUnit: "Day"`) — has `DollarValueUsage` populated, `KilowattHourUsage` null
- **24 Hour records** (`TimeMeasureUnit: "Hour"`) — has `KilowattHourUsage` populated, `DollarValueUsage` null

| Field | Type | Description |
|-------|------|-------------|
| `StartTime` | ISO 8601 UTC | Period start |
| `EndTime` | ISO 8601 UTC | Period end |
| `TimeMeasureUnit` | string | `"Hour"`, `"Day"`, `"Week"`, `"Month"` |
| `TimeMeasureCount` | int | Always `1` |
| `HasSubstitutedData` | bool | Whether this interval used estimated data |
| `KilowattHourUsage` | object or null | kWh by tariff key — present on Hour records once that hour's meter data has been delivered; `null` before then (a delivered hour with no usage carries explicit `0.0` values) |
| `KilowattHourUsageAEST` | object or null | The same hour slot on the AEST (NEM) clock. In the December (AEDT) fixture, every Hour record has it, and each record's value equals the **next** record's `KilowattHourUsage`. The record labelled 00:00 local (13:00Z) therefore carries 00:00 AEST (14:00Z), and the day's last record carries the next local day's first hour. Summed over the day, these values equal `SummaryTotals` exactly (T93OFFPEAK 15.39, against 15.411 from the local values), which confirms that `SummaryTotals` is the AEST day. It is null on Day records, in both the day and the week fixture. Our own sample above, taken during AEST when the two clocks agree, shows null. It hasn't been checked whether our account fills it in during AEDT. The integration doesn't use it. See [Known quirks](#known-quirks): *Meter data arrives in AEST days*. *(fixture)* |
| `DollarValueUsage` | object or null | Dollars by tariff key — present on Day record only |

### `NonMeteredUsageRecords` items

One item per fixed charge for the period, such as the daily supply charge. The integration doesn't read these; the same amount appears as `Other` in `SummaryTotals.DollarValueUsage`.

| Field | Type | Description |
|-------|------|-------------|
| `Description` | string | e.g. `"Supply Charge - Residential Time of Use - Tariff 93"` |
| `DollarAmount` | float | The charge for the period, e.g. `1.511814` for one day (equal to `SummaryTotals.DollarValueUsage.Other`) |
| `StartTime` | ISO 8601 UTC | Period start, e.g. `"2025-12-24T13:00:00Z"` (local midnight). *(fixture)* |
| `EndTime` | ISO 8601 UTC | Period end. *(fixture)* |
| `TimeMeasureUnit` | string | `"Day"` for `/usage/day`, `"Week"` for `/usage/week`. *(fixture)* |
| `TimeMeasureCount` | int | `1` in every fixture. *(fixture)* |

### `ServiceAgreements` entries

Keyed by `ServiceAgreementID`.

| Field | Type | Description |
|-------|------|-------------|
| `Id` | string | The service agreement ID (same as the key) |
| `StartDate` | ISO 8601 string | Agreement start, e.g. `"2026-02-24T13:00:00+00:00"` |
| `EndDate` | string | `"0001-01-01T00:00:00"` (no timezone) for an agreement that hasn't ended |
| `IsPaygServiceAgreement` | bool | Fixture: `true`. Presumably whether this is a pay-as-you-go agreement. *(fixture)* |
| `PremiseName` | string | Fixture: `"1 EXAMPLE ST HOBART 7000"`, the street address and postcode. *(fixture)* |
| `PremiseSuburb` | string | Fixture: `"HOBART"`. *(fixture)* |
| `Solar` | bool | Fixture: `true`. Presumably whether the premise has solar. *(fixture)* |
| `Status` | string | Fixture: `"A"`, presumably "active". *(fixture)* |
| `Type` | string | Fixture: `"TERAP010"`. This is the same value as the premise's `ServiceAgreementOfferNumber`, i.e. an offer/product code rather than `"Residential"`. *(fixture)* |

---

## Tariff keys

Tariff keys appear as keys within `KilowattHourUsage` and `DollarValueUsage` objects.

| Key | Description |
|-----|-------------|
| `T93PEAK` | Time of Use — Peak rate consumption |
| `T93OFFPEAK` | Time of Use — Off-peak rate consumption |
| `T31` | Flat rate — General power |
| `T41` | Flat rate — Controlled load (heating) |
| `T140` | Solar feed-in / export — **negative dollar value = earnings** |
| `Other` | Supply (daily fixed) charge — appears in `DollarValueUsage` `SummaryTotals` only, **not a tariff** |
| `Total` | Appears in `SummaryTotals` only. In `KilowattHourUsage` it is the sum of **all** tariffs including T140 export (day level; the billing-period form is unconfirmed), so it is not consumption. In `DollarValueUsage` it is the net cost, including `Other` and the T140 credit |

**Important:** `T140` kWh represents solar energy exported to the grid (always positive). The corresponding `DollarValueUsage.T140` is **negative** because it is a credit to the customer.

**Important:** `Other` in `DollarValueUsage` is the **supply charge** (daily fixed fee), not solar. It comes from `NonMeteredUsageRecords` and appears in the summary total but not in individual hour records.

**Important:** On weekend days there is no T93 peak window, and Aurora **omits the `T93PEAK` key** from `SummaryTotals` entirely instead of reporting 0. The integration treats a missing T93 kWh component as 0 when its sibling (`T93OFFPEAK`/`T93PEAK`) is present in the same summary (issue #14); dollar components are passed through as-reported.

---

## Dates and timezones

All `StartDate`, `EndDate`, `StartTime`, and `EndTime` values are in **UTC**. Tasmania observes:
- AEST (UTC+10) in winter
- AEDT (UTC+11) in summer (daylight saving)

A day period starting at `2026-04-05T14:00:00Z` corresponds to **midnight AEST on April 6** (UTC+10).

---

## Data availability

Aurora Energy typically makes the previous day's meter data available at approximately **8–9am AEST** each morning. Until then, the API returns records with `KilowattHourUsage: null` and `SummaryTotals` with zero values.

Querying with `index=-1` returns the most recent available completed period. `index=-9` is the oldest available (approximately 9 days back). `index=0` is undocumented — it may return today's partial in-progress data (hours completed so far), but behaviour varies: it may return yesterday's data or an error. Do not rely on it being supported.

**Important:** When checking whether an `index=0` response is for today, do not compare the raw `YYYY-MM-DD` prefix of `StartDate` to today's date. `StartDate` is UTC and represents the start of a Hobart-local calendar day. In AEST (UTC+10) the day boundary falls at 14:00 UTC the previous calendar day; in AEDT (UTC+11) it is 13:00 UTC. Comparing the raw prefix will therefore fail during Hobart business hours. Always parse the UTC timestamp and convert it to `Australia/Hobart` local time before comparing to today's local date.

---

## Known quirks

| Quirk | Detail |
|-------|--------|
| Response is a list | `GET /customers/current` returns a JSON **array**, not an object. Take `[0]`. |
| Multiple premises | The `Premises` array may include old closed accounts. Always filter for `IsActive: true`. |
| Wrong `serviceAgreementID` = null data | Using the ID from a closed premise returns 25 records with all null usage values and no error. |
| `NoDataFlag: true` with records | `NoDataFlag` is often `true` even when 25 records are returned and hourly kWh data is present. Do not use this flag to skip processing — check for non-zero values in `KilowattHourUsage` directly instead. |
| Power Hours datetimes are naive local | All datetime fields in `/powerhour/*` responses have no timezone suffix and represent `Australia/Hobart` local time. Must be localised before converting to UTC. |
| Power Hours ordering | `/powerhour/upcoming-active` is ordered by announcement date, and multiple events are live concurrently. The first element is not the most relevant one — rank by accepted/active slot before falling back to open offers. |
| No event-level `ExpiryDateTime` | Events carry `OfferExpiryDateTime`; only timeslots carry `ExpiryDateTime`. Reading `ExpiryDateTime` off an event silently yields `None`. |
| Power Hours `Cost` sign | `Customer.Cost` after a completed event may be negative (credit) or positive (savings amount) depending on API version — use `abs()` to get the savings value. |
| `accessToken` includes prefix | The `accessToken` value in login/refresh responses is `"bearer <token>"` — strip the prefix before using as a Bearer token. |
| `Accept` header required | Omitting `Accept: application/json` causes usage records to return null usage values. |
| `User-Agent` header | The API expects `User-Agent: python/auroraplus` — other values may work but this is the tested value. |
| `KilowattHourUsageAEST` is the AEST-aligned hour | Null in our own sample, which was taken during AEST. In another client's recorded December (AEDT) response it is populated on every Hour record and holds the same hour slot on the AEST clock: each record's value equals the next record's `KilowattHourUsage`. Its day total matches `SummaryTotals`, the AEST day (see *Meter data arrives in AEST days* below). Not checked against our own account during AEDT. |
| Dollar data split | `DollarValueUsage` is only populated on the Day-level record, not on individual Hour records. kWh data is only on Hour records. |
| `index=0` date is UTC, not local | `StartDate` on an `index=0` response is a UTC timestamp representing midnight Hobart-local time. Comparing the raw `YYYY-MM-DD` prefix to today's date will fail during Hobart business hours (before ~14:00–15:00 UTC). Convert to `Australia/Hobart` local time before comparing. |
| Meter data arrives in AEST days | Aurora delivers meter data per NEM day (14:00–14:00 UTC, AEST year-round), the morning after. A `/usage/day` response, however, covers the **local** day, starting at Hobart midnight. During AEDT that's 13:00 UTC, so the local day's first hour (00:00–01:00 AEDT) arrives with the *previous* delivery and the remaining hours a day later. Until then, those hours have `KilowattHourUsage: null`. A day is complete only when every Hour record is non-null. "Any non-zero hour" is true a day early (#17). Observed 2026-10-06. |
| Concurrent requests return shifted data | When several `/usage/day` requests overlap, some responses come back with every `StartTime` correct but the hourly values taken from 1–2 hours **earlier**. For example, index=-2's 13:00Z hour carried the 11:00Z value, and index=0's first hour carried the previous day's last hour. Sequential requests are stable and identical. Reproduced 2026-10-07: 3 of 8 responses differed in one concurrent round of 9 requests and 1 of 8 in another, while sequential passes matched exactly. There's no error or flag in the response, so **never issue requests concurrently**. The client serialises every GET. |
| `SummaryTotals` is the AEST day | `SummaryTotals` is summed over the AEST/NEM day, not the local-day Hour records. During AEDT it is offset by one hour from the records: it includes the next local day's first hour and excludes this day's. It differs from the sum of the Hour records by that hour's difference, e.g. 37.128 vs 36.951. For `index=0` it reads all zeros even when the first hour is already present. So don't use it to check completeness, and expect daily sensors (from `SummaryTotals`) and the Energy Dashboard (from Hour records) to disagree slightly during AEDT. |
| `Total` kWh includes solar export | `SummaryTotals.KilowattHourUsage.Total` at the day level is the sum of every tariff **including T140 export**: 5.117 + 15.206 + 12.937 = 33.26 in our real sample, and the same holds in another client's recorded day and week. It is not consumption. Sum the tariff components except T140 and `Total` instead; the integration does this from 1.0.17 (earlier versions over-reported Daily/Billing Period Usage by the export). The billing-period form is unconfirmed. The dollar `Total` is the net cost, which includes `Other` and the T140 credit. |
| `T93PEAK` absent on weekends | On weekend days `SummaryTotals` omits the `T93PEAK` key entirely (from both `KilowattHourUsage` and `DollarValueUsage`) rather than reporting 0 — no peak window exists Sat/Sun. Absence alongside a present `T93OFFPEAK` sibling means 0, not missing data. |

---

## Example: computing daily totals from records

Since `SummaryTotals` is the most reliable source for daily totals, use it directly:

```python
summary = usage_response.get("SummaryTotals", {})
kwh = summary.get("KilowattHourUsage", {})
dollars = summary.get("DollarValueUsage", {})

# Consumption: every tariff except T140. Aurora's kWh "Total" also counts T140.
total_kwh = sum(v for k, v in kwh.items() if k not in ("T140", "Total") and v is not None)
solar_kwh = kwh.get("T140")              # Solar exported to grid

total_dollars = dollars.get("Total")     # Net: energy + supply charge - solar credit
solar_earnings = abs(dollars.get("T140", 0))  # Credit for solar export
supply_charge = dollars.get("Other", 0)  # Daily fixed supply charge
```

For hourly breakdowns, iterate `MeteredUsageRecords` and filter for `TimeMeasureUnit == "Hour"`:

```python
for record in usage_response.get("MeteredUsageRecords", []):
    if record.get("TimeMeasureUnit") != "Hour":
        continue
    kwh_by_tariff = record.get("KilowattHourUsage") or {}
    hour_start = record.get("StartTime")
    consumption_kwh = sum(
        v for k, v in kwh_by_tariff.items()
        if k != "T140" and v is not None
    )
    solar_export_kwh = kwh_by_tariff.get("T140", 0) or 0
```

---

## References

- [LeighCurran/AuroraPlusHA](https://github.com/LeighCurran/AuroraPlusHA) — original community HA integration
- [shtrom/AuroraPlusHA](https://github.com/shtrom/AuroraPlusHA) — fork with HA 2025.11 fixes and auth improvements
- [LeighCurran/auroraplus](https://github.com/LeighCurran/auroraplus) — standalone Python library for the Aurora+ API
