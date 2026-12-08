"""Constants for the Aurora Energy integration."""
DOMAIN = "aurora_energy"

# Fired once per newly recorded day of Energy Dashboard statistics (#30).
EVENT_STATISTICS_UPDATED = "aurora_energy_statistics_updated"
# Fired once per Power Hour event: when it is first offered, and when Aurora
# posts its savings.
EVENT_POWERHOUR_OFFERED = "aurora_energy_powerhour_offered"
EVENT_POWERHOUR_SAVINGS = "aurora_energy_powerhour_savings"

# Config entry keys
CONF_ID_TOKEN = "id_token"
CONF_SERVICE_AGREEMENT_ID = "service_agreement_id"
CONF_CUSTOMER_ID = "customer_id"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_REFRESH_COOKIE = "refresh_cookie"
# Azure B2C sign-in (1.6.0, #35). The B2C refresh token renews the Aurora+
# session without the user, so it never reaches its roughly monthly end.
CONF_B2C_REFRESH_TOKEN = "b2c_refresh_token"
CONF_B2C_REFRESH_EXPIRES = "b2c_refresh_expires"  # UTC ISO, when B2C says it expires
CONF_B2C_REFRESHED = "b2c_refreshed"              # UTC ISO, when it was last issued
CONF_SESSION_STARTED = "session_started"          # UTC ISO, last Aurora LoginToken

# Azure B2C endpoints and client details for the Aurora+ portal
B2C_AUTHORIZE_URL = (
    "https://customers.auroraenergy.com.au/"
    "auroracustomers1p.onmicrosoft.com/b2c_1a_sign_in/oauth2/v2.0/authorize"
)
B2C_TOKEN_URL = (
    "https://customers.auroraenergy.com.au/"
    "auroracustomers1p.onmicrosoft.com/b2c_1a_sign_in/oauth2/v2.0/token"
)
B2C_CLIENT_ID = "2ff9da64-8629-4a92-a4b6-850a3f02053d"
B2C_REDIRECT_URI = "https://my.auroraenergy.com.au/login/redirect"
B2C_SCOPE = "openid profile offline_access"
# Used when B2C doesn't say how long its refresh token lasts: Azure B2C gives
# refresh tokens issued to a browser (single-page) app 24 hours.
B2C_DEFAULT_REFRESH_LIFETIME_S = 24 * 3600
# Log in to Aurora again with a fresh id_token this often, well inside the
# roughly monthly end of an Aurora+ session (#35).
AURORA_RELOGIN_AFTER_S = 7 * 24 * 3600
# The coordinator polls once an hour; renewal is checked on each poll.
POLL_INTERVAL_S = 3600

# API
BASE_URL = "https://api.auroraenergy.com.au/api"
ENDPOINT_LOGIN = "/identity/LoginToken"
ENDPOINT_REFRESH = "/identity/refreshToken"
ENDPOINT_CUSTOMERS = "/customers/current"
ENDPOINT_USAGE = "/usage/{timespan}"
ENDPOINT_POWERHOUR_UPCOMING   = "/powerhour/upcoming-active"
ENDPOINT_POWERHOUR_ALL        = "/powerhour/all"
ENDPOINT_USAGE_BILLING_PERIOD = "/usage/billing-period"
ENDPOINT_PAYMENT_ACTIVE       = "/payment/activepayment/{account_number}"

# Tariff names as returned by the API
TARIFF_T41 = "T41"
TARIFF_T31 = "T31"
TARIFF_T140 = "T140"          # Solar feed-in / export (negative dollars = earnings)
TARIFF_OTHER = "Other"        # Supply charge (non-metered, not solar)
TARIFF_TOTAL = "Total"
TARIFF_T93PEAK    = "T93PEAK"    # Time-of-use peak
TARIFF_T93OFFPEAK = "T93OFFPEAK" # Time-of-use off-peak

# Timezone for Aurora Energy Tasmania
TZ_HOBART = "Australia/Hobart"

# Sensor data keys (used to look up values from coordinator.data)
SENSOR_ESTIMATED_BALANCE = "estimated_balance"
SENSOR_AMOUNT_OWED = "amount_owed"
SENSOR_UNBILLED_AMOUNT = "unbilled_amount"
SENSOR_AVG_DAILY_USAGE = "average_daily_usage"
SENSOR_DAYS_REMAINING = "usage_days_remaining"
SENSOR_BILL_TOTAL = "bill_total_amount"

