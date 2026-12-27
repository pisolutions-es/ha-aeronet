"""Tests for v0.8.0 scientific parsing, aerosol classification, and AOD extras."""
from __future__ import annotations

import asyncio
import datetime as dt
import pathlib
import unittest

import tests.ha_stubs  # noqa: F401 - installs HA stubs before integration imports

from custom_components.aeronet import client as client_mod
from custom_components.aeronet import parsers

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


class _FakeResp:
    def __init__(self, text: str, status: int = 200):
        self.status = status
        self._text = text
        self.headers = {}

    def raise_for_status(self):
        return None

    async def text(self, errors="replace"):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    @property
    def content(self):
        data = self._text.encode("utf-8")

        class _Stream:
            def __init__(self):
                self._done = False

            async def iter_chunked(self, n):
                if not self._done:
                    self._done = True
                    yield data

        return _Stream()


class _FakeSession:
    def __init__(self, body: str):
        self._body = body

    def get(self, url, **kwargs):
        return _FakeResp(self._body)


class ScientificParsingTests(unittest.TestCase):
    def test_valladolid_fixture_parses_pwv_and_angstrom(self):
        body = (FIXTURES / "valladolid_aod_all.csv").read_text(encoding="utf-8")
        data = parsers.parse_data_csv(
            body,
            expected_site="Valladolid",
            column_sets={
                "aod": parsers.AOD_COLUMNS,
                parsers.PWV_SLOT: parsers.PWV_COLUMNS,
                parsers.ANGSTROM_SLOT: parsers.ANGSTROM_COLUMNS,
            },
            channel_families=("aod",),
        )
        pwv = data.values.get(parsers.PWV_SLOT)
        ang = data.values.get(parsers.ANGSTROM_SLOT)
        self.assertTrue(pwv, "Expected Precipitable_Water(cm) series")
        self.assertTrue(ang, "Expected 440-870_Angstrom_Exponent series")
        self.assertGreater(pwv[-1].aod, 0.0)
        self.assertLess(pwv[-1].aod, 10.0)
        self.assertEqual(pwv[-1].wavelength, "Precipitable_Water(cm)")
        self.assertEqual(ang[-1].wavelength, "440-870_Angstrom_Exponent")
        # Channel discovery must ignore non-wavelength slots.
        channels = parsers.detect_channels(data)
        self.assertNotIn(parsers.PWV_SLOT, channels)
        self.assertNotIn(parsers.ANGSTROM_SLOT, channels)

    def test_angstrom_allows_small_negative_but_skips_nodata_sentinel(self):
        csv_body = "\n".join([
            "AERONET Version 3",
            "AERONET_Site,Date(dd:mm:yyyy),Time(hh:mm:ss),AOD_500nm,Precipitable_Water(cm),440-870_Angstrom_Exponent,Site_Latitude(Degrees),Site_Longitude(Degrees),Site_Elevation(m)",
            "Valladolid,26:12:2026,10:00:00,0.25,1.20,-0.12,41.66,-4.71,705",
            "Valladolid,26:12:2026,11:00:00,0.30,-999.0,-999.0,41.66,-4.71,705",
            "Valladolid,26:12:2026,12:00:00,0.28,1.15,NaN,41.66,-4.71,705",
        ])
        data = parsers.parse_data_csv(
            csv_body,
            expected_site="Valladolid",
            column_sets={
                "aod": parsers.AOD_COLUMNS,
                parsers.PWV_SLOT: parsers.PWV_COLUMNS,
                parsers.ANGSTROM_SLOT: parsers.ANGSTROM_COLUMNS,
            },
        )
        self.assertEqual(len(data.values[parsers.ANGSTROM_SLOT]), 1)
        self.assertAlmostEqual(data.values[parsers.ANGSTROM_SLOT][0].aod, -0.12, places=3)
        self.assertEqual(len(data.values[parsers.PWV_SLOT]), 2)

    def test_angstrom_value_prefers_csv_regression_with_two_wavelength_fallback(self):
        t = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
        meta = parsers.SiteMeta("Valladolid", 41.66, -4.71, 705.0)
        with_csv = parsers.AeronetData(
            meta=meta,
            points=[parsers.AodPoint(t, 0.06, "AOD_500nm")],
            values={
                "aod": [parsers.AodPoint(t, 0.06, "AOD_500nm")],
                "aod_440nm": [parsers.AodPoint(t, 0.08, "AOD_440nm")],
                "aod_870nm": [parsers.AodPoint(t, 0.03, "AOD_870nm")],
                parsers.ANGSTROM_SLOT: [parsers.AodPoint(t, 1.234, "440-870_Angstrom_Exponent")],
            },
        )
        val, src = parsers.angstrom_440_870_value(with_csv)
        self.assertEqual(src, "csv_regression")
        self.assertAlmostEqual(val, 1.234, places=3)

        without_csv = parsers.AeronetData(
            meta=meta,
            points=[parsers.AodPoint(t, 0.06, "AOD_500nm")],
            values={
                "aod": [parsers.AodPoint(t, 0.06, "AOD_500nm")],
                "aod_440nm": [parsers.AodPoint(t, 0.08, "AOD_440nm")],
                "aod_870nm": [parsers.AodPoint(t, 0.03, "AOD_870nm")],
            },
        )
        val2, src2 = parsers.angstrom_440_870_value(without_csv)
        self.assertEqual(src2, "two_wavelength")
        self.assertEqual(val2, parsers.angstrom_440_870(without_csv))

    def test_classify_aerosol_regimes_and_dust_alert(self):
        t = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
        meta = parsers.SiteMeta("Valladolid", 41.66, -4.71, 705.0)

        def make(aod, ang=None):
            vals = {}
            pts = []
            if aod is not None:
                p = parsers.AodPoint(t, aod, "AOD_500nm")
                pts = [p]
                vals["aod"] = [p]
            if ang is not None:
                vals[parsers.ANGSTROM_SLOT] = [
                    parsers.AodPoint(t, ang, "440-870_Angstrom_Exponent")
                ]
            return parsers.AeronetData(meta=meta, points=pts, values=vals)

        empty = parsers.classify_aerosol(make(None))
        self.assertIsNone(empty["regime"])
        self.assertFalse(empty["dust_alert"])
        self.assertIsNone(empty["air_clarity"])

        clean = parsers.classify_aerosol(make(0.04, 1.2))
        self.assertEqual(clean["regime"], "clean")
        self.assertEqual(clean["air_clarity"], "very_clear")
        self.assertFalse(clean["dust_alert"])

        dust_mild = parsers.classify_aerosol(make(0.15, 0.45))
        self.assertEqual(dust_mild["regime"], "dust")
        self.assertEqual(dust_mild["air_clarity"], "moderate")
        self.assertFalse(dust_mild["dust_alert"])

        calima = parsers.classify_aerosol(make(0.55, 0.25))
        self.assertEqual(calima["regime"], "dust")
        self.assertEqual(calima["air_clarity"], "very_hazy")
        self.assertTrue(calima["dust_alert"])

        smoke = parsers.classify_aerosol(make(0.35, 1.75))
        self.assertEqual(smoke["regime"], "urban_smoke")
        self.assertEqual(smoke["air_clarity"], "hazy")
        self.assertFalse(smoke["dust_alert"])

        mixed = parsers.classify_aerosol(make(0.18, 1.0))
        self.assertEqual(mixed["regime"], "mixed")
        self.assertFalse(mixed["dust_alert"])

        elevated = parsers.classify_aerosol(make(0.22, None))
        self.assertEqual(elevated["regime"], "elevated")
        self.assertFalse(elevated["dust_alert"])

    def test_client_fetch_data_populates_pwv_and_angstrom_slots(self):
        body = (FIXTURES / "valladolid_aod_all.csv").read_text(encoding="utf-8")
        cli = client_mod.AeronetClient(_FakeSession(body), max_retries=0)
        now = dt.datetime(2026, 9, 16, 12, 0, tzinfo=dt.timezone.utc)
        data = asyncio.run(cli.fetch_data("Valladolid", now))
        self.assertIn(parsers.PWV_SLOT, data.values)
        self.assertIn(parsers.ANGSTROM_SLOT, data.values)
        self.assertTrue(data.values[parsers.PWV_SLOT])
        self.assertTrue(data.values[parsers.ANGSTROM_SLOT])

    def test_channel_only_aod_header_with_pwv_does_not_hijack_primary_slot(self):
        """Regression for F5 + v0.8.0: stations with AOD_440nm/870nm only (no
        500/551/555/560nm) plus Precipitable_Water(cm) must promote an AOD
        channel as primary, never PWV."""
        csv_body = "\n".join([
            "AERONET Version 3",
            "AERONET_Site,Date(dd:mm:yyyy),Time(hh:mm:ss),AOD_440nm,AOD_870nm,Precipitable_Water(cm),440-870_Angstrom_Exponent,Site_Latitude(Degrees),Site_Longitude(Degrees),Site_Elevation(m)",
            "Valladolid,26:12:2026,10:00:00,0.12,0.05,1.85,1.28,41.66,-4.71,705",
        ])
        data = parsers.parse_data_csv(
            csv_body,
            expected_site="Valladolid",
            column_sets={
                "aod": parsers.AOD_COLUMNS,
                parsers.PWV_SLOT: parsers.PWV_COLUMNS,
                parsers.ANGSTROM_SLOT: parsers.ANGSTROM_COLUMNS,
            },
            channel_families=("aod",),
        )
        self.assertIn("aod", data.values)
        self.assertEqual(data.points[-1].wavelength, "AOD_440nm")
        self.assertAlmostEqual(data.points[-1].aod, 0.12, places=4)
        self.assertEqual(data.meta.extras.get("main_channel_aod"), "aod_440nm")
        self.assertAlmostEqual(data.values[parsers.PWV_SLOT][-1].aod, 1.85, places=3)

    def test_classify_aerosol_ignores_stale_sda_fine_mode_fraction(self):
        now = dt.datetime.now(dt.timezone.utc)
        old = now - dt.timedelta(days=10)
        meta = parsers.SiteMeta(
            "Valladolid",
            41.66,
            -4.71,
            705.0,
            extras={"fine_mode_fraction": {old.isoformat(): 0.91}},
        )
        data = parsers.AeronetData(
            meta=meta,
            points=[parsers.AodPoint(now, 0.25, "AOD_500nm")],
            values={
                "aod": [parsers.AodPoint(now, 0.25, "AOD_500nm")],
                parsers.ANGSTROM_SLOT: [parsers.AodPoint(now, 0.4, "440-870_Angstrom_Exponent")],
                parsers.SDA_FINE_SLOT: [parsers.AodPoint(old, 0.2, "Fine_Mode_AOD_500nm[tau_f]")],
            },
        )
        info = parsers.classify_aerosol(data)
        self.assertIsNone(info["fine_mode_fraction"])


if __name__ == "__main__":
    unittest.main()
