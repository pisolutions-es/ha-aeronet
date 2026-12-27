"""Sensor platform for the NASA AERONET integration."""
from __future__ import annotations

import json
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_CHANNELS,
    CONF_PRODUCTS,
    CONF_SITE,
    DOMAIN,
    PRODUCT_AOD,
    PRODUCT_SDA,
    PRODUCT_SSA,
    PRODUCT_VOL,
)
from .coordinators import AeronetDataCoordinator, active_channels
from .parsers import (
    AEROSOL_REGIMES,
    ANGSTROM_SLOT,
    PWV_SLOT,
    SDA_COARSE_SLOT,
    SDA_FINE_SLOT,
    SSA_SLOT,
    VOL_SLOT,
    angstrom_440_870,
    angstrom_440_870_value,
    channel_label,
    channel_nm,
    channel_spectrum,
    classify_aerosol,
    daily_series,
    latest_point,
    latest_timestamp,
    latest_value,
    last_24h_mean_with_window,
    last_days_series,
    points_recent,
    points_today,
    recent_points,
    today_series,
    value_series,
)

# Recorder cap per state's attributes is 16 KiB (HA core). Keep a margin:
# any channel sensor whose attributes would serialize past this budget
# drops its graph series instead (see channel_series_attrs).
ATTRS_BYTE_BUDGET = 14000

# Primary wavelength used for the main AOD sensor: 500 nm (fallbacks
# 551/555/560 nm are chosen automatically per site; see README).
SENSORS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="aod",
        translation_key="aod",
        state_class=SensorStateClass.MEASUREMENT,
        # v0.7.0 (review L1): a consistent display hint so every dashboard
        # tile renders the same number of decimals (AOD is dimensionless).
        suggested_display_precision=4,
    ),
    SensorEntityDescription(
        key="aod_24h",
        translation_key="aod_24h",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
    ),
    SensorEntityDescription(
        key="last_data",
        translation_key="last_data",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="latitude",
        translation_key="latitude",
        # No device class: "°" is not a valid unit for any numeric device
        # class (HA logs "native unit ° is not a valid unit for device
        # class distance" otherwise). Plain degree values are still shown.
        native_unit_of_measurement="°",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=4,
    ),
    SensorEntityDescription(
        key="longitude",
        translation_key="longitude",
        native_unit_of_measurement="°",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=4,
    ),
    SensorEntityDescription(
        key="elevation",
        translation_key="elevation",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement="m",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=0,
    ),
)

# Sensors created only when the matching product is enabled in config.
PRODUCT_SENSORS: dict[str, tuple[SensorEntityDescription, ...]] = {
    PRODUCT_AOD: (
        SensorEntityDescription(
            key="aod_daily",
            translation_key="aod_daily",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=4,
        ),
        SensorEntityDescription(
            key="angstrom_440_870",
            translation_key="angstrom_440_870",
            icon="mdi:alpha-a-circle-outline",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=2,
        ),
        SensorEntityDescription(
            key="precipitable_water",
            translation_key="precipitable_water",
            icon="mdi:water-percent",
            native_unit_of_measurement="cm",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=2,
        ),
        SensorEntityDescription(
            key="aerosol_type",
            translation_key="aerosol_type",
            icon="mdi:weather-dust",
            device_class=SensorDeviceClass.ENUM,
            options=list(AEROSOL_REGIMES),
        ),
    ),
    PRODUCT_SDA: (
        SensorEntityDescription(
            key="sda_fine",
            translation_key="sda_fine",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=4,
        ),
        SensorEntityDescription(
            key="sda_coarse",
            translation_key="sda_coarse",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=4,
        ),
    ),
    PRODUCT_SSA: (
        SensorEntityDescription(
            key="ssa",
            translation_key="ssa",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=4,
        ),
    ),
    PRODUCT_VOL: (
        SensorEntityDescription(
            key="vol",
            translation_key="vol",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement="µm³/cm³",
            suggested_display_precision=4,
        ),
    ),
}


def channel_description(channel: str) -> SensorEntityDescription:
    """Description for one wavelength-channel sensor (v0.4.0).

    No device class on purpose: AOD and SSA are dimensionless optical
    quantities; inventing one is exactly the v0.3.1 lat/lon log-noise bug.
    Visible entity (no entity_category) so channels appear next to the
    main AOD sensor and work straight from dashboard cards.
    """
    return SensorEntityDescription(
        key=channel,
        name=channel_label(channel),
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
    )


def _attr_blob_size(attrs: dict) -> int:
    try:
        return len(json.dumps(attrs).encode("utf-8"))
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return 0


