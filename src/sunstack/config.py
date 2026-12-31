from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast

from dotenv import load_dotenv

_ = load_dotenv()


@dataclass(frozen=True)
class Site:
    """One forecast location. South Bend stays the default; new sites append."""

    slug: str
    name: str
    lat: float
    lon: float
    timezone: str
    zip: str | None = None
    enabled: bool = True
    default: bool = False


def _registry_path() -> Path:
    here = Path(__file__).resolve()
    for parent in (here.parent.parent.parent, Path.cwd()):
        cand = parent / "locations.yaml"
        if cand.exists():
            return cand
    # Installed wheel: locations.yaml ships as sunstack/_data/locations.yaml
    # (audit: unpackaged registry fell back silently outside the repo).
    try:
        from importlib import resources as _res

        _pkg = _res.files("sunstack") / "_data" / "locations.yaml"
        if _pkg.is_file():
            return Path(str(_pkg))
    except (ImportError, TypeError, ValueError):
        pass
    return Path("locations.yaml")

def load_sites(registry: Path | None = None) -> list[Site]:
    """Parse locations.yaml. Missing file falls back to the env-default site."""
    import yaml

    path = registry or _registry_path()
    if not path.exists():
        return [Site(slug="south-bend", name="South Bend, IN", lat=LATITUDE,
                     lon=LONGITUDE, timezone=TIMEZONE, default=True)]
    text: str = path.read_text(encoding="utf-8")
    raw = cast("object", yaml.safe_load(text))
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TypeError("locations registry must be a list")
    sites = [_parse_site(item) for item in cast("list[object]", raw)]
    _validate_sites(sites)
    return sites


def _parse_site(item: object) -> Site:
    from collections.abc import Mapping

    if not isinstance(item, Mapping):
        raise TypeError(f"location entry must be a mapping: {item!r}")
    raw_mapping = cast("Mapping[object, object]", item)
    mapping: dict[str, object] = {}
    for key in raw_mapping:
        if not isinstance(key, str):
            raise TypeError(f"location entry keys must be strings: {item!r}")
        mapping[key] = raw_mapping[key]
    slug: object = mapping.get("slug")
    lat: object = mapping.get("lat")
    lon: object = mapping.get("lon")
    tz_name: object = mapping.get("timezone")
    if not isinstance(slug, str) or not slug:
        raise TypeError(f"location entry missing slug: {item!r}")
    if isinstance(lat, bool) or not isinstance(lat, (int, float)):
        raise TypeError(f"{slug}: lat must be a number")
    if isinstance(lon, bool) or not isinstance(lon, (int, float)):
        raise TypeError(f"{slug}: lon must be a number")
    if not isinstance(tz_name, str) or not tz_name:
        raise TypeError(f"{slug}: timezone must be a string")
    name: object = mapping.get("name", slug)
    enabled: object = mapping.get("enabled", True)
    default: object = mapping.get("default", False)
    zip_raw: object = mapping.get("zip")
    zip_code: str | None = None
    if zip_raw is not None:
        zip_code = str(zip_raw).strip() or None
        if zip_code is not None and not zip_code.isdigit():
            raise TypeError(f"{slug}: zip must be a US ZIP code")
    return Site(slug=slug, name=name if isinstance(name, str) else slug,
                lat=float(lat), lon=float(lon), timezone=tz_name, zip=zip_code,
                enabled=bool(enabled), default=bool(default))


def _validate_sites(sites: list[Site]) -> None:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    if not sites:
        raise ValueError("locations registry is empty")
    slugs = [s.slug for s in sites]
    if len(set(slugs)) != len(slugs):
        raise ValueError(f"duplicate location slug: {slugs}")
    if sum(1 for s in sites if s.default) != 1:
        raise ValueError("exactly one location must be default")
    for s in sites:
        if not (-90 <= s.lat <= 90 and -180 <= s.lon <= 180):
            raise ValueError(f"{s.slug}: coordinates out of range")
        try:
            _ = ZoneInfo(s.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"{s.slug}: unknown timezone {s.timezone}") from exc


