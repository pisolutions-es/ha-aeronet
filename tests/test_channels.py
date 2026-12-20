"""v0.4.0 multispectral-channel tests (TDD RED first).

Covers:
- parser keeps EVERY wavelength column of a product family (real Valladolid
  multi-channel fixture: AOD_340nm..AOD_1640nm, -999 skipped, AOD_Empty
  placeholder columns ignored);
- channel detection helpers (dynamic discovery, sorting, options filter);
- config-entry migration v2 -> v3 (version bump; channels live in options);
- entity surface: one description per channel family/channel, the 16 KiB
  attribute budget rule (drop recent_points_24h, then today_series, flag
  series_limited) and channel visibility filtering.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import types
import unittest

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "custom_components"),
)
from tests.ha_stubs import install as _install_ha_stubs  # noqa: E402

_install_ha_stubs()

from custom_components.aeronet import parsers  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture(name: str) -> str:
    with open(os.path.join(FIXTURES, name), encoding="utf-8", errors="replace") as f:
        return f.read()


def _run(coro):
    return asyncio.run(coro)


class TestParserKeepsAllChannels(unittest.TestCase):
    def setUp(self):
        self.body = fixture("valladolid_aod_all.csv")
        self.data = parsers.parse_data_csv(
            self.body,
            expected_site="Valladolid",
            column_sets={"aod": parsers.AOD_COLUMNS},
            channel_families=("aod",),
        )

    def test_main_slot_unchanged(self):
        # The preferred-column main slot must still exist (no dashboard break).
        self.assertTrue(self.data.points)
        self.assertTrue(all(p.wavelength.startswith("AOD_") for p in self.data.points))

    def test_every_wavelength_channel_kept(self):
        # Real Valladolid payload carries AOD_340nm .. AOD_1640nm.
        for nm in (340, 380, 440, 443, 490, 500, 510, 531, 532, 551, 555,
                   560, 620, 667, 675, 779, 865, 870, 1020, 1640):
            self.assertIn(f"aod_{nm}nm", self.data.values,
                          f"channel aod_{nm}nm missing from parsed values")

    def test_placeholder_columns_not_channels(self):
        # 'AOD_Empty' columns carry no wavelength and must never become channels.
        self.assertFalse([k for k in self.data.values if "empty" in k.lower()])
        self.assertNotIn("aod_empty", self.data.values)

    def test_channel_values_match_raw_columns(self):
        # Cross-check one channel against the raw CSV first data row.
        lines = self.body.splitlines()
        header_idx = next(
            i for i, line in enumerate(lines) if line.startswith("AERONET_Site,Date")
        )
        header = lines[header_idx].split(",")
        col = header.index("AOD_1020nm")
        raw = float(lines[header_idx + 1].split(",")[col])
        first = self.data.values["aod_1020nm"][0]
        self.assertAlmostEqual(first.aod, round(raw, 6), places=5)

    def test_no_nodata_values_in_channels(self):
        for key, series in self.data.values.items():
            if key.startswith("aod_"):
                self.assertTrue(all(p.aod >= 0 for p in series), key)

    def test_main_channel_recorded_in_extras(self):
        # Which channel the main sensor reads (so channel entities skip the
        # duplicate and channels_latest includes it explicitly).
        self.assertEqual(
            self.data.meta.extras.get("main_channel_aod"), "aod_500nm"
        )

    def test_without_family_only_main_slot(self):
        legacy = parsers.parse_data_csv(
            self.body, expected_site="Valladolid",
            column_sets={"aod": parsers.AOD_COLUMNS},
        )
        self.assertEqual(list(legacy.values), ["aod"])

    def test_ssa_prefers_440nm_over_500nm(self):
        # v0.7.3 (review F4): README documents 440 nm as the preferred SSA
        # wavelength; SSA_COLUMNS used to try 500/550 nm first.
        body = (
            "AERONET_Site,Date_(dd:mm:yyyy),Time_(hh:mm:ss),"
            "Single_Scattering_Albedo[500nm],"
            "Single_Scattering_Albedo[440nm]\n"
            "Valladolid,10:09:2026,09:00:00,0.90,0.80\n"
        )
        data = parsers.parse_data_csv(
            body, expected_site="Valladolid",
            column_sets={parsers.SSA_SLOT: parsers.SSA_COLUMNS},
            channel_families=("ssa",),
        )
        self.assertEqual(data.points[0].wavelength,
                         "Single_Scattering_Albedo[440nm]")
        self.assertAlmostEqual(data.points[0].aod, 0.80)
        self.assertEqual(data.meta.extras.get("main_channel_ssa"),
                         "ssa_440nm")
        self.assertIn("ssa_500nm", data.values)

    def test_ssa_channels(self):
        data = parsers.parse_data_csv(
            fixture("valladolid_ssa.csv"),
            expected_site="Valladolid",
            column_sets={parsers.SSA_SLOT: parsers.SSA_COLUMNS},
            channel_families=("ssa",),
        )
        for nm in (440, 675, 870, 1020):
            self.assertIn(f"ssa_{nm}nm", data.values)
        self.assertEqual(data.meta.extras.get("main_channel_ssa"), "ssa_440nm")


class TestChannelHelpers(unittest.TestCase):
    def setUp(self):
        self.data = parsers.parse_data_csv(
            fixture("valladolid_aod_all.csv"),
            expected_site="Valladolid",
            column_sets={"aod": parsers.AOD_COLUMNS},
            channel_families=("aod",),
        )

    def test_detect_sorted_by_wavelength(self):
        ch = parsers.detect_channels(self.data)
        # The truncated fixture carries valid data in 8 wavelengths; the rest
        # are all -999 and must NOT be detected (dynamic, data-driven list).
        self.assertGreaterEqual(len(ch), 8)
        nms = [parsers.channel_nm(c) for c in ch]
        self.assertEqual(nms, sorted(nms))
        self.assertEqual(ch[0], "aod_340nm")
        self.assertIn("aod_500nm", ch)

    def test_channel_nm_parses_id(self):
        self.assertEqual(parsers.channel_nm("aod_1640nm"), 1640)
        self.assertEqual(parsers.channel_nm("ssa_870nm"), 870)

    def test_active_channels_all_by_default(self):
        detected = parsers.detect_channels(self.data)
        self.assertEqual(parsers.active_channels(detected, None), detected)
        self.assertEqual(parsers.active_channels(detected, []), detected)

    def test_active_channels_filters_configured(self):
        detected = parsers.detect_channels(self.data)
        chosen = ["aod_340nm", "aod_500nm", "aod_1640nm"]
        self.assertEqual(parsers.active_channels(detected, chosen), chosen)
        # configured-but-absent channels are dropped, order follows detection
        self.assertEqual(
            parsers.active_channels(detected, ["aod_999nm", "aod_440nm"]),
            ["aod_440nm"],
        )

    def test_channel_label(self):
        self.assertEqual(parsers.channel_label("aod_1640nm"), "AOD 1640nm")
        self.assertEqual(parsers.channel_label("ssa_440nm"), "SSA 440nm")


class TestMigrationV2ToV3(unittest.TestCase):
    def _handler(self):
        import custom_components.aeronet as integration_module
        return integration_module.async_migrate_entry

    def test_entry_version_is_3(self):
        from custom_components.aeronet import const
        self.assertEqual(const.ENTRY_VERSION, 3)

    def test_v2_entry_upgraded_in_place(self):
        from tests.test_migration import FakeEntry, FakeHass  # reuse stubs
        migrate = self._handler()
        entry = FakeEntry(2, {"email": "", "level": "1.5", "site": "Valladolid",
                              "products": ["AOD"], "interval_min": 60})
        hass = FakeHass()
        ok = _run(migrate(hass, entry))
        self.assertTrue(ok)
        self.assertEqual(entry.version, 3)
        # products survive; no channel data is injected into entry.data
        self.assertEqual(entry.data["products"], ["AOD"])
        self.assertNotIn("channels", entry.data)

    def test_v1_entry_reaches_3(self):
        from tests.test_migration import FakeEntry, FakeHass
        migrate = self._handler()
        entry = FakeEntry(1, {"email": "", "level": "1.5", "site": "Madrid",
                              "interval_min": 60})
        hass = FakeHass()
        ok = _run(migrate(hass, entry))
        self.assertTrue(ok)
        self.assertEqual(entry.version, 3)
        self.assertEqual(entry.data["products"], ["AOD"])

    def test_current_version_is_noop(self):
        from tests.test_migration import FakeEntry, FakeHass
        migrate = self._handler()
        entry = FakeEntry(3, {"site": "Valladolid", "products": ["AOD"]})
        hass = FakeHass()
        ok = _run(migrate(hass, entry))
        self.assertTrue(ok)
        self.assertEqual(hass.updates, [])


class TestChannelEntitySurface(unittest.TestCase):
    def test_description_factory(self):
        from custom_components.aeronet import sensor as sm
        d = sm.channel_description("aod_340nm")
        self.assertEqual(d.key, "aod_340nm")
        self.assertEqual(d.name, "AOD 340nm")
        self.assertEqual(
            d.state_class.value if hasattr(d.state_class, "value") else d.state_class,
            "measurement",
        )
        # AOD is dimensionless: NO device class (v0.3.1 lat/lon lesson).
        self.assertIsNone(getattr(d, "device_class", None))
        # Visible entity, not diagnostic.
        self.assertIsNone(getattr(d, "entity_category", None))

    def test_series_attr_budget_rule(self):
        from custom_components.aeronet import sensor as sm
        # A tiny series keeps both graphs.
        small = [["2026-09-17T08:00:00+00:00", 0.05]]
        attrs = sm.channel_series_attrs(small, small)
        self.assertIn("today_series", attrs)
        self.assertIn("recent_points_24h", attrs)
        self.assertNotIn("series_limited", attrs)
        # A giant series must stay under the recorder's 16 KiB attribute cap.
        # v0.7.0 (M5): series are decimated (kept, coarser) instead of being
        # dropped outright, and the trim is flagged with series_limited.
        big = [[f"2026-09-{d:02d}T{h:02d}:00:00+00:00", 0.04321]
               for d in range(1, 29) for h in range(24)]
        attrs = sm.channel_series_attrs(big, big)
        blob = json.dumps(attrs)
        self.assertLess(len(blob.encode("utf-8")), 16384)
        self.assertTrue(attrs.get("series_limited"))
        self.assertIn("recent_points_24h", attrs)
        self.assertIn("today_series", attrs)
        self.assertLess(len(attrs["recent_points_24h"]), len(big))
        self.assertLess(len(attrs["today_series"]), len(big))
        # Decimation must keep chronological order.
        times = [iso for iso, _ in attrs["recent_points_24h"]]
        self.assertEqual(times, sorted(times))

    def test_main_aod_attrs_honour_the_budget(self):
        """v0.5.0 F5: the MAIN aod sensor carried its series WITHOUT the
        budget the channel sensors got — a dense station's 7-day points blow
        past the recorder's 16 KiB cap and the state is silently dropped.

        v0.7.0 (M5): the series are decimated instead of being dropped, and
        the 24 h window is anchored on *now*, so the payload is built
        around the current time.
        """
        import datetime as dt
        from custom_components.aeronet import sensor as sm
        from custom_components.aeronet.parsers import AeronetData, SiteMeta, AodPoint
        data = AeronetData(meta=SiteMeta(name="Madrid", latitude=1,
                                         longitude=2, elevation=3))
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        base = now - dt.timedelta(minutes=9900)
        # ~6.9 days at 1-minute cadence: ~1.4k points inside the last 24 h,
        # far past 16 KiB.
        data.points = [AodPoint(time=base + dt.timedelta(minutes=i),
                                aod=0.1234, wavelength="AOD_500nm")
                       for i in range(9900)]
        data.values = {"aod": data.points}

        coord = types.SimpleNamespace(
            data=data, site="Madrid", last_update_success=True)
        entry = types.SimpleNamespace(entry_id="E1", data={}, options={})
        desc = next(d for d in sm.SENSORS if d.key == "aod")
        ent = sm.AeronetSensor(coord, entry, desc)
        attrs = ent.extra_state_attributes
        self.assertIsNotNone(attrs)
        blob = json.dumps(attrs)
        self.assertLess(
            len(blob.encode("utf-8")), 16384,
            "main aod sensor attributes must stay under the recorder cap")
        self.assertTrue(attrs.get("series_limited"))
        # M5: decimated, not deleted — a chart still has a curve to draw.
        self.assertIn("recent_points_24h", attrs)
        self.assertIn("today_series", attrs)
        self.assertLessEqual(len(attrs["recent_points_24h"]), 512)
        self.assertLessEqual(len(attrs["today_series"]), 512)
        # decimation keeps chronological order
        times = [iso for iso, _ in attrs["recent_points_24h"]]
        self.assertEqual(times, sorted(times))
        # compact attrs survive: the spectrum map and per-day means are kept
        self.assertIn("channels_latest", attrs)
        self.assertIn("daily_mean_aod", attrs)


class TestOptionsFlowChannelSemantics(unittest.TestCase):
    """v0.5.1 (M1): the options flow must not freeze the channel set on the
    first save nor turn an untouched save into a reload + fetch burst.

    Real behavior: the dialog is opened (schema), the exact payload an
    untouched dialog submits is saved, and the resulting options data is
    asserted. No source grepping.
    """

    def _data_with_channels(self):
        import datetime as dt
        pt = parsers.AodPoint(
            time=dt.datetime(2026, 9, 16, tzinfo=dt.timezone.utc),
            aod=0.1, wavelength="AOD_500nm")
        data = parsers.AeronetData(
            meta=parsers.SiteMeta(name="Valladolid", latitude=1, longitude=2,
                                  elevation=3))
        data.values = {
            "aod": [pt], "aod_340nm": [pt], "aod_440nm": [pt],
            "aod_500nm": [pt],
        }
        return data

    def _flow(self, data=None, options=None, coord_data=None):
        from custom_components.aeronet import config_flow
        entry = types.SimpleNamespace(
            entry_id="E1", data=dict(data or {}), options=dict(options or {}))
        flow = config_flow.AeronetOptionsFlow(entry)
        # hass.data shaped like the integration store; coord_data=None means
        # "no successful poll yet" (empty channel options).
        flow.hass = types.SimpleNamespace(data={
            "aeronet": {"E1": {"data": types.SimpleNamespace(data=coord_data)}}
        } if coord_data is not None else {})
        return flow

    def _schema_fields(self, flow):
        result = asyncio.run(flow.async_step_init(None))
        fields = {f.key: f for f in result["data_schema"] if f.key}
        return result, fields

    def _untouched_submit(self, flow):
        """Submit the dialog with every field left at its default."""
        _, fields = self._schema_fields(flow)
        user_input = {k: f.default for k, f in fields.items()}
        return asyncio.run(flow.async_step_init(user_input))

    def test_dialog_prefills_sentinel_not_detected_channels(self):
        """An entry with no explicit channels must NOT open preselected with
        every currently-detected channel (that froze the set on save). The
        sentinel is offered first, detected channels stay selectable."""
        flow = self._flow(coord_data=self._data_with_channels())
        result, fields = self._schema_fields(flow)
        ch_desc = fields["channels"]
        self.assertEqual(ch_desc.default, [""])
        selector = result["data_schema"][ch_desc]
        options = [o["value"] for o in selector.config.options]
        self.assertEqual(options[0], "")
        self.assertIn("aod_340nm", options)
        self.assertIn("aod_500nm", options)

    def test_untouched_save_writes_no_channels(self):
        """Saving the opened dialog without touching anything must keep
        CONF_CHANNELS absent (absent = all detected, the shipped default)."""
        flow = self._flow(coord_data=self._data_with_channels())
        result = self._untouched_submit(flow)
        self.assertEqual(result["type"], "create_entry")
        self.assertNotIn("channels", result["data"])

    def test_no_poll_yet_untouched_save_writes_no_channels(self):
        flow = self._flow()
        result = self._untouched_submit(flow)
        self.assertNotIn("channels", result["data"])

    def test_explicit_selection_saved_unchanged_stays_explicit(self):
        flow = self._flow(options={"channels": ["aod_340nm"]})
        result = self._untouched_submit(flow)
        self.assertEqual(result["data"]["channels"], ["aod_340nm"])

    def test_sentinel_selection_normalizes_to_all(self):
        from custom_components.aeronet import config_flow
        # Selecting only the sentinel = back to "all channels".
        saved = config_flow._normalize_saved({"channels": [""]})
        self.assertNotIn("channels", saved)
        # Mixed sentinel + explicit: sentinel dropped, explicit kept.
        saved = config_flow._normalize_saved(
            {"channels": ["", "aod_340nm"]})
        self.assertEqual(saved["channels"], ["aod_340nm"])
        # Empty selection = all channels.
        saved = config_flow._normalize_saved({"channels": []})
        self.assertNotIn("channels", saved)

    def test_listener_noop_save_does_not_reload(self):
        """End to end: an options payload exactly like the untouched dialog
        produces must not reload the entry (no fetch burst)."""
        import asyncio
        from custom_components.aeronet import _async_update_listener
        from custom_components.aeronet import const

        calls = []

        async def _noop():
            return None

        coord = types.SimpleNamespace(
            configure=lambda **kw: calls.append("configure"),
            async_refresh=lambda: calls.append("refresh") or _noop(),
        )
        snapshot = {
            "email": "", "level": "1.5", "interval_min": 60,
            "products": ["AOD"], "channels": [],
            "site_list_url": const.SITE_LIST_URL,
        }
        hass = types.SimpleNamespace(
            data={"aeronet": {"E1": {"data": coord, "config": snapshot}}},
            config_entries=types.SimpleNamespace(
                async_reload=lambda eid: calls.append("reload") or _noop()),
        )
        # Untouched-dialog payload: every scalar unchanged, channels absent.
        entry = types.SimpleNamespace(entry_id="E1", data={
            "email": "", "level": "1.5", "interval_min": 60,
            "products": ["AOD"], "site": "Madrid",
        }, options={})
        asyncio.run(_async_update_listener(hass, entry))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
