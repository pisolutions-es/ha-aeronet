"""DataUpdateCoordinator wrappers for AERONET site list + per-entry data."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import AeronetClient
from .const import (
    BACKOFF_MAX_INTERVAL_SECONDS,
    CONF_LEVEL,
    DATA_WINDOW_DAYS,
    DATA_WINDOW_WIDE_DAYS,
    DEFAULT_INTERVAL_MIN,
    DEFAULT_PRODUCTS,
    DOMAIN,
    PRODUCTS_INVERSION,
    PRODUCT_AOD,
    PRODUCT_SDA,
    SITES_REFRESH_DAYS,
    SITE_LIST_URL,
)
from .parsers import (
    AeronetData,
    AeronetError,
    Site,
    detect_channels,
    normalize_site,
    active_channels as _filter_channels,
)
from .site_cache import (
    STORAGE_VERSION,
    is_stale,
    sites_from_payload,
    sites_to_payload,
    storage_key,
)


def _merge(base: AeronetData | None, other: AeronetData) -> AeronetData:
    """Merge one payload's product series/extras into the base payload."""
    if base is None:
        return other
    base.values.update(other.values)
    base.meta.extras.update(other.meta.extras)
    if base.meta.name in ("", "unknown") and other.meta.name not in ("", "unknown"):
        base.meta.name = other.meta.name
        base.meta.latitude = other.meta.latitude
        base.meta.longitude = other.meta.longitude
        base.meta.elevation = other.meta.elevation
    return base


def payload_is_empty(data: AeronetData | None) -> bool:
    """True when a payload carries no usable measurement points at all."""
    if data is None:
        return True
    if data.points:
        return False
    return not any(series for series in data.values.values())


def detected_channels(data: AeronetData | None) -> list[str]:
    """Channel ids with valid data in the current payload (sorted by nm)."""
    if data is None:
        return []
    return detect_channels(data)


def active_channels(data: AeronetData | None,
                    configured: list[str] | None) -> list[str]:
    """Channels to expose: configured ∩ detected, minus the main-sensor
    wavelengths (those already have their own sensor and must not be
    duplicated as channel entities)."""
    if data is None:
        return []
    detected = detected_channels(data)
    chosen = _filter_channels(detected, configured)
    mains = {v for k, v in data.meta.extras.items()
             if k.startswith("main_channel_")}
    return [c for c in chosen if c not in mains]


def backoff_seconds(base_seconds: float, failures: int, *,
                    threshold: int, cap_seconds: float) -> float | None:
    """Effective poll delay for a failure streak, or None while below it.

    v0.7.2 circuit breaker: the first ``threshold`` consecutive failures keep
    the configured interval (a transient hiccup must not slow polling down),
    and every failure from there on doubles the delay until ``cap_seconds``.

    The exponent is clamped before the multiplication so a months-long outage
    cannot build a gigantic integer (2**exponent is already far past the cap).
    """
    if failures < threshold:
        return None
    exponent = min(failures - threshold + 1, 32)
    delay = min(base_seconds * (2 ** exponent), cap_seconds)
    # The cap must never make polling *faster* than the user's own cadence:
    # an entry configured above 6 h keeps its interval during an outage.
    return max(delay, base_seconds)


_LOGGER = logging.getLogger(__name__)

# Module-level cache of the (slow-changing) global site list, keyed by the
# configured source URL so entries using different lists coexist. Freshness
# per key is tracked from the disk payload's saved_at date.
_sites_cache: dict[str, list[Any]] = {}
_sites_cache_saved_at: dict[str, str] = {}
_sites_coordinators: dict[str, "SiteListCoordinator"] = {}
# v0.5.0: refcount of live config entries holding each shared site
# coordinator. Without it the module dict kept coordinators (and their
# weekly poll timers) alive forever after every entry was unloaded.
_sites_refs: dict[str, int] = {}
# Strong references to fire-and-forget shutdown tasks, so they are not
# garbage-collected before they run (and to keep the loop warnings away).
_shutdown_tasks: set[asyncio.Task] = set()