# ncep_hrrr_conus is a CONUS-only model; Open-Meteo returns 400 "No data is
# available for this location" outside this box (verified for Hawaii).
HRRR_CONUS_LAT_MIN = 21.0
HRRR_CONUS_LAT_MAX = 53.0
HRRR_CONUS_LON_MIN = -134.0
HRRR_CONUS_LON_MAX = -60.0


def hrrr_conus_covers(lat: float, lon: float) -> bool:
    """True when ncep_hrrr_conus is expected to serve this coordinate."""
    return (
        HRRR_CONUS_LAT_MIN <= lat <= HRRR_CONUS_LAT_MAX
        and HRRR_CONUS_LON_MIN <= lon <= HRRR_CONUS_LON_MAX
    )


def active_sites(registry: Path | None = None) -> list[Site]:
    """Enabled sites only. Single-site runs filter to the default."""
    return [s for s in load_sites(registry) if s.enabled]


def default_site(registry: Path | None = None) -> Site:
    """South Bend unless the registry says otherwise. Keeps old URLs working."""
    for s in load_sites(registry):
        if s.default:
            return s
    raise ValueError("no default location")
SITE_STACK: list[Site] = []


def current_site() -> Site | None:
    """Innermost active site, or None when running legacy single-site mode."""
    return SITE_STACK[-1] if SITE_STACK else None


_site_lock: threading.RLock | None = None
def site_lock() -> threading.RLock:
    """Process-wide reentrant lock serializing per-site runs.

    use_site mutates module globals (thread-unsafe by construction); holders
    of this lock cannot interleave coordinates. Use with `with site_lock()`
    around run_one_site / refresh handlers.
    """
    global _site_lock
    lock = _site_lock
    if lock is None:
        lock = threading.RLock()
        _site_lock = lock
    return lock


class use_site:
    """Run a block as one location: config.* reads follow the site.

    Read-only override, not mutation: globals are restored on exit, so
    SEQUENTIAL per-site runs cannot leak coordinates. CONCURRENT runs must
    hold site_lock() (audit: threads could otherwise cross-contaminate).
    """

    _site: Site
    _saved: dict[str, float | str]

    def __init__(self, site: Site):
        self._site = site
        self._saved = {}

    def __enter__(self) -> Site:
        self._saved = {"LATITUDE": LATITUDE, "LONGITUDE": LONGITUDE, "TIMEZONE": TIMEZONE}
        active = globals()
        active["LATITUDE"] = self._site.lat
        active["LONGITUDE"] = self._site.lon
        active["TIMEZONE"] = self._site.timezone
        SITE_STACK.append(self._site)
        return self._site

    def __exit__(self, *_exc: object) -> bool:
        active = globals()
        active["LATITUDE"] = self._saved["LATITUDE"]
        active["LONGITUDE"] = self._saved["LONGITUDE"]
        active["TIMEZONE"] = self._saved["TIMEZONE"]
        closed: Site = SITE_STACK.pop()
        if closed is not self._site:
            # Explicit raise, never assert: site-stack corruption silently
            # misattributes coordinates across locations, and assert vanishes
            # under python -O.
            raise RuntimeError(
                "site stack corrupted: nested use_site blocks crossed")
        return False



LATITUDE = float(os.getenv("SUNSTACK_LAT", "41.703293"))
LONGITUDE = float(os.getenv("SUNSTACK_LON", "-86.238292"))
TIMEZONE = os.getenv("SUNSTACK_TZ", "America/Indiana/Indianapolis")
FORECAST_DAYS = int(os.getenv("SUNSTACK_FORECAST_DAYS", "14"))
AIR_QUALITY_DAYS = int(os.getenv("SUNSTACK_AIR_QUALITY_DAYS", "7"))
HRRR_15MIN_STEPS = int(os.getenv("SUNSTACK_HRRR_15MIN_STEPS", "72"))

