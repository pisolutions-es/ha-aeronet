# Changelog

All notable changes to this project are documented here.
Releases before v0.5.0 are described in the [GitHub releases](https://github.com/pisolutions-es/ha-aeronet/releases).

## [0.8.0] - 2026-12-27

### Added

- **Dedicated scientific sensors (0 extra HTTP requests):** parsed directly from the existing AOD CSV:
  - `angstrom_440_870`: Ångström exponent α(440–870 nm) with `state_class: measurement`, long-term statistics, and `recent_points_24h` (prefers AERONET's `440-870_Angstrom_Exponent` regression column, allowing small negative coarse-dust values down to `-900`, with two-wavelength fallback).
  - `precipitable_water`: atmospheric precipitable water vapor (`Precipitable_Water(cm)`, unit `cm`) with `state_class: measurement`, `today_series`, and `recent_points_24h`.
  - `aerosol_type`: categorical `ENUM` sensor (`clean`, `dust`, `mixed`, `urban_smoke`, `elevated`) with translated states, `air_clarity`, and `dust_alert` (`AOD >= 0.20` and `α < 0.75`) for mineral-dust / calima automations.
- **Manual refresh button (`button.py`):** diagnostic `Refresh data` button entity (`Platform.BUTTON`) to trigger an immediate poll (bypassing backoff delay).
- **Config entry diagnostics (`diagnostics.py`):** exports coordinator health, circuit breaker state, active window (7 vs 30 days), detected/active channels, slot counts, and site cache timestamp with `email` redacted.
- **GitHub Actions CI (`.github/workflows/ci.yml`):** runs unit tests (Python 3.12 & 3.13), JSON/syntax checks, HACS validation (`hacs/action`), and `hassfest` on every push and PR.
- **Upgraded observatory dashboard (`dashboards/aeronet.yaml`):** modern Home Assistant `sections` layout with AOD severity gauge, aerosol type / Ångström / precipitable water tiles, spectral AOD(λ) curve, 24 h AOD with turbidity threshold annotations, dual-axis Ångström + PWV 24 h chart, 7-day statistics, and manual refresh button.

## [0.7.4] - 2026-12-27

### Fixed

- **HACS installation/update metadata file.** Renamed `.hacs.json` to `hacs.json` at the repository root so HACS recognizes the release as installable.

## [0.7.3] - 2026-12-20

Code-quality review pass (2026-12). Entity ids, unique_ids, the published
state format and the config-entry schema are unchanged; no migration is
needed and `requirements` stays empty.

### Fixed

- **Spectrum duplicated the main wavelength.** `channel_spectrum()` emitted
  the main `aod` slot and its `aod_<nm>` channel slot (e.g. 500 nm twice);
  the spectrum is now keyed by wavelength so each appears once.
- **SDA series attributes carried 7/30 days under a `*_series_24h` name.**
  `sda_fine_series_24h` / `sda_coarse_series_24h` are now windowed to the
  last 24 h like the sensor value, and `sda_coarse` reads its
  `fine_mode_fraction` at the coarse point's own timestamp.
- **Non-AOD products leaked into the AOD sensors.** With AOD disabled (or
  when the AOD fetch failed), the main `aod` sensor and `aod_24h` published
  SDA fine mode / SSA / VOL numbers as AOD. Only the AOD payload owns the
  AOD points series now; `last_data` falls back to the latest non-daily
  product series.
- **SSA main sensor now prefers 440 nm** as documented (it tried 500/550 nm
  first).
- **Channel-only payloads are parsed.** A station whose header carries only
  non-preferred wavelengths (no `AOD_500/551/555/560nm`) promotes the first
  discovered channel instead of raising `AeronetEmptyError`.
- **Options flow could not save a stored channel set from another station.**
  Stored explicit channel ids the current payload no longer detects stay
  selectable, so the dialog validates.
- **Station select state for duplicate names.** Duplicate station names are
  listed only with a coordinate suffix; the select state now uses the
  matching display label instead of the plain station name (which was not
  one of its options). The options cache also refreshes when the current
  station changes.
- **Non-finite numbers are rejected.** `NaN`/`inf` cells in data rows, SDA
  fractions, site metadata and site-list coordinates are skipped instead of
  poisoning means and sensor states.
- **URL builders reject unknown levels consistently** with `ValueError`
  (`build_sda_url` / `build_inversion_url` raised `KeyError`).

### Internal

- Removed the unread `_sites_saved_at` state and unused imports; corrected
  the `apply_series_budget` docstring.
- The `tests_ha` fixture helper no longer double-shifts shared `AodPoint`
  objects.
- Tests: 257 stdlib tests (was 235) and 22 real-HA tests (was 20).

## [0.7.2] - 2026-11-03

Resilience and log-noise fix for a full NASA outage. Entity ids, unique_ids,
the published state format and the config-entry schema are unchanged; no
migration is needed and `requirements` stays empty.

### Fixed

- **A dead host no longer burns the retry budget.** `aeronet.gsfc.nasa.gov`
  resolved normally but accepted no TCP connection from the LAN (the CGI
  timed out at 40 s), and `client.py` still ran `MAX_RETRIES + 1` attempts
  with exponential backoff on every poll: three doomed requests and ~60 s of
  poll latency per product. A refused connection (`ClientConnectorError`) or
  an expired connect phase (`ConnectionTimeoutError`) now fails immediately.
  Retries are kept where a second attempt can genuinely help: 429, 5xx and
  read/body errors (`ClientPayloadError` on a cut chunked stream).
- **Exponential poll backoff (circuit breaker).** After
  `FAILURE_ISSUE_THRESHOLD` (3) consecutive failed polls the coordinator
  hands HA an `UpdateFailed(retry_after=...)`, so the next poll is scheduled
  2 h, 4 h, then 6 h out (for the default 60-minute cadence) instead of
  retrying every configured cycle. The delay doubles per failure, is capped
  at 6 h and is never shorter than the configured interval. The first
  successful poll restores the configured cadence and resets the counter;
  `update_interval` itself is never mutated, so a recovered entry returns to
  exactly what the user configured.
- **One log line per state instead of one per poll.** The per-product fetch
  failure warnings (AOD, SDA, daily, inversions) were demoted to `debug`:
  they fired on every poll and, together with HA's own transition line, made
  up the 88 warnings accumulated in `system_log` during the outage. The
  coordinator now logs a single `warning` when it enters the failed state, a
  single `info` when it recovers (with the number of failed polls), and
  `debug` for every further failed poll. The `api_failing` repair issue is
  raised once per outage instead of being re-created every cycle.

### Added

- **Per-entry HTTP budget** in the options dialog: *Request timeout*
  (5–300 s, default 60), *Connect timeout* (1–300 s, default 15, clamped to
  the request timeout) and *Retries after a transient error* (0–5, default
  2). Absent options fall back to the `const.py` defaults, so existing
  entries behave exactly as before and need no migration.
- `scripts/live_check_failfast.py` — checks the fail-fast classification
  against the real aiohttp (refused port, TEST-NET connect timeout, and a
  503 that must still be retried).

### Tests

- Stdlib suite (`python3 -m unittest discover -s tests -t .`): 235 tests.
  New coverage for the fail-fast paths, the configurable budget, the backoff
  schedule (threshold, doubling, 6 h cap, long configured intervals), the
  restore-on-recovery path, the single-warning/single-info logging contract
  and the options wiring.
- Real-HA suite (`tests_ha/test_resilience.py`, HA 2026.10.4): asserts the
  backoff contract through the real `DataUpdateCoordinator`/`UpdateFailed`.

## [0.7.1] - 2026-10-28

Hotfix for the data loss introduced in 0.7.0. Entity ids, unique_ids and
the published state format are unchanged; no migration is needed and
`requirements` stays empty.

### Fixed

- **Truncated chunked responses were accepted as valid data.** NASA's
  `print_web_data_v3` answers with `Transfer-Encoding: chunked` and no
  `Content-Length`. 0.7.0 (review M1) replaced `resp.text()` with
  `resp.content.read(MAX_RESPONSE_BYTES + 1)` to cap the body, which also
  removed the only truncation detection: when the chunked stream is cut,
  `content.read(n)` returns the buffered partial body and
  `content.exception()` is `None` — no error, no retry. A cut 30-day
  response (0, 4 or 8 rows, varying per poll) was therefore parsed and
  published as valid data, so the sensor reported a handful of stale
  points, `daily_mean_aod` held a single day, and `recent_points_24h` /
  `today_series` came back empty, leaving the apexcharts cards blank.
  The client reads through `resp.text()` again, which validates the
  chunked framing and raises `ClientPayloadError` (an
  `aiohttp.ClientError`) on a cut stream, restoring the 0.6.x retry path.
  The 8 MiB body cap is kept, now enforced after the read because the
  response carries no `Content-Length`.
- **Regression test for the truncated body** in the stdlib-only suite
  (`tests/test_client.py`): a stub that returns the partial body from
  `content.read(n)` while `text()` raises `ClientPayloadError` proves the
  partial CSV is retried and never reaches the parser.

## [0.7.0] - 2026-10-28

Audit of the whole integration (read-only review) plus the first-class
visualization deliverable. Entity ids, unique_ids and the published state
format are unchanged; no migration is needed and `requirements` stays
empty.

### Added

- **`dashboards/aeronet.yaml`**: a ready-to-use Lovelace dashboard for the
  example station Valladolid — header with live values, station picker and
  metadata, two native `statistics-graph` cards (7-day hourly statistics of
  the main AOD and of every wavelength channel), two native `history-graph`
  cards (24 h) and two optional `custom:apexcharts-card` cards for the
  AOD(λ) spectrum and the 24 h intraday series. Every card is commented
  with the attribute that feeds it, how to substitute the station and what
  to delete without HACS.
- **`spectrum` attribute** on the main `aod` (and `ssa`) sensor: the
  wavelength-ordered, numeric `[[nm, value], ...]` form of the spectrum, so
  a chart does not have to parse `channels_latest` labels.
- **`angstrom_440_870` attribute**: the Ångström exponent α(440–870 nm)
  derived from the two channels (`-ln(τ₄₄₀/τ₈₇₀)/ln(440/870)`), `null`
  when either channel is missing or non-positive. Documented as a derived
  quantity, not a NASA product.
- **`tests_ha/`**: a pytest-homeassistant-custom-component suite (17 tests)
  running the integration inside real Home Assistant 2026.10.4 — setup,
  statistics eligibility, channel entities, select options, unload, stable
  entity ids, both flows and the shipped dashboard.
- **README "Visualización" section** and updated test counts.

### Changed

- **Series attributes are decimated, not dropped (M5).** The largest raw
  series is halved repeatedly (down to 32 points) until the payload fits
  the 14 KiB budget, so a dense station still renders a curve;
  `series_limited: true` marks any trim. Compact aggregates are untouched.
- **Concurrent product fetches (L2)**: all enabled products are requested
  in parallel instead of one after another.
- **Cached option list and 24 h mean (L4)**: the station dropdown and the
  `aod_24h` window are computed once per payload instead of on every state
  write.
- **`entry.runtime_data`** is populated alongside `hass.data` (L3).

### Fixed

- **SDA was never fetched when AOD was enabled (C1).** SDA used to be a
  fallback used only when the AOD request failed, so enabling AOD+SDA left
  `sda_fine`/`sda_coarse` empty forever. Every enabled product is now
  fetched on every poll.
- **All-`-999` preferred column emptied the main sensor (C2).** When a
  station reports `AOD_500nm` as `-999` on every row while another
  wavelength carries data, the first populated candidate is promoted and
  marked as the family's main channel (no duplicate channel entity).
- **Missing English translation for the repair issue (H1)**:
  `translations/en.json` lacked `issues.api_failing`, so English users saw
  the raw translation key. A parity test now guards `strings.json`
  against both translation files.
- **Options snapshot never refreshed (H2).** After `configure()`, the
  stored snapshot kept the old values, so every later options save
  re-applied the same change and triggered a full multi-product refresh.
- **`latest_value(hours=...)` was a no-op (H3).** The window anchored on the
  newest point, which every point trivially satisfies; a months-old daily
  row was served as a current value. It anchors on `now` and returns
  unknown for a stale series.
- **"Today" and "last 24 h" were anchored on the newest point (H4)**, so
  they could describe a different day than the user's. Both are anchored
  on UTC `now`.
- **Station switch left the device registry and duplicate check stale
  (H5)**: the Device Registry entry is now renamed on switch and the
  config flow also compares the stored station, not only the unique_id.
- **HTTP retries held the connection open and retried permanent errors
  (M1)**: the 429/backoff sleep is scheduled outside the response context,
  4xx (except 408) fails fast, and response bodies are capped at 8 MiB.
- **Widened window was forgotten and partial failures dropped data (M2)**:
  the daily-average fetch now follows the widened window, and a failed
  product keeps its previous series instead of going unavailable.
- **Coordinator lifecycle (M3)**: the coordinator receives its
  `config_entry`, `async_shutdown()` runs on unload (its timer no longer
  keeps polling NASA), and the station-switch task is cancelled when the
  select entity is removed.
- **Options dropdown showed raw URLs (M4)**: it now lists the
  human-readable source labels while storing the URL values.
- **`suggested_display_precision` added and lat/lon device class removed
  (L1)**: latitude/longitude no longer claim `device_class: distance` with
  a `"°"` unit, which HA rejects for that class.

### Internal

- Test hygiene: the global coordinator-class swap in `test_lifecycle.py`
  is restored after each test (M6), and the client tests rebind their own
  aiohttp stub so retry semantics are not masked by another module's
  permissive stub.
- New `tests/test_audit_v070.py` (16 tests) covering the findings that had
  no behavioural test.
- `pytest.ini` pins `testpaths = tests_ha` so the stub suite is never
  collected into the real-HA run.
- Test counts: 184 → 204 (stub suite) + 17 (real-HA suite).

## [0.6.0] - 2026-10-02

Second pass over the 2026-10-02 critical review (M3–M5 and the MINOR
findings; C1/M1/M2 were fixed in v0.5.1).

### Fixed

- **`aod_24h` no longer silently reports stale data (M4).** When no points
  fall inside the last 24 h (campaign or monthly-reporting stations), the
  mean used to fall back to "the last calendar day with data" — possibly
  weeks old — without saying so. The mean is still the best available
  estimate, but the sensor now always carries a `window` attribute:
  `last_24h` (fresh), `last_day_with_data` + `window_date` (stale), or
  `no_data`. Automations that assume recency can key on `window`.
- **Device name followed a stale station (m4).** The device advertised
  `AERONET · <station>` frozen at entity creation; a select-driven
  station switch (which does not reload the entry) kept the old name in
  the device registry until the next restart. The device name is now
  computed from the entry's stored station, which the switch updates.
- **Select dropdown could show the same station twice (m4).** When a
  station appears under coordinate-suffixed labels (duplicate station
  names), the plain current name was appended next to them; the current
  station is now mapped through the same dedupe logic first.
- **Config-flow unique_id was case-sensitive (m6).** `aeronet_Madrid` and
  `aeronet_MADRID` could be created as separate entries and would poll
  the identical station in parallel, while AERONET matching is
  case/underscore-insensitive. New entries get a canonical unique_id
  (`aeronet_<canonical site>`), and a case-insensitive duplicate check
  blocks legacy-cased duplicates at flow time. **No migration needed:**
  existing entries keep their unique_id (the duplicate check compares
  canonically), so no stored data changes in this release.
- **Deprecated OptionsFlow pattern (m7).** The options flow now extends
  `OptionsFlowWithConfigEntry` (HA 2024.11+) instead of overriding the
  deprecated `OptionsFlow.__init__(config_entry)`; the deprecation
  warning on current HA is gone.
- **README documented attributes and behavior the code does not have
  (M3).** The VOL sensor lists its real attributes (`column`,
  `daily_mean`) instead of the nonexistent `vol_fine`/`vol_coarse`/
  `effective_radius`; the 14 KiB series budget is documented as applying
  to the main sensors too (since v0.5.0); the false "products use
  different update intervals" claim is corrected (one shared coordinator
  and interval; only endpoints differ); AVG=20 rows are stamped 12:00
  UTC, not "solar noon".

### Changed

- **User-Agent no longer drifts or misattributes (m1).** The version is
  read from `manifest.json` at import (it was hardcoded `0.4` while the
  integration shipped 0.5.x) and the repository URL points at
  `pisolutions-es/ha-aeronet` instead of `home-assistant/core`.
- **No more `try/except ImportError` flat-import fallbacks (m2).** All
  integration modules import their siblings as a package; the duplicate
  fallback blocks silently masked packaging breakage. Tests import the
  integration as a package through a single shared HA stub module.

### Added

- **manifest metadata (m9).** `issue_tracker` (links HA repair issues)
  and a real `codeowners` entry.

### Tests

- **No test asserts on source text anymore (M5).** The remaining
  source-grep and counter-poke tests were replaced with behavior tests:
  real setup/unload lifecycle (v0.5.1), repair issues asserted through a
  recording issue registry (translated `api_failing` issue created after
  3 failed polls, deleted on success, nothing below threshold), entity
  state/device-info behavior, options-flow save semantics and
  config-flow unique-id/duplicate behavior. The dead
  `reset_site_list_state` hasattr trick is gone. Suite: 184 tests.

### Not addressed (documented decisions)

- **m8** (sync CSV parsing on the event loop): payloads today are
  ms-scale; `async_add_executor_job` only pays off for the site-list
  path and is left for a dedicated change.
- **m10** (internal working docs and one-off scripts in the repo):
  repo-layout/HACS packaging decision, out of scope for a fix pass.
- **m5** (unload KeyError) was already fixed in v0.5.1; this release
  only adds the behavior test that locks it.

## [0.5.1] - 2026-10-02

### Fixed

- **Setup retries no longer leak "ghost" coordinators (critical).** When
  the first poll after a (re)start failed, every HA setup retry used to
  construct a new data coordinator without shutting the previous one
  down — and `DataUpdateCoordinator` reschedules itself in all paths, so
  each failed attempt left a permanently polling ghost that duplicated
  every request against NASA with zero listeners, unbounded over a long
  outage. Setup is now ordered per HA's documentation (first refresh
  BEFORE forwarding platforms) and a failed first refresh shuts its
  coordinator down and releases the shared site-list hold before
  re-raising, leaving no timers behind. The site-list refcount is also
  idempotent per entry (repeated retries no longer inflate it past 1),
  and releasing a shared coordinator now actually runs HA's coroutine
  `async_shutdown()` (the old call-and-discard left the weekly poll
  timer armed).
