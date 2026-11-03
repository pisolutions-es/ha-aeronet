"""v0.7.2 resilience behaviour against the REAL Home Assistant coordinator.

Run with the HA venv: ``.venv-ha/bin/python -m pytest tests_ha -q``.

The stdlib suite (``tests/test_coordinators.py``) exercises the same paths
with HA stubs; this file proves the contract still holds against
HA 2026.10.4's real ``DataUpdateCoordinator``/``UpdateFailed`` — notably
that ``UpdateFailed(retry_after=...)`` is accepted and carried out of
``_async_update_data``, which is what makes the backoff take effect.
"""
from __future__ import annotations

import datetime as dt
import logging

import pytest
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.aeronet import coordinators, parsers

SITE = "Valladolid"


class FailingClient:
    """AeronetClient double: NASA accepts no connection."""

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    async def fetch_data(self, site, now, *, days=7):
        raise parsers.AeronetError(
            "request failed (host unreachable, not retried): "
            "Connection timeout to host https://aeronet.gsfc.nasa.gov/"
        )

    async def fetch_daily(self, site, now, *, days=7):
        raise parsers.AeronetError(
            "request failed (host unreachable, not retried): "
            "Connection timeout to host https://aeronet.gsfc.nasa.gov/"
        )


class RecoveringClient(FailingClient):
    """Same station, but NASA answers again."""

    async def fetch_data(self, site, now, *, days=7):
        data = parsers.AeronetData(meta=parsers.SiteMeta(
            name=site, latitude=41.6, longitude=-4.7, elevation=700.0))
        data.points.append(parsers.AodPoint(
            time=now, aod=0.12, wavelength="AOD_500nm"))
        data.values = {"aod": list(data.points)}
        return data

    async def fetch_daily(self, site, now, *, days=7):
        return parsers.AeronetData(meta=parsers.SiteMeta(
            name=site, latitude=41.6, longitude=-4.7, elevation=700.0))


def _coordinator(hass):
    return coordinators.AeronetDataCoordinator(
        hass,
        async_get_clientsession(hass),
        email="",
        level="1.5",
        interval_min=60,
        site=SITE,
        products=["AOD"],
        entry_id="resilience-entry",
    )


async def test_outage_backs_off_and_logs_once(hass, monkeypatch, caplog):
    coord = _coordinator(hass)
    monkeypatch.setattr(
        coordinators, "AeronetClient", lambda *a, **k: FailingClient())

    delays = []
    with caplog.at_level(logging.DEBUG,
                         logger="custom_components.aeronet.coordinators"):
        for _ in range(5):
            with pytest.raises(coordinators.UpdateFailed) as exc:
                await coord._async_update_data()
            delays.append(exc.value.retry_after)

    # 60-minute cadence: the first two failures keep it, then 2 h, 4 h, 6 h.
    assert delays == [None, None, 7200.0, 14400.0, 21600.0]

    records = [r for r in caplog.records
               if r.name == "custom_components.aeronet.coordinators"]
    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "degraded state" in warnings[0].getMessage()
    # The per-product detail is still available, at debug level.
    assert any("product AOD fetch failed" in r.getMessage()
               for r in records if r.levelno == logging.DEBUG)


async def test_recovery_restores_the_configured_interval(hass, monkeypatch,
                                                         caplog):
    coord = _coordinator(hass)
    monkeypatch.setattr(
        coordinators, "AeronetClient", lambda *a, **k: FailingClient())
    for _ in range(5):
        with pytest.raises(coordinators.UpdateFailed):
            await coord._async_update_data()
    assert coord._consecutive_failures == 5

    monkeypatch.setattr(
        coordinators, "AeronetClient", lambda *a, **k: RecoveringClient())
    with caplog.at_level(logging.INFO,
                         logger="custom_components.aeronet.coordinators"):
        await coord._async_update_data()

    assert coord._consecutive_failures == 0
    assert coord.update_interval == dt.timedelta(minutes=60)
    assert any("recovered after 5 failed poll(s)" in r.getMessage()
               for r in caplog.records if r.levelno == logging.INFO)


async def test_http_budget_options_reach_the_client(hass, monkeypatch):
    coord = coordinators.AeronetDataCoordinator(
        hass,
        async_get_clientsession(hass),
        email="",
        level="1.5",
        interval_min=60,
        site=SITE,
        products=["AOD"],
        entry_id="resilience-entry",
        timeout_total=20,
        timeout_connect=4,
        max_retries=0,
    )
    seen = {}

    def factory(*args, **kwargs):
        seen.update(kwargs)
        return RecoveringClient()

    monkeypatch.setattr(coordinators, "AeronetClient", factory)
    await coord._async_update_data()
    assert seen["timeout_total"] == 20
    assert seen["timeout_connect"] == 4
    assert seen["max_retries"] == 0