# Absolute score is intentionally NOT local-normalized. These are reference anchors
# for unusually strong natural terrestrial UV, not local South Bend maxima.
# LEGACY (deprecated, retained for migration diagnostics only; never used in v4
# production scoring): the 55/30/15 heuristic and its sqrt(UVIxUVA) interaction
# are biologically indefensible (see docs/PHOTOBIOLOGY_MODEL.md: Keong 1990
# photoaddition). Use absolute_tan_score_from_melanogenic_irradiance instead.
ABSOLUTE_UVI_REFERENCE = 20.0  # LEGACY - do not use in v4 calculations
ABSOLUTE_UVA_REFERENCE_WM2 = 60.0  # LEGACY - do not use in v4 calculations
ABSOLUTE_TAN_WEIGHTS = {"uvi": 0.55, "uva": 0.30, "interaction": 0.15}  # LEGACY

# v5 version identities (contract §3). Do not mutate values under old labels;
# recalibration mints a new version. Docs/examples are tested against these
# constants (see tests/test_v5_contract.py); update both together.
SCHEMA_VERSION = "sunstack-output-v5"
TEMPORAL_SEMANTICS_VERSION = "interval-contract-v1"
PHOTOBIOLOGY_MODEL_VERSION = "delayed-pigmentation-v2"
ACTION_SPECTRUM_VERSION = "parrish-fda-3630-v1"
ACTION_SPECTRUM_STEM = "parrish_fda_3630"
# v4 photobiology: fixed versioned global melanogenic reference (W/m^2).
# Recalibration creates a new score model version; never silently change.
GLOBAL_MELANOGENIC_REFERENCE_WM2 = float(os.getenv("SUNSTACK_GLOBAL_MEL_REF_WM2", "1.793"))
GLOBAL_MELANOGENIC_REFERENCE_VERSION = os.getenv(
    "SUNSTACK_GLOBAL_MEL_REF_VERSION", "global-mel-ref-v2"
)
TAN_SCORE_MODEL_VERSION = "action-spectrum-v2"
SPECTRAL_BACKEND_VERSION_V5 = "tierB-libradtran-emulator-v1"
SPECTRAL_DEGRADED_BACKEND = "tierC-broadband-proxy-v2"
SURFACE_MODEL_VERSION = "uv-surface-v1"
FUSION_VERSION = "calibrated-uvi-fusion-v2"

# §5 (audit): the fused UVI is published, but the HEADLINE must not be worse
# than its best input. On the identical-row common case the fusion measures
# MAE 0.62 against Open-Meteo best match at 0.13, so best-match is the headline
# and the fusion rides alongside as context. The weights come from a different
# (availability-weighted) population than the row set that judges them; an
# operator re-enables the fused headline only after a fit on identical rows
# shows it helps.
UVI_HEADLINE = os.getenv("SUNSTACK_UVI_HEADLINE", "best_match")
UVI_HEADLINE_VERSION = "best-match-headline-v1"
# Audit §4: the expected-error model is a handwritten formula (see
# calibrate.estimate_expected_uvi_error) with no fitted coefficients and no
# demonstrated held-out interval coverage, so it is NOT calibrated. Calling
# the version `calibrated-error-v1` claimed statistical evidence the number
# does not have; the UI already labels it "heuristic reliability". Renamed
# for the same reason, old value kept here for one migration:
#   calibrated-error-v1 -> heuristic-reliability-v1
CONFIDENCE_VERSION = "heuristic-reliability-v1"
WINDOW_RANK_VERSION = "fixed-duration-dose-v2"
DEPRECATED_FIELDS = (
    "overall_tan_opportunity_0_100",
    "sun_adjusted_feels_like_f",
    "sun_window_confidence_0_100",
    "tierB-clear-sky-v1",
)
DEPRECATED_ALIASES = {
    "melanogenic_effective_irradiance_wm2": (
        "delayed_pigmentation_effective_irradiance_horizontal_wm2 "
        "(migration alias)"
    ),
}