- **Options flow: a first save no longer freezes the channel set.** The
  dialog used to prefill every channel detected in the current payload
  for entries without an explicit selection; saving untouched then
  silently changed "absent = all channels" into "the set I saw that
  day" (new wavelengths never appeared) and triggered a full entry
  reload + fetch burst, breaking the "save without changes does not
  refetch" guarantee. The dialog now preselects an explicit "All
  channels (default)" sentinel that normalizes back to an absent
  selection on save; explicit selections are unchanged.
- **Station switch no longer blocks for minutes.** The
  `select.select_option` service call awaited a full multi-product fetch
  (worst case ~13 minutes with timeouts, backoff and Retry-After
  waits). The re-poll now runs in the background; the switch is
  persisted immediately and a rapid re-selection cancels the previous
  in-flight fetch instead of stacking duplicate bursts.

## [0.5.0] - 2026-09-18

### Fixed

- **Email as query param broke every poll.** The optional *Email* config
  field was sent as an `email` query parameter on every AERONET request.
  The version-3 web service rejects any request carrying an `email`
  parameter with its HTML help page ("Error: Not enough parameters"), so
  users who filled the field saw every poll fail with
  `AeronetParamError`. Contact info now travels in a sanitized
  `User-Agent` header instead (NASA's own recommendation); no `email`
  parameter is ever appended again. Config storage and flows are
  unchanged. Verified live: the same request returns 924 Madrid points.
- **Email no longer leaks into logs.** Request URLs embed the configured
  email; HA debug logs routinely end up in public issue reports. Debug
  logs and retry-error strings now pass through a query-param sanitizer.
- **Recorder attribute budget on the main sensors.** v0.4.0 capped the
  *channel* sensors at ~14 KiB but the main `aod`/`ssa`/`sda` sensors
  still shipped `today_series` + `recent_points_24h` +
  `*_series_24h` unbounded. A dense station (1-min cadence, widened
  window) serializes >100 KiB and the recorder silently refuses the
  whole state: the sensor looks fine in the UI but has no history.
  `apply_series_budget` now trims `recent_points_24h`, then
  `today_series`, then product `*_series_24h` until the payload fits,
  flagging `series_limited: true`.
- **Coordinator lifecycle discipline.**
  - Shared site-list coordinators are refcounted and shut down when the
    last config entry using them unloads (the module-level dict used to
    keep poll timers alive forever); a shut-down coordinator is never
    handed back.
  - Setup uses `async_config_entry_first_refresh`, so a failed first
    poll raises `ConfigEntryNotReady` and HA retries instead of leaving
    entities unavailable for a full interval.
  - The update listener compares against the setup snapshot: saving the
    options dialog unchanged no longer triggers a fetch burst, and a
    station-only change no longer doubles the NASA request burst per
    switch.

### Added

- **Repair issues for consecutive API failures.** After 3 consecutive
  coordinator failures the integration raises a translated repair issue
  in the HA UI naming the station and the last error; it clears
  automatically when the next poll succeeds.

### Tests

- `Retry-After` edge cases asserted against the real contract: numeric
  values clamp to `[1, RETRY_AFTER_MAX]` (300 s — not the backoff), and
  HTTP-date/garbage headers fall back to `RETRY_BACKOFF * 2` plus
  uniform jitter (~10–11 s).
- New parser coverage: a station whose every `AOD_*nm` column is `-999`
  detects zero channels with `channel_families=("aod",)`, and
  malformed rows interleaved with valid ones (truncated rows, bad
  dates, empty site cell, non-numeric values) are skipped while the
  valid rows survive in order.
- Suite: 140 unit tests green (`python -m unittest discover -s tests`).
