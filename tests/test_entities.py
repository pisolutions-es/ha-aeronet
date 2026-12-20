"""Entity behavior tests (v0.6.0, review m4 + M5).

Real entity instances (not source greps): device info must follow the
entry's stored station across select-driven switches, and the select's
option list must map the current station through the same dedupe logic
as the dropdown names.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import sys
import types
import unittest

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "custom_components"),
)

from tests.ha_stubs import install as _install_ha_stubs  # noqa: E402

_install_ha_stubs()

from custom_components.aeronet import sensor as sensor_mod  # noqa: E402
from custom_components.aeronet import select as select_mod  # noqa: E402
from custom_components.aeronet import parsers  # noqa: E402


class FakeEntry:
    def __init__(self, entry_id="E1", data=None, options=None):
        self.entry_id = entry_id
        self.data = dict(data or {})
        self.options = dict(options or {})

    def async_update_entry_data(self, data):
        self.data = {**self.data, **data}


class FakeDataCoord:
    def __init__(self, site="Old"):
        self.site = site

    async def set_site(self, site):
        self.site = site


class _FakeTask:
    def __init__(self, coro):
        self.coro = coro
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        self.coro.close()

    def done(self):
        return False


class _FakeConfigEntries:
    def async_update_entry(self, entry, *, data=None, title=None):
        if data:
            entry.data = {**entry.data, **data}


class _FakeSelectHass:
    def __init__(self):
        self.config_entries = _FakeConfigEntries()
        self.created_tasks = []

    def async_create_task(self, coro):
        task = _FakeTask(coro)
        self.created_tasks.append(task)
        return task


def _point(minute: int, aod: float = 0.2) -> parsers.AodPoint:
    return parsers.AodPoint(
        time=dt.datetime(2026, 10, 2, 12, minute, tzinfo=dt.timezone.utc),
        aod=aod, wavelength="AOD_500nm")


class DeviceNameFollowsEntryTests(unittest.TestCase):
    """m4: the device name is computed from entry.data, not a constructor
    snapshot — a station switch updates entry.data without a reload."""

    def _sensor(self, coord_site="Old", entry_site="Old"):
        coord = types.SimpleNamespace(
            data=None, last_update_success=True, site=coord_site)
        entry = FakeEntry(data={"site": entry_site})
        desc = sensor_mod.SENSORS[0]  # "aod"
        return sensor_mod.AeronetSensor(coord, entry, desc), coord, entry

    def test_device_name_reflects_entry_station(self):
        ent, _coord, _entry = self._sensor(coord_site="Old",
                                           entry_site="Barajas")
        self.assertEqual(ent.device_info["name"], "AERONET · Barajas")

    def test_device_name_follows_a_station_switch(self):
        ent, coord, entry = self._sensor(coord_site="Old", entry_site="Old")
        self.assertEqual(ent.device_info["name"], "AERONET · Old")
        # Station switch (select): entry.data is persisted, no reload.
        entry.data = {**entry.data, "site": "Valladolid"}
        coord.site = "Valladolid"
        self.assertEqual(ent.device_info["name"], "AERONET · Valladolid")

    def test_channel_sensor_device_name_follows_entry_station(self):
        coord = types.SimpleNamespace(
            data=None, last_update_success=True, site="Old")
        entry = FakeEntry(data={"site": "Old"})
        ent = sensor_mod.AeronetChannelSensor(coord, entry, "aod_340nm")
        entry.data = {**entry.data, "site": "Madrid"}
        self.assertEqual(ent.device_info["name"], "AERONET · Madrid")


class SelectOptionsDedupeTests(unittest.TestCase):
    """m4: the current station must not be appended next to its own
    coordinate-suffixed duplicate-name variants."""

    def _entity(self, sites, coord_site):
        coord = FakeDataCoord(site=coord_site)
        sites_coord = types.SimpleNamespace(data=sites)
        entry = FakeEntry(data={"site": coord_site})
        return select_mod.AeronetSiteSelect(coord, sites_coord, entry)

    def test_current_appended_when_missing(self):
        sites = [parsers.Site(name="Madrid", longitude=1.0, latitude=2.0,
                              elevation=0.0)]
        ent = self._entity(sites, coord_site="Barajas")
        self.assertIn("Barajas", ent.options)

    def test_current_not_duplicated_next_to_suffixed_variant(self):
        # Two genuinely different stations share the name "Twin" ->
        # dedupe_display_names emits coordinate-suffixed labels only.
        sites = [
            parsers.Site(name="Twin", longitude=1.0, latitude=2.0,
                         elevation=0.0),
            parsers.Site(name="Twin", longitude=3.0, latitude=4.0,
                         elevation=0.0),
        ]
        ent = self._entity(sites, coord_site="Twin")
        self.assertNotIn("Twin", ent.options)
        self.assertEqual([o for o in ent.options if o.startswith("Twin")],
                         ["Twin (2.00,1.00)", "Twin (4.00,3.00)"])

    def test_plain_current_stays_listed_once(self):
        sites = [parsers.Site(name="Madrid", longitude=1.0, latitude=2.0,
                              elevation=0.0)]
        ent = self._entity(sites, coord_site="Madrid")
        self.assertEqual(ent.options.count("Madrid"), 1)

    def test_current_option_is_one_of_the_options_for_duplicate_names(self):
        # v0.7.3 (review F7): duplicate names are only listed with a
        # coordinate suffix, so the state must be the matching display label.
        sites = [
            parsers.Site(name="Twin", longitude=1.0, latitude=2.0,
                         elevation=0.0),
            parsers.Site(name="Twin", longitude=3.0, latitude=4.0,
                         elevation=0.0),
        ]
        ent = self._entity(sites, coord_site="Twin")
        self.assertIn(ent._attr_current_option, ent.options)

    def test_select_option_keeps_the_display_label_in_state(self):
        sites = [
            parsers.Site(name="Twin", longitude=1.0, latitude=2.0,
                         elevation=0.0),
            parsers.Site(name="Twin", longitude=3.0, latitude=4.0,
                         elevation=0.0),
        ]
        ent = self._entity(sites, coord_site="Madrid")
        ent.hass = _FakeSelectHass()
        asyncio.run(ent.async_select_option("Twin (2.00,1.00)"))
        self.assertEqual(ent._attr_current_option, "Twin (2.00,1.00)")
        self.assertIn(ent._attr_current_option, ent.options)
        self.assertEqual(ent._entry.data["site"], "Twin")
        for task in ent.hass.created_tasks:
            task.coro.close()

    def test_options_cache_invalidates_when_current_station_changes(self):
        sites = [parsers.Site(name="Madrid", longitude=1.0, latitude=2.0,
                              elevation=0.0)]
        ent = self._entity(sites, coord_site="Madrid")
        self.assertIn("Madrid", ent.options)
        ent._data_coord.site = "Barajas"
        self.assertIn("Barajas", ent.options)


class SensorStateTests(unittest.TestCase):
    """M5 follow-up: native_value/attributes read real coordinator data."""

    def _sensor_with_data(self, key):
        data = parsers.AeronetData(
            meta=parsers.SiteMeta(name="X", latitude=1, longitude=2,
                                  elevation=3))
        data.points = [_point(0, 0.1), _point(30, 0.3)]
        data.values = {"aod": list(data.points)}
        coord = types.SimpleNamespace(
            data=data, last_update_success=True, site="X")
        desc = next(d for d in sensor_mod.SENSORS if d.key == key)
        return sensor_mod.AeronetSensor(coord, FakeEntry(data={"site": "X"}),
                                        desc)

    def test_aod_native_value_is_latest_point(self):
        ent = self._sensor_with_data("aod")
        self.assertEqual(ent.native_value, 0.3)

    def test_last_data_is_latest_timestamp(self):
        ent = self._sensor_with_data("last_data")
        self.assertEqual(ent.native_value, _point(30).time)

    def test_last_data_falls_back_to_product_series_without_aod(self):
        # v0.7.3 (review F3): product-only payloads have no AOD points;
        # last_data still reports the latest non-daily measurement.
        now = dt.datetime.now(dt.timezone.utc)
        data = parsers.AeronetData(
            meta=parsers.SiteMeta(name="X", latitude=1, longitude=2,
                                  elevation=3))
        data.points = []
        data.values = {
            "aod_daily": [parsers.AodPoint(time=now, aod=0.1,
                                           wavelength="AOD_500nm")],
            "sda_fine": [parsers.AodPoint(
                time=now - dt.timedelta(hours=1), aod=0.08,
                wavelength="Fine_Mode_AOD_500nm[tau_f]")],
        }
        coord = types.SimpleNamespace(
            data=data, last_update_success=True, site="X")
        desc = next(d for d in sensor_mod.SENSORS if d.key == "last_data")
        ent = sensor_mod.AeronetSensor(coord, FakeEntry(data={"site": "X"}),
                                       desc)
        self.assertEqual(ent.native_value, now - dt.timedelta(hours=1))


class SdaSeriesAttributeTests(unittest.TestCase):
    """v0.7.3 (review F2): the SDA *_series_24h attributes must hold the
    last 24 h, not the whole 7/30-day payload, and the coarse sensor must
    read its fine_mode_fraction at its own latest point time."""

    def _sensor(self, key, values, extras=None):
        data = parsers.AeronetData(
            meta=parsers.SiteMeta(name="X", latitude=1, longitude=2,
                                  elevation=3, extras=extras or {}))
        data.values = values
        data.points = values.get("aod", [])
        coord = types.SimpleNamespace(
            data=data, last_update_success=True, site="X")
        desc = next(d for descs in sensor_mod.PRODUCT_SENSORS.values()
                    for d in descs if d.key == key)
        return sensor_mod.AeronetSensor(coord, FakeEntry(data={"site": "X"}),
                                        desc)

    def test_sda_series_attribute_is_windowed_to_24h(self):
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        old = now - dt.timedelta(hours=48)
        fresh = now - dt.timedelta(hours=2)
        values = {"sda_fine": [
            parsers.AodPoint(time=old, aod=0.05, wavelength="Fine"),
            parsers.AodPoint(time=fresh, aod=0.08, wavelength="Fine"),
        ]}
        ent = self._sensor("sda_fine", values)
        series = ent.extra_state_attributes["sda_fine_series_24h"]
        self.assertEqual([iso for iso, _ in series],
                         [fresh.isoformat()])
        self.assertEqual(ent.native_value, 0.08)

    def test_stale_sda_series_attribute_is_empty(self):
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=48)
        values = {"sda_fine": [
            parsers.AodPoint(time=old, aod=0.05, wavelength="Fine"),
        ]}
        ent = self._sensor("sda_fine", values)
        self.assertEqual(ent.extra_state_attributes["sda_fine_series_24h"],
                         [])
        self.assertIsNone(ent.native_value)

    def test_coarse_sensor_reads_fraction_at_its_own_point(self):
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        t_fine = now - dt.timedelta(hours=3)
        t_coarse = now - dt.timedelta(hours=1)
        values = {
            "sda_fine": [parsers.AodPoint(time=t_fine, aod=0.08,
                                          wavelength="Fine")],
            "sda_coarse": [parsers.AodPoint(time=t_coarse, aod=0.12,
                                            wavelength="Coarse")],
        }
        extras = {"fine_mode_fraction": {
            t_fine.isoformat(): 0.5,
            t_coarse.isoformat(): 0.9,
        }}
        ent = self._sensor("sda_coarse", values, extras=extras)
        self.assertEqual(ent.extra_state_attributes["fine_mode_fraction"],
                         0.9)
        self.assertEqual(ent.native_value, 0.12)


class Aod24hWindowAttributeTests(unittest.TestCase):
    """M4: the aod_24h sensor's attributes expose the window the mean
    was computed from (fresh vs last_day_with_data)."""

    def _sensor(self, points):
        data = parsers.AeronetData(
            meta=parsers.SiteMeta(name="X", latitude=1, longitude=2,
                                  elevation=3))
        data.points = list(points)
        data.values = {"aod": list(data.points)}
        coord = types.SimpleNamespace(
            data=data, last_update_success=True, site="X")
        desc = next(d for d in sensor_mod.SENSORS if d.key == "aod_24h")
        return sensor_mod.AeronetSensor(coord, FakeEntry(data={"site": "X"}),
                                        desc)

    def test_fresh_points_report_last_24h_window(self):
        now = dt.datetime.now(dt.timezone.utc)
        fresh = now - dt.timedelta(hours=2)
        ent = self._sensor([
            parsers.AodPoint(time=fresh, aod=0.2, wavelength="AOD_500nm")])
        self.assertEqual(ent.extra_state_attributes,
                         {"window": "last_24h", "point_count": 1})

    def test_stale_points_report_the_day_they_come_from(self):
        ent = self._sensor([
            parsers.AodPoint(
                time=dt.datetime(2026, 9, 10, 9, tzinfo=dt.timezone.utc),
                aod=0.1, wavelength="AOD_500nm"),
            parsers.AodPoint(
                time=dt.datetime(2026, 9, 10, 15, tzinfo=dt.timezone.utc),
                aod=0.3, wavelength="AOD_500nm"),
        ])
        attrs = ent.extra_state_attributes
        self.assertEqual(attrs["window"], "last_day_with_data")
        self.assertEqual(attrs["window_date"], "2026-09-10")
        # The mean value itself is still the best available estimate.
        self.assertEqual(ent.native_value, 0.2)


if __name__ == "__main__":
    unittest.main()