REQUIRE_CANONICAL_SPECTRUM = (
    os.getenv("SUNSTACK_REQUIRE_CANONICAL_SPECTRUM", "0").strip().lower()
    in {"1", "true", "yes", "on"}
)
# Tier-B emulator manifest path. None means no validated emulator is wired:
# any claim of tier A/B then fails loudly in score_forecast instead of
# silently scoring as Tier C while labeled otherwise.
TIERB_MANIFEST_PATH = os.getenv("SUNSTACK_TIERB_MANIFEST") or None
# TanDose integration: gaps larger than this split the integral (never silent).
# Audit: 3h bridged half the morning for UV doses. 1h default; override via env.
TANDOSE_MAX_INTERP_GAP_S = float(os.getenv("SUNSTACK_TANDOSE_MAX_GAP_S", "3600"))
# CAMS/Open-Meteo UVI disagreement: fractional disagreement above this reduces
# confidence (physics untouched).
UVI_DISAGREEMENT_WARN_FRAC = float(os.getenv("SUNSTACK_UVI_DISAGREE_FRAC", "0.35"))
UVI_DISAGREEMENT_STRONG_FRAC = float(os.getenv("SUNSTACK_UVI_DISAGREE_STRONG_FRAC", "0.60"))
LOCAL_DOY_WINDOW_DAYS = 21
LOCAL_SOLAR_ELEVATION_WINDOW_DEG = 7.5
SKIN_TILT_DEG = float(os.getenv("SUNSTACK_SKIN_TILT_DEG", "0"))
SKIN_AZIMUTH_DEG = float(os.getenv("SUNSTACK_SKIN_AZIMUTH_DEG", "180"))

# Outdoor opportunity / usability. These do NOT change physical TanScore.
MIN_TAN_TEMP_F = float(os.getenv("SUNSTACK_MIN_TAN_TEMP_F", "50"))
COMFORTABLE_TAN_TEMP_F = float(os.getenv("SUNSTACK_COMFORTABLE_TAN_TEMP_F", "68"))
HEAT_WARNING_TEMP_F = float(os.getenv("SUNSTACK_HEAT_WARNING_TEMP_F", "100"))
MAX_TAN_TEMP_F = float(os.getenv("SUNSTACK_MAX_TAN_TEMP_F", "110"))
ACTIVE_PRECIP_IN_THRESHOLD = float(os.getenv("SUNSTACK_ACTIVE_PRECIP_IN_THRESHOLD", "0.001"))
ACTIVE_SNOW_IN_THRESHOLD = float(os.getenv("SUNSTACK_ACTIVE_SNOW_IN_THRESHOLD", "0.001"))
PRECIP_PROBABILITY_PENALTY_MAX = float(os.getenv("SUNSTACK_PRECIP_PROBABILITY_PENALTY_MAX", "0.55"))
WIND_WARNING_MPH = float(os.getenv("SUNSTACK_WIND_WARNING_MPH", "25"))
WIND_STRONG_MPH = float(os.getenv("SUNSTACK_WIND_STRONG_MPH", "35"))
# Tanning weather leads (audit: 65F scorcher-sun must stay GOOD). Absolute
# dominates; local is context; atmosphere/confidence are small modifiers.
OVERALL_SCORE_WEIGHTS = {"absolute": 0.70, "local": 0.15, "atmosphere": 0.05, "confidence": 0.10}
OVERALL_ABSOLUTE_HEADROOM = float(os.getenv("SUNSTACK_OVERALL_ABSOLUTE_HEADROOM", "20"))
_SCORE_SEMANTIC_TEXT = {
    "absolute": (
        "global physical melanogenic intensity "
        "(100*E_mel/E_mel_global_ref); not locally normalized"
    ),
    "local": "serving-domain historical local seasonal percentile (rebuilt with v5 scores)",
    "atmospheric": (
        "geometry-conditioned transmission percentile "
        "(conditional comparison, not causal isolation)"
    ),
    "confidence": (
        "calibrated reliability from expected error "
        f"({CONFIDENCE_VERSION}); higher bins mean lower realized error, "
        "never sunnier skies"
    ),
    "strong_sun_probability": (
        "probability of useful sun (ensemble/DNI/GHI/cloud); "
        "product quantity, not confidence"
    ),
    "atmospheric_note": (
        "transmission percentile = conditional comparison vs history, "
        "not a direct aerosol measurement"
    ),
    "uvi_note": (
        "Headline UVI is bias-corrected inverse-error weighted fusion over "
        "unique providers (drives SED only); TanScore/TanDose come from the "
        "UVA/UVB model, not from UVI"
    ),
    "overall": (
        "absolute-dominant composite (70% worldwide strength + local rarity, "
        "air clarity, confidence; capped at strength +20 so context cannot "
        "lift weak radiation); interpretation only - ranking uses "
        "fixed-duration dose"
    ),
    "tandose": (
        "model-defined action-spectrum-weighted cumulative "
        "delayed-melanogenesis exposure (melanogenic-effective J/m^2); "
        "NOT an internationally standardized dose"
    ),
    "sed": (
        "independent erythemal channel: integral(E_ery dt)/100; "
        "NEVER positively increases TanScore/Opportunity"
    ),
    "uva_uvb_dose": (
        "diagnostic physical broadband doses; "
        "NOT action-spectrum-weighted biological endpoints"
    ),
}


