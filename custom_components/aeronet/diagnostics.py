"""Diagnostics support for the NASA AERONET integration."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_CHANNELS, CONF_EMAIL, DOMAIN
from .coordinators import active_channels, detected_channels

TO_REDACT = {CONF_EMAIL}
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, dt.datetime) else None


def _scrub_error(text: str | None, emails: set[str]) -> str | None:
    if not text:
        return text
    cleaned = text
    for email in emails:
        if email:
            cleaned = cleaned.replace(email, "**REDACTED**")
    return _EMAIL_RE.sub("**REDACTED**", cleaned)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry with PII redacted."""
    store = hass.data.get(DOMAIN, {}).get(entry.entry_id) or getattr(
        entry, "runtime_data", None
    ) or {}
    coord = store.get("data")
    sites_coord = store.get("sites")

    emails_to_scrub = {
        str(v)
        for v in (
            entry.data.get(CONF_EMAIL),
            entry.options.get(CONF_EMAIL),
            getattr(coord, "_email", None) if coord is not None else None,
        )
        if v
    }

    coord_info: dict[str, Any] = {}
    if coord is not None:
        data = getattr(coord, "data", None)
        detected = detected_channels(data) if data is not None else []
        configured_channels = (
            {**entry.data, **entry.options}.get(CONF_CHANNELS) or None
        )
        active = active_channels(data, configured_channels) if data is not None else []
        slot_counts = (
            {slot: len(series) for slot, series in data.values.items()}
            if data is not None and getattr(data, "values", None)
            else {}
        )
        interval = getattr(coord, "_configured_interval", None)
        backoff_fn = getattr(coord, "_backoff_delay", None)
        meta = getattr(data, "meta", None) if data is not None else None
        coord_info = {
            "site": getattr(coord, "site", None),
            "level": getattr(coord, "_level", None),
            "products": list(getattr(coord, "_products", []) or []),
            "configured_interval_min": (
                int(interval.total_seconds() // 60)
                if isinstance(interval, dt.timedelta)
                else None
            ),
            "http_budget": {
                "timeout_total": getattr(coord, "_timeout_total", None),
                "timeout_connect": getattr(coord, "_timeout_connect", None),
                "max_retries": getattr(coord, "_max_retries", None),
            },
            "active_window_days": getattr(coord, "active_window_days", None),
            "last_update_success": getattr(coord, "last_update_success", None),
            "consecutive_failures": getattr(coord, "_consecutive_failures", 0),
            "backoff_delay_seconds": backoff_fn() if callable(backoff_fn) else None,
            "last_success_time": _iso(getattr(coord, "last_success_time", None)),
            "last_error": _scrub_error(
                getattr(coord, "last_error", None), emails_to_scrub
            ),
            "last_error_time": _iso(getattr(coord, "last_error_time", None)),
            "detected_channels": detected,
            "active_channels": active,
            "slot_point_counts": slot_counts,
            "site_meta": (
                {
                    "name": meta.name,
                    "latitude": meta.latitude,
                    "longitude": meta.longitude,
                    "elevation": meta.elevation,
                    "last_date_processed": _iso(meta.last_date_processed),
                }
                if meta is not None
                else None
            ),
        }

    sites_info: dict[str, Any] = {}
    if sites_coord is not None:
        sites_data = getattr(sites_coord, "data", None)
        sites_info = {
            "url": getattr(sites_coord, "_url", None),
            "station_count": len(sites_data) if sites_data is not None else 0,
            "cache_saved_at": getattr(sites_coord, "cache_saved_at", None),
        }

    return {
        "entry": {
            "title": entry.title,
            "version": entry.version,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "coordinator": coord_info,
        "site_list": sites_info,
    }