class SiteListCoordinator(DataUpdateCoordinator):
    """Cache of AERONET stations for one source URL.

    The list is persisted through the Home Assistant storage helper so the
    config-flow dropdown can be populated from disk on the very first boot
    (no live NASA fetch needed when the cached copy is fresh); when the
    on-disk copy is older than SITES_REFRESH_DAYS the refresh runs in the
    background instead of blocking the dropdown.
    """

    def __init__(self, hass: HomeAssistant, session: aiohttp.ClientSession,
                 *, url: str = SITE_LIST_URL) -> None:
        self._url = url
        self._client = AeronetClient(session)
        self.cache_saved_at: str | None = _sites_cache_saved_at.get(url)
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_sites",
            update_interval=dt.timedelta(days=SITES_REFRESH_DAYS),
        )
        self.data = _sites_cache.get(url)  # serve in-memory cache immediately

    def _store(self) -> Store:
        return Store(self.hass, STORAGE_VERSION, storage_key(self._url),
                     private=True)

    async def async_load_storage(self) -> None:
        """Hydrate the cache from disk (call during setup, before refreshing)."""
        payload = await self._store().async_load()
        if isinstance(payload, dict) and payload.get("saved_at"):
            self.cache_saved_at = payload.get("saved_at")
            _sites_cache_saved_at[self._url] = self.cache_saved_at
        sites = sites_from_payload(payload, Site) if payload else None
        if not sites:
            return
        if self._url not in _sites_cache:
            _sites_cache[self._url] = sites
            self.data = sites
        if is_stale(payload, dt.datetime.now(dt.timezone.utc)):
            _LOGGER.info(
                "AERONET site list cache older than %d days; refreshing in "
                "the background", SITES_REFRESH_DAYS)
            # Dropdown is usable immediately from the stale list; NASA fetch
            # happens off the setup path.
            self.hass.async_create_task(self.async_refresh())

    async def _async_update_data(self):
        try:
            sites = await self._client.fetch_site_list(self._url)
        except AeronetError as err:
            cached = _sites_cache.get(self._url)
            if cached is not None:
                _LOGGER.warning("Site list refresh failed, keeping cache: %s", err)
                return cached
            raise UpdateFailed(f"Could not load AERONET site list: {err}") from err
        _sites_cache[self._url] = sites
        payload = sites_to_payload(sites, dt.datetime.now(dt.timezone.utc))
        self.cache_saved_at = payload.get("saved_at")
        if self.cache_saved_at:
            _sites_cache_saved_at[self._url] = self.cache_saved_at
        try:
            await self._store().async_save(payload)
        except Exception:  # pragma: no cover - disk problems must not fail HA
            _LOGGER.warning("Could not persist AERONET site list cache",
                            exc_info=True)
        return sites


def get_sites_coordinator(hass: HomeAssistant,
                         session: aiohttp.ClientSession,
                         *, url: str = SITE_LIST_URL) -> SiteListCoordinator:
    coord = _sites_coordinators.get(url)
    # A coordinator HA already shut down (is_shut_down) has dead timers and
    # listeners; never hand it back.
    if coord is None or coord.hass is not hass or getattr(
            coord, "is_shut_down", False):
        coord = SiteListCoordinator(hass, session, url=url)
        _sites_coordinators[url] = coord
    return coord


def hold_sites_coordinator(url: str) -> None:
    """Register one live config entry against the shared coordinator."""
    _sites_refs[url] = _sites_refs.get(url, 0) + 1


def _shutdown_coordinator(coord) -> None:
    """Shut a coordinator down for real.

    DataUpdateCoordinator.async_shutdown() is a coroutine in HA: calling it
    and discarding the result would leave the poll timer alive — the exact
    ghost this refcount exists to kill. Coroutine shutdowns are scheduled on
    the running loop (unload runs inside it); plain sync shutdowns (test
    doubles) are invoked directly.
    """
    try:
        result = coord.async_shutdown()
    except Exception:  # pragma: no cover - defensive
        _LOGGER.warning("AERONET site coordinator shutdown failed",
                        exc_info=True)
        return
    if result is None or not asyncio.iscoroutine(result):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # No loop: nothing can poll without one. Discard cleanly.
        result.close()
        return
    task = loop.create_task(result)
    _shutdown_tasks.add(task)
    task.add_done_callback(_shutdown_tasks.discard)


def release_sites_coordinator(url: str) -> None:
    """Drop one entry's reference; shut polling down when the last went away."""
    refs = _sites_refs.get(url, 0) - 1
    if refs > 0:
        _sites_refs[url] = refs
        return
    _sites_refs.pop(url, None)
    coord = _sites_coordinators.pop(url, None)
    if coord is not None:
        _shutdown_coordinator(coord)


