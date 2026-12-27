"""Pure-stdlib parsers for AERONET CSV/HTML payloads.

Kept free of Home Assistant imports so they can be unit tested anywhere.
All functions are synchronous and operate on already-decoded ``str`` bodies.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import math
import re
from dataclasses import dataclass, field

_LOGGER = logging.getLogger(__name__)

NODATA = -999.0

# Preferred AOD wavelengths in order (kept local so parsers stay stdlib-only;
# const.py re-exports the same tuple).
AOD_WAVELENGTHS = ("AOD_500nm", "AOD_551nm", "AOD_555nm", "AOD_560nm")


class AeronetError(Exception):
    """Base error for AERONET parsing/fetch problems."""


class AeronetParamError(AeronetError):
    """The web service returned its HTML help page: bad request parameters."""


class AeronetEmptyError(AeronetError):
    """Response is not a recognizable AERONET CSV payload at all."""


class AeronetSiteMismatchError(AeronetError):
    """Rows belong to a different site (or several sites mixed) instead of
    the one requested. AERONET silently drops a malformed/blank ``site``
    parameter and returns *all* stations, so this must be treated as an
    error rather than parsed as data."""


@dataclass
class Site:
    name: str
    longitude: float
    latitude: float
    elevation: float


@dataclass
class AodPoint:
    time: dt.datetime  # UTC, AERONET reports UTC
    aod: float
    wavelength: str


@dataclass
class SiteMeta:
    name: str
    latitude: float
    longitude: float
    elevation: float
    last_date_processed: dt.datetime | None = None
    # Per-payload extra attribute series (e.g. SDA fine_mode_fraction keyed by
    # ISO time). Not a sensor value; consumed by entity attributes.
    extras: dict = field(default_factory=dict)


@dataclass
class AeronetData:
    meta: SiteMeta
    points: list[AodPoint] = field(default_factory=list)
    # Extra product series keyed by slot name: "aod_daily", "sda_fine",
    # "sda_coarse", "ssa", "vol". Each is a chronological list of points whose
    # ``wavelength`` field records the CSV column the value came from.
    values: dict[str, list[AodPoint]] = field(default_factory=dict)


# Column candidate sets per product slot (first match in the header wins).
# Names verified against live Valladolid payloads 2026-09-16: the SDA payload
# uses bracketed names (Fine_Mode_AOD_500nm[tau_f]); SSA comes from the
# inversion service (Single_Scattering_Albedo[<nm>], typically 440/675/870/1020);
# VOL total volume concentration is VolC-T [µm³/cm³].
AOD_DAILY_SLOT = "aod_daily"
PWV_SLOT = "precipitable_water"
ANGSTROM_SLOT = "angstrom_440_870"
SDA_FINE_SLOT = "sda_fine"
SDA_COARSE_SLOT = "sda_coarse"
SSA_SLOT = "ssa"
VOL_SLOT = "vol"

AOD_COLUMNS = AOD_WAVELENGTHS
PWV_COLUMNS = ("Precipitable_Water(cm)",)
ANGSTROM_COLUMNS = ("440-870_Angstrom_Exponent",)
# Slots where small negative values are physically valid (e.g. coarse dust
# or sea-salt Ångström exponent); AERONET's no-data sentinel is -999.0.
SIGNED_SLOTS = frozenset({ANGSTROM_SLOT})
SDA_FINE_COLUMNS = ("Fine_Mode_AOD_500nm[tau_f]", "Fine_Mode_AOD_500nm")
SDA_COARSE_COLUMNS = ("Coarse_Mode_AOD_500nm[tau_c]", "Coarse_Mode_AOD_500nm")
# Preferred SSA wavelength is 440 nm (documented in README and the
# standard AERONET inversion channel); the rest are fallbacks.
SSA_COLUMNS = (
    "Single_Scattering_Albedo[440nm]",
    "Single_Scattering_Albedo[500nm]",
    "Single_Scattering_Albedo[550nm]",
    "Single_Scattering_Albedo[675nm]",
    "Single_Scattering_Albedo[870nm]",
    "Single_Scattering_Albedo[1020nm]",
)
VOL_COLUMNS = ("VolC-T", "VolC")

# SDA payload also carries the fine-mode fraction per row (attribute data).
SDA_FRACTION_COLUMNS = ("FineModeFraction_500nm[eta]", "FineModeFraction_500nm")

# --- Multispectral channel discovery (v0.4.0) --------------------------------
# Every wavelength-keyed column of a product family becomes its own channel
# series (channel id: "<family>_<nm>nm", e.g. "aod_340nm", "ssa_1020nm").
# The regexes are anchored so placeholder/related columns (AOD_Empty,
# Coincident_AOD440nm, *_Input_AOD, Scattering_Angle_Bin_*[440nm]) never
# become channels. VOL is deliberately absent: its columns (VolC-T/F/C,
# REff-T) are size-retrieval components, not wavelengths.

_CHANNEL_ID_RE = re.compile(r"^(aod|ssa)_(\d+)nm$")

# family -> (column regex, main-slot name whose column is the "main channel")
CHANNEL_FAMILY_COLUMNS = {
    "aod": re.compile(r"^AOD_(\d+)nm$"),
    "ssa": re.compile(r"^Single_Scattering_Albedo\[(\d+)nm\]$"),
}
CHANNEL_FAMILY_MAIN_SLOT = {"aod": "aod", "ssa": SSA_SLOT}


def channel_id(family: str, nm: int) -> str:
    return f"{family}_{nm}nm"


def channel_nm(channel: str) -> int:
    """Wavelength in nm encoded in a channel id ('aod_1640nm' -> 1640)."""
    m = _CHANNEL_ID_RE.match(channel or "")
    if not m:
        raise ValueError(f"not a channel id: {channel!r}")
    return int(m.group(2))


def channel_label(channel: str) -> str:
    """Human-friendly entity/attribute label ('aod_1640nm' -> 'AOD 1640nm')."""
    m = _CHANNEL_ID_RE.match(channel or "")
    if not m:
        raise ValueError(f"not a channel id: {channel!r}")
    return f"{m.group(1).upper()} {m.group(2)}nm"


def _channel_sort_key(channel: str) -> tuple:
    m = _CHANNEL_ID_RE.match(channel)
    return (m.group(1), int(m.group(2)))


def detect_channels(data: "AeronetData") -> list[str]:
    """Channel ids present (>=1 valid point) in a payload, family then nm."""
    return sorted(
        (k for k in data.values if _CHANNEL_ID_RE.match(k) and data.values[k]),
        key=_channel_sort_key,
    )


def active_channels(detected: list[str],
                    configured: list[str] | None) -> list[str]:
    """Channels to expose: configured ∩ detected, or all when unset/empty.

    Order always follows detection (ascending wavelength); configured ids the
    station never reported are silently dropped.
    """
    if not configured:
        return list(detected)
    chosen = set(configured)
    return [c for c in detected if c in chosen]


def channel_spectrum(data: "AeronetData", family: str) -> list[list[int | float]]:
    """Wavelength-ordered ``[nm, latest_value]`` pairs of a product family.

    v0.7.0: the compact spectrum view for graphing cards (AOD(λ)). Unlike
    ``channels_latest`` (a label->value dict) this is already sorted by
    wavelength and carries the numeric wavelength, so a chart does not have
    to parse labels. The main-sensor wavelength is included.
    """
    # v0.7.3 (review F1): the main slot and its channel slot (e.g. "aod" and
    # "aod_500nm") carry the same wavelength, so keying by nm keeps each
    # wavelength exactly once in the spectrum.
    by_nm: dict[int, float] = {}
    for slot, series in data.values.items():
        if not series:
            continue
        if slot == family:
            # The main slot carries the promoted/preferred wavelength in the
            # point label (e.g. "AOD_500nm"), not in its key.
            pattern = CHANNEL_FAMILY_COLUMNS.get(family)
            mm = pattern.match(series[-1].wavelength or "") if pattern else None
            if not mm:
                continue
            nm = int(mm.group(1))
        elif slot.startswith(f"{family}_"):
            try:
                nm = channel_nm(slot)
            except ValueError:
                continue
        else:
            continue
        by_nm[nm] = round(series[-1].aod, 4)
    return [[nm, by_nm[nm]] for nm in sorted(by_nm)]


def angstrom_440_870(data: "AeronetData") -> float | None:
    """Ångström exponent α(440–870) from the latest 440/870 nm AOD values.

    α = -ln(τ440 / τ870) / ln(440 / 870). A derived quantity (not a NASA
    product): None when either channel is missing or non-positive, since the
    logarithm is undefined there.
    """
    s440 = data.values.get("aod_440nm") or []
    s870 = data.values.get("aod_870nm") or []
    if not s440 or not s870:
        return None
    a440 = s440[-1].aod
    a870 = s870[-1].aod
    if a440 <= 0 or a870 <= 0:
        return None
    return round(-math.log(a440 / a870) / math.log(440.0 / 870.0), 3)


def angstrom_440_870_value(data: "AeronetData") -> tuple[float | None, str | None]:
    """Latest α(440–870) preferring AERONET's CSV regression column.

    Falls back to the two-wavelength calculation from 440/870 nm channels when
    the CSV column is absent. Returns ``(value, source)`` where *source* is
    ``"csv_regression"``, ``"two_wavelength"``, or ``None``.
    """
    csv_series = data.values.get(ANGSTROM_SLOT) or []
    if csv_series:
        return round(csv_series[-1].aod, 3), "csv_regression"
    derived = angstrom_440_870(data)
    if derived is not None:
        return derived, "two_wavelength"
    return None, None


AEROSOL_REGIMES = ("clean", "dust", "mixed", "urban_smoke", "elevated")


def classify_aerosol(data: "AeronetData") -> dict[str, float | bool | str | None]:
    """Classify the current atmospheric aerosol regime from AOD and α(440–870).

    Follows standard AERONET AOD₅₀₀ vs α₄₄₀₋₈₇₀ climatology:
    - ``clean``: AOD < 0.10 (background atmosphere)
    - ``dust``: AOD >= 0.10 and α < 0.75 (coarse mineral dust / calima)
    - ``urban_smoke``: AOD >= 0.10 and α > 1.30 (fine-mode urban/biomass smoke)
    - ``mixed``: AOD >= 0.10 and 0.75 <= α <= 1.30
    - ``elevated``: AOD >= 0.10 when α is unavailable

    ``dust_alert`` flags significant coarse-dust intrusions (AOD >= 0.20 and
    α < 0.75).
    """
    pt = latest_point(data)
    aod = pt.aod if pt is not None else None
    ang, _ = angstrom_440_870_value(data)

    fmf = None
    fmf_map = data.meta.extras.get("fine_mode_fraction") or {}
    sda_fine_pt = latest_value(data, SDA_FINE_SLOT, hours=24)
    if sda_fine_pt is not None and fmf_map:
        fmf = fmf_map.get(sda_fine_pt.time.isoformat())

    if aod is None:
        return {
            "regime": None,
            "aod_500": None,
            "angstrom_440_870": ang,
            "air_clarity": None,
            "dust_alert": False,
            "fine_mode_fraction": fmf,
        }

    if aod < 0.05:
        clarity = "very_clear"
    elif aod < 0.15:
        clarity = "clear"
    elif aod < 0.30:
        clarity = "moderate"
    elif aod < 0.50:
        clarity = "hazy"
    else:
        clarity = "very_hazy"

    if aod < 0.10:
        regime = "clean"
    elif ang is None:
        regime = "elevated"
    elif ang < 0.75:
        regime = "dust"
    elif ang > 1.30:
        regime = "urban_smoke"
    else:
        regime = "mixed"

    dust_alert = bool(ang is not None and aod >= 0.20 and ang < 0.75)
    return {
        "regime": regime,
        "aod_500": round(aod, 4),
        "angstrom_440_870": ang,
        "air_clarity": clarity,
        "dust_alert": dust_alert,
        "fine_mode_fraction": fmf,
    }


def is_help_html(body: str) -> bool:
    """Detect the web service HTML help/error page (invalid parameters)."""
    head = body[:2000]
    lowered = head.lower()
    return (
        "<html" in lowered
        or "<!doctype html" in lowered
        or "aeronet version 3 web service help" in lowered
    )


def normalize_site(site: str) -> str:
    """Canonical station name: no surrounding whitespace.

    AERONET station names never contain spaces (they use underscores), and
    the web service silently *drops* a ``site`` parameter that does not match
    an exact station name — returning every station's rows mixed together.
    Every boundary that carries a station name must pass it through here.
    """
    return (site or "").strip()


def _canonical_site(site: str) -> str:
    """Comparison form of a station name: case-insensitive, and any run of
    whitespace/underscores collapsed to a single underscore."""
    return "_".join(normalize_site(site).lower().replace(" ", "_").split("_"))


# Suffix pattern for disambiguating genuinely duplicated station names in
# the dropdown (see dedupe_display_names).
_DISPLAY_SUFFIX_RE = re.compile(r" \(-?\d+\.\d{2}, ?-?\d+\.\d{2}\)$")


def dedupe_display_names(sites) -> list[str]:
    """Sorted, unique display names for the station dropdown/select.

    Plain duplicates (the same station listed twice) collapse to one entry.
    Genuinely *different* stations that share a name are kept apart with a
    coordinate suffix `` (lat, lon)`` so a user can tell them apart and the
    real name can be recovered with ``display_to_site_name``. The active
    v3921 list has no duplicate names (verified 2026-09-16); this is
    defensive for the full historical list.
    """
    by_name: dict[str, set[str]] = {}
    for s in sites:
        name = normalize_site(s.name)
        if name:
            by_name.setdefault(name, set()).add(f"{s.latitude:.2f},{s.longitude:.2f}")
    display: list[str] = []
    for name, coords in by_name.items():
        if len(coords) == 1:
            display.append(name)
        else:
            display.extend(f"{name} ({c})" for c in sorted(coords))
    return sorted(display)


def display_to_site_name(display: str) -> str:
    """Reverse a deduped display label back to the real AERONET station name.

    A coordinate suffix added by ``dedupe_display_names`` is stripped; every
    other label passes through ``normalize_site`` unchanged. Selecting a
    suffixed option therefore still queries AERONET with the exact name the
    web service expects.
    """
    return _DISPLAY_SUFFIX_RE.sub("", normalize_site(display))

def parse_site_list(body: str) -> list[Site]:
    """Parse an AERONET site-list file (v3 or the active v3921 variant).

    Layout: line 1 'AERONET_Database_Site_List,...' banner, line 2 CSV header
    (Site_Name,Longitude(...),Latitude(...),Elevation(...)), then one row per
    station. Both official files share this layout; only the row population
    differs (all historical vs currently active stations).
    """
    if is_help_html(body):
        raise AeronetParamError("site list request returned HTML help page")
    lines = body.splitlines()
    # Locate the header row regardless of banner count.
    header_idx = None
    for i, line in enumerate(lines[:10]):
        if line.lower().startswith("site_name,"):
            header_idx = i
            break
    if header_idx is None:
        raise AeronetEmptyError("site list header not found")
    sites: list[Site] = []
    reader = csv.reader(io.StringIO("\n".join(lines[header_idx:])))
    header = next(reader)
    cols = {name.lower().split("(")[0]: idx for idx, name in enumerate(header)}
    try:
        i_name = cols["site_name"]
        i_lon = cols["longitude"]
        i_lat = cols["latitude"]
        i_elev = cols["elevation"]
    except KeyError as err:  # pragma: no cover - defensive
        raise AeronetEmptyError(f"site list columns missing: {err}") from err
    for row in reader:
        if len(row) <= max(i_name, i_lon, i_lat, i_elev):
            continue
        try:
            lon = float(row[i_lon])
            lat = float(row[i_lat])
            elev = float(row[i_elev])
        except ValueError:
            continue  # skip malformed rows
        if not (math.isfinite(lon) and math.isfinite(lat)
                and math.isfinite(elev)):
            continue  # skip NaN/inf coordinates (v0.7.3, review F8)
        sites.append(
            Site(
                name=row[i_name].strip(),
                longitude=lon,
                latitude=lat,
                elevation=elev,
            )
        )
    if not sites:
        raise AeronetEmptyError("site list contains no rows")
    return sites


def _header_index(header_row: list[str]) -> dict[str, int]:
    return {name: idx for idx, name in enumerate(header_row)}


def _find_data_header(lines: list[str]) -> int | None:
    for i, line in enumerate(lines[:30]):
        # Direct-sun AOD/TOT payloads start 'AERONET_Site,Date(dd:mm:yyyy)';
        # SDA and inversion payloads start 'AERONET_Site,Date_(dd:mm:yyyy)'
        # (note the underscore) — accept both prefixes.
        if line.startswith("AERONET_Site,Date"):
            return i
    return None


_DATE_KEYS = ("Date(dd:mm:yyyy)", "Date_(dd:mm:yyyy)")
_TIME_KEYS = ("Time(hh:mm:ss)", "Time_(hh:mm:ss)")


def _pick(idx: dict[str, int], keys: tuple) -> int | None:
    for k in keys:
        if k in idx:
            return idx[k]
    return None


def parse_data_csv(
    body: str,
    expected_site: str | None = None,
    *,
    column_sets: dict[str, tuple] | None = None,
    channel_families: tuple = (),
) -> AeronetData:
    """Parse an AERONET all-points or daily-average CSV response.

    Format: 5+ banner lines, a header line starting 'AERONET_Site,Date...'
    (SDA/inversion payloads use 'Date_'/Time_' with an underscore), then one
    row per measurement or per day. -999.0 means no data.

    ``column_sets`` maps slot name -> candidate column tuple. The slot named
    first (or 'aod' for AOD payloads) fills ``data.points``; every slot also
    lands in ``data.values``. Default is the AOD wavelength fallback chain.

    ``channel_families`` (v0.4.0) additionally keeps EVERY wavelength column
    of each named family ("aod"/"ssa") as its own series in ``data.values``
    under a channel id ("<family>_<nm>nm"). The preferred-column main slot
    is untouched, and ``meta.extras["main_channel_<family>"]`` records which
    channel id the main sensor reads (so channel entities can skip the
    duplicate). Columns whose channel equals the main slot's column are not
    duplicated as channel series.

    When ``expected_site`` is given, the parsed rows are checked against it:
    the web service silently ignores an unmatched ``site`` parameter and
    replies with every station's rows, so a multi-site payload or a payload
    from another station raises AeronetSiteMismatchError instead of being
    returned as if it were the requested site's data.
    """
    if is_help_html(body):
        raise AeronetParamError(
            "web service returned the HTML help page (invalid parameters)"
        )
    lines = body.splitlines()
    header_idx = _find_data_header(lines)
    if header_idx is None:
        raise AeronetEmptyError("data CSV header row not found")

    reader = csv.reader(io.StringIO("\n".join(lines[header_idx:])))
    header = next(reader)
    idx = _header_index(header)

    if column_sets is None:
        column_sets = {"aod": AOD_COLUMNS}
    resolved: dict[str, int] = {}
    for slot, candidates in column_sets.items():
        col = _pick(idx, candidates)
        if col is not None:
            resolved[slot] = col
    primary_slot = "aod" if "aod" in column_sets else next(iter(column_sets))

    # v0.4.0: keep every wavelength column of the requested families as its
    # own channel series alongside the preferred-column main slot.
    main_channels: dict[str, str] = {}
    for family in channel_families:
        pattern = CHANNEL_FAMILY_COLUMNS.get(family)
        if pattern is None:
            continue
        for col_idx, col_name in enumerate(header):
            m = pattern.match(col_name)
            if not m:
                continue
            slot = channel_id(family, int(m.group(1)))
            if slot not in resolved:
                resolved[slot] = col_idx

    # v0.7.3 (review F5) / v0.8.0: promote the first discovered channel of the
    # primary family BEFORE considering another requested slot as primary, so
    # auxiliary slots (PWV, Ångström) never hijack "aod" on channel-only sites.
    if primary_slot not in resolved:
        family = next(
            (fam for fam, main in CHANNEL_FAMILY_MAIN_SLOT.items()
             if main == primary_slot), None)
        pattern = CHANNEL_FAMILY_COLUMNS.get(family) if family else None
        promoted_col = None
        if pattern is not None:
            for col_idx, col_name in enumerate(header):
                if pattern.match(col_name):
                    promoted_col = col_idx
                    break
        if promoted_col is not None:
            resolved[primary_slot] = promoted_col
        else:
            # Prefer another non-auxiliary requested slot (e.g. SDA coarse only).
            alt_primary = next(
                (
                    s for s in column_sets
                    if s in resolved and s not in (PWV_SLOT, ANGSTROM_SLOT)
                ),
                None,
            )
            if alt_primary is not None:
                primary_slot = alt_primary
            else:
                raise AeronetEmptyError(
                    "none of the requested columns in response: "
                    + ", ".join(sorted(c for cs in column_sets.values()
                                       for c in cs))
                )

    # Record which channel the main sensor reads (so channel entities skip
    # the duplicate); computed after any channel-only promotion.
    for family in channel_families:
        main_slot = CHANNEL_FAMILY_MAIN_SLOT.get(family)
        main_col = resolved.get(main_slot) if main_slot else None
        if main_col is None:
            continue
        pattern = CHANNEL_FAMILY_COLUMNS.get(family)
        mm = pattern.match(header[main_col]) if pattern else None
        if mm:
            main_channels[family] = channel_id(family, int(mm.group(1)))
    # v0.7.0 (review C2): the preferred column of the primary slot can be
    # present in the header while every one of its rows is -999 (stations
    # without that filter — e.g. no 500 nm channel). Parse the remaining
    # candidates of that slot too, so the main sensor can fall back to one
    # that actually carries data instead of staying empty forever.
    alt_columns: dict[str, int] = {}
    for candidate in column_sets[primary_slot]:
        col = idx.get(candidate)
        if col is not None and col != resolved.get(primary_slot):
            alt_columns[f"__alt_{col}"] = col
    parse_columns: dict[str, int] = {**resolved, **alt_columns}
    value_slots = list(parse_columns)

    # Fine-mode fraction is attribute data on SDA payloads, not a sensor.
    frac_col = idx.get(SDA_FRACTION_COLUMNS[0])
    if frac_col is None:
        frac_col = idx.get(SDA_FRACTION_COLUMNS[1])

    meta = SiteMeta(
        name="",
        latitude=NODATA,
        longitude=NODATA,
        elevation=NODATA,
    )
    series: dict[str, list[AodPoint]] = {s: [] for s in value_slots}
    fractions: dict[str, float] = {}
    sites_seen: set[str] = set()
    date_col = _pick(idx, _DATE_KEYS)
    time_col = _pick(idx, _TIME_KEYS)
    for row in reader:
        if len(row) < len(header) or not row[0].strip():
            continue
        site_name = row[0].strip()
        sites_seen.add(_canonical_site(site_name))
        if date_col is None or time_col is None:
            continue
        try:
            d = dt.datetime.strptime(row[date_col], "%d:%m:%Y")
            t = dt.datetime.strptime(row[time_col], "%H:%M:%S")
            when = dt.datetime.combine(
                d.date(), t.time(), tzinfo=dt.timezone.utc
            )
        except ValueError:
            continue
        row_ok = False
        for slot in value_slots:
            col = parse_columns[slot]
            try:
                val = float(row[col])
            except (ValueError, IndexError):
                continue
            if not math.isfinite(val):
                continue
            if slot in SIGNED_SLOTS:
                if val <= -900.0:
                    continue  # -999 no-data sentinel; small negatives are valid
            elif val < 0:
                continue  # -999 no-data (and noisy negatives)
            series[slot].append(
                AodPoint(time=when, aod=val, wavelength=header[col])
            )
            row_ok = True
            if frac_col is not None and slot == SDA_FINE_SLOT:
                try:
                    frac = float(row[frac_col])
                except (ValueError, IndexError):
                    frac = NODATA
                if math.isfinite(frac) and frac >= 0:
                    fractions[when.isoformat()] = round(frac, 4)
        if row_ok and meta.name == "":
            meta.name = site_name
            try:
                lat = float(row[idx["Site_Latitude(Degrees)"]])
                lon = float(row[idx["Site_Longitude(Degrees)"]])
                elev = float(row[idx["Site_Elevation(m)"]])
            except (KeyError, ValueError):
                pass
            else:
                if math.isfinite(lat) and math.isfinite(lon) \
                        and math.isfinite(elev):
                    meta.latitude = lat
                    meta.longitude = lon
                    meta.elevation = elev
            ldp_col = idx.get("Last_Date_Processed")
            if ldp_col is not None:
                try:
                    ldp = dt.datetime.strptime(row[ldp_col], "%d:%m:%Y")
                    meta.last_date_processed = ldp.replace(
                        hour=0, minute=0, second=0, tzinfo=dt.timezone.utc
                    )
                except ValueError:
                    meta.last_date_processed = None

    if not any(series.values()) and meta.name == "":
        # Header present but zero usable rows: valid response, no data in window.
        meta.name = "unknown"
    for lst in series.values():
        lst.sort(key=lambda p: p.time)
    # v0.7.0 (review C2): if the preferred column carried no data at all,
    # promote the first candidate column that did, and record it as the
    # main channel of its family so no duplicate channel entity is created.
    # v0.7.3 (review F5): channel columns of the primary family are also
    # candidates, so a channel-only header still gets a main series.
    if not series[primary_slot]:
        family = next(
            (fam for fam, main in CHANNEL_FAMILY_MAIN_SLOT.items()
             if main == primary_slot), None)
        fallback: list[tuple[str, int]] = list(alt_columns.items())
        if family is not None:
            for slot, col in resolved.items():
                if (slot != primary_slot
                        and slot.startswith(f"{family}_")
                        and col != resolved.get(primary_slot)):
                    fallback.append((slot, col))
        for slot_key, col in fallback:
            if not series.get(slot_key):
                continue
            series[primary_slot] = series[slot_key]
            chosen = header[col]
            for fam, main_slot in CHANNEL_FAMILY_MAIN_SLOT.items():
                if main_slot != primary_slot:
                    continue
                pattern = CHANNEL_FAMILY_COLUMNS.get(fam)
                mm = pattern.match(chosen) if pattern else None
                if mm:
                    main_channels[fam] = channel_id(fam, int(mm.group(1)))
            break
    for alt in alt_columns:
        series.pop(alt, None)
    if fractions:
        meta.extras["fine_mode_fraction"] = fractions
    for family, chan in main_channels.items():
        meta.extras[f"main_channel_{family}"] = chan

    expected = normalize_site(expected_site or "")
    if expected and sites_seen:
        if len(sites_seen) > 1:
            sample = ", ".join(sorted(sites_seen)[:5])
            _LOGGER.warning(
                "AERONET returned %d mixed sites (expected '%s'); sample: %s",
                len(sites_seen), expected, sample,
            )
            raise AeronetSiteMismatchError(
                f"AERONET returned data for {len(sites_seen)} different "
                f"stations instead of the requested '{expected}' — the site "
                "parameter was not matched by the web service"
            )
        returned = next(iter(sites_seen))
        if returned != _canonical_site(expected):
            _LOGGER.warning(
                "AERONET returned site '%s' but '%s' was requested",
                meta.name, expected,
            )
            raise AeronetSiteMismatchError(
                f"AERONET returned data for site '{meta.name}' instead of "
                f"the requested '{expected}' — the site parameter was not "
                "matched by the web service"
            )
    points = series[primary_slot]
    return AeronetData(meta=meta, points=points, values=series)


def latest_point(data: AeronetData) -> AodPoint | None:
    return data.points[-1] if data.points else None


def latest_timestamp(data: AeronetData) -> dt.datetime | None:
    """Latest measurement timestamp across a payload.

    v0.7.3 (review F3): ``data.points`` only carries the AOD series. When
    AOD is disabled the payload still has product series (SDA/SSA/VOL), so
    fall back to the latest non-daily series point; the daily average row
    is excluded because it is stamped 12:00 UTC regardless of measurement
    time (it can be ahead of *now*).
    """
    if data.points:
        return data.points[-1].time
    times = [
        series[-1].time
        for slot, series in data.values.items()
        if slot != AOD_DAILY_SLOT and series
    ]
    return max(times) if times else None


def last_24h_mean_with_window(
    data: AeronetData, now: dt.datetime | None = None
) -> tuple[float | None, dict]:
    """Mean AOD over the last 24 h, plus an honest description of the
    window it was computed from (v0.6.0, review M4).

    When no points fall inside the last 24 h (campaign or monthly-reporting
    stations), the mean used to silently fall back to "the last calendar day
    with data" — potentially weeks old — under a sensor named "AOD 24h
    mean". The fallback mean is still returned (it is the best available
    estimate), but ``window`` now says what it actually covers:

        {"window": "last_24h"}                                        — fresh
        {"window": "last_day_with_data", "window_date": "YYYY-MM-DD"} — stale
        {"window": "no_data"}                                         (mean None)

    Automations that assume recency can key on ``window``.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(hours=24)
    vals = [p.aod for p in data.points if p.time >= cutoff]
    if vals:
        return round(sum(vals) / len(vals), 4), {
            "window": "last_24h", "point_count": len(vals)}
    if not data.points:
        return None, {"window": "no_data"}
    # Fall back to the last calendar day with data — and say so.
    last_day = data.points[-1].time.date()
    vals = [p.aod for p in data.points if p.time.date() == last_day]
    return round(sum(vals) / len(vals), 4), {
        "window": "last_day_with_data", "window_date": last_day.isoformat(),
        "point_count": len(vals),
    }