def score_semantics() -> dict[str, object]:
    return {
        **_SCORE_SEMANTIC_TEXT,
        "overall_weights": OVERALL_SCORE_WEIGHTS,
        "overall_absolute_headroom": OVERALL_ABSOLUTE_HEADROOM,
        "schema_version": SCHEMA_VERSION,
        "temporal_semantics_version": TEMPORAL_SEMANTICS_VERSION,
        "photobiology_model_version": PHOTOBIOLOGY_MODEL_VERSION,
        "tan_score_model_version": TAN_SCORE_MODEL_VERSION,
        "action_spectrum_version": ACTION_SPECTRUM_VERSION,
        "spectral_backend_strict": SPECTRAL_BACKEND_VERSION_V5,
        "spectral_backend_degraded": SPECTRAL_DEGRADED_BACKEND,
        "surface_model_version": SURFACE_MODEL_VERSION,
        "fusion_version": FUSION_VERSION,
        "confidence_version": CONFIDENCE_VERSION,
        "window_rank_version": WINDOW_RANK_VERSION,
        "global_reference_version": GLOBAL_MELANOGENIC_REFERENCE_VERSION,
        "global_reference_e_mel_wm2": GLOBAL_MELANOGENIC_REFERENCE_WM2,
        "min_tan_temp_f": MIN_TAN_TEMP_F,
        "comfortable_tan_temp_f": COMFORTABLE_TAN_TEMP_F,
        "heat_warning_temp_f": HEAT_WARNING_TEMP_F,
        "max_tan_temp_f": MAX_TAN_TEMP_F,
        "active_precip_in_threshold": ACTIVE_PRECIP_IN_THRESHOLD,
        "active_snow_in_threshold": ACTIVE_SNOW_IN_THRESHOLD,
        "precip_probability_penalty_max": PRECIP_PROBABILITY_PENALTY_MAX,
        "wind_warning_mph": WIND_WARNING_MPH,
        "wind_strong_mph": WIND_STRONG_MPH,
        "uvi_disagreement_warn_frac": UVI_DISAGREEMENT_WARN_FRAC,
        "uvi_disagreement_strong_frac": UVI_DISAGREEMENT_STRONG_FRAC,
        "skin_tilt_deg": SKIN_TILT_DEG,
        "skin_azimuth_deg": SKIN_AZIMUTH_DEG,
        "tandose_max_interp_gap_s": TANDOSE_MAX_INTERP_GAP_S,
        "deprecated_fields": DEPRECATED_FIELDS,
        "deprecated_aliases": DEPRECATED_ALIASES,
    }

