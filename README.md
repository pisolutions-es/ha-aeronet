# NASA AERONET for Home Assistant

![AERONET Logo](logo.png)

Custom integration that fetches atmospheric aerosol data from NASA's
[AERONET](https://aeronet.gsfc.nasa.gov/) network, with support for multiple
data products (AOD, SDA, SSA, VOL) and complete time series for analysis.

## What it creates

Adding the integration creates an "AERONET · <station>" device with:

| Entity | Description |
|---|---|
| `sensor.aeronet_<station>_aod` | AOD at latest valid point. Wavelength: **500 nm** (fallback 551/555/560 nm). Includes `today_series` attribute with today's complete time series from 00:00 UTC and `channels_latest` with the last value of every wavelength channel (see *Wavelength channels*). |
| `sensor.aeronet_<station>_aod_<nm>nm` | One sensor per AOD wavelength channel (e.g. `aod_340nm` … `aod_1640nm`), created automatically for every wavelength the station actually reports. Excludes 500 nm (that is the main `aod` sensor). See *Wavelength channels*. |
| `sensor.aeronet_<station>_ssa_<nm>nm` | One sensor per SSA wavelength channel (typically 440/675/870/1020 nm) when the SSA product is enabled; the preferred channel stays in `sensor.aeronet_<station>_ssa`. |
| `sensor.aeronet_<station>_aod_24h_mean` | Mean AOD from the last 24 hours. Attributes always include `window`: `last_24h` when the mean is computed from points inside the last 24 h, `last_day_with_data` (+ `window_date`) when the station has not reported within 24 h — the value then covers that older day — or `no_data`. Automations that assume recency should check `window`. |
| `sensor.aeronet_<station>_aod_daily` | Today's partial daily average (AERONET AVG=20). Includes `daily_series_7d` attribute with the last 7 daily averages. |
| `sensor.aeronet_<station>_angstrom_440_870` | Ångström exponent α(440–870 nm) with `state_class: measurement` and `recent_points_24h` (prefers AERONET's CSV regression column with two-wavelength fallback). |
| `sensor.aeronet_<station>_precipitable_water` | Atmospheric precipitable water vapor in `cm` (`Precipitable_Water(cm)`) with `today_series` and `recent_points_24h`. |
| `sensor.aeronet_<station>_aerosol_type` | Categorical aerosol regime (`clean`, `dust`, `mixed`, `urban_smoke`, `elevated`) with `air_clarity` and `dust_alert` (`AOD >= 0.20` & `α < 0.75`). |
| `sensor.aeronet_<station>_sda_fine` | SDA Fine Mode AOD at 500nm (Fine_Mode_AOD_500nm). Includes a `sda_fine_series_24h` attribute with the last 24 h. Only present if SDA product is enabled. |
| `sensor.aeronet_<station>_sda_coarse` | SDA Coarse Mode AOD at 500nm (Coarse_Mode_AOD_500nm). Includes `fine_mode_fraction` and `sda_coarse_series_24h` (last 24 h) attributes. Only present if SDA product is enabled. |
| `sensor.aeronet_<station>_ssa` | Single Scattering Albedo, preferred wavelength 440nm. Includes `wavelength` attribute. Only present if SSA product is enabled. |
| `sensor.aeronet_<station>_vol` | Volume concentration VolC-T in µm³/cm³. Includes `column` (source CSV column) and `daily_mean` (same-day average) attributes. Only present if VOL product is enabled. |
| `sensor.aeronet_<station>_last_data` | Timestamp of the latest data point (UTC internally; shown in your local time via the `timestamp` device class) |
| `sensor.aeronet_<station>_latitude/longitude/elevation` | Station location |
| `select.aeronet_<station>_station` | Dropdown to switch stations at runtime |
| `button.aeronet_<station>_refresh` | Diagnostic button to trigger an immediate poll (bypasses backoff delay) |

Config entry **Diagnostics** (`Download diagnostics` on the integration card) export coordinator health, circuit breaker state, active data window (7 vs 30 days), detected/active channels, and site-list cache timestamp with `email` redacted.

Product selection is configured per integration instance. Default: AOD only.

## Installation

### Manual
1. Copy `custom_components/aeronet/` into `<config>/custom_components/aeronet/`.
2. Restart Home Assistant.
3. Settings → Devices & services → Add integration → "NASA AERONET".

### HACS
Add this repository as a *custom repository* (type "Integration") and it will
appear in the HACS explorer.

### Config flow
- **Initial station**: dropdown fed from the active station list
  (`https://aeronet.gsfc.nasa.gov/aeronet_locations_v3921.txt`, loaded from
  disk on first boot), falling back to a text field with the exact name only
  if no list is available yet. Change it later via the select entity.
- **Email (optional)**: AERONET recommends registering an email for heavy web
  service usage.
- **Data level**: 1.0 (provisional calibration), 1.5 (recommended) or 2.0
  (AERONET-net validated).
- **Update interval**: 10–1440 min (default 60).
- **Products**: Multi-select for AERONET data products to fetch (default: AOD only).
- **Station list source** (options dialog): active stations (v3921, default)
  or the full historical list. Changing it reloads the integration entry
  (the site-list coordinator is rebound).
- **HTTP budget** (options dialog, v0.7.2): *Request timeout* (5–300 s,
  default 60), *Connect timeout* (1–300 s, default 15, clamped to the request
  timeout) and *Retries after a transient error* (0–5, default 2). Absent
  options keep the integration defaults, so existing entries need no
  migration.

### During a NASA outage (v0.7.2)

The web service occasionally stops accepting connections altogether. The
integration now degrades instead of hammering it:

- **Fail fast**: a refused connection or an expired *connect* phase is not
  retried (retries stay for 429, 5xx and truncated/cut bodies), so a dead
  host costs one connect timeout instead of three.
- **Circuit breaker**: the first `FAILURE_ISSUE_THRESHOLD` (3) consecutive
  failures keep the configured interval; from there the effective poll delay
  doubles per failure (2 h → 4 h → 6 h for the default 60-minute cadence),
  capped at 6 h and never shorter than the configured interval. The first
  successful poll restores the configured cadence and resets the counter.
- **One log line per state**: `warning` when entering the failed state,
  `info` on recovery, `debug` for the following failed polls. The
  `api_failing` repair is raised once per outage.
- **Sensors** still report `unavailable` during the outage — no value is
  invented, interpolated or carried over from an older poll.

### Available Products
- **AOD** (Aerosol Optical Depth): Direct-sun measurements, all points and daily averages
- **SDA** (Size Distribution Algorithm): Fine/coarse mode aerosol optical depth at 500nm
- **SSA** (Single Scattering Albedo): Inversion product, wavelengths 440-1020nm  
- **VOL** (Volume concentration): Inversion product, µm³/cm³ units

Each enabled product creates its own sensor entities. All enabled products
are fetched by a single coordinator per station at one shared update
interval — only the AERONET endpoint differs between product families.

### Wavelength channels (v0.4.0)

AERONET reports aerosol optical depth at many wavelengths at once (up to
~20 columns, 340–1640 nm, depending on the station's photometer). Instead
of exposing only one preferred wavelength, the integration now keeps **all
channels found in the data**:

- **Automatic detection**: channel sets are discovered from what the
  station actually reports (a column that is always `-999` produces no
  entity), so Valladolid shows `aod_340nm` … `aod_1640nm` while another
  station may show fewer.
- **The product picker is unchanged**: channels appear as soon as the AOD
  product is selected (and SSA channels when SSA is enabled). The main
  `aod` sensor keeps its exact entity_id and behavior, so existing
  dashboards keep working.
- **Configuration**: the options dialog (⋙ on the integration card) has a
  *Wavelength channels* multi-select, pre-filled with the channels detected
  for your station. Deselecting a channel makes its sensor `unavailable`
  (its history is kept). Empty/absent selection = all detected channels,
  which is the default for fresh installs and migrated v0.3.x entries.
- **Attributes**: the main `aod` (and `ssa`) sensor carries
  `channels_latest`, a compact `{ "AOD 340nm": 0.043, ... }` spectrum map,
  and `spectrum`, the same data already sorted by wavelength as numeric
  `[nm, value]` pairs (`[[340, 0.043], [380, 0.041], ...]`) so a chart does
  not have to parse labels. It also exposes `angstrom_440_870`, the
  Ångström exponent α(440–870 nm) derived from the two channels
  (`α = -ln(τ₄₄₀/τ₈₇₀) / ln(440/870)`), or `null` when a channel is
  missing. Each channel sensor carries its own `today_series` and
  `recent_points_24h` for per-channel ApexCharts cards.
- **Attribute size limit**: Home Assistant's recorder refuses state
  objects whose attributes exceed **16 KiB**. Sensors therefore build
  their attributes under a 14 KiB budget: the largest raw series is
  decimated (every second point, down to 32 points) until the payload
  fits, so a dense station still gets a chartable curve; only if that is
  not enough is a series dropped. Either way `series_limited: true` marks
  the trim. This applies to **every** sensor carrying raw series — the
  main 500 nm `aod` sensor included (since v0.5.0) — while compact
  aggregates (`channels_latest`, `spectrum`, `daily_mean_aod`) are kept
  as long as possible.
- **VOL has no wavelength channels**: its columns (VolC-T/F/C, REff-T) are
  size-retrieval components, not wavelengths, so the VOL product keeps its
  single sensor with component attributes.

## Visualización

The integration is built so a dashboard works out of the box: every
numeric sensor declares `state_class: measurement` (so Home Assistant
records long-term statistics for it), AOD/SSA are unitless by design, and
`suggested_display_precision` is 4 for optical quantities. A ready-to-use
dashboard ships in [`dashboards/aeronet.yaml`](dashboards/aeronet.yaml)
(station example: **Valladolid**, slug `aeronet_valladolid`).

### Importing the dashboard

- **UI only (no file access)**: *Settings → Dashboards → Add dashboard →
  empty dashboard*, open it, ⋮ → *Edit dashboard* → ⋮ →
  **Raw configuration editor**, paste the YAML from the `title:` line down
  and save.
- **YAML mode dashboard**: copy the file to `<config>/dashboards/aeronet.yaml`
  and register it once:

  ```yaml
  service: lovelace/dashboards/create
  data:
    url_path: aeronet
    title: NASA AERONET
    mode: yaml
    filename: dashboards/aeronet.yaml
    show_in_sidebar: true
    icon: mdi:weather-sunny
  ```

- **Other station**: replace `aeronet_valladolid` with your slug everywhere.
  Entity ids are fixed once created, so look them up under *Settings →
  Devices & services → NASA AERONET → Entities* if your instance was
  created in a different language.

### Requirements

| Card | Needs |
| --- | --- |
| `entities`, `glance` | nothing (core) |
| `statistics-graph` | recorder enabled (default) and `state_class: measurement` |
| `history-graph` | recorder enabled (default) |
| `custom:apexcharts-card` | **optional**: HACS + apexcharts-card |

Without HACS, delete the two ApexCharts cards at the bottom of the file;
the native cards keep covering the same data.

### Which attribute feeds which card

| Card | Data source |
| --- | --- |
| `glance` / `entities` | sensor states; one row shows the `angstrom_440_870` attribute of the main AOD sensor |
| `statistics-graph` | long-term statistics of the entities (hourly mean/max, 7 days) — not attributes |
| `history-graph` | recorder state history (24 h) of the selected channels |
| ApexCharts spectrum | `spectrum` attribute → `[[nm, value], ...]`; falls back to `channels_latest` |
| ApexCharts 24 h | `recent_points_24h` attribute → `[[iso, value], ...]`; falls back to `today_series` |

### Long-term statistics

Statistics are recorded per entity as soon as it has `state_class:
measurement`; the unit is optional and **must not be invented** — adding a
synthetic unit such as `""` or `"AOD"` would make the recorder treat
existing history as a unit change. The `statistics-graph` cards therefore
read the recorder's hourly statistics, which survive purges of raw states
and stay available for years. The `tests_ha/` suite asserts this
eligibility against a real Home Assistant build.


## Technical details

### Data intervals and endpoints
- **AOD all-points**: Last 7 days, `AVG=10` (all available measurements)
- **AOD daily averages**: Last 7 days, `AVG=20` (one row per calendar day, stamped 12:00 UTC)
- **SDA products**: Last 7 days, `AVG=10`, separate direct-sun endpoint
- **SSA/VOL products**: Last 7 days, `AVG=10`, inversion algorithm endpoint (`print_web_data_inv_v3`)

### Implementation
- A `DataUpdateCoordinator` per station plus one station-list coordinator
  per configured source URL, with in-memory + disk (HA storage helper)
  cache, weekly refresh and date-stamped payloads.
- Multi-product fetching with partial failure tolerance (failed products keep
  previous data) and automatic 30-day window widening when the 7-day payload
  is empty.
- aiohttp client with identifiable User-Agent (`home-assistant-aeronet/<manifest version>`),
  15s connect / 60s total timeout, 2 retries with exponential backoff +
  jitter and `Retry-After` honored on HTTP 429.
- Config entry migration: v1→v2 adds products, v2→v3 introduces the
  channel layer (selection lives in entry options; a missing selection
  means all channels detected in the data), so existing installs upgrade
  in place and immediately see every channel.

## Tests

Two suites, deliberately separated:

```
# 1. Fast, stdlib-only suite against a hand-written HA stub
python3 -m unittest discover -s tests        # 269 tests

# 2. Real Home Assistant 2026.10.4 (Python 3.14 venv, uv)
.venv-ha/bin/python -m pytest tests_ha       # 22 tests
```

GitHub Actions CI (`.github/workflows/ci.yml`) runs the stdlib suite, syntax/JSON checks, `hacs/action`, and `hassfest` on every push and pull request.

`tests/` (269 tests) covers real fixtures (active v3921 station list,
Valladolid data across all products and all wavelength channels
340–1640 nm, CSV parsing, URL generation incl. the widened 30-day window,
HTTP retry/`Retry-After` behaviour and the permanent-4xx fast path,
site-list disk persistence and dedupe, sensor state mapping, config-entry
migrations v1→v3, the attribute-size budget rule and decimation, the
multi-product fetch, the widened-window bookkeeping, partial-failure
retention, translation parity and the Ångström/spectrum helpers). Real
behaviour tests cover the setup/unload lifecycle, the update listener, the
station select, both config flows and the repair-issue registry.

`tests_ha/` (22 tests) runs the integration inside a real Home Assistant:
setup creates the sensors with values, every measurement sensor is
statistics-eligible under HA's own rule, channel entities appear, unload
stops the coordinator, the published entity_ids are unchanged, both flows
validate against real selectors and `OptionsFlowWithConfigEntry`, and the
shipped dashboard parses and only references existing entities.

The stub suite must not be collected by pytest: importing
`tests/ha_stubs.py` injects fake `homeassistant` modules into
`sys.modules`. `pytest.ini` therefore pins `testpaths = tests_ha`.

## Known limitations

Resolved in v0.3.0 (each item states what the integration does now):

- **Select options**: the station list now defaults to the *active* station
  file (`aeronet_locations_v3921.txt`, 562 stations), which stays under HA
  core's ~600-options-per-select suggestion. The full historical list
  (`aeronet_locations_v3.txt`, ~1,675 stations incl. inactive sites) can be
  selected in the options dialog; if a future HA build enforces the 600
  suggestion, switch the source back to the active list — sensors keep
  working with the station stored in the config entry either way.
- **Station list cache**: the list is persisted to disk through the Home
  Assistant storage helper, tagged with its fetch date. After an install or
  restart the config-flow dropdown is populated from disk immediately; if
  the cached copy is older than 7 days it is served right away and refreshed
  in the background (no live NASA fetch on the critical path).
- **Empty data windows**: if the 7-day request returns no rows at all (some
  stations only publish campaign or monthly data), the coordinator retries
  once automatically with the window widened to **30 days** and logs it. If
  both windows are empty the sensors stay `unavailable` until the next poll
  returns data — this is intentional: it distinguishes "no data published"
  from "request failed".
- **Rate limits (HTTP 429)**: the client waits for the server's
  `Retry-After` header before retrying (bounded to 300 s) and uses
  exponential backoff with jitter on transient errors. AERONET still asks
  users not to hammer the web service: intervals <30 min with many
  instances can trip rate limits; the integration backs off instead of
  hammering.
- **Duplicate station names**: genuinely different stations that share a
  name are shown in the dropdown with a `(lat, lon)` suffix so each is
  selectable, and the exact AERONET name is recovered when you pick one.
  Exact duplicate rows collapse to a single entry. (The active v3921 list
  currently has no duplicate names; the handling is defensive for the full
  list.)
- **Timestamps**: raw AERONET data is UTC and is stored as such. The
  "Last data" sensor uses the `timestamp` device class, so Home Assistant
  renders it in your **local** time in the UI; `today_series`/series
  attributes keep ISO timestamps with an explicit `+00:00` UTC offset, so
  automations can convert them.

Unchanged:

- All data is public (NASA open data); the integration never writes to NASA.