def channel_series_attrs(today: list, recent: list) -> dict:
    """Series attributes for a channel sensor, sized for the recorder.

    HA's recorder refuses state objects whose serialized attributes exceed
    16 KiB. Full series live on the main 500 nm AOD sensor; channel
    sensors carry their own series *only while they fit* under
    ATTRS_BYTE_BUDGET: the largest raw series is decimated (then dropped)
    until the payload fits, and the loss is flagged with
    ``series_limited: true``.
    """
    attrs: dict[str, Any] = {"today_series": today,
                             "recent_points_24h": recent}
    return apply_series_budget(attrs)


def apply_series_budget(attrs: dict) -> dict:
    """v0.5.0: keep a state's raw point series under the recorder budget.

    Trims the *largest* raw-series attribute first (``recent_points_24h``,
    ``today_series``, ``<product>_series_24h``) until the serialized dict
    fits ATTRS_BYTE_BUDGET; compact aggregates (point counts, channels_latest)
    are kept as long as possible. Any change is flagged
    ``series_limited: true`` so automations can tell a trimmed series from
    a genuinely empty one. Used by channel sensors and, since v0.5.0, the
    main aod/ssa/sda sensors: a dense station's raw points blow past 16 KiB
    and the recorder silently drops the whole state otherwise.

    v0.7.0 (review M5): a series is *decimated* (every other point, down to
    32 points) before it is dropped, so a card reading it renders a coarser
    curve instead of going blank on high-cadence stations.
    """
    series_keys = ("recent_points_24h", "today_series")

    def _candidates():
        # Candidate raw-series keys: the documented series names plus any
        # product-specific *_series_24h; trimming always picks the largest
        # serialized series first (see below).
        out = [k for k in series_keys if k in attrs]
        extras = [k for k in attrs
                  if k.endswith("_series_24h") and k not in series_keys]
        out += sorted(extras, key=lambda k: -_attr_blob_size({k: attrs[k]}))
        return out

    keys = _candidates()
    # v0.7.0 (review M5): decimate the *largest* series repeatedly instead
    # of dropping one outright, so every series survives (coarser) while the
    # payload shrinks. A series is only dropped once it is down to 32
    # points and the dict still does not fit.
    while _attr_blob_size(attrs) > ATTRS_BYTE_BUDGET:
        decimatable = [k for k in keys
                       if k in attrs and isinstance(attrs[k], list)
                       and len(attrs[k]) > 32]
        if decimatable:
            key = max(decimatable,
                      key=lambda k: _attr_blob_size({k: attrs[k]}))
            attrs[key] = attrs[key][::2]
            attrs["series_limited"] = True
            continue
        remaining = [k for k in keys if k in attrs]
        if not remaining:
            break
        key = max(remaining, key=lambda k: _attr_blob_size({k: attrs[k]}))
        attrs.pop(key)
        attrs["series_limited"] = True
    return attrs


def channels_latest(data, family: str) -> dict[str, float]:
    """{label: last valid value} for every channel of one product family.

    Includes the main-sensor wavelength: ``channels_latest`` is the compact
    spectrum view (NASA-style AOD(λ)) that always fits in the attributes.
    """
    out: dict[str, tuple] = {}
    for slot, series in data.values.items():
        if not slot.startswith(f"{family}_") or not series:
            continue
        try:
            nm = channel_nm(slot)  # validate it really is a wavelength channel
        except ValueError:
            continue
        out[channel_label(slot)] = (nm, round(series[-1].aod, 4))
    return {label: val for label, (_nm, val) in sorted(
        out.items(), key=lambda kv: kv[1][0])}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: AeronetDataCoordinator = hass.data[DOMAIN][entry.entry_id]["data"]
    entities = [
        AeronetSensor(coord, entry, description) for description in SENSORS
    ]
    products = (
        {**entry.data, **entry.options}.get(CONF_PRODUCTS)
        or [PRODUCT_AOD]
    )
    for product in products:
        for description in PRODUCT_SENSORS.get(product, ()):
            entities.append(AeronetSensor(coord, entry, description))

    # v0.4.0: one sensor per active wavelength channel. Channels are only
    # known after the first fetch (they depend on what the station
    # reports), so entities created later are added through a coordinator
    # listener; `added` keeps each unique_id created at most once.
    configured_channels = (
        {**entry.data, **entry.options}.get(CONF_CHANNELS) or None
    )
    added: set[str] = {entity._attr_unique_id for entity in entities}

    def _new_channel_entities() -> list:
        fresh = []
        for channel in active_channels(coord.data, configured_channels):
            uid = f"{entry.entry_id}_{channel}"
            if uid in added:
                continue
            added.add(uid)
            fresh.append(AeronetChannelSensor(coord, entry, channel))
        return fresh

    entities += _new_channel_entities()
    async_add_entities(entities)

    def _on_coordinator_update() -> None:
        fresh = _new_channel_entities()
        if fresh:
            async_add_entities(fresh)

    entry.async_on_unload(coord.async_add_listener(_on_coordinator_update))


class AeronetSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coord: AeronetDataCoordinator,
        entry: ConfigEntry,
        description: SensorEntityDescription,
    ) -> None:
        super().__init__(coord)
        self.entity_description = description
        self._coord = coord
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"

    @property
    def device_info(self) -> DeviceInfo:
        # v0.6.0 (review m4): the device name follows the *entry's stored
        # station* — a select switch updates entry.data without reloading
        # the entry, and a DeviceInfo frozen at construction kept
        # advertising the previous station until the next restart.
        return DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(DOMAIN, self._entry.entry_id)},
            name=f"AERONET · {self._entry.data.get(CONF_SITE, '')}",
            manufacturer="NASA AERONET",
            configuration_url="https://aeronet.gsfc.nasa.gov/",
        )

    @property
    def available(self) -> bool:
        return bool(self._coord.last_update_success and self._coord.data is not None)

    def _mean_24h(self) -> tuple[float | None, dict]:
        """24 h mean and its window description, cached per payload (L4)."""
        data = self._coord.data
        if data is None:
            return None, {"window": "no_data"}
        cache = getattr(self, "_mean_cache", None)
        if cache is not None and cache[0] is data:
            return cache[1]
        result = last_24h_mean_with_window(data)
        self._mean_cache = (data, result)
        return result

    @property
    def native_value(self) -> Any:
        data = self._coord.data
        key = self.entity_description.key
        if data is None:
            return None
        if key == "aod":
            p = latest_point(data)
            return round(p.aod, 4) if p else None
        if key == "aod_24h":
            return self._mean_24h()[0]
        if key == "aod_daily":
            p = latest_value(data, "aod_daily", hours=26)
            return round(p.aod, 4) if p else None
        if key == "angstrom_440_870":
            val, _ = angstrom_440_870_value(data)
            return val
        if key == "precipitable_water":
            p = latest_value(data, PWV_SLOT, hours=None)
            return round(p.aod, 3) if p else None
        if key == "aerosol_type":
            return classify_aerosol(data)["regime"]
        if key == "sda_fine":
            p = latest_value(data, SDA_FINE_SLOT, hours=24)
            return round(p.aod, 4) if p else None
        if key == "sda_coarse":
            p = latest_value(data, SDA_COARSE_SLOT, hours=24)
            return round(p.aod, 4) if p else None
        if key == "ssa":
            p = latest_value(data, SSA_SLOT, hours=26)
            return round(p.aod, 4) if p else None
        if key == "vol":
            p = latest_value(data, VOL_SLOT, hours=26)
            return round(p.aod, 6) if p else None
        if key == "last_data":
            return latest_timestamp(data)
        if key == "latitude":
            return data.meta.latitude if data.meta.latitude > -900 else None
        if key == "longitude":
            return data.meta.longitude if data.meta.longitude > -900 else None
        if key == "elevation":
            return data.meta.elevation if data.meta.elevation > -900 else None
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        data = self._coord.data
        if data is None:
            return None
        key = self.entity_description.key
        if key == "aod":
            p = latest_point(data)
            return apply_series_budget({
                "site": data.meta.name or self._coord.site,
                "wavelength": p.wavelength if p else None,
                "point_count": len(data.points),
                "daily_mean_aod": daily_series(data),
                "recent_points_24h": recent_points(data, hours=24),
                "today_series": today_series(data),
                "channels_latest": channels_latest(data, "aod"),
                # v0.7.0: chart-ready additions. `spectrum` is the compact
                # wavelength-ordered [nm, AOD] view (AOD(λ) cards) and
                # `angstrom_440_870` the derived Ångström exponent.
                "spectrum": channel_spectrum(data, "aod"),
                "angstrom_440_870": angstrom_440_870(data),
            })
        if key == "aod_daily":
            return {"daily_series_7d": last_days_series(data, "aod_daily")}
        if key == "angstrom_440_870":
            _, src = angstrom_440_870_value(data)
            series = data.values.get(ANGSTROM_SLOT) or []
            return apply_series_budget({
                "source": src,
                "recent_points_24h": points_recent(series, hours=24),
            })
        if key == "precipitable_water":
            series = data.values.get(PWV_SLOT) or []
            return apply_series_budget({
                "today_series": points_today(series),
                "recent_points_24h": points_recent(series, hours=24),
            })
        if key == "aerosol_type":
            info = classify_aerosol(data)
            return {
                "aod_500": info["aod_500"],
                "angstrom_440_870": info["angstrom_440_870"],
                "air_clarity": info["air_clarity"],
                "dust_alert": info["dust_alert"],
                "fine_mode_fraction": info["fine_mode_fraction"],
            }
        if key == "aod_24h":
            # v0.6.0 (review M4): make the staleness visible. A mean over
            # "the last day with data" may be weeks old for campaign
            # stations; the window attribute tells automations what the
            # value actually covers.
            # v0.7.0 (review L4): shared with native_value through a per-data
            # cache so both read the same 24 h window (no midnight race).
            return self._mean_24h()[1]
        if key in ("sda_fine", "sda_coarse"):
            slot = SDA_FINE_SLOT if key == "sda_fine" else SDA_COARSE_SLOT
            attrs = apply_series_budget({
                f"{key}_series_24h": value_series(data, slot, hours=24),
            })
            fractions = data.meta.extras.get("fine_mode_fraction")
            # v0.7.3 (review F2): the coarse sensor looks the fraction up at
            # its own latest point time, not at the fine slot's point.
            p = latest_value(data, slot, hours=24)
            if fractions and p is not None:
                attrs["fine_mode_fraction"] = fractions.get(p.time.isoformat())
            return attrs
        if key == "ssa":
            p = latest_value(data, SSA_SLOT, hours=26)
            return {
                "wavelength": p.wavelength if p else None,
                "channels_latest": channels_latest(data, "ssa"),
                # v0.7.0: same compact spectrum shape as the AOD sensor.
                "spectrum": channel_spectrum(data, "ssa"),
            }
        if key == "vol":
            p = latest_value(data, VOL_SLOT, hours=26)
            attrs: dict[str, Any] = {}
            if p is not None:
                attrs["column"] = p.wavelength
                day_points = [
                    q for q in (data.values.get(VOL_SLOT) or [])
                    if q.time.date() == p.time.date()
                ]
                if day_points:
                    mean = sum(q.aod for q in day_points) / len(day_points)
                    attrs["daily_mean"] = round(mean, 6)
            return attrs
        return None


