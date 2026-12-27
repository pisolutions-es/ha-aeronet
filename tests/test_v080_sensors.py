"""Tests for v0.8.0 scientific sensors: angstrom_440_870, precipitable_water, aerosol_type."""
from __future__ import annotations

import datetime as dt
import pathlib
import types
import unittest

import tests.ha_stubs  # noqa: F401

from custom_components.aeronet import const, parsers, sensor as sensor_mod

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def _fake_coord(data, site="Valladolid", ok=True):
    return types.SimpleNamespace(
        data=data,
        site=site,
        last_update_success=ok,
        async_add_listener=lambda cb: (lambda: None),
    )


def _fake_entry(site="Valladolid", products=None):
    return types.SimpleNamespace(
        entry_id="entry_v080",
        data={
            const.CONF_SITE: site,
            const.CONF_PRODUCTS: products or [const.PRODUCT_AOD],
        },
        options={},
    )


class V080ScientificSensorTests(unittest.TestCase):
    def _valladolid_data(self):
        body = (FIXTURES / "valladolid_aod_all.csv").read_text(encoding="utf-8")
        return parsers.parse_data_csv(
            body,
            expected_site="Valladolid",
            column_sets={
                "aod": parsers.AOD_COLUMNS,
                parsers.PWV_SLOT: parsers.PWV_COLUMNS,
                parsers.ANGSTROM_SLOT: parsers.ANGSTROM_COLUMNS,
            },
            channel_families=("aod",),
        )

    def _desc(self, key: str):
        for descs in sensor_mod.PRODUCT_SENSORS.values():
            for d in descs:
                if d.key == key:
                    return d
        self.fail(f"Sensor description {key!r} not found in PRODUCT_SENSORS")

    def test_angstrom_sensor_value_and_attrs(self):
        data = self._valladolid_data()
        desc = self._desc("angstrom_440_870")
        ent = sensor_mod.AeronetSensor(_fake_coord(data), _fake_entry(), desc)
        self.assertEqual(desc.state_class, "measurement")
        self.assertEqual(desc.suggested_display_precision, 2)
        self.assertIsNone(getattr(desc, "native_unit_of_measurement", None))
        self.assertIsInstance(ent.native_value, float)
        attrs = ent.extra_state_attributes
        self.assertEqual(attrs["source"], "csv_regression")
        self.assertIn("recent_points_24h", attrs)

    def test_precipitable_water_sensor_value_unit_and_attrs(self):
        data = self._valladolid_data()
        desc = self._desc("precipitable_water")
        ent = sensor_mod.AeronetSensor(_fake_coord(data), _fake_entry(), desc)
        self.assertEqual(desc.state_class, "measurement")
        self.assertEqual(desc.native_unit_of_measurement, "cm")
        self.assertEqual(desc.suggested_display_precision, 2)
        self.assertGreater(ent.native_value, 0.0)
        attrs = ent.extra_state_attributes
        self.assertIn("recent_points_24h", attrs)
        self.assertIn("today_series", attrs)

    def test_aerosol_type_enum_sensor_dust_and_clean(self):
        desc = self._desc("aerosol_type")
        self.assertEqual(desc.device_class, "enum")
        self.assertEqual(tuple(desc.options), parsers.AEROSOL_REGIMES)

        t = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
        meta = parsers.SiteMeta("Valladolid", 41.66, -4.71, 705.0)
        dust_data = parsers.AeronetData(
            meta=meta,
            points=[parsers.AodPoint(t, 0.42, "AOD_500nm")],
            values={
                "aod": [parsers.AodPoint(t, 0.42, "AOD_500nm")],
                parsers.ANGSTROM_SLOT: [parsers.AodPoint(t, 0.35, "440-870_Angstrom_Exponent")],
            },
        )
        ent = sensor_mod.AeronetSensor(_fake_coord(dust_data), _fake_entry(), desc)
        self.assertEqual(ent.native_value, "dust")
        attrs = ent.extra_state_attributes
        self.assertTrue(attrs["dust_alert"])
        self.assertEqual(attrs["air_clarity"], "hazy")
        self.assertAlmostEqual(attrs["aod_500"], 0.42, places=4)
        self.assertAlmostEqual(attrs["angstrom_440_870"], 0.35, places=3)


if __name__ == "__main__":
    unittest.main()