STRICT_DEFAULT = os.getenv("SUNSTACK_STRICT", "1").strip().lower() not in {"0", "false", "no"}
REQUIRE_DIRECT_CAMS = os.getenv("SUNSTACK_REQUIRE_DIRECT_CAMS", "1").strip().lower() not in {"0", "false", "no"}
UI_HOST = os.getenv("SUNSTACK_UI_HOST", "127.0.0.1")
UI_PORT = int(os.getenv("SUNSTACK_UI_PORT", "8765"))
# Historical bootstrap. NASA POWER UV begins in 2001. POWER can lag NRT by months,
# so default to 120 days behind today; unavailable tail years are skipped cleanly.
NASA_POWER_START = date(2001, 1, 1)
NASA_POWER_END = datetime.now(UTC).date() - timedelta(days=120)
OPENMETEO_HISTORY_START = date(2022, 1, 1)
OPENMETEO_HISTORY_END = datetime.now(UTC).date() - timedelta(days=2)
OPENMETEO_PREVIOUS_RUNS_DAYS = int(os.getenv("SUNSTACK_PREVIOUS_RUNS_DAYS", "1000"))
CAMS_EAC4_START_YEAR = int(os.getenv("SUNSTACK_CAMS_EAC4_START_YEAR", "2003"))
CAMS_EAC4_END_YEAR = int(os.getenv("SUNSTACK_CAMS_EAC4_END_YEAR", "2025"))
CAMS_REQUEST_TIMEOUT_S = int(os.getenv("SUNSTACK_CAMS_TIMEOUT_S", "1800"))
CAMS_EAC4_WORKERS = int(os.getenv("SUNSTACK_CAMS_WORKERS", "3"))
# A forecast-cycle request that ADS serves finishes within two minutes; one it
# accepts and never starts would otherwise hold the run until the long timeout.
CAMS_FORECAST_TIMEOUT_S = 600
# ADS rejects a submission outright while the account already has too many
# requests queued, so an EAC4 year waits and submits again.
CAMS_REJECTED_WAIT_S = 600
CAMS_REJECTED_ATTEMPTS = 30

DETERMINISTIC_MODELS = [
    "best_match",
    "ncep_hrrr_conus",
    "ncep_nbm_conus",
    "ncep_nam_conus",
    "ncep_gfs_global",
    "ncep_aigfs025",
    "ecmwf_ifs",
    "ecmwf_aifs025_single",
    "icon_seamless",
    "cmc_gem_seamless",
    "gem_regional",
    "gem_hrdps_continental",
    "ukmo_seamless",
    "bom_access_global",
    "cma_grapes_global",
]

ENSEMBLE_MEMBER_MODELS = [
    "ncep_gefs025",
    "ncep_aigefs025",
    "ecmwf_ifs025_ensemble",
    "ecmwf_aifs025_ensemble",
]

ENSEMBLE_MEAN_MODELS = [
    "ncep_gefs025_ensemble_mean",
    "ecmwf_ifs025_ensemble_mean",
    "ecmwf_aifs025_ensemble_mean",
    "ncep_aigefs025_ensemble_mean",
    "ncep_hgefs025_ensemble_mean",
    "cmc_gem_geps_ensemble_mean",
    "bom_access_global_ensemble_mean",
    "ukmo_global_ensemble_mean_20km",
    "google_weathernext2_ensemble_mean",
]

HOURLY_VARIABLES = [
    "temperature_2m", "relative_humidity_2m", "dew_point_2m",
    "apparent_temperature", "wet_bulb_temperature_2m",
    "pressure_msl", "surface_pressure", "visibility", "weather_code",
    "cloud_cover", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high",
    "precipitation_probability", "precipitation", "rain", "showers", "snowfall",
    "snow_depth",
    "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m",
    "uv_index", "uv_index_clear_sky", "sunshine_duration", "is_day",
    "cape", "lifted_index", "convective_inhibition", "freezing_level_height",
    "boundary_layer_height", "total_column_integrated_water_vapour",
    "evapotranspiration", "et0_fao_evapotranspiration", "vapour_pressure_deficit",
    "shortwave_radiation", "direct_radiation", "diffuse_radiation",
    "direct_normal_irradiance", "terrestrial_radiation",
    "shortwave_radiation_instant", "direct_radiation_instant",
    "diffuse_radiation_instant", "direct_normal_irradiance_instant",
    "terrestrial_radiation_instant",
    "relative_humidity_925hPa", "relative_humidity_850hPa",
    "relative_humidity_700hPa", "relative_humidity_500hPa", "relative_humidity_300hPa",
    "cloud_cover_925hPa", "cloud_cover_850hPa", "cloud_cover_700hPa",
    "cloud_cover_500hPa", "cloud_cover_300hPa",
    "geopotential_height_925hPa", "geopotential_height_850hPa",
    "geopotential_height_700hPa", "geopotential_height_500hPa",
    "geopotential_height_300hPa",
]

