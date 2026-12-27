"""Platform factories for the NASA AERONET integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_CHANNELS,
    CONF_EMAIL,
    CONF_INTERVAL_MIN,
    CONF_LEVEL,
    CONF_MAX_RETRIES,
    CONF_PRODUCTS,
    CONF_REQUEST_TIMEOUT_CONNECT,
    CONF_REQUEST_TIMEOUT_TOTAL,
    CONF_SITE,
    CONF_SITE_LIST_URL,
    DEFAULT_LEVEL,
    DEFAULT_PRODUCTS,
    DEFAULT_SITE,
    DOMAIN,
    ENTRY_VERSION,
    SITE_LIST_URL,
)
from .coordinators import (
    AeronetDataCoordinator,
    get_sites_coordinator,
    hold_sites_coordinator,
    release_sites_coordinator,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.SELECT, Platform.BUTTON]

# v0.5.1 (C1): entries currently holding the shared site-list coordinator,
# keyed by entry_id. Kept outside hass.data so the "release exactly once"
# guard survives even when the per-entry store is already gone (unload runs
# its async_on_unload callbacks after async_unload_entry returns).
_HELD_SITES: dict[str, str] = {}


def _release_sites_hold(entry_id: str, url: str) -> None:
    """Drop the entry's site-list hold exactly once (idempotent)."""
    if _HELD_SITES.get(entry_id) != url:
        return  # already released, or never held
    del _HELD_SITES[entry_id]
    release_sites_coordinator(url)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_get_clientsession(hass)

    # Hydrate the station list from disk first (so the config-flow dropdown
    # is ready on the very first boot), then refresh only when there is no
    # usable cached copy yet.
    sites_url = {**entry.data, **entry.options}.get(
        CONF_SITE_LIST_URL, SITE_LIST_URL
    )
    sites_coord = get_sites_coordinator(hass, session, url=sites_url)
    # v0.5.0: refcount so the shared site coordinator stops polling when the
    # last entry using it is unloaded (memory/timer leak otherwise).
    # v0.5.1 (C1): hold at most once per entry — a setup retry must not
    # inflate the refcount, or unloading would leave the shared coordinator
    # (and its weekly poll timer) alive forever.
    remove_sites_unload = None
    if entry.entry_id not in _HELD_SITES:
        hold_sites_coordinator(sites_url)
        _HELD_SITES[entry.entry_id] = sites_url
        remove_sites_unload = entry.async_on_unload(
            lambda: _release_sites_hold(entry.entry_id, sites_url)
        )
    if sites_coord.data is None:
        await sites_coord.async_load_storage()
    if sites_coord.data is None:
        hass.async_create_task(sites_coord.async_refresh())

    merged = {**entry.data, **entry.options}
    data_coord = AeronetDataCoordinator(
        hass,
        session,
        email=entry.data.get(CONF_EMAIL, ""),
        level=merged.get(CONF_LEVEL, DEFAULT_LEVEL),
        interval_min=merged.get(CONF_INTERVAL_MIN, 60),
        site=merged.get(CONF_SITE) or "",
        products=list(merged.get(CONF_PRODUCTS) or DEFAULT_PRODUCTS),
        entry_id=entry.entry_id,
        # v0.7.2: optional per-entry HTTP budget. Absent options stay None so
        # the client keeps its const.py defaults (no migration needed).
        timeout_total=merged.get(CONF_REQUEST_TIMEOUT_TOTAL),
        timeout_connect=merged.get(CONF_REQUEST_TIMEOUT_CONNECT),
        max_retries=merged.get(CONF_MAX_RETRIES),
        # v0.7.0 (review M3): HA can identify the coordinator's entry.
        config_entry=entry,
    )
    store = {
        "data": data_coord,
        "sites": sites_coord,
        # v0.5.0 snapshot of every option the update listener compares
        # against, so saving the dialog without changing anything does not
        # trigger a full multi-product fetch burst.
        "config": {
            CONF_EMAIL: merged.get(CONF_EMAIL, ""),
            CONF_LEVEL: merged.get(CONF_LEVEL, DEFAULT_LEVEL),
            CONF_INTERVAL_MIN: int(merged.get(CONF_INTERVAL_MIN, 60)),
            CONF_PRODUCTS: list(merged.get(CONF_PRODUCTS)
                                or DEFAULT_PRODUCTS),
            CONF_CHANNELS: list(merged.get(CONF_CHANNELS) or []),
            CONF_SITE_LIST_URL: sites_url,
            # v0.7.2: HTTP budget overrides (None = integration default).
            CONF_REQUEST_TIMEOUT_TOTAL: merged.get(CONF_REQUEST_TIMEOUT_TOTAL),
            CONF_REQUEST_TIMEOUT_CONNECT: merged.get(
                CONF_REQUEST_TIMEOUT_CONNECT),
            CONF_MAX_RETRIES: merged.get(CONF_MAX_RETRIES),
            # Station changes are persisted to entry.data by the select
            # entity (which fires this listener) but applied through
            # set_site(); the listener must not fetch a second time.
            CONF_SITE: entry.data.get(CONF_SITE, DEFAULT_SITE),
        },
    }
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = store
    # v0.7.0 (review L3): expose the store the modern way too. hass.data
    # stays as an alias so nothing that already reads it breaks.
    entry.runtime_data = store

    # v0.5.1 (C1): first_refresh BEFORE forwarding platforms — HA's
    # documented order. A failed first poll now raises ConfigEntryNotReady
    # before any entity exists, instead of creating entities bound to a
    # coordinator whose data is still None.
    try:
        await data_coord.async_config_entry_first_refresh()
    except Exception:
        # Leave no ghost behind: DataUpdateCoordinator reschedules itself in
        # every path (success or failure), so a coordinator whose first
        # refresh failed would keep polling NASA forever with zero
        # listeners — one ghost poller per failed retry. Shut it down and
        # release the site hold (and its unload hook) before re-raising, so
        # HA's next setup attempt starts from a clean slate.
        if remove_sites_unload is not None:
            remove_sites_unload()
        _release_sites_hold(entry.entry_id, sites_url)
        await data_coord.async_shutdown()
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        raise

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        # .get(): unload may run while setup never completed (entry sitting
        # in HA's retry loop) — hass.data[DOMAIN] may not hold this entry.
        store = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        # v0.7.0 (review M3): shut the data coordinator down. Its refresh
        # timer and listeners otherwise survive the unload and keep polling
        # NASA for an entry that no longer exists.
        coord = (store or {}).get("data")
        if coord is not None:
            try:
                await coord.async_shutdown()
            except Exception:  # pragma: no cover - teardown must not fail
                _LOGGER.debug("AERONET coordinator shutdown failed",
                              exc_info=True)
        try:
            entry.runtime_data = None
        except AttributeError:  # pragma: no cover - very old HA entries
            pass
    return unload_ok


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate a stored config entry to the current schema, in place.

    HA core invokes THIS module-level handler (it introspects the
    integration component, not the ConfigFlow class). Missing it caused
    "Migration handler not found for entry ... for aeronet" and aborted
    setup after updating from v0.1.x (schema v1).

    Steps are cumulative (v1 -> v2 -> ... -> ENTRY_VERSION) and the whole
    handler is idempotent: running it on an already-current entry is a
    no-op, and re-running after a partial failure finishes the job.
    """
    if entry.version > ENTRY_VERSION:
        _LOGGER.error(
            "AERONET config entry '%s' has version %s, newer than this"
            " integration supports (%s); not downgrading",
            entry.title, entry.version, ENTRY_VERSION,
        )
        return False

    data = {**entry.data}
    changed = False
    old_version = entry.version

    if entry.version < 2:
        # v1 -> v2 (v0.2.0): products list, default ["AOD"].
        if CONF_PRODUCTS not in data:
            data[CONF_PRODUCTS] = list(DEFAULT_PRODUCTS)
        changed = True

    if entry.version < 3:
        # v2 -> v3 (v0.4.0): multispectral channels. Nothing to add to
        # stored data — the channel selection lives in options, and its
        # absence means "all channels detected in the data". The version
        # bump is the migration; it is idempotent by construction.
        changed = True

    if changed:
        try:
            hass.config_entries.async_update_entry(
                entry, data=data, version=ENTRY_VERSION
            )
        except AttributeError:  # older HA without the version kwarg
            hass.config_entries.async_update_entry(entry, data=data)
        _LOGGER.info(
            "Migrated AERONET config entry '%s' from version %s to %s",
            entry.title, old_version, ENTRY_VERSION,
        )
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """React to config-entry updates.

    Compares the new merged options against the snapshot taken at setup:
    a save that changed nothing must not reconfigure, reload, or refresh
    (each refresh is a full multi-product request burst against NASA).
    A products/channels/site-list-source change requires re-creating
    entities, so the entry is reloaded in those cases.
    """
    store = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not store:
        return
    coord: AeronetDataCoordinator = store["data"]
    merged = {**entry.data, **entry.options}
    snap = store.get("config") or {}

    new_products = list(merged.get(CONF_PRODUCTS) or DEFAULT_PRODUCTS)
    if sorted(new_products) != sorted(snap.get(CONF_PRODUCTS)
                                      or DEFAULT_PRODUCTS):
        await hass.config_entries.async_reload(entry.entry_id)
        return
    if sorted(merged.get(CONF_CHANNELS) or []) != \
            sorted(snap.get(CONF_CHANNELS) or []):
        # Channel selection changed: newly selected channels may need
        # entities that do not exist yet, so rebuild the entity set.
        await hass.config_entries.async_reload(entry.entry_id)
        return
    if merged.get(CONF_SITE_LIST_URL, SITE_LIST_URL) != \
            snap.get(CONF_SITE_LIST_URL, SITE_LIST_URL):
        # Station-list source changed: rebind the sites coordinator.
        await hass.config_entries.async_reload(entry.entry_id)
        return

    new_email = merged.get(CONF_EMAIL, "")
    new_level = merged.get(CONF_LEVEL, DEFAULT_LEVEL)
    new_interval = int(merged.get(CONF_INTERVAL_MIN, 60))
    # v0.7.2: the HTTP budget is applied in place, like email/level/interval
    # (a coordinator rebuild would drop the failure streak and the backoff).
    new_timeout_total = merged.get(CONF_REQUEST_TIMEOUT_TOTAL)
    new_timeout_connect = merged.get(CONF_REQUEST_TIMEOUT_CONNECT)
    new_max_retries = merged.get(CONF_MAX_RETRIES)
    changed = (
        new_email != snap.get(CONF_EMAIL, "")
        or new_level != snap.get(CONF_LEVEL, DEFAULT_LEVEL)
        or new_interval != snap.get(CONF_INTERVAL_MIN, 60)
        or new_timeout_total != snap.get(CONF_REQUEST_TIMEOUT_TOTAL)
        or new_timeout_connect != snap.get(CONF_REQUEST_TIMEOUT_CONNECT)
        or new_max_retries != snap.get(CONF_MAX_RETRIES)
    )
    # A station-only change fires this listener because the select entity
    # persists entry.data, but the select already re-polls via set_site();
    # refreshing here would double every station-switch's request burst.
    if not changed:
        return
    coord.configure(
        email=new_email,
        level=new_level,
        interval_min=new_interval,
        timeout_total=new_timeout_total,
        timeout_connect=new_timeout_connect,
        max_retries=new_max_retries,
    )
    # v0.7.0 (review H2): refresh the snapshot with what was just applied.
    # It used to stay at the setup-time values, so every later save
    # re-applied the same change (and reverting an option to its original
    # value looked like a no-op and was silently ignored).
    snap[CONF_EMAIL] = new_email
    snap[CONF_LEVEL] = new_level
    snap[CONF_INTERVAL_MIN] = new_interval
    snap[CONF_REQUEST_TIMEOUT_TOTAL] = new_timeout_total
    snap[CONF_REQUEST_TIMEOUT_CONNECT] = new_timeout_connect
    snap[CONF_MAX_RETRIES] = new_max_retries
    await coord.async_refresh()