def mean_last_24h(data: AeronetData, now: dt.datetime | None = None) -> float | None:
    """Mean AOD of the last 24 h (falling back to the last day with data).

    See ``last_24h_mean_with_window`` for the window description exposed
    on the aod_24h sensor's attributes.
    """
    return last_24h_mean_with_window(data, now)[0]


def daily_series(data: AeronetData) -> dict[str, float]:
    """Mean AOD per calendar day (UTC), for history-friendly attributes."""
    buckets: dict[str, list[float]] = {}
    for p in data.points:
        buckets.setdefault(p.time.date().isoformat(), []).append(p.aod)
    return {day: round(sum(v) / len(v), 4) for day, v in sorted(buckets.items())}


def recent_points(
    data: AeronetData, hours: int = 24, now: dt.datetime | None = None
) -> list[list[str | float]]:
    """[iso_time, aod] pairs of the last `hours` for graphing attributes."""
    return points_recent(data.points, hours, now)


def latest_value(
    data: AeronetData,
    slot: str,
    hours: int | None = None,
    now: dt.datetime | None = None,
) -> AodPoint | None:
    """Latest point of a product series (optionally within the last `hours`).

    v0.7.0 (review H3): the window used to be anchored on the newest point
    of the series (``pts[-1].time - hours``), which every point trivially
    satisfies — the ``hours`` argument was a no-op and a station whose last
    daily row was months old still reported it as a current value. It is
    anchored on *now* now, so a stale series yields None (unknown) instead
    of a silently stale number.
    """
    pts = data.values.get(slot) or []
    if hours is not None:
        if not pts:
            return None
        ref = (now or dt.datetime.now(dt.timezone.utc)).astimezone(
            dt.timezone.utc
        )
        cutoff = ref - dt.timedelta(hours=hours)
        pts = [p for p in pts if p.time >= cutoff]
    return pts[-1] if pts else None


