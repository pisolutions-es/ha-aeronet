"""Tests for v0.8.0 HA UX: refresh button, diagnostics, and coordinator observability."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import types
import unittest

import tests.ha_stubs  # noqa: F401

from custom_components.aeronet import const, parsers


class _FakeCoord:
    def __init__(self):
        self.site = "Valladolid"
        self._level = "1.5"
        self._products = [const.PRODUCT_AOD]
        self._configured_interval = dt.timedelta(minutes=60)
        self.update_interval = dt.timedelta(minutes=60)
        self._timeout_total = 60.0
        self._timeout_connect = 15.0
        self._max_retries = 2
        self._consecutive_failures = 0
        self.last_update_success = True
        self.active_window_days = 7
        self.last_success_time = dt.datetime(2026, 12, 27, 15, 0, tzinfo=dt.timezone.utc)
        self.last_error = None
        self.last_error_time = None
        self.refresh_calls = 0
        t = dt.datetime(2026, 12, 27, 14, 0, tzinfo=dt.timezone.utc)
        self.data = parsers.AeronetData(
            meta=parsers.SiteMeta("Valladolid", 41.66, -4.71, 705.0),
            points=[parsers.AodPoint(t, 0.06, "AOD_500nm")],
            values={
                "aod": [parsers.AodPoint(t, 0.06, "AOD_500nm")],
                "aod_440nm": [parsers.AodPoint(t, 0.07, "AOD_440nm")],
                "aod_870nm": [parsers.AodPoint(t, 0.03, "AOD_870nm")],
                parsers.PWV_SLOT: [parsers.AodPoint(t, 1.1, "Precipitable_Water(cm)")],
            },
        )

    def _backoff_delay(self):
        return None

    async def async_refresh(self):
        self.refresh_calls += 1


class _FakeSitesCoord:
    def __init__(self):
        self._url = const.SITE_LIST_URL_ACTIVE
        self.data = [parsers.Site("Valladolid", 41.66, -4.71, 705.0)]
        self.cache_saved_at = "2026-12-26T00:00:00+00:00"


class RefreshButtonTests(unittest.TestCase):
    def test_button_setup_metadata_and_press_triggers_refresh(self):
        from custom_components.aeronet import button as button_mod

        coord = _FakeCoord()
        entry = types.SimpleNamespace(
            entry_id="entry_btn",
            title="AERONET · Valladolid",
            data={const.CONF_SITE: "Valladolid"},
            options={},
        )
        hass = types.SimpleNamespace(
            data={const.DOMAIN: {entry.entry_id: {"data": coord}}}
        )
        added = []
        asyncio.run(button_mod.async_setup_entry(hass, entry, added.extend))
        self.assertEqual(len(added), 1)
        btn = added[0]
        self.assertEqual(btn.unique_id, "entry_btn_refresh")
        self.assertEqual(btn.entity_description.translation_key, "refresh")
        self.assertEqual(btn.entity_description.entity_category, "diagnostic")
        self.assertEqual(btn.device_info["name"], "AERONET · Valladolid")

        asyncio.run(btn.async_press())
        self.assertEqual(coord.refresh_calls, 1)

        # Button must remain available during outages/backoff.
        coord.last_update_success = False
        self.assertTrue(btn.available)


class DiagnosticsTests(unittest.TestCase):
    def test_diagnostics_redacts_email_and_exposes_coordinator_health(self):
        from custom_components.aeronet import diagnostics as diag_mod

        coord = _FakeCoord()
        coord._email = "private-user@example.com"
        coord.last_error = (
            "Proxy echoed User-Agent contact private-user@example.com "
            "and fallback other.contact@corp.org"
        )
        sites = _FakeSitesCoord()
        secret_email = "private-user@example.com"
        entry = types.SimpleNamespace(
            entry_id="entry_diag",
            version=const.ENTRY_VERSION,
            title="AERONET · Valladolid",
            data={
                const.CONF_SITE: "Valladolid",
                const.CONF_EMAIL: secret_email,
                const.CONF_LEVEL: "1.5",
                const.CONF_INTERVAL_MIN: 60,
                const.CONF_PRODUCTS: [const.PRODUCT_AOD],
            },
            options={const.CONF_EMAIL: secret_email},
        )
        hass = types.SimpleNamespace(
            data={const.DOMAIN: {entry.entry_id: {"data": coord, "sites": sites}}}
        )
        payload = asyncio.run(
            diag_mod.async_get_config_entry_diagnostics(hass, entry)
        )
        serialized = json.dumps(payload)
        self.assertNotIn(secret_email, serialized)
        self.assertNotIn("other.contact@corp.org", serialized)
        self.assertIn("**REDACTED**", payload["coordinator"]["last_error"])
        self.assertEqual(payload["entry"]["data"][const.CONF_EMAIL], "**REDACTED**")
        self.assertEqual(payload["entry"]["options"][const.CONF_EMAIL], "**REDACTED**")
        self.assertEqual(payload["coordinator"]["site"], "Valladolid")
        self.assertEqual(payload["coordinator"]["active_window_days"], 7)
        self.assertEqual(payload["coordinator"]["consecutive_failures"], 0)
        self.assertIn("aod_440nm", payload["coordinator"]["detected_channels"])
        self.assertEqual(payload["coordinator"]["slot_point_counts"]["aod"], 1)
        self.assertEqual(payload["site_list"]["station_count"], 1)
        self.assertEqual(payload["site_list"]["cache_saved_at"], "2026-12-26T00:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
