"""Tests for coordinator disk-cache persistence and 30-day widening.

Home Assistant is not installed in the host test env, so minimal module
stubs stand in (tests/ha_stubs.py, the single shared stub set — v0.6.0
review m2: the integration is imported as a package, the duplicate flat
import blocks are gone); coordinators are constructed via __new__
(bypassing the DataUpdateCoordinator base __init__) and their update
paths are driven directly with scripted fake clients.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import sys
import types
import unittest

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "custom_components"),
)

from tests.ha_stubs import install as _install_ha_stubs  # noqa: E402

_install_ha_stubs()

from custom_components.aeronet import coordinators  # noqa: E402
from custom_components.aeronet import parsers  # noqa: E402
from custom_components.aeronet import site_cache  # noqa: E402
from homeassistant.helpers.storage import Store  # noqa: E402

URL = "https://example.test/list.txt"


def _data(with_points=True):
    d = parsers.AeronetData(
        meta=parsers.SiteMeta(name="X", latitude=1, longitude=2, elevation=3))
    if with_points:
        d.points.append(parsers.AodPoint(
            time=dt.datetime(2026, 9, 16, tzinfo=dt.timezone.utc),
            aod=0.1, wavelength="AOD_500nm"))
    d.values = {"aod": list(d.points)}
    return d


class FakeClient:
    """Scripted AeronetClient: returns data per (method, days) request."""

    def __init__(self, results):
        self.results = results  # {(method, days): AeronetData | Exception}
        self.calls = []

    def _ret(self, method, days):
        self.calls.append((method, days))
        item = self.results.get((method, days), _data())
        if isinstance(item, Exception):
            raise item
        return item

    async def fetch_data(self, site, now, *, days=7):
        return self._ret("data", days)

    async def fetch_daily(self, site, now, *, days=7):
        return self._ret("daily", days)


class PayloadIsEmptyTests(unittest.TestCase):
    def test_empty(self):
        self.assertTrue(coordinators.payload_is_empty(None))
        self.assertTrue(coordinators.payload_is_empty(_data(False)))

    def test_nonempty(self):
        self.assertFalse(coordinators.payload_is_empty(_data(True)))


class SiteListStorageTests(unittest.TestCase):
    def setUp(self):
        coordinators._sites_cache.clear()
        coordinators._sites_saved_at.clear()
        coordinators._sites_coordinators.clear()
        Store.data.clear()

    def _coord(self, url=URL):
        coord = coordinators.SiteListCoordinator.__new__(
            coordinators.SiteListCoordinator)
        coord._url = url
        coord.hass = types.SimpleNamespace(
            async_create_task=lambda coro: coro.close())
        coord.data = None
        return coord

    def test_update_saves_payload_with_date(self):
        coord = self._coord()
        sites = [parsers.Site(name="A", longitude=1.0, latitude=2.0,
                              elevation=3.0)]

        async def fake_fetch(url):
            return sites

        coord._client = types.SimpleNamespace(fetch_site_list=fake_fetch)
        out = asyncio.run(coord._async_update_data())
        self.assertEqual([s.name for s in out], ["A"])
        stored = Store.data[site_cache.storage_key(URL)]
        self.assertEqual(len(stored["sites"]), 1)
        self.assertFalse(site_cache.is_stale(
            stored, dt.datetime.now(dt.timezone.utc)))

    def test_load_storage_hydrates_dropdown(self):
        sites = [parsers.Site(name="B", longitude=1.0, latitude=2.0,
                              elevation=3.0)]
        Store.data[site_cache.storage_key(URL)] = site_cache.sites_to_payload(
            sites, dt.datetime.now(dt.timezone.utc))
        coord = self._coord()
        asyncio.run(coord.async_load_storage())
        self.assertEqual([s.name for s in coord.data], ["B"])

    def test_stale_cache_serves_then_refreshes(self):
        refreshed = []
        sites = [parsers.Site(name="C", longitude=1.0, latitude=2.0,
                              elevation=3.0)]
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)
        Store.data[site_cache.storage_key(URL)] = site_cache.sites_to_payload(
            sites, old)

        coord = self._coord()

        async def fake_refresh():
            refreshed.append(True)

        coord.async_refresh = fake_refresh
        coord.hass = types.SimpleNamespace(
            async_create_task=lambda coro: asyncio.ensure_future(coro))
        asyncio.run(coord.async_load_storage())
        # dropdown usable immediately from the stale list...
        self.assertEqual([s.name for s in coord.data], ["C"])
        # ...and a background refresh was requested.
        self.assertEqual(refreshed, [True])

    def test_failure_falls_back_to_cache(self):
        sites = [parsers.Site(name="D", longitude=1.0, latitude=2.0,
                              elevation=3.0)]
        coordinators._sites_cache[URL] = sites
        coord = self._coord()

        async def boom(url):
            raise parsers.AeronetError("down")

        coord._client = types.SimpleNamespace(fetch_site_list=boom)
        out = asyncio.run(coord._async_update_data())
        self.assertIs(out, sites)


class WideningTests(unittest.TestCase):
    """30-day auto-widening when the 7-day window comes back empty."""

    def _coord(self, results):
        calls: list[tuple] = []

        class Recording(FakeClient):
            async def fetch_data(self_, site, now, *, days=7):
                calls.append(("data", days))
                return self_._ret("data", days)

            async def fetch_daily(self_, site, now, *, days=7):
                calls.append(("daily", days))
                return self_._ret("daily", days)

        coord = coordinators.AeronetDataCoordinator.__new__(
            coordinators.AeronetDataCoordinator)
        coord._products = ["AOD"]
        coord._email = ""
        coord._level = "1.5"
        coord.site = "Nowhere"
        coord.data = None
        coord._session = None
        coord._session_unused = None
        # The coordinator constructs an AeronetClient internally; inject the
        # scripted recording client instead.
        orig = coordinators.AeronetClient
        coordinators.AeronetClient = lambda *a, **k: Recording(results)
        self.addCleanup(setattr, coordinators, "AeronetClient", orig)
        coord._calls = calls
        return coord

    def test_empty_7d_retries_widened_to_30(self):
        coord = self._coord({
            ("data", 7): _data(False), ("daily", 7): _data(False),
            ("data", 30): _data(True), ("daily", 30): _data(True),
        })
        out = asyncio.run(coord._async_update_data())
        self.assertFalse(coordinators.payload_is_empty(out))
        self.assertIn(("data", 7), coord._calls)
        self.assertIn(("data", 30), coord._calls)

    def test_no_widening_when_data_present(self):
        coord = self._coord({
            ("data", 7): _data(True), ("daily", 7): _data(True),
        })
        out = asyncio.run(coord._async_update_data())
        self.assertFalse(coordinators.payload_is_empty(out))
        self.assertNotIn(("data", 30), coord._calls)

    def test_both_windows_empty_raises(self):
        coord = self._coord({
            ("data", 7): _data(False), ("daily", 7): _data(False),
            ("data", 30): _data(False), ("daily", 30): _data(False),
        })
        with self.assertRaises(coordinators.UpdateFailed) as ctx:
            asyncio.run(coord._async_update_data())
        self.assertIn("30 days", str(ctx.exception))


class SiteListLifecycleTests(unittest.TestCase):
    """v0.5.0 F1: shared site coordinators must stop polling when the last
    config entry using them is unloaded (module dict kept them alive, and
    their timers kept hitting NASA forever)."""

    def setUp(self):
        coordinators._sites_cache.clear()
        coordinators._sites_saved_at.clear()
        coordinators._sites_coordinators.clear()
        coordinators._sites_refs.clear()
        Store.data.clear()

    def _fake_hass(self):
        return types.SimpleNamespace(
            async_create_task=lambda coro: coro.close())

    def test_get_increments_and_release_shuts_down(self):
        fake = coordinators.SiteListCoordinator.__new__(
            coordinators.SiteListCoordinator)
        fake.hass = self._fake_hass()
        fake.data = None
        fake.url = URL
        fake.shutdown_calls = []

        def shutdown():
            fake.shutdown_calls.append(True)
            coordinators._sites_coordinators.pop(URL, None)
            coordinators._sites_refs.pop(URL, None)

        fake.async_shutdown = shutdown
        coordinators._sites_coordinators[URL] = fake

        # get_sites_coordinator is a pure lookup (the config flow calls it
        # too); references are taken explicitly by async_setup_entry.
        self.assertIs(coordinators.get_sites_coordinator(
            fake.hass, None, url=URL), fake)
        self.assertEqual(coordinators._sites_refs.get(URL, 0), 0)

        coordinators.hold_sites_coordinator(URL)
        self.assertEqual(coordinators._sites_refs[URL], 1)
        # A second entry sharing the same URL bumps the refcount.
        coordinators.hold_sites_coordinator(URL)
        self.assertEqual(coordinators._sites_refs[URL], 2)

        # Unloading one entry keeps it alive.
        coordinators.release_sites_coordinator(URL)
        self.assertEqual(fake.shutdown_calls, [])
        # Unloading the last one shuts polling down and forgets it.
        coordinators.release_sites_coordinator(URL)
        self.assertEqual(fake.shutdown_calls, [True])
        self.assertNotIn(URL, coordinators._sites_coordinators)

    def test_release_unknown_url_is_noop(self):
        coordinators.release_sites_coordinator("https://nope.test/x.txt")

    def test_shutdown_coordinator_is_replaced_not_reused(self):
        """A shut-down coordinator must never be handed back (its timer and
        listeners are dead after HA shutdown)."""
        dead = coordinators.SiteListCoordinator.__new__(
            coordinators.SiteListCoordinator)
        dead.hass = self._fake_hass()
        dead.data = None
        dead.is_shut_down = True
        coordinators._sites_coordinators[URL] = dead
        coordinators._sites_refs[URL] = 0

        coord = coordinators.get_sites_coordinator(
            dead.hass, None, url=URL)
        self.assertIsNot(coord, dead)


# v0.5.1: the source-grep FirstRefreshTests (asserting a string in
# __init__.py) was removed — it passed even with the wrong call order.
# Real setup/retry lifecycle behavior lives in tests/test_lifecycle.py.


class OptionsListenerRefreshTests(unittest.TestCase):
    """v0.5.0 F3: an options save with unchanged values must not trigger a
    full multi-product fetch burst; only real changes may refresh."""

    def _run(self, entry_data, entry_options, snapshot):
        import tests.ha_stubs as ha_stubs
        ha_stubs.install()
        cc_dir = os.path.join(os.path.dirname(__file__), "..",
                              "custom_components")
        if cc_dir not in sys.path:
            sys.path.insert(0, cc_dir)
        import importlib
        mod = importlib.import_module("custom_components.aeronet")
        calls = []
        coord = types.SimpleNamespace(
            products=["AOD"],
            configure=lambda **kw: calls.append(("configure", kw)),
            async_refresh=lambda: calls.append(("refresh",)) or _noop_coro(),
        )
        hass = types.SimpleNamespace(
            data={"aeronet": {"E1": {
                "data": coord, "sites_url": "u",
                "config": dict(snapshot),
            }}},
            config_entries=types.SimpleNamespace(
                async_reload=lambda eid: calls.append(("reload",))
                or _noop_coro()),
        )
        entry = types.SimpleNamespace(
            entry_id="E1", data=entry_data, options=entry_options)
        asyncio.run(mod._async_update_listener(hass, entry))
        return calls

    def test_noop_options_save_does_not_refresh(self):
        data = {"email": "", "level": "1.5", "interval_min": 60,
                "products": ["AOD"], "site": "Madrid"}
        calls = self._run(data, {}, self._snapshot())
        self.assertEqual(calls, [])

    def _snapshot(self):
        from custom_components.aeronet.const import SITE_LIST_URL
        return {"email": "", "level": "1.5", "interval_min": 60,
                "products": ["AOD"], "site_list_url": SITE_LIST_URL}

    def test_changed_level_configures_and_refreshes(self):
        data = {"email": "", "level": "2.0", "interval_min": 60,
                "products": ["AOD"]}
        calls = self._run(data, {}, self._snapshot())
        self.assertEqual(calls[0][0], "configure")
        self.assertIn(("refresh",), calls)

    def test_site_only_change_does_not_refresh_via_listener(self):
        """A station switch persists entry.data (fires this listener) but the
        select entity already refreshes through set_site: the listener must
        stay silent or every station change doubles the NASA requests."""
        data = {"email": "", "level": "1.5", "interval_min": 60,
                "products": ["AOD"], "site": "Valladolid"}
        calls = self._run(data, {}, self._snapshot())
        self.assertEqual(calls, [])

    def test_http_budget_change_configures_and_refreshes(self):
        """v0.7.2: the three new options are applied in place, so the
        failure streak and the backoff survive an options save."""
        data = {"email": "", "level": "1.5", "interval_min": 60,
                "products": ["AOD"], "request_timeout_total": 30,
                "request_timeout_connect": 5, "max_retries": 1}
        calls = self._run(data, {}, self._snapshot())
        self.assertEqual(calls[0][0], "configure")
        self.assertEqual(calls[0][1]["timeout_total"], 30)
        self.assertEqual(calls[0][1]["timeout_connect"], 5)
        self.assertEqual(calls[0][1]["max_retries"], 1)
        self.assertIn(("refresh",), calls)

    def test_absent_http_budget_keeps_defaults(self):
        """An entry created before v0.7.2 carries no budget options: they must
        reach configure() as None (integration defaults), not as zeros."""
        data = {"email": "", "level": "2.0", "interval_min": 60,
                "products": ["AOD"]}
        calls = self._run(data, {}, self._snapshot())
        self.assertEqual(calls[0][0], "configure")
        self.assertIsNone(calls[0][1]["timeout_total"])
        self.assertIsNone(calls[0][1]["timeout_connect"])
        self.assertIsNone(calls[0][1]["max_retries"])


def _noop_coro():
    async def _n():
        return None
    return _n()


class RepairIssueBehaviorTests(unittest.TestCase):
    """v0.6.0 (review M5): the repair-issue path is asserted through the
    REAL issue registry (recording stub), driven by actual failing polls —
    not by poking internal counters.

    v0.5.0 T5 originally shipped counter-only assertions; these replace
    them with registry-level behavior: a translated `api_failing` issue
    appears after FAILURE_ISSUE_THRESHOLD consecutive failed polls and is
    deleted by the next successful one.
    """

    ENTRY_ID = "E1"

    def setUp(self):
        from homeassistant.helpers import issue_registry as ir
        ir.created_issues.clear()

    def _coord(self, results):
        """__new__-built coordinator wired to a scripted failing client."""
        coord = coordinators.AeronetDataCoordinator.__new__(
            coordinators.AeronetDataCoordinator)
        coord._products = ["AOD"]
        coord._email = ""
        coord._level = "1.5"
        coord.site = "Nowhere"
        coord.data = None
        coord._session = None
        coord._entry_id = self.ENTRY_ID
        coord._consecutive_failures = 0
        coord.hass = types.SimpleNamespace()
        orig = coordinators.AeronetClient
        coordinators.AeronetClient = lambda *a, **k: FakeClient(results)
        self.addCleanup(setattr, coordinators, "AeronetClient", orig)
        return coord

    def _poll(self, coord):
        """One coordinator refresh; failures surface as UpdateFailed."""
        try:
            asyncio.run(coord._async_update_data())
            return True
        except coordinators.UpdateFailed:
            return False

    def test_three_failing_polls_create_a_translated_issue(self):
        coord = self._coord({
            ("data", 7): parsers.AeronetError("connection reset"),
            ("daily", 7): parsers.AeronetError("connection reset"),
        })
        for _ in range(coordinators.AeronetDataCoordinator.
                       FAILURE_ISSUE_THRESHOLD):
            self.assertFalse(self._poll(coord))

        from homeassistant.helpers import issue_registry as ir
        issue = ir.created_issues.get(("aeronet", coord._issue_id))
        self.assertIsNotNone(issue, "no repair issue after 3 failed polls")
        self.assertEqual(issue["translation_key"], "api_failing")
        self.assertEqual(issue["severity"], ir.IssueSeverity.WARNING)
        self.assertFalse(issue["is_fixable"])
        self.assertEqual(issue["translation_placeholders"]["site"], "Nowhere")
        self.assertIn("connection reset",
                      issue["translation_placeholders"]["error"])

    def test_transient_failures_do_not_create_an_issue(self):
        coord = self._coord({
            ("data", 7): parsers.AeronetError("connection reset"),
            ("daily", 7): parsers.AeronetError("connection reset"),
        })
        for _ in range(coordinators.AeronetDataCoordinator.
                       FAILURE_ISSUE_THRESHOLD - 1):
            self.assertFalse(self._poll(coord))
        from homeassistant.helpers import issue_registry as ir
        self.assertEqual(ir.created_issues, {})

    def test_successful_poll_deletes_the_issue(self):
        coord = self._coord({
            ("data", 7): parsers.AeronetError("connection reset"),
            ("daily", 7): parsers.AeronetError("connection reset"),
        })
        for _ in range(coordinators.AeronetDataCoordinator.
                       FAILURE_ISSUE_THRESHOLD):
            self.assertFalse(self._poll(coord))

        # NASA comes back: the next poll succeeds and clears the issue.
        coord._consecutive_failures = \
            coordinators.AeronetDataCoordinator.FAILURE_ISSUE_THRESHOLD
        coordinators.AeronetClient = \
            lambda *a, **k: FakeClient({("data", 7): _data(True),
                                        ("daily", 7): _data(True)})
        self.assertTrue(self._poll(coord))

        from homeassistant.helpers import issue_registry as ir
        self.assertNotIn(("aeronet", coord._issue_id), ir.created_issues)

    def test_issue_id_from_entry_id(self):
        coord = self._coord({})
        self.assertEqual(coord._issue_id,
                         f"api_failing_{self.ENTRY_ID}")


class BackoffScheduleTests(unittest.TestCase):
    """v0.7.2: pure backoff math (x2 per failure past the threshold, 6 h cap)."""

    def test_none_below_threshold(self):
        for failures in range(0, 3):
            self.assertIsNone(coordinators.backoff_seconds(
                3600, failures, threshold=3, cap_seconds=21600))

    def test_doubles_from_threshold(self):
        # 60-minute interval: 2 h, 4 h, then the 6 h cap.
        self.assertEqual(coordinators.backoff_seconds(
            3600, 3, threshold=3, cap_seconds=21600), 7200.0)
        self.assertEqual(coordinators.backoff_seconds(
            3600, 4, threshold=3, cap_seconds=21600), 14400.0)
        self.assertEqual(coordinators.backoff_seconds(
            3600, 5, threshold=3, cap_seconds=21600), 21600.0)
        self.assertEqual(coordinators.backoff_seconds(
            3600, 6, threshold=3, cap_seconds=21600), 21600.0)

    def test_cap_holds_for_an_endless_outage(self):
        self.assertEqual(coordinators.backoff_seconds(
            60, 10 ** 6, threshold=3, cap_seconds=21600), 21600.0)

    def test_cap_never_shortens_a_longer_configured_interval(self):
        # A 10 h configured interval is already past the 6 h cap: an outage
        # must not make polling faster than the user asked for.
        self.assertEqual(coordinators.backoff_seconds(
            36000, 3, threshold=3, cap_seconds=21600), 36000.0)


class CircuitBreakerTests(unittest.TestCase):
    """v0.7.2: consecutive failed polls back the coordinator off.

    Driven through the real ``_async_update_data`` path with a scripted
    failing client, asserting the ``retry_after`` HA receives (the effective
    poll delay) rather than internal counters.
    """

    THRESHOLD = coordinators.AeronetDataCoordinator.FAILURE_ISSUE_THRESHOLD
    FAILING = {
        ("data", 7): parsers.AeronetError(
            "request failed (host unreachable, not retried): "
            "Connection timeout to host https://aeronet.gsfc.nasa.gov/"),
        ("daily", 7): parsers.AeronetError(
            "request failed (host unreachable, not retried): "
            "Connection timeout to host https://aeronet.gsfc.nasa.gov/"),
    }
    OK = {("data", 7): _data(True), ("daily", 7): _data(True)}

    def setUp(self):
        from homeassistant.helpers import issue_registry as ir
        ir.created_issues.clear()

    def _coord(self, interval_min=60):
        coord = coordinators.AeronetDataCoordinator.__new__(
            coordinators.AeronetDataCoordinator)
        coord._products = ["AOD"]
        coord._email = ""
        coord._level = "1.5"
        coord.site = "Valladolid"
        coord.data = None
        coord._session = None
        coord._entry_id = "E1"
        coord._consecutive_failures = 0
        coord._configured_interval = dt.timedelta(minutes=interval_min)
        coord.update_interval = coord._configured_interval
        coord._timeout_total = None
        coord._timeout_connect = None
        coord._max_retries = None
        coord.hass = types.SimpleNamespace()
        self._script(coord, self.FAILING)
        return coord

    def _script(self, coord, results):
        orig = coordinators.AeronetClient
        coordinators.AeronetClient = lambda *a, **k: FakeClient(results)
        self.addCleanup(setattr, coordinators, "AeronetClient", orig)

    def _poll(self, coord):
        """One poll; returns the UpdateFailed (with retry_after) or None."""
        try:
            asyncio.run(coord._async_update_data())
        except coordinators.UpdateFailed as err:
            return err
        return None

    def test_no_backoff_below_threshold(self):
        coord = self._coord()
        for _ in range(self.THRESHOLD - 1):
            err = self._poll(coord)
            self.assertIsNotNone(err)
            self.assertIsNone(err.retry_after,
                              "a transient failure must keep the cadence")

    def test_backoff_starts_at_threshold_and_doubles(self):
        coord = self._coord()
        delays = []
        for _ in range(5):
            err = self._poll(coord)
            self.assertIsNotNone(err)
            delays.append(err.retry_after)
        # 60-minute interval: no delay, no delay, 2 h, 4 h, 6 h (capped).
        self.assertEqual(delays, [None, None, 7200.0, 14400.0, 21600.0])

    def test_backoff_is_capped(self):
        coord = self._coord()
        last = None
        for _ in range(12):
            last = self._poll(coord).retry_after
        self.assertEqual(last, 21600.0)

    def test_backoff_scales_with_the_configured_interval(self):
        coord = self._coord(interval_min=30)
        for _ in range(self.THRESHOLD - 1):
            self._poll(coord)
        self.assertEqual(self._poll(coord).retry_after, 3600.0)

    def test_first_success_restores_the_configured_interval(self):
        coord = self._coord()
        for _ in range(5):
            self._poll(coord)
        self._script(coord, self.OK)
        self.assertIsNone(self._poll(coord))
        self.assertEqual(coord._consecutive_failures, 0)
        self.assertEqual(coord.update_interval,
                         dt.timedelta(minutes=60))
        # A later failure starts a fresh streak: no backoff on the first one.
        self._script(coord, self.FAILING)
        self.assertIsNone(self._poll(coord).retry_after)

    def test_configure_updates_interval_and_http_budget(self):
        coord = self._coord()
        coord.configure(interval_min=120, timeout_total=30,
                        timeout_connect=5, max_retries=1)
        self.assertEqual(coord._configured_interval,
                         dt.timedelta(minutes=120))
        self.assertEqual(coord.update_interval, dt.timedelta(minutes=120))
        self.assertEqual(coord._timeout_total, 30)
        self.assertEqual(coord._timeout_connect, 5)
        self.assertEqual(coord._max_retries, 1)

    def test_http_budget_reaches_the_client(self):
        seen = {}

        class Recording(FakeClient):
            def __init__(self, results, kwargs):
                super().__init__(results)
                seen.update(kwargs)

        coord = self._coord()
        coord._timeout_total = 20
        coord._timeout_connect = 4
        coord._max_retries = 0
        orig = coordinators.AeronetClient
        coordinators.AeronetClient = (
            lambda *a, **k: Recording(self.OK, k))
        self.addCleanup(setattr, coordinators, "AeronetClient", orig)
        self.assertIsNone(self._poll(coord))
        self.assertEqual(seen["timeout_total"], 20)
        self.assertEqual(seen["timeout_connect"], 4)
        self.assertEqual(seen["max_retries"], 0)


class DegradedStateLoggingTests(unittest.TestCase):
    """v0.7.2: one warning per outage, one info per recovery, debug after.

    The 88 warnings in system_log came from a per-product warning on every
    poll plus HA's own transition line. These assert the integration's share.
    """

    THRESHOLD = coordinators.AeronetDataCoordinator.FAILURE_ISSUE_THRESHOLD

    def setUp(self):
        from homeassistant.helpers import issue_registry as ir
        ir.created_issues.clear()
        self.coord = coordinators.AeronetDataCoordinator.__new__(
            coordinators.AeronetDataCoordinator)
        self.coord._products = ["AOD"]
        self.coord._email = ""
        self.coord._level = "1.5"
        self.coord.site = "Valladolid"
        self.coord.data = None
        self.coord._session = None
        self.coord._entry_id = "E1"
        self.coord._consecutive_failures = 0
        self.coord._configured_interval = dt.timedelta(minutes=60)
        self.coord.update_interval = self.coord._configured_interval
        self.coord._timeout_total = None
        self.coord._timeout_connect = None
        self.coord._max_retries = None
        self.coord.hass = types.SimpleNamespace()
        self._script(CircuitBreakerTests.FAILING)

    def _script(self, results):
        orig = coordinators.AeronetClient
        coordinators.AeronetClient = lambda *a, **k: FakeClient(results)
        self.addCleanup(setattr, coordinators, "AeronetClient", orig)

    def _poll(self):
        try:
            asyncio.run(self.coord._async_update_data())
        except coordinators.UpdateFailed:
            return False
        return True

    def test_one_warning_per_outage_and_one_info_on_recovery(self):
        with self.assertLogs(coordinators._LOGGER, level="DEBUG") as cap:
            for _ in range(5):
                self.assertFalse(self._poll())
            self._script(CircuitBreakerTests.OK)
            self.assertTrue(self._poll())

        warnings = [r for r in cap.records if r.levelno == logging.WARNING]
        infos = [r for r in cap.records if r.levelno == logging.INFO]
        debugs = [r.getMessage() for r in cap.records
                  if r.levelno == logging.DEBUG]

        self.assertEqual(len(warnings), 1,
                         [r.getMessage() for r in warnings])
        self.assertIn("degraded state", warnings[0].getMessage())
        self.assertIn("Valladolid", warnings[0].getMessage())
        self.assertEqual(len(infos), 1)
        self.assertIn("recovered after 5 failed poll(s)",
                      infos[0].getMessage())
        # The per-product failure detail survives, but at debug level.
        self.assertTrue(any("product AOD fetch failed" in m for m in debugs))

    def test_second_outage_warns_again(self):
        with self.assertLogs(coordinators._LOGGER, level="DEBUG") as cap:
            self.assertFalse(self._poll())
            self._script(CircuitBreakerTests.OK)
            self.assertTrue(self._poll())
            self._script(CircuitBreakerTests.FAILING)
            self.assertFalse(self._poll())
        warnings = [r for r in cap.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 2)

    def test_issue_is_created_once_per_outage(self):
        from homeassistant.helpers import issue_registry as ir
        calls = []
        orig = ir.async_create_issue
        ir.async_create_issue = lambda *a, **k: (
            calls.append(a[2]), orig(*a, **k))
        self.addCleanup(setattr, ir, "async_create_issue", orig)
        for _ in range(self.THRESHOLD + 3):
            self.assertFalse(self._poll())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], self.coord._issue_id)


if __name__ == "__main__":
    unittest.main()