def value_series(
    data: AeronetData,
    slot: str,
    points: list[AodPoint] | None = None,
    *,
    hours: int | None = None,
    now: dt.datetime | None = None,
) -> list[list[str | float]]:
    """[iso_time, value] pairs of a product series for graphing attributes.

    v0.7.3 (review F2): with ``hours`` the series is anchored on *now* (the
    same rule as ``latest_value``), so an attribute named ``*_series_24h``
    only carries the last 24 h instead of the whole 7/30-day payload.
    """
    pts = points if points is not None else (data.values.get(slot) or [])
    if hours is not None:
        ref = (now or dt.datetime.now(dt.timezone.utc)).astimezone(
            dt.timezone.utc
        )
        cutoff = ref - dt.timedelta(hours=hours)
        pts = [p for p in pts if p.time >= cutoff]
    return [[p.time.isoformat(), p.aod] for p in pts]


def points_today(
    pts: list[AodPoint], now: dt.datetime | None = None
) -> list[list[str | float]]:
    """[iso_time, aod] pairs of the current UTC day, from a point list.

    v0.7.0 (review H4): the day boundary is anchored to *now*, not to the
    newest point. Anchoring on the newest point made a station whose last
    measurement was weeks ago report that old day as "today".
    """
    if not pts:
        return []
    ref = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    midnight = ref.replace(hour=0, minute=0, second=0, microsecond=0)
    return [[p.time.isoformat(), p.aod] for p in pts if p.time >= midnight]