# Deep profile is fetched separately so unsupported pressure-level fields cannot
# break the main forecast request for any model.
PROFILE_MODELS = [
    "best_match", "ncep_hrrr_conus", "ncep_gfs_global", "ecmwf_ifs",
    "cmc_gem_seamless", "cma_grapes_global",
]
PROFILE_LEVELS = [1000, 925, 850, 700, 600, 500, 400, 300]
PROFILE_VARIABLES = [
    f"{var}_{level}hPa"
    for level in PROFILE_LEVELS
    for var in (
        "temperature", "relative_humidity", "dew_point", "cloud_cover",
        "vertical_velocity", "geopotential_height",
    )
]

DAILY_VARIABLES = [
    "weather_code", "temperature_2m_min", "temperature_2m_mean", "temperature_2m_max",
    "apparent_temperature_min", "apparent_temperature_mean", "apparent_temperature_max",
    "uv_index_max", "uv_index_clear_sky_max", "sunrise", "sunset",
    "daylight_duration", "sunshine_duration", "shortwave_radiation_sum",
    "precipitation_sum", "rain_sum", "showers_sum", "snowfall_sum",
    "precipitation_hours", "precipitation_probability_min",
    "precipitation_probability_mean", "precipitation_probability_max",
    "cloud_cover_min", "cloud_cover_mean", "cloud_cover_max",
    "visibility_min", "visibility_mean", "visibility_max",
    "cape_min", "cape_mean", "cape_max", "relative_humidity_2m_min",
    "relative_humidity_2m_mean", "relative_humidity_2m_max",
    "dew_point_2m_min", "dew_point_2m_mean", "dew_point_2m_max",
    "wet_bulb_temperature_2m_min", "wet_bulb_temperature_2m_mean",
    "wet_bulb_temperature_2m_max", "wind_speed_10m_min", "wind_speed_10m_mean",
    "wind_speed_10m_max", "wind_gusts_10m_min", "wind_gusts_10m_mean",
    "wind_gusts_10m_max", "wind_direction_10m_dominant", "pressure_msl_min",
    "pressure_msl_mean", "pressure_msl_max", "surface_pressure_min",
    "surface_pressure_mean", "surface_pressure_max", "et0_fao_evapotranspiration",
    "vapour_pressure_deficit_max", "leaf_wetness_probability_mean",
]

HRRR_15MIN_VARIABLES = [
    "temperature_2m", "relative_humidity_2m", "dew_point_2m", "apparent_temperature",
    "precipitation", "rain", "snowfall", "weather_code", "cape", "visibility",
    "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "sunshine_duration",
    "is_day", "shortwave_radiation", "direct_radiation", "diffuse_radiation",
    "direct_normal_irradiance", "terrestrial_radiation", "shortwave_radiation_instant",
    "direct_radiation_instant", "diffuse_radiation_instant",
    "direct_normal_irradiance_instant", "terrestrial_radiation_instant",
]

ENSEMBLE_VARIABLES = [
    "temperature_2m", "relative_humidity_2m", "dew_point_2m", "apparent_temperature",
    "precipitation", "rain", "cloud_cover", "cloud_cover_low", "cloud_cover_mid",
    "cloud_cover_high", "visibility", "wind_speed_10m", "wind_gusts_10m",
    "uv_index", "uv_index_clear_sky", "cape", "convective_inhibition",
    "sunshine_duration", "shortwave_radiation", "direct_radiation", "diffuse_radiation",
    "direct_normal_irradiance", "shortwave_radiation_instant",
    "direct_radiation_instant", "diffuse_radiation_instant",
    "direct_normal_irradiance_instant",
]
ENSEMBLE_MEAN_VARIABLES = [
    item for variable in ENSEMBLE_VARIABLES for item in (variable, f"{variable}_spread")
]

AIR_QUALITY_VARIABLES = [
    "pm10", "pm2_5", "carbon_monoxide", "carbon_dioxide", "nitrogen_dioxide",
    "sulphur_dioxide", "ozone", "methane", "aerosol_optical_depth", "dust",
    "uv_index", "uv_index_clear_sky", "us_aqi", "us_aqi_pm2_5", "us_aqi_pm10",
    "us_aqi_ozone",
]