SENSOR_TOTAL_KWH = "total_kwh"
SENSOR_TOTAL_DOLLARS = "total_dollars"
SENSOR_T41_KWH = "t41_kwh"
SENSOR_T41_DOLLARS = "t41_dollars"
SENSOR_T31_KWH = "t31_kwh"
SENSOR_T31_DOLLARS = "t31_dollars"
SENSOR_SOLAR_KWH = "solar_feedin_kwh"
SENSOR_SOLAR_DOLLARS = "solar_feedin_dollars"

SENSOR_T93PEAK_KWH        = "t93peak_kwh"
SENSOR_T93PEAK_DOLLARS    = "t93peak_dollars"
SENSOR_T93OFFPEAK_KWH     = "t93offpeak_kwh"
SENSOR_T93OFFPEAK_DOLLARS = "t93offpeak_dollars"

SENSOR_PH_STATUS             = "powerhour_status"
SENSOR_PH_EVENT_NAME         = "powerhour_event_name"
SENSOR_PH_START              = "powerhour_start"
SENSOR_PH_END                = "powerhour_end"
SENSOR_PH_SELECTION_DEADLINE = "powerhour_selection_deadline"
SENSOR_PH_TOTAL_SAVINGS      = "powerhour_total_savings"
SENSOR_PH_FIRST_SLOT_START   = "powerhour_first_slot_start"
SENSOR_PH_SLOTS              = "powerhour_slots"  # attribute data on Power Hour Status (not its own sensor)
SENSOR_PH_EVENTS             = "powerhour_events"  # attribute data: every live event (#33)

# Group A: extra fields already in /customers/current response
SENSOR_BILL_DUE          = "bill_due_date"
SENSOR_OVERDUE_AMOUNT    = "overdue_amount"
SENSOR_UNPAID_BILLS      = "unpaid_bills"
SENSOR_TARIFF_PERIOD_END = "tariff_period_end"
SENSOR_UNREAD_NOTIFS     = "unread_notifications"
SENSOR_ACTUAL_BALANCE    = "actual_balance"
SENSOR_NEXT_BILL_DATE    = "next_bill_date"
SENSOR_BALANCE_UPDATED   = "balance_last_updated"

# Group B: billing period totals (/usage/billing-period)
SENSOR_BP_KWH            = "billing_period_kwh"
SENSOR_BP_COST           = "billing_period_cost"
SENSOR_BP_SOLAR_KWH      = "billing_period_solar_kwh"
SENSOR_BP_SOLAR_EARNINGS = "billing_period_solar_earnings"

# Group C: payment status (/payment/activepayment/{accountNumber})
SENSOR_DIRECT_DEBIT      = "direct_debit_active"
SENSOR_AUTO_PAYMENT      = "auto_payment_active"

# External statistic IDs for the Energy Dashboard
STAT_ID_TOTAL_KWH = f"{DOMAIN}:total_kwh"
STAT_ID_T41_KWH = f"{DOMAIN}:t41_kwh"
STAT_ID_T31_KWH = f"{DOMAIN}:t31_kwh"
STAT_ID_SOLAR_KWH = f"{DOMAIN}:solar_feedin_kwh"
STAT_ID_TOTAL_DOLLARS = f"{DOMAIN}:total_dollars"
STAT_ID_T41_DOLLARS = f"{DOMAIN}:t41_dollars"
STAT_ID_T31_DOLLARS = f"{DOMAIN}:t31_dollars"
STAT_ID_SOLAR_DOLLARS = f"{DOMAIN}:solar_feedin_dollars"
STAT_ID_T93PEAK_KWH        = f"{DOMAIN}:t93peak_kwh"
STAT_ID_T93PEAK_DOLLARS    = f"{DOMAIN}:t93peak_dollars"
STAT_ID_T93OFFPEAK_KWH     = f"{DOMAIN}:t93offpeak_kwh"
STAT_ID_T93OFFPEAK_DOLLARS = f"{DOMAIN}:t93offpeak_dollars"

# Number of past days to backfill on first run (API supports up to index -9)
BACKFILL_DAYS = 7