class AeronetDataCoordinator(DataUpdateCoordinator):
    """Per-config-entry coordinator pulling AOD data for the selected site."""

    # Consecutive failures before a repair issue is raised: transient NASA
    # hiccups (single timeout, one 429 storm) must not spam the UI.
    FAILURE_ISSUE_THRESHOLD = 3

    def __init__(
        self,
        hass: HomeAssistant,
        session: aiohttp.ClientSession,
        *,
        email: str,
        level: str,
        interval_min: int,
        site: str,
        products: list[str] | None = None,
        entry_id: str = "",
        timeout_total: float | None = None,
        timeout_connect: float | None = None,
        max_retries: int | None = None,
        config_entry=None,
    ) -> None:
        self._session = session
        self._email = email
        self._level = level
        self._products = list(products) if products else list(DEFAULT_PRODUCTS)
        self._entry_id = entry_id
        self._consecutive_failures = 0
        # v0.7.2: the configured interval is remembered apart from
        # ``update_interval`` so a backoff/restore cycle can never lose it.
        self._configured_interval = dt.timedelta(minutes=int(interval_min))
        # v0.7.2: per-entry HTTP budget overrides (None = const.py default).
        self._timeout_total = timeout_total
        self._timeout_connect = timeout_connect
        self._max_retries = max_retries
        self.active_window_days: int = DATA_WINDOW_DAYS
        self.last_success_time: dt.datetime | None = None
        self.last_error: str | None = None
        self.last_error_time: dt.datetime | None = None
        self.site = site.strip()
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{site}",
            update_interval=self._configured_interval,
            # v0.7.0 (review M3): hand the coordinator its config entry so
            # HA's own lifecycle bookkeeping (async_config_entry_first_refresh,
            # shutdown, listener cleanup) works on a coordinator it can
            # identify, instead of relying on the implicit context variable.
            config_entry=config_entry,
        )

    @property
    def _issue_id(self) -> str:
        return f"api_failing_{self._entry_id}"

    def _backoff_delay(self) -> float | None:
        """Poll delay to request after the current failure streak.

        ``None`` while the streak is below FAILURE_ISSUE_THRESHOLD: the
        configured interval keeps applying, so a single transient timeout
        costs nothing. From the threshold on the delay doubles per extra
        failure, capped at BACKOFF_MAX_INTERVAL_SECONDS (6 h).
        """
        base = getattr(self, "_configured_interval", None)
        if base is None:  # coordinator built without __init__ (test doubles)
            base = getattr(self, "update_interval", None)
        if base is None:
            base = dt.timedelta(minutes=DEFAULT_INTERVAL_MIN)
        return backoff_seconds(
            base.total_seconds(),
            self._consecutive_failures,
            threshold=self.FAILURE_ISSUE_THRESHOLD,
            cap_seconds=BACKOFF_MAX_INTERVAL_SECONDS,
        )

    def _create_issue(self, err: Exception) -> None:
        """Raise the translated repair issue for a sustained outage."""
        try:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="api_failing",
                translation_placeholders={
                    "site": self.site,
                    "failures": str(self._consecutive_failures),
                    "error": str(err)[:200],
                },
            )
        except Exception:  # pragma: no cover - registry must not break polls
            _LOGGER.warning("AERONET repair issue could not be created",
                            exc_info=True)

    def _note_failure(self, err: Exception) -> float | None:
        """Record one failed poll and return the backoff delay to request.

        v0.7.2: one log line per degraded state instead of one per poll. The
        first failure of a streak logs at WARNING (that is the state change),
        every later failed poll logs at DEBUG, and the repair issue is raised
        once, when the streak reaches FAILURE_ISSUE_THRESHOLD.
        """
        if not hasattr(self, '_consecutive_failures'):
            return None  # coordinator was not fully initialized (test mocking)
        self._consecutive_failures += 1
        self.last_error = str(err)[:300]
        self.last_error_time = dt.datetime.now(dt.timezone.utc)
        failures = self._consecutive_failures
        if failures == 1:
            _LOGGER.warning(
                "AERONET update for '%s' failed; entering degraded state "
                "(entities stay unavailable until NASA answers again): %s",
                self.site, err,
            )
        else:
            _LOGGER.debug(
                "AERONET update for '%s' still failing (%d consecutive): %s",
                self.site, failures, err,
            )
        if failures == self.FAILURE_ISSUE_THRESHOLD:
            self._create_issue(err)
        return self._backoff_delay()

    def _note_success(self) -> None:
        self.last_success_time = dt.datetime.now(dt.timezone.utc)
        self.last_error = None
        if not hasattr(self, '_consecutive_failures') or not self._consecutive_failures:
            return
        failures = self._consecutive_failures
        self._consecutive_failures = 0
        configured = getattr(self, "_configured_interval", None)
        if configured is not None:
            # v0.7.2: the backoff was requested per failure through
            # UpdateFailed(retry_after=...), so HA never had to change
            # ``update_interval``. Re-asserting it here keeps the configured
            # cadence even if a caller mutated the attribute meanwhile.
            self.update_interval = configured
        _LOGGER.info(
            "AERONET update for '%s' recovered after %d failed poll(s); "
            "resuming the configured poll interval", self.site, failures,
        )
        try:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        except Exception:  # pragma: no cover - defensive
            _LOGGER.warning("AERONET repair issue could not be cleared",
                            exc_info=True)

    @property
    def products(self) -> list[str]:
        return list(self._products)

    def configure(self, *, email: str | None = None, level: str | None = None,
                  interval_min: int | None = None,
                  products: list[str] | None = None,
                  timeout_total: float | None = None,
                  timeout_connect: float | None = None,
                  max_retries: int | None = None) -> None:
        """Apply options-flow changes without re-creating the coordinator."""
        if email is not None:
            self._email = email
        if level is not None:
            self._level = level
        if interval_min is not None:
            self._configured_interval = dt.timedelta(minutes=int(interval_min))
            self.update_interval = self._configured_interval
        if products is not None:
            self._products = list(products)
        if timeout_total is not None:
            self._timeout_total = timeout_total
        if timeout_connect is not None:
            self._timeout_connect = timeout_connect
        if max_retries is not None:
            self._max_retries = max_retries

    async def _fetch_all(self, client: AeronetClient, site: str,
                        now: dt.datetime, days: int,
                        errors: list[str]) -> AeronetData | None:
        """One pass over the configured products at the given window width.

        v0.7.0 (review C1): SDA used to be fetched *only* as a fallback when
        the AOD fetch failed, so enabling both products silently never
        requested SDA and the sda_fine/sda_coarse sensors stayed empty
        forever. Every enabled product is now fetched.

        v0.7.0 (review L2): the requests run concurrently instead of
        serially, so a 4-product configuration no longer multiplies the
        worst-case poll latency by the number of products.
        """

        async def _try(label, coro):
            try:
                return await coro
            except AeronetError as err:
                errors.append(f"{label}: {err}")
                # v0.7.2: demoted from warning. The coordinator logs the
                # degraded state once, and HA logs the transition itself;
                # a per-product warning on every poll is what turned a NASA
                # outage into 88 lines in system_log.
                _LOGGER.debug("AERONET product %s fetch failed: %s", label, err)
                return None

        products = self._products or DEFAULT_PRODUCTS
        jobs: list[tuple[str, Any]] = []
        if PRODUCT_AOD in products:
            jobs.append(("AOD", client.fetch_data(site, now, days=days)))
        if PRODUCT_SDA in products:
            jobs.append(("SDA", client.fetch_sda(site, now, days=days)))
        for product in products:
            if product in PRODUCTS_INVERSION:
                jobs.append((product,
                             client.fetch_inversion(product, site, now,
                                                    days=days)))
        if not jobs:
            return None

        results = await asyncio.gather(
            *(_try(label, coro) for label, coro in jobs)
        )
        fetched = dict(zip((label for label, _ in jobs), results))

        # Merge deterministically: AOD first (its all-points payload owns
        # ``points`` and the site metadata), then SDA, then the inversions.
        base: AeronetData | None = None
        for label in ("AOD", "SDA") + tuple(PRODUCTS_INVERSION):
            payload = fetched.get(label)
            if payload is not None:
                base = _merge(base, payload)
        return base

    async def _async_update_data(self):
        now = dt.datetime.now(dt.timezone.utc)
        client = AeronetClient(
            self._session,
            email=self._email,
            level=self._level,
            # v0.7.2: per-entry HTTP budget (None keeps the const.py default).
            timeout_total=getattr(self, "_timeout_total", None),
            timeout_connect=getattr(self, "_timeout_connect", None),
            max_retries=getattr(self, "_max_retries", None),
        )
        site = self.site
        products = self._products or DEFAULT_PRODUCTS
        errors: list[str] = []

        try:
            # v0.7.0 (review M2): remember the window width that actually
            # produced data, so the daily-average fetch widens with it.
            days_used = DATA_WINDOW_DAYS
            base = await self._fetch_all(client, site, now, days_used, errors)

            # Some stations report only campaign/monthly data and answer the 7-day
            # window with an empty payload: widen once to DATA_WINDOW_WIDE_DAYS
            # (documented in README). Widening only applies when the requests
            # themselves worked — a request failure retries on the next poll.
            if (base is not None and payload_is_empty(base)
                    and not errors):
                _LOGGER.info(
                    "AERONET 7-day window empty for '%s'; retrying widened to "
                    "%d days", site, DATA_WINDOW_WIDE_DAYS)
                wide_errors: list[str] = []
                widened = await self._fetch_all(client, site, now,
                                                DATA_WINDOW_WIDE_DAYS, wide_errors)
                if widened is not None and not payload_is_empty(widened):
                    base = widened
                    errors = wide_errors
                    days_used = DATA_WINDOW_WIDE_DAYS

            if base is None:
                if errors:
                    raise UpdateFailed("; ".join(errors))
                raise UpdateFailed("no AERONET products configured")

            # Daily averages only make sense for AOD and are additive: on failure,
            # keep the previously fetched daily series.
            if PRODUCT_AOD in products:
                async def _try_daily():
                    try:
                        return await client.fetch_daily(site, now,
                                                        days=days_used)
                    except AeronetError as err:
                        errors.append(f"AOD daily: {err}")
                        # v0.7.2: same as the product fetches — debug, the
                        # state transition is logged once by _note_failure.
                        _LOGGER.debug("AERONET AOD daily fetch failed: %s", err)
                        return None
                daily = await _try_daily()
                if daily is not None:
                    base.values.update(daily.values)
                    base.meta.extras.update(daily.meta.extras)

            # v0.7.0 (review M2): any product slot missing from this poll
            # (daily averages OR a transient SDA/SSA/VOL failure) keeps the
            # previous value instead of dropping to unavailable — matching
            # what the README documents. set_site() clears self.data, so a
            # previous station's data can never leak into a new one.
            if (
                errors
                and self.data is not None
                and getattr(self.data, "values", None)
                and normalize_site(self.data.meta.name) in (
                    "", normalize_site(site)
                )
            ):
                previous = getattr(self.data, "values", None) or {}
                base.values.update(
                    {k: v for k, v in previous.items()
                     if not base.values.get(k)}
                )

            # v0.7.3 (review F3): only the AOD payload owns ``data.points``.
            # A product-only payload (SDA/SSA/VOL) used to land its primary
            # slot there, so the main aod sensor published SDA fine mode (or
            # SSA/VOL) as AOD. Re-binding after retention also restores the
            # previous AOD series when an AOD fetch failed but its slot was
            # kept from the last poll.
            base.points = base.values.get("aod") or []

            if errors:
                _LOGGER.info("AERONET partial update for '%s': %s", site, "; ".join(errors))
            if payload_is_empty(base):
                raise UpdateFailed(
                    "AERONET returned no data for site '%s' in the last %d days"
                    % (site, DATA_WINDOW_WIDE_DAYS)
                )
            
            self.active_window_days = days_used
            self._note_success()
            return base
        
        except UpdateFailed as err:
            retry_after = self._note_failure(err)
            if retry_after is not None:
                # v0.7.2 circuit breaker: HA schedules the next poll
                # `retry_after` seconds out instead of the configured
                # interval, so an outage backs off (x2 per failure, 6 h cap)
                # without ever mutating the user's configured cadence.
                raise UpdateFailed(str(err), retry_after=retry_after) from err
            raise
        except Exception as err:
            retry_after = self._note_failure(err)
            failed = UpdateFailed(f"Unexpected error: {err}")
            if retry_after is not None:
                raise UpdateFailed(f"Unexpected error: {err}",
                                   retry_after=retry_after) from err
            raise failed from err

    async def set_site(self, site: str) -> None:
        site = (site or "").strip()
        changed = site != self.site
        self.site = site
        if changed:
            # Drop data from the previous station so sensors never render it
            # while the new fetch is in flight.
            self.data = None
        # Force an immediate refresh (not the debounced request_refresh) so
        # the sensors show the new station right away, even if unchanged.
        await self.async_refresh()
