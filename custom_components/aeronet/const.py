"""Constants for the NASA AERONET integration."""
from __future__ import annotations

import json as _json
import os as _os

DOMAIN = "aeronet"

# Two official AERONET site lists with identical CSV layout:
#  * v3921: currently *active* stations only (~562 rows, verified 2026-09-16 —
#    under HA's ~600-options-per-select suggestion, which is why the default
#    station source is this file).
#  * v3: the full historical list (~1,675 rows, includes inactive stations).
# Selectable through the options flow (CONF_SITE_LIST_URL); the active list
# is the default.
SITE_LIST_URL_ACTIVE = "https://aeronet.gsfc.nasa.gov/aeronet_locations_v3921.txt"
SITE_LIST_URL_ALL = "https://aeronet.gsfc.nasa.gov/aeronet_locations_v3.txt"
SITE_LIST_URL = SITE_LIST_URL_ACTIVE  # default source
SITE_LIST_URL_OPTIONS = {
    SITE_LIST_URL_ACTIVE: "Active stations (aeronet_locations_v3921.txt)",
    SITE_LIST_URL_ALL: "All stations incl. inactive (aeronet_locations_v3.txt)",
}
WEB_SERVICE_URL = "https://aeronet.gsfc.nasa.gov/cgi-bin/print_web_data_v3"
INVERSION_WEB_SERVICE_URL = (
    "https://aeronet.gsfc.nasa.gov/cgi-bin/print_web_data_inv_v3"
)

REPO_URL = "https://github.com/pisolutions-es/ha-aeronet"


def _manifest_version() -> str:
    """Integration version, read from manifest.json (single source of truth).

    v0.6.0 (review m1): the User-Agent version used to be hardcoded and
    drifted from the manifest on every release (it advertised 0.4 while the
    integration shipped 0.5.x). Reading the manifest at import keeps the
    identifier NASA sees in sync with the installed release forever.
    """
    try:
        path = _os.path.join(_os.path.dirname(__file__), "manifest.json")
        with open(path, encoding="utf-8") as fh:
            return str(_json.load(fh).get("version") or "unknown")
    except Exception:  # pragma: no cover - a broken manifest must not block import
        return "unknown"


VERSION = _manifest_version()

USER_AGENT = (
    f"home-assistant-aeronet/{VERSION} "
    f"(NASA AERONET custom integration; +{REPO_URL})"
)

CONF_EMAIL = "email"
CONF_SITE_LIST_URL = "site_list_url"
CONF_LEVEL = "level"
CONF_INTERVAL_MIN = "interval_min"
CONF_SITE = "site"
CONF_PRODUCTS = "products"
# Wavelength channels to expose as sensors (options flow multi-select of the
# ids detected in the fetched data, e.g. ["aod_340nm", "aod_500nm", ...]).
# Absent or empty means "all channels detected in the data" — so existing
# installs see every channel with no action (v0.4.0).
CONF_CHANNELS = "channels"

LEVELS = {"1.0": "AOD10", "1.5": "AOD15", "2.0": "AOD20"}

# Inversion web-service retrieval type per data level. AERONET publishes V3
# inversions only at Level 1.5 (ALM15) and 2.0 (ALM20); Level 1.0 requests use
# ALM15 (there is no Level 1.0 inversion product).
INVERSION_LEVELS = {"1.0": "ALM15", "1.5": "ALM15", "2.0": "ALM20"}

# Selectable AERONET products (config flow multiselect, default ["AOD"]).
# Direct-sun data types per level (verified against the web service help page;
# note products CANNOT be combined in one direct-sun request — each family
# needs its own GET): https://aeronet.gsfc.nasa.gov/print_web_data_help_v3_new.html
# SSA/VOL are inversion products requested from print_web_data_inv_v3 with
# product=SSA|VOL: https://aeronet.gsfc.nasa.gov/print_web_data_help_v3_inv_new.html
PRODUCT_AOD = "AOD"
PRODUCT_SDA = "SDA"
PRODUCT_SSA = "SSA"
PRODUCT_VOL = "VOL"
PRODUCTS = (PRODUCT_AOD, PRODUCT_SDA, PRODUCT_SSA, PRODUCT_VOL)
PRODUCTS_INVERSION = (PRODUCT_SSA, PRODUCT_VOL)
DEFAULT_PRODUCTS = [PRODUCT_AOD]

DEFAULT_LEVEL = "1.5"
DEFAULT_INTERVAL_MIN = 60
# Used only as the initial station selection until the user changes it
# through the select entity.
DEFAULT_SITE = "Madrid"

SITES_REFRESH_DAYS = 7
DATA_WINDOW_DAYS = 7
# If the 7-day window returns an empty payload, the coordinator retries the
# same request widened to this many days (some stations report only monthly
# or campaign data; documented in README).
DATA_WINDOW_WIDE_DAYS = 30

# Preferred AOD wavelengths, in order (primary documented in README).
AOD_WAVELENGTHS = ("AOD_500nm", "AOD_551nm", "AOD_555nm", "AOD_560nm")

REQUEST_TIMEOUT_TOTAL = 60
REQUEST_TIMEOUT_CONNECT = 15
MAX_RETRIES = 2
RETRY_BACKOFF = 5

# v0.7.2: the HTTP budget is overridable per config entry through the options
# flow. Absent options fall back to the constants above, so existing entries
# need no migration.
CONF_REQUEST_TIMEOUT_TOTAL = "request_timeout_total"
CONF_REQUEST_TIMEOUT_CONNECT = "request_timeout_connect"
CONF_MAX_RETRIES = "max_retries"

# v0.7.2 circuit breaker: after FAILURE_ISSUE_THRESHOLD consecutive failed
# polls the effective poll interval doubles per failure, capped here so a
# long NASA outage settles into four cheap polls a day instead of hammering
# an unreachable host every configured minute.
BACKOFF_MAX_INTERVAL_SECONDS = 6 * 60 * 60
# v0.7.0 (review M1): hard cap on a response body. A malformed request can
# make the web service answer with every station's rows; the parser rejects
# it, but only after the whole body was already read into memory.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# Upper bound for a 429 Retry-After wait (seconds); larger values are clamped
# so a poll cycle never stalls on a bogus server value.
RETRY_AFTER_MAX = 300

# Config-entry schema version. Single source of truth for both the
# ConfigFlow (new entries) and the module-level migration handler that HA
# core invokes (custom_components/aeronet/__init__.py).
#   v1 -> v2 (v0.2.0): added CONF_PRODUCTS (default ["AOD"]).
#   v2 -> v3 (v0.4.0): multispectral channels. No stored-data change: the
#     channel selection lives in entry.options (CONF_CHANNELS); an absent
#     option means "all channels detected in the data", so a plain version
#     bump is the complete migration.
ENTRY_VERSION = 3