CURRENT_VARIABLES = [
    "temperature_2m", "relative_humidity_2m", "dew_point_2m", "apparent_temperature",
    "is_day", "precipitation", "rain", "showers", "weather_code", "cloud_cover",
    "pressure_msl", "surface_pressure", "wind_speed_10m", "wind_direction_10m",
    "wind_gusts_10m", "shortwave_radiation", "direct_radiation", "diffuse_radiation",
    "direct_normal_irradiance", "uv_index", "uv_index_clear_sky",
]

# NASA POWER: exactly 15 parameters, the Hourly API maximum. UVA/UVB/UVI are
# calibration targets; the remainder are predictors shared with live forecasts.
NASA_POWER_PARAMETERS = [
    "ALLSKY_SFC_UVA", "ALLSKY_SFC_UVB", "ALLSKY_SFC_UV_INDEX",
    "ALLSKY_SFC_SW_DWN", "ALLSKY_SFC_SW_DNI", "ALLSKY_SFC_SW_DIFF",
    "CLRSKY_SFC_SW_DWN", "ALLSKY_KT", "ALLSKY_SRF_ALB", "AOD_55",
    "CLOUD_AMT", "SZA", "T2M", "RH2M", "PS",
]

OPENMETEO_HISTORY_VARIABLES = [
    "temperature_2m", "relative_humidity_2m", "surface_pressure",
    "cloud_cover", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high",
    "precipitation", "shortwave_radiation", "direct_radiation", "diffuse_radiation",
    "direct_normal_irradiance", "terrestrial_radiation", "uv_index",
    "uv_index_clear_sky", "sunshine_duration",
]

PREVIOUS_RUN_BASE_VARIABLES = [
    "cloud_cover", "precipitation", "shortwave_radiation", "diffuse_radiation",
    "direct_normal_irradiance", "uv_index", "uv_index_clear_sky",
]
PREVIOUS_RUN_LEADS = list(range(8))
PREVIOUS_RUN_MODELS = [
    "ncep_hrrr_conus", "ncep_nbm_conus", "ncep_gfs_global", "ecmwf_ifs",
]

# Direct CAMS NRT spectral/atmospheric inputs. Requests are split into groups to
# isolate dataset/variable incompatibilities and keep failures local.
CAMS_FORECAST_VARIABLE_GROUPS = {
    "uv": [
        "uv_biologically_effective_dose",
        "uv_biologically_effective_dose_clear_sky",
    ],
    "spectral_aod": [
        "total_aerosol_optical_depth_340nm", "total_aerosol_optical_depth_355nm",
        "total_aerosol_optical_depth_380nm", "total_aerosol_optical_depth_400nm",
        "total_absorption_aerosol_optical_depth_340nm",
        "total_absorption_aerosol_optical_depth_355nm",
        "total_absorption_aerosol_optical_depth_380nm",
        "total_absorption_aerosol_optical_depth_400nm",
    ],
    "aerosol_optics": [
        "single_scattering_albedo_340nm", "single_scattering_albedo_355nm",
        "single_scattering_albedo_380nm", "single_scattering_albedo_400nm",
        "asymmetry_factor_340nm", "asymmetry_factor_355nm",
        "asymmetry_factor_380nm", "asymmetry_factor_400nm",
    ],
    "columns": [
        "total_column_ozone", "total_column_water_vapour",
        "total_column_cloud_liquid_water", "total_column_cloud_ice_water",
        "forecast_albedo", "total_cloud_cover",
    ],
    "radiation_context": [
        "direct_solar_radiation", "surface_solar_radiation_downwards",
    ],
    "uv_downward": ["downward_uv_radiation_at_the_surface"],
}
# Diagnostic fields that scoring does without. A failure here neither costs the
# cycle nor triggers further requests. Keep these groups last.
CAMS_FORECAST_OPTIONAL_GROUPS = frozenset({"uv_downward"})

CAMS_EAC4_VARIABLES = [
    "total_aerosol_optical_depth_469nm", "total_aerosol_optical_depth_550nm",
    "total_aerosol_optical_depth_670nm", "total_aerosol_optical_depth_865nm",
    "total_column_ozone", "total_cloud_cover",
]