class AeronetChannelSensor(CoordinatorEntity, SensorEntity):
    """One wavelength channel of a spectral product (v0.4.0).

    `sensor.aeronet_<site>_aod_340nm`, `..._aod_1640nm`, `..._ssa_870nm`.
    The main-sensor wavelength (AOD 500nm / SSA preferred) never gets one:
    it already IS a sensor, and duplicating its entity_id would fork the
    history. The main channel stays included in the main sensor's
    ``channels_latest`` attribute.

    Channel sets are discovered from the data, so an entity may exist for a
    channel the user later excluded in the options dialog (or that vanished
    from the station's payload): such entities render unavailable instead of
    reporting stale values.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coord: AeronetDataCoordinator,
        entry: ConfigEntry,
        channel: str,
    ) -> None:
        super().__init__(coord)
        self.entity_description = channel_description(channel)
        self._coord = coord
        self._entry = entry
        self.channel = channel
        self._attr_unique_id = f"{entry.entry_id}_{channel}"

    @property
    def device_info(self) -> DeviceInfo:
        # v0.6.0 (review m4): same as AeronetSensor.device_info — follow the
        # entry's stored station instead of the coordinator snapshot taken
        # at entity creation.
        return DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(DOMAIN, self._entry.entry_id)},
            name=f"AERONET · {self._entry.data.get(CONF_SITE, '')}",
            manufacturer="NASA AERONET",
            configuration_url="https://aeronet.gsfc.nasa.gov/",
        )

    @property
    def _enabled(self) -> bool:
        configured = {**self._entry.data,
                      **self._entry.options}.get(CONF_CHANNELS) or None
        return self.channel in active_channels(self._coord.data, configured)

    @property
    def available(self) -> bool:
        data = self._coord.data
        return bool(
            self._coord.last_update_success
            and data is not None
            and (data.values.get(self.channel) or [])
            and self._enabled
        )

    @property
    def native_value(self) -> Any:
        data = self._coord.data
        if data is None:
            return None
        series = data.values.get(self.channel) or []
        return round(series[-1].aod, 4) if series else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        data = self._coord.data
        if data is None:
            return None
        series = data.values.get(self.channel) or []
        return channel_series_attrs(points_today(series),
                                    points_recent(series))