def points_recent(
    pts: list[AodPoint], hours: int = 24, now: dt.datetime | None = None
) -> list[list[str | float]]:
    """[iso_time, aod] pairs of the last `hours` of a point list.

    v0.7.0 (review H4): the window ends at *now*, not at the newest point —
    a stale station no longer advertises a weeks-old window as "24 h".
    """
    if not pts:
        return []
    ref = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cutoff = ref - dt.timedelta(hours=hours)
    return [[p.time.isoformat(), p.aod] for p in pts if p.time >= cutoff]


def today_series(
    data: AeronetData, now: dt.datetime | None = None
) -> list[list[str | float]]:
    """Full current UTC day [iso_time, aod] series (00:00 -> latest point).

    Sourced from the all-points fetch, so it covers today's measurements
    since midnight regardless of how long the poll window is. Empty before
    the station's first measurement of the day — that is the honest answer
    for "today".
    """
    return points_today(data.points, now)


def last_days_series(
    data: AeronetData, slot: str, days: int = 7
) -> dict[str, float]:
    """Latest value per calendar day (UTC) for the last `days`, keyed by ISO day."""
    pts = data.values.get(slot) or []
    buckets: dict[str, AodPoint] = {}
    for p in pts:  # chronological: last valid point of each day wins
        buckets[p.time.date().isoformat()] = p
    return {d: round(b.aod, 4) for d, b in sorted(buckets.items())[-days:]}
