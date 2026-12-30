from __future__ import annotations

import json
import math
from datetime import timedelta
from pathlib import Path
from typing import Protocol, SupportsFloat, TypedDict, cast
from zoneinfo import ZoneInfo

import joblib
import numpy as np
import pandas as pd

from . import config
from .calibrate import (
    MODEL_FEATURES,
    SERVING_REFERENCE_BANDS,
    absolute_tan_score,
    solar_features,
)
from .frame import num, scol
from .temporal import cams_accumulation_to_interval_means


def _find_col(df: pd.DataFrame, tokens: tuple[str, ...], excludes: tuple[str, ...] = ()) -> str | None:
    for c in df.columns:
        low = c.lower()
        if all(t.lower() in low for t in tokens) and not any(x.lower() in low for x in excludes):
            return c
    return None


class _Regressor(Protocol):
    """Only the sklearn surface the pickled UVA/UVB bundle is called through."""

    def predict(self, X: pd.DataFrame) -> np.ndarray: ...


class _UVBundle(TypedDict):
    """Shape of the pickled UVA/UVB bundle written by `calibrate.train_uv_models`.

    Every key is required: callers index it directly, so a bundle missing one
    is a KeyError at the unpack site, exactly as before this annotation.
    """

    features: list[str]
    uva_model: _Regressor
    uvb_model: _Regressor
    manifest: dict[str, object]


def _as_float(value: object, default: float = math.nan) -> float:
    """float() view of an untyped scalar; None or unparseable → default."""
    if value is None:
        return default
    try:
        return float(cast(SupportsFloat, value))
    except (TypeError, ValueError):
        return default


def _as_str_dict(raw: object) -> dict[str, object] | None:
    """str-keyed view of an untyped mapping; non-mappings stay None.

    JSON objects and unpickled bundles both arrive typed as `object`; the
    runtime shape is only checked to the extent the callers branch on it.
    """
    if not isinstance(raw, dict):
        return None
    return cast("dict[str, object]", raw)


def _as_str_list(value: object) -> list[str] | None:
    """List-of-string view of a manifest field; non-lists stay None.

    Non-string entries are dropped: the only consumer matches them against
    known band names, which they can never equal.
    """
    if not isinstance(value, list):
        return None
    return [item for item in cast("list[object]", value) if isinstance(item, str)]


def _json_object(text: str) -> dict[str, object]:
    """Mapping view of a JSON document; the parse itself is unchecked.

    `json.loads` is declared `Any`; widening to `object` first keeps one
    untyped document from erasing every field read to `Any`. A non-object
    document still fails downstream exactly as it did before.
    """
    return cast("dict[str, object]", cast(object, json.loads(text)))


def _feature_schema(bundle: dict[str, object]) -> list[str]:
    """Model feature list from the bundle manifest, most specific field first."""
    man = _as_str_dict(bundle.get("manifest")) or {}
    for field in ("feature_schema", "features"):
        if field in man:
            listed = _as_str_list(man[field])
            if listed is not None:
                return listed
    listed = _as_str_list(bundle.get("features"))
    return listed if listed is not None else []


def to_utc_from_openmeteo(times: pd.Series) -> pd.Series[pd.Timestamp]:
    parsed = pd.to_datetime(times)
    if getattr(parsed.dt, "tz", None) is None:
        try:
            parsed = parsed.dt.tz_localize(
                ZoneInfo(config.TIMEZONE), ambiguous="infer", nonexistent="shift_forward"
            )
        except ValueError:
            # A frame that repeats the ambiguous hour resolves one row per
            # occurrence; Open-Meteo does not. It emits 24 wall-clock hours per
            # local day even across a DST fall-back, so `infer` has nothing to
            # key on ("there are no repeated times") - which failed every publish
            # once the 14-day horizon first reached 2026-11-01. The provider
            # reports the offset in effect for the response, so read that label
            # on its side: a single pre-dawn hour, outside every daylight window.
            parsed = parsed.dt.tz_localize(
                ZoneInfo(config.TIMEZONE), ambiguous=True, nonexistent="shift_forward"
            )
    # Canonical ns unit: live Open-Meteo strings parse as us, while xarray-derived
    # CAMS frames are ns, and merges require identical key dtypes.
    return parsed.dt.tz_convert("UTC").astype("datetime64[ns, UTC]")


def cams_features(cams: pd.DataFrame | None) -> pd.DataFrame:
    """Propagate every direct CAMS UV/aerosol/column field (never fetch-and-drop).

    Adds erythemal irradiance (CAMS UVBED is a dose rate/irradiance, NOT an
    already-integrated SED), clear-sky companion, CAMS UVI (= 40 * E_ery),
    UV transmission, and downward-surface-UV irradiance derived from the
    accumulated CAMS field by time differencing. All spectral aerosol optics
    (AOD / absorption AOD / SSA / asymmetry at 340/355/380/400 nm) plus ozone,
    water vapor, cloud liquid/ice, total cloud, albedo, and radiation context
    are carried through for the spectral layer.
    """
    base_cols = [
        "time_utc", "ozone_du", "aod340", "aod380", "cams_forecast_albedo",
    ]
    if cams is None or cams.empty:
        return pd.DataFrame(columns=base_cols)
    out = pd.DataFrame({"time_utc": pd.to_datetime(cams["time_utc"], utc=True).astype("datetime64[ns, UTC]")})

    def grab(tokens: tuple[str, ...], excludes: tuple[str, ...] = ()) -> pd.Series:
        col = _find_col(cams, tokens, excludes)
        return num(cams, col) if col else pd.Series(np.nan, index=cams.index, dtype="float64")

    # Spectral aerosol optics at all four UV wavelengths.
    for wave in ("340", "355", "380", "400"):
        out[f"cams_aod_{wave}"] = grab(("aerosol", "optical", "depth", wave), ("absorption",))
        # Absorption AOD columns also contain "aerosol optical depth" tokens;
        # require "absorption" to disambiguate from total AOD above.
        out[f"cams_abs_aod_{wave}"] = grab(("absorption", "aerosol", "optical", wave))
        out[f"cams_ssa_{wave}"] = grab(("single", "scattering", "albedo", wave))
        out[f"cams_asymmetry_{wave}"] = grab(("asymmetry", wave))
    # Back-compat aliases used by the UVA/UVB estimator feature frame.
    out["aod340"] = out["cams_aod_340"]
    out["aod355"] = out["cams_aod_355"]
    out["aod380"] = out["cams_aod_380"]
    out["aod400"] = out["cams_aod_400"]

    ozone = _find_col(cams, ("total", "column", "ozone"))
    if ozone:
        oz = num(cams, ozone)
        med = oz.dropna().median() if oz.notna().any() else np.nan
        out["ozone_du"] = oz / 2.1415e-5 if pd.notna(med) and med < 5 else oz
        out["cams_ozone_du"] = out["ozone_du"]
    else:
        out["ozone_du"] = np.nan
        out["cams_ozone_du"] = np.nan

    out["cams_water_vapor"] = grab(("water", "vapour"))
    out["cams_cloud_liquid_water"] = grab(("cloud", "liquid", "water"))
    out["cams_cloud_ice_water"] = grab(("cloud", "ice", "water"))
    out["cams_total_cloud"] = grab(("total", "cloud", "cover"))
    albedo = _find_col(cams, ("forecast", "albedo"))
    out["cams_forecast_albedo"] = num(cams, albedo) if albedo else np.nan
    out["cams_direct_radiation"] = grab(("direct", "normal", "short", "wave"))
    out["cams_surface_solar_down"] = grab(("surface", "short", "wave", "downwards"))

    # Direct CAMS UV diagnostics. UVBED fields are dose RATES (W/m^2
    # erythemally weighted); they map 1:1 to erythemal irradiance.
    uvbed = grab(("uv", "biologically", "effective", "dose"), ("clear",))
    if uvbed.isna().all():
        uvbed = grab(("biologically", "effective"), ("clear",))
    uvbed_clear = grab(("biologically", "effective", "clear",))
    out["cams_erythemal_irradiance_wm2"] = uvbed
    out["cams_clear_sky_erythemal_irradiance_wm2"] = uvbed_clear
    out["cams_uv_index"] = uvbed * 40.0
    out["cams_uv_index_clear_sky"] = uvbed_clear * 40.0
    with np.errstate(divide="ignore", invalid="ignore"):
        out["cams_uv_transmission"] = (uvbed / uvbed_clear.replace(0, np.nan)).clip(0, 1.5)

    # Downward surface UV is an ACCUMULATED dose (J/m^2); differentiate to W/m^2.
    down_acc = grab(("downward", "uv"))
    if down_acc.isna().all():
        down_acc = grab(("downward_uv",))
    out["cams_downward_uv_accumulated_j_m2"] = down_acc
    try:
        # Contract §5.7: partition by forecast cycle before differencing. The
        # helper sorts by time, never crosses cycles, maps resets/negatives to
        # NaN, and leaves each cycle's unknown first interval NaN (no back-fill).
        times = pd.to_datetime(cams["time_utc"], utc=True)
        cycles = cams["cams_cycle"] if "cams_cycle" in cams else np.full(len(cams), "whole-frame")
        diffs = cams_accumulation_to_interval_means(times, down_acc, cycles)
        irr = np.full(len(cams), np.nan, dtype=float)
        # Helper rows follow its internal stable time sort; scatter back.
        order = np.argsort(
            times.map(lambda x: x.timestamp() if not pd.isna(x) else float("nan")).to_numpy(dtype=float), kind="stable"
        )
        irr[order] = diffs["interval_mean_wm2"].to_numpy(dtype=float)
        out["cams_downward_surface_uv_wm2"] = irr
    except (TypeError, ValueError):
        out["cams_downward_surface_uv_wm2"] = np.nan
    return out


def build_live_feature_frame(best: pd.DataFrame, cams_direct: pd.DataFrame | None = None) -> pd.DataFrame:
    if best.empty:
        return pd.DataFrame()
    out = best.copy()
    out["time_utc"] = to_utc_from_openmeteo(scol(out, "time"))
    if "elevation_m" in out:
        elev = num(out, "elevation_m").dropna()
        altitude = float(elev.median()) if elev.notna().any() else 220.0
    else:
        altitude = 220.0
    solar = solar_features(scol(out, "time_utc"), altitude)
    out = out.merge(solar, on="time_utc", how="left")

    # Training-feature mapping. POWER training uses hourly-mean broadband radiation,
    # so prefer Open-Meteo's preceding-hour means rather than *_instant fields.
    out["ghi"] = num(out, "shortwave_radiation")
    out["dni"] = num(out, "direct_normal_irradiance")
    out["dhi"] = num(out, "diffuse_radiation")
    toa = num(out, "terrestrial_radiation")
    out["kt"] = out["ghi"] / toa.where(toa > 1)
    out["cloud"] = num(out, "cloud_cover")
    out["temp_c"] = (num(out, "temperature_2m") - 32.0) * (5.0 / 9.0)
    out["rh"] = num(out, "relative_humidity_2m")
    out["pressure_kpa"] = num(out, "surface_pressure") / 10.0

    # Open-Meteo CAMS AOD550 is already merged by merge_air_quality() under air__*.
    if "air__aerosol_optical_depth" in out:
        out["aod55"] = num(out, "air__aerosol_optical_depth")
    else:
        out["aod55"] = np.nan

    camsf = cams_features(cams_direct)
    if cams_direct is not None and not cams_direct.empty and "cams_cycle" in cams_direct:
        # Mode, not row zero: fallback cycles can concatenate, and the label
        # must describe the bulk of the data, not whichever row came first.
        modes = cast("pd.Series[str]", pd.Series(cams_direct["cams_cycle"]).dropna().mode())
        out["cams_cycle"] = str(modes.iloc[0]) if len(modes) else np.nan
    else:
        out["cams_cycle"] = np.nan
    if not camsf.empty:
        out = pd.merge_asof(
            out.sort_values("time_utc"), camsf.sort_values("time_utc"), on="time_utc",
            direction="nearest", tolerance=timedelta(minutes=70),
        )
    else:
        out["ozone_du"] = np.nan
        out["aod340"] = np.nan
        out["aod380"] = np.nan
        out["cams_forecast_albedo"] = np.nan

    # Prefer direct CAMS forecast albedo. Otherwise use a conservative generic 0.20;
    # the model learns albedo as a modest modifier, not a dominant term.
    out["albedo"] = num(out, "cams_forecast_albedo").fillna(0.20)
    for c in MODEL_FEATURES:
        if c not in out:
            out[c] = np.nan
    return out


def _load_bundle(calibration_dir: Path, *, strict: bool = True) -> object:
    """Load the UVA/UVB bundle, failing closed on version mismatch.

    A stale pickle (old sklearn, old model version, changed training code)
    must never masquerade as the current model: missing manifest, sklearn
    drift, model-version drift, and training-code hash drift are all fatal in
    strict mode. Degraded mode (--allow-degraded) keeps the old
    warn-and-continue behavior for pre-manifest bundles, sklearn drift, and
    training-code drift, but model-version drift still errors (a wrong-model
    pickle is never acceptable output).

    The pickle is an arbitrary object; callers narrow it (`_UVBundle`) where
    they unpack it.
    """
    import logging as _logging

    path = calibration_dir / "uva_uvb_models.joblib"
    if not path.exists():
        return None
    bundle = joblib.load(path)
    _bundle = _as_str_dict(bundle)
    man = _as_str_dict(_bundle.get("manifest")) if _bundle is not None else None
    if man is None:
        msg = ("UVA/UVB bundle has no manifest (pre-manifest training); "
               "retrain with `sunstack bootstrap` to bind versions.")
        if strict:
            raise RuntimeError(f"ERROR bundle: {msg}")
        _logging.getLogger("sunstack").warning("%s", msg)
        return bundle
    try:
        import sklearn as _sk
        _rt_sk = _sk.__version__
    except ImportError:
        _rt_sk = "unknown"
    if man.get("sklearn_version") != _rt_sk:
        msg = (f"UVA/UVB bundle trained under sklearn {man.get('sklearn_version')}, "
               f"runtime is {_rt_sk}; retrain to remove version skew.")
        if strict:
            raise RuntimeError(f"ERROR bundle: {msg}")
        _logging.getLogger("sunstack").warning("%s", msg)
    if man.get("model_version") != config.TAN_SCORE_MODEL_VERSION:
        msg = (f"UVA/UVB bundle model_version={man.get('model_version')} != "
               f"runtime {config.TAN_SCORE_MODEL_VERSION}: retrain with "
               f"`sunstack bootstrap`.")
        raise RuntimeError(msg)
    # Contract §20.2: a recorded-but-uncompared hash is not enforcement.
    # Recompute the training-code fingerprint and fail strict on mismatch.
    # The fingerprint is prose-insensitive on purpose: a docstring edit must
    # not orphan a trained model (see calibrate.training_code_fingerprint).
    from .calibrate import training_code_fingerprint

    _expected_sha = training_code_fingerprint()
    if man.get("training_code_sha256") != _expected_sha:
        msg = (f"UVA/UVB bundle training_code_sha256={man.get('training_code_sha256')} != "
               f"current {_expected_sha}: retrain with `sunstack bootstrap`.")
        if strict:
            raise RuntimeError(f"ERROR bundle: {msg}")
        _logging.getLogger("sunstack").warning("%s", msg)
    return bundle


def predict_uva_uvb(features: pd.DataFrame, calibration_dir: Path,
                    *, strict: bool = True) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    bundle = _load_bundle(calibration_dir, strict=strict)
    if bundle is not None:
        _b = cast(_UVBundle, bundle)
        X = features.reindex(columns=_b["features"])
        uva = np.clip(_b["uva_model"].predict(X), 0, None)
        uvb = np.clip(_b["uvb_model"].predict(X), 0, None)
        # Per-row tier: whole-frame .any() used to stamp full-CAMS on rows
        # past the CAMS horizon with no CAMS data (audit P1).
        def _has(c: str) -> np.ndarray:
            return (num(features, c).notna().to_numpy()
                    if c in features else np.full(len(features), False))
        _full = (_has("ozone_du") & _has("aod340") & _has("aod380"))
        # Per-row array: the caller assigns it as the column (audit P1: the
        # old scalar stamped full-CAMS on rows past the CAMS horizon).
        tier = np.where(_full, "nasa_power_ml_plus_cams_spectral", "nasa_power_ml")
    else:
        # Degraded clear-sky parametric fallback (Tier C, no ML bundle).
        # Beaten badly by the calibrated model (~11 vs 0.35 UVA MAE) but
        # physical, labeled, and better than the old 0.055*GHI heuristic.
        # Missing inputs stay missing (NaN): only confirmed night rows
        # (below) become zero.
        from .spectral import tierB_clear_sky_uv as _tierB

        sza = num(features, "sza").to_numpy(dtype=float)
        o3 = num(features, "ozone_du").to_numpy(dtype=float)
        aod = num(features, "aod340").to_numpy(dtype=float)
        alb = num(features, "albedo").fillna(0.2).to_numpy(dtype=float)
        # Fall back per-row to the heuristic only where physics inputs miss.
        uva, uvb = _tierB(sza, o3, aod, alb)
        ghi = num(features, "ghi").to_numpy(dtype=float)
        uvi = num(features, "uv_index").to_numpy(dtype=float)
        _miss = ~(np.isfinite(sza) & np.isfinite(o3) & np.isfinite(aod))
        uva = np.where(_miss, np.clip(0.055 * ghi, 0, 70), uva)
        uvb = np.where(_miss, np.clip(0.10 * uvi, 0, 3), uvb)
        tier = np.where(_miss, "uncalibrated_fallback", "degraded_clear_sky_parametric_v1")
    # No sun above the horizon means no surface UV, full stop. The ML models
    # otherwise leak small positive values through the night.
    night = num(features, "is_day").fillna(1) == 0
    uva = np.where(night.to_numpy(), 0.0, uva)
    uvb = np.where(night.to_numpy(), 0.0, uvb)
    return uva, uvb, tier


def percentile(values: pd.Series, value: float) -> float:
    clean = cast(object, pd.to_numeric(values, errors="coerce"))
    if not isinstance(clean, pd.Series):
        raise TypeError("percentile values must be a Series")
    vals = cast("pd.Series[float]", clean).dropna().to_numpy(dtype=float)
    if not len(vals) or not np.isfinite(value):
        return np.nan
    return float(100.0 * np.mean(vals <= value))


def circular_doy_distance(series: pd.Series, doy: int) -> pd.Series[float]:
    nums = cast(object, pd.to_numeric(series, errors="coerce"))
    if not isinstance(nums, pd.Series):
        raise TypeError("doy series must be a Series")
    diff = (cast("pd.Series[float]", nums) - doy).abs()
    mirror = 366 - diff
    return diff.where(diff <= mirror, mirror)


def fnum(row: pd.Series, name: str, default: float = math.nan) -> float:
    """Scalar float read with a quiet default (missing/garbage → default)."""
    return _as_float(cast(object, row.get(name, default)), default)


def add_local_scores(forecast: pd.DataFrame, local_ref: pd.DataFrame | None) -> pd.DataFrame:
    out = forecast.copy()
    if local_ref is None or local_ref.empty:
        out["local_tan_score_0_100"] = np.nan * np.ones(len(out))
        out["geometry_conditioned_transmission_percentile_0_100"] = np.nan * np.ones(len(out))
        out["atmospheric_quality_percentile_0_100"] = np.nan * np.ones(len(out))
        return out
    ref = local_ref.copy()
    local_times = pd.to_datetime(scol(out, "time_utc"), utc=True).dt.tz_convert(ZoneInfo(config.TIMEZONE))
    local_scores: list[float] = []
    atm_scores: list[float] = []
    for pos in range(len(out)):
        row = out.iloc[pos]
        _lt = cast(object, local_times.iloc[pos] if pos < len(local_times) else local_times.iloc[0])
        lt = _lt if isinstance(_lt, pd.Timestamp) else pd.to_datetime(cast("str | pd.Timestamp", _lt))
        doy = int(lt.dayofyear)
        elev = fnum(row, "solar_elevation_deg")
        score = fnum(row, "tan_score_absolute_0_100")
        seasonal = ref.loc[circular_doy_distance(scol(ref, "day_of_year"), doy) <= config.LOCAL_DOY_WINDOW_DAYS]
        if len(seasonal) < 250:
            seasonal = ref
        local_scores.append(percentile(scol(seasonal, "absolute_tan_score_0_100"), score))

        same_geometry = seasonal.loc[
            (num(seasonal, "solar_elevation_deg") - elev).abs()
            <= config.LOCAL_SOLAR_ELEVATION_WINDOW_DEG
        ]
        if len(same_geometry) < 100:
            same_geometry = seasonal.loc[
                (num(seasonal, "solar_elevation_deg") - elev).abs() <= 15.0
            ]
        atm_scores.append(percentile(scol(same_geometry, "absolute_tan_score_0_100"), score))
    out["local_tan_score_0_100"] = np.round(local_scores, 1)
    out["geometry_conditioned_transmission_percentile_0_100"] = np.round(atm_scores, 1)
    # Deprecated alias (one migration version): old name stays parseable but
    # must never be the primary contract key.
    out["atmospheric_quality_percentile_0_100"] = out["geometry_conditioned_transmission_percentile_0_100"]
    return out


def _add_serving_local_scores(
    forecast: pd.DataFrame,
    references: dict[str, pd.DataFrame],
    fallback_ref: pd.DataFrame,
) -> tuple[pd.DataFrame, np.ndarray]:
    """Score each forecast row against its matching archived forecast lead."""
    out = forecast.copy()
    out["local_tan_score_0_100"] = np.nan * np.ones(len(out))
    out["geometry_conditioned_transmission_percentile_0_100"] = np.nan * np.ones(len(out))
    out["atmospheric_quality_percentile_0_100"] = np.nan * np.ones(len(out))
    lead_days = np.arange(len(out), dtype=float) / 24.0
    bands = tuple(SERVING_REFERENCE_BANDS)
    row_bands = np.select(
        [lead_days < 1.0, lead_days < 3.0, lead_days < 7.0],
        [bands[0], bands[1], bands[2]],
        default="fallback",
    )
    fallback = np.zeros(len(out), dtype=bool)
    for band in (*bands, "fallback"):
        positions = np.flatnonzero(
            cast("np.ndarray[tuple[int, ...], np.dtype[np.bool_]]", row_bands == band))
        if not len(positions):
            continue
        reference = references.get(band)
        if reference is None or reference.empty:
            fallback[positions] = True
            reference = fallback_ref
        scored = add_local_scores(out.iloc[positions], reference)
        for column in (
            "local_tan_score_0_100",
            "geometry_conditioned_transmission_percentile_0_100",
            "atmospheric_quality_percentile_0_100",
        ):
            _col = out.columns.get_loc(str(column))
            assert isinstance(_col, int)
            out.iloc[positions, _col] = scored[str(column)].to_numpy()
    return out, fallback


def grade_absolute(score: float) -> str:
    if not np.isfinite(score): return "unknown"
    if score >= 80: return "extreme natural tanning intensity"
    if score >= 65: return "very strong"
    if score >= 50: return "strong"
    if score >= 35: return "moderate"
    if score >= 20: return "low-moderate"
    return "low"


def grade_local(score: float) -> str:
    if not np.isfinite(score): return "unknown"
    if score >= 98: return "exceptional locally"
    if score >= 90: return "excellent locally"
    if score >= 75: return "good locally"
    if score >= 50: return "typical-to-good locally"
    if score >= 25: return "below typical locally"
    return "poor locally"


def uv_ghi_disagree(frame: pd.DataFrame) -> pd.Series[bool]:
    """True where broadband and UV inputs describe different skies.

    Heuristic priors, not fitted: flag only strong disagreement with the sun
    well up, so twilight angular physics (UV dies faster than GHI past ~65
    degrees) and night never trip it. NaN inputs never flag.
    """
    ghi = num(frame, "ghi")
    toa = num(frame, "terrestrial_radiation")
    uvi = num(frame, "uv_index")
    uvic = num(frame, "uv_index_clear_sky")
    sza = num(frame, "sza")
    sun_up = toa.fillna(0) > 100
    high_sun = sza.fillna(90) < 65
    kt_g = ghi / toa.where(toa.fillna(0) > 1)
    kt_u = uvi / uvic.where(uvic.fillna(0) > 1)
    bright_ghi_dark_uv = (kt_g > 0.5) & (kt_u < 0.3)
    dark_ghi_bright_uv = (kt_g < 0.25) & (kt_u > 0.6)
    return (sun_up & high_sun & (bright_ghi_dark_uv | dark_ghi_bright_uv)).fillna(False)


def apply_disagreement_penalty(confidence: pd.Series, disagree: pd.Series) -> pd.Series[float]:
    """Halve confidence where inputs disagree. Values stay untouched; only
    trust is discounted. Both series must come from the same frame."""
    vals = cast("pd.Series[float]", pd.to_numeric(confidence, errors="coerce")).to_numpy(dtype=float).copy()
    vals[disagree.fillna(False).to_numpy(dtype=bool)] *= 0.5
    return pd.Series(np.round(vals, 1), index=confidence.index)


_COMPASS_16 = (
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
)


def sun_compass(azimuth_deg: float) -> str:
    """16-point compass label for a pvlib azimuth (degrees clockwise from N)."""
    if not np.isfinite(azimuth_deg):
        return "—"
    return _COMPASS_16[int((float(azimuth_deg) + 11.25) // 22.5) % 16]


def torso_lift_deg(elevation_deg: float) -> float | None:
    """Upper-body lift above horizontal that faces the torso normal at the sun.

    Pure geometry, not a fitted model: a horizontal torso's normal points at
    the zenith, so closing the (90 - elevation) gap points the chest at the
    sun. NaN or below-horizon elevation returns None — there is no sun to
    face, and a 90° "lift" would be a false prescription.
    """
    if not np.isfinite(elevation_deg) or elevation_deg <= 0:
        return None
    return round(min(max(90.0 - elevation_deg, 0.0), 90.0), 1)


def sun_posture_guidance(elevation_deg: float, azimuth_deg: float) -> str:
    """One-line lay guidance from solar geometry. Context only, never scored."""
    if not np.isfinite(elevation_deg) or elevation_deg <= 0:
        return "sun below horizon — no direct-sun posture"
    lift = torso_lift_deg(elevation_deg)
    compass = sun_compass(azimuth_deg)
    if elevation_deg >= 55:
        return f"sun {elevation_deg:.0f}° up ({compass}) — lay flat on back, face up"
    if elevation_deg >= 30:
        return (
            f"sun {elevation_deg:.0f}° up ({compass}) — lay flat, "
            f"or lift torso ~{lift:.0f}° toward {compass} to face it"
        )
    return (
        f"sun low {elevation_deg:.0f}° ({compass}) — face {compass}, "
        f"lift torso ~{lift:.0f}° toward the sun if comfortable"
    )


def add_sun_posture(frame: pd.DataFrame) -> pd.DataFrame:
    """Attach sun-position context columns. Values untouched by construction."""
    out = frame.copy()
    elev = num(frame, "solar_elevation_deg")
    azim = num(frame, "solar_azimuth_deg")
    out["sun_compass"] = [sun_compass(float(a)) if pd.notna(a) else "—" for a in azim]
    out["torso_lift_deg"] = [torso_lift_deg(float(e)) if pd.notna(e) else None for e in elev]
    out["sun_posture_guidance"] = [
        sun_posture_guidance(float(e) if pd.notna(e) else float("nan"),
                             float(a) if pd.notna(a) else float("nan"))
        for e, a in zip(elev, azim)
    ]
    return out


def require_photobiology_or_fail() -> tuple[float, str]:
    """Global melanogenic reference + action-spectrum tier, failing loudly.

    Loads the melanogenesis spectrum because a missing or corrupt one must
    fail loudly, but returns only what callers consume: the reference and the
    tier. The spectrum's own identity is published by ``photobiology.meta``
    and ``state.attach_*``.
    """
    from .photobiology import ACTION_SPECTRUM_STEM, load_action_spectrum

    try:
        spec = load_action_spectrum(ACTION_SPECTRUM_STEM)
    except (FileNotFoundError, ValueError) as exc:
        raise RuntimeError(f"ERROR photobiology: {exc}") from exc
    ref = float(config.GLOBAL_MELANOGENIC_REFERENCE_WM2)
    if not np.isfinite(ref) or ref <= 0:
        raise RuntimeError("ERROR photobiology: global melanogenic reference invalid")
    return ref, spec.tier


def score_forecast(
    best_enriched: pd.DataFrame,
    calibration_dir: Path,
    cams_direct: pd.DataFrame | None = None,
    forecast_confidence: pd.DataFrame | None = None,
    *,
    strict: bool = True,
) -> pd.DataFrame:
    from .photobiology import (
        TAN_SCORE_MODEL_VERSION as _TSV,
    )
    from .photobiology import (
        absolute_tan_score_from_melanogenic_irradiance,
        erythemal_irradiance_from_uvi,
    )
    from .spectral import (
        SPECTRAL_BACKEND_VERSION,
        melanogenic_from_broadband,
        pigment_darkening_from_broadband,
        spectral_tier_for_row,
    )

    features = build_live_feature_frame(best_enriched, cams_direct)
    if features.empty:
        return features
    # Strict photobiology gate: missing spectrum or bad reference fails loudly,
    # never silently falls back to the legacy 55/30/15 formula.
    if config.REQUIRE_CANONICAL_SPECTRUM:
        from .photobiology import ACTION_SPECTRUM_STEM as _STEM
        from .photobiology import require_canonical_spectrum

        _ = require_canonical_spectrum(_STEM)
    global_ref, spectrum_tier = require_photobiology_or_fail()
    uva, uvb, tier = predict_uva_uvb(features, calibration_dir, strict=strict)
    out = features.copy()
    # v5 contract §11.4 coverage fractions: computed from the bundle/backend
    # manifest feature list after mapping — the old hand-written column names
    # did not match model features and read missing inputs as full model.
    # Emitted for transparency only: coverage is NOT coupled into confidence
    # or any score (no error-model coupling — no historical calibration shows
    # a coverage→error relationship, so uncertainty stays heuristic-reliability-v1).
    _schema: list[str] = []
    _bundle = _as_str_dict(_load_bundle(calibration_dir, strict=strict))
    if _bundle is not None:
        _schema = _feature_schema(_bundle)
    if _schema:
        _cov = np.zeros(len(features), dtype=int)
        for c in _schema:
            _cov = _cov + num(features, c).notna().to_numpy().astype(int)
        out["model_feature_coverage_fraction"] = np.round(_cov / len(_schema), 4)
    else:
        # No bundle manifest (degraded parametric fallback): model feature
        # coverage is unknown, so emit NaN rather than assume full coverage.
        out["model_feature_coverage_fraction"] = np.nan
    # Spectral proxy: Tier-C broadband proxy has no spectral feature matrix
    # to count against, so this is binary 1.0/0.0 — 1.0 where the spectral
    # layer's two inputs (predicted UVA/UVB) are both present, 0.0 otherwise.
    out["spectral_feature_coverage_fraction"] = np.where(
        np.isfinite(np.asarray(uva, dtype=float))
        & np.isfinite(np.asarray(uvb, dtype=float)),
        1.0, 0.0,
    )
    out["predicted_uva_wm2"] = np.round(uva, 3)
    out["predicted_uvb_wm2"] = np.round(uvb, 4)
    out["tan_calibration_tier"] = tier

    # v5 physical core: Tier-B emulator E_mel when a validated bundle is
    # wired (SUNSTACK_TIERB_MANIFEST); otherwise the wavelength-additive
    # Tier-C proxy with its degraded label. Tier-B never silently degrades:
    # a corrupt bundle raises, an absent one keeps Tier-C stamps.
    from .spectral import load_tierB_emulator, predict_tierB_channels

    _tierB_bundle = load_tierB_emulator()
    _tierB_out = (predict_tierB_channels(features, _tierB_bundle)
                  if _tierB_bundle is not None else None)
    if _tierB_out is not None:
        e_mel = np.asarray(_tierB_out[2], dtype=float)
    else:
        e_mel = melanogenic_from_broadband(
            np.asarray(uva, dtype=float), np.asarray(uvb, dtype=float)
        )
    night = num(out, "is_day").fillna(1) == 0
    e_mel = np.where(night.to_numpy(), 0.0, e_mel)
    out["melanogenic_effective_irradiance_wm2"] = np.round(e_mel, 5)
    out["tan_score_absolute_0_100"] = np.round(
        absolute_tan_score_from_melanogenic_irradiance(e_mel, global_ref), 1
    )
    out["tan_score_model_version"] = _TSV
    out["photobiology_action_spectrum_tier"] = spectrum_tier
    out["global_reference_version"] = config.GLOBAL_MELANOGENIC_REFERENCE_VERSION
    out["global_reference_e_mel_wm2"] = global_ref
    out["spectral_backend"] = (
        config.SPECTRAL_BACKEND_VERSION_V5 if _tierB_bundle is not None
        else SPECTRAL_BACKEND_VERSION)
    out["spectral_tier"] = spectral_tier_for_row(
        has_emulator=_tierB_bundle is not None)
    if str(cast(object, out["spectral_tier"].iloc[0])) in ("A", "B"):
        # No silent tier inflation: reference/emulator quality may only be
        # claimed behind a validated manifest (SUNSTACK_TIERB_MANIFEST).
        from .spectral import validate_tierB_manifest

        if not config.TIERB_MANIFEST_PATH:
            msg = ("ERROR spectral: tier A/B claimed with no emulator manifest "
                   "configured (SUNSTACK_TIERB_MANIFEST unset). Build the corpus "
                   "with scripts/build_spectral_corpus.py first.")
            raise RuntimeError(msg)
        from pathlib import Path as _Path

        _ = validate_tierB_manifest(
            _json_object(_Path(config.TIERB_MANIFEST_PATH).read_text(encoding="utf-8")))
    # Temporary migration diagnostic: legacy value for comparison reports only.
    # Never used in ranking or UI headline scores after validation.
    out["legacy_absolute_tan_score_55_30_15"] = np.round(
        absolute_tan_score(num(out, "uv_index"), scol(out, "predicted_uva_wm2")), 1
    )
    out["absolute_tan_intensity_label"] = [
        grade_absolute(float(x)) for x in num(out, "tan_score_absolute_0_100").fillna(np.nan)
    ]

    # UVI source fusion: EPA/NWS operational (US public product) + CAMS
    # spectral + Open-Meteo Best Match (not GFS-only), bias-corrected
    # inverse-error weighting over unique providers via
    # state.fuse_uvi_unique_count. 127-snapshot verification (Sep 2026)
    # showed 1-day-lead OM MAE 0.48 bias -0.11 vs CAMS MAE 1.14 bias -1.03
    # (EPA unscored: bias 0 MAE 1.0 default); the weighted consensus trusts
    # skill over luck, and lone-source rows stay that source. Legacy OMx2
    # vote count rides along as a migration diagnostic.
    out["uvi_openmeteo"] = num(out, "uv_index")
    if "cams_uv_index" in out:
        out["uvi_cams"] = num(out, "cams_uv_index")
    else:
        out["uvi_cams"] = np.nan
    if "uvi_epa" in out:
        out["uvi_epa"] = num(out, "uvi_epa")
    else:
        out["uvi_epa"] = np.nan
    # Provider coverage: fraction of the three fused UVI providers (OM/CAMS/
    # EPA) finite on this row. Same transparency-only rule: no error-model
    # coupling until calibrated (see §11.4 comment on the model fraction).
    out["source_coverage_fraction"] = np.round((
        num(out, "uvi_openmeteo").notna().to_numpy().astype(int)
        + num(out, "uvi_cams").notna().to_numpy().astype(int)
        + num(out, "uvi_epa").notna().to_numpy().astype(int)
    ) / 3.0, 4)
    # Single fusion everywhere (contract §4): bias-corrected inverse-error
    # weights over unique providers via state.fuse_uvi_unique_count. The old
    # OMx2 vote median disagreed with the 30-min recompute on identical
    # inputs (4.95/5.62/NaN fused 4.95 hourly but 5.1 at :30), faking a
    # cross-product mismatch the gate correctly refused to publish.
    from .state import fuse_uvi_unique_count as _fuse

    _fused = _fuse(out)
    for _col in ("uvi_consensus", "uvi_consensus_sources",
                 "uvi_consensus_vote_count", "uvi_source_spread",
                 "uvi_source_values", "uvi_source_weights",
                 "uvi_sunny", "uvi_cloudy", "fusion_version",
                 # §5: the published fused value, the headline's provenance and
                 # its version. A stage that dropped them would silently lose
                 # the record of which UVI the headline is.
                 "uvi_fusion", "uvi_headline_source", "uvi_headline_version"):
        out[_col] = _fused[_col].to_numpy()
    # Independent erythemal channel (SED input) from the consensus UVI. NEVER
    # added to TanScore. Consensus resists one bad source; raw OM UVI kept as
    # uvi_openmeteo for display/debug. Missing consensus stays missing: only
    # confirmed night rows read as zero, so the SED integrator marks true gaps
    # instead of trapezoids through invented zeros.
    out["erythemal_irradiance_wm2"] = np.round(
        erythemal_irradiance_from_uvi(num(out, "uvi_consensus").to_numpy(dtype=float)), 5
    )
    # Separate UVA-dominant pigment-darkening channel (existing pigment only).
    try:
        out["pigment_darkening_effective_irradiance"] = np.round(
            pigment_darkening_from_broadband(
                np.asarray(uva, dtype=float), np.asarray(uvb, dtype=float)
            ), 5,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise RuntimeError(f"ERROR photobiology: {exc}") from exc
    out["pigment_darkening_endpoint"] = (
        "existing-pigment oxidation/redistribution / persistent darkening"
    )

    # Agreement modulates confidence below via all-source spread (never the
    # action-spectrum weighting or E_mel). Pairwise OM/CAMS difference kept
    # for back-compat; uvi_source_spread covers every source including EPA.
    with np.errstate(divide="ignore", invalid="ignore"):
        denom = np.maximum(
            np.maximum(num(out, "uvi_openmeteo").to_numpy(dtype=float),
                       num(out, "uvi_cams").to_numpy(dtype=float)), 0.5,
        )
        out["uvi_difference_absolute"] = (
            num(out, "uvi_openmeteo") - num(out, "uvi_cams")
        ).round(3)
        # Percent (0-100), not fraction: the old 0-1 storage rendered as
        # 0.4% instead of 35% wherever a % sign was appended (audit 100x bug).
        out["uvi_difference_percent"] = (
            100.0 * (num(out, "uvi_openmeteo") - num(out, "uvi_cams")).abs() / denom
        ).round(2)

    ref_path = calibration_dir / "local_reference.parquet"
    # Version-gate BEFORE scoring percentiles: a stale/missing version file
    # means the parquet may hold legacy-55/30/15 percentiles, which must never
    # be mixed into v4 overall opportunity. Reject first (NaN = unavailable),
    # mark loudly; validation WARNs downstream.
    out["local_reference_version"] = "unknown"
    out["local_reference_stale"] = True
    _ref_usable = False
    try:
        _ver_path = calibration_dir / "local_reference_version.json"
        if _ver_path.exists():
            _ver = _json_object(_ver_path.read_text(encoding="utf-8"))
            out["local_reference_version"] = str(
                _ver.get("tan_score_model_version", "unknown"))
            _model_ok = (_ver.get("tan_score_model_version")
                         == config.TAN_SCORE_MODEL_VERSION)
            # Contract §20.3: missing metadata is stale, not backward-compatible
            # "okay". Every key must match exactly; absent key = stale file.
            _spec_ok = (_ver.get("action_spectrum_version")
                        == config.ACTION_SPECTRUM_VERSION)
            _tier_ok = (_ver.get("spectral_backend_version")
                        == config.SPECTRAL_DEGRADED_BACKEND)
            _temp_ok = (_ver.get("temporal_semantics_version")
                        == config.TEMPORAL_SEMANTICS_VERSION)
            _refver_ok = (_ver.get("global_reference_version")
                          == config.GLOBAL_MELANOGENIC_REFERENCE_VERSION)
            _refval = _ver.get("global_reference_e_mel_wm2", None)
            _refval_ok = (_refval is not None and float(cast(SupportsFloat, _refval)) ==
                          float(config.GLOBAL_MELANOGENIC_REFERENCE_WM2))
            _ref_usable = bool(_model_ok and _spec_ok and _tier_ok and _temp_ok
                               and _refver_ok and _refval_ok)
            out["local_reference_stale"] = not _ref_usable
    except (OSError, ValueError, TypeError):
        pass
    local_ref = (pd.read_parquet(ref_path)
                 if (_ref_usable and ref_path.exists()) else pd.DataFrame())
    _lead_refs: dict[str, pd.DataFrame] = {}
    _lead_version = "unknown"
    try:
        _lead_path = calibration_dir / "lead_reference_manifest.json"
        if _lead_path.exists():
            _lead_manifest = _json_object(_lead_path.read_text(encoding="utf-8"))
            _lead_version = str(_lead_manifest.get("tan_score_model_version", "unknown"))
            _lead_model_ok = (_lead_manifest.get("tan_score_model_version")
                              == config.TAN_SCORE_MODEL_VERSION)
            _lead_spec_ok = (_lead_manifest.get("action_spectrum_version")
                             == config.ACTION_SPECTRUM_VERSION)
            _lead_tier_ok = (_lead_manifest.get("spectral_backend_version")
                             == config.SPECTRAL_DEGRADED_BACKEND)
            _lead_temp_ok = (_lead_manifest.get("temporal_semantics_version")
                             == config.TEMPORAL_SEMANTICS_VERSION)
            _lead_refver_ok = (_lead_manifest.get("global_reference_version")
                               == config.GLOBAL_MELANOGENIC_REFERENCE_VERSION)
            _lead_refval = _lead_manifest.get("global_reference_e_mel_wm2", None)
            _lead_refval_ok = (_lead_refval is not None
                               and float(cast(SupportsFloat, _lead_refval)) ==
                               float(config.GLOBAL_MELANOGENIC_REFERENCE_WM2))
            _lead_bands = _as_str_list(_lead_manifest.get("bands"))
            _lead_ok = (_lead_model_ok and _lead_spec_ok and _lead_tier_ok
                        and _lead_temp_ok and _lead_refver_ok and _lead_refval_ok)
            if _lead_ok and _lead_bands is not None:
                _lead_base = calibration_dir
                _lead_generation = _lead_manifest.get("generation")
                if (
                    isinstance(_lead_generation, str)
                    and _lead_generation
                    and _lead_generation not in {".", ".."}
                    and Path(_lead_generation).name == _lead_generation
                ):
                    _lead_base = (
                        calibration_dir
                        / "serving_reference_generations"
                        / _lead_generation
                    )
                for _band in _lead_bands:
                    if _band not in SERVING_REFERENCE_BANDS:
                        continue
                    _band_path = _lead_base / f"local_reference_serving_{_band}.parquet"
                    if _band_path.exists():
                        _band_ref = pd.read_parquet(_band_path)
                        if not _band_ref.empty:
                            _lead_refs[_band] = _band_ref
    except (AttributeError, OSError, ValueError, TypeError):
        _lead_refs = {}
    import logging as _logging

    if _lead_refs:
        out, _fallback = _add_serving_local_scores(out, _lead_refs, local_ref)
        out["local_reference_fallback"] = _fallback
        _served = ~_fallback
        if _served.any():
            out.loc[_served, "local_reference_version"] = _lead_version
            out.loc[_served, "local_reference_stale"] = False
        if _fallback.any():
            msg = ("Serving local reference unavailable for forecast lead; "
                   "falling back to legacy local_reference.parquet")
            _logging.getLogger("sunstack").warning(msg)
    else:
        out = add_local_scores(out, local_ref)
        out["local_reference_fallback"] = True
        msg = ("Serving local references unavailable; "
               "falling back to legacy local_reference.parquet")
        _logging.getLogger("sunstack").warning(msg)
    out["local_tan_label"] = [
        grade_local(float(x)) for x in num(out, "local_tan_score_0_100").fillna(np.nan)
    ]

    # Reliability from the calibrated error model (§11): confidence is a
    # monotonic transform of expected error, never of sunniness. Ensemble
    # strong-sun probability rides along as a separate product column.
    if forecast_confidence is not None and not forecast_confidence.empty and "time" in forecast_confidence:
        confidence_cols = [c for c in [
            "time", "ensemble_strong_sun_support_0_100", "strong_sun_probability_0_100",
            "deterministic_agreement_0_100",
            "sun_window_confidence_0_100",
        ] if c in forecast_confidence]
        if len(confidence_cols) > 1:
            out = out.merge(forecast_confidence.loc[:, confidence_cols], on="time", how="left")
    if "strong_sun_probability_0_100" in out:
        out["strong_sun_probability_0_100"] = num(out, "strong_sun_probability_0_100")
    elif "ensemble_strong_sun_support_0_100" in out:
        out["strong_sun_probability_0_100"] = num(out, "ensemble_strong_sun_support_0_100")
    else:
        out["strong_sun_probability_0_100"] = np.nan
    from .calibrate import estimate_expected_uvi_error as _estimate_err

    out = _estimate_err(out)
    out["uv_input_disagree"] = uv_ghi_disagree(out).to_numpy(dtype=bool)
    out["tan_forecast_confidence_0_100"] = apply_disagreement_penalty(
        out["tan_forecast_confidence_0_100"], out["uv_input_disagree"]
    )
    # All-source spread disagreement reduces confidence (physics untouched).
    # Spread is absolute UVI (not fractional): a 3-UVI split matters at any
    # level, and fractional thresholds go blind at low sun. Pairwise
    # uvi_difference_percent is kept for back-compat only.
    # Env-wired thresholds (audit: SUNSTACK_UVI_DISAGREE_* were read but
    # ignored). Absolute UVI spread stays the mechanism; env fractions scale
    # the defaults so stock config reproduces 1.0/2.0 exactly.
    _warn_thr = 1.0 * (config.UVI_DISAGREEMENT_WARN_FRAC / 0.35)
    _strong_thr = 2.0 * (config.UVI_DISAGREEMENT_STRONG_FRAC / 0.60)
    spread = pd.to_numeric(out["uvi_source_spread"], errors="coerce").fillna(0)
    strong = spread >= _strong_thr
    mild = (spread >= _warn_thr) & ~strong
    conf = pd.to_numeric(out["tan_forecast_confidence_0_100"], errors="coerce")
    conf = conf.where(~mild, conf * 0.85).where(~strong, conf * 0.65)
    out["tan_forecast_confidence_0_100"] = np.round(conf, 1)
    out["uvi_source_disagree"] = (mild | strong).to_numpy(dtype=bool)

    # Useful contextual diagnostics that deliberately do NOT get TanScore weight.
    out["humidity_context_pct"] = num(out, "relative_humidity_2m")
    out["wet_bulb_context_f"] = num(out, "wet_bulb_temperature_2m")
    out["wind_context_mph"] = num(out, "wind_speed_10m")
    out["precipitation_context_probability_pct"] = num(out, "precipitation_probability")
    out["skin_plane_standard"] = "horizontal environmental reference"
    try:
        from .spectral import apply_skin_plane as _apply_plane

        out = _apply_plane(out)
    except ValueError as exc:
        import logging as _logging

        _logging.getLogger("sunstack").error(
            "Skin-plane configuration invalid (tilt=%s, azimuth=%s): %s",
            config.SKIN_TILT_DEG, config.SKIN_AZIMUTH_DEG, exc)
        raise
    out = add_sun_posture(out)
    return out


def best_tan_windows(scored: pd.DataFrame) -> pd.DataFrame:
    if scored.empty:
        return scored
    out = scored.copy()
    daylight = num(out, "is_day").fillna(1) > 0
    out = out.loc[daylight].copy()
    # v5: fixed-duration physical dose is the ranking objective (§16.3); the
    # legacy Overall geometric composite is a deprecated product heuristic,
    # never the default ranking key (§2.5).
    if "overall_tan_opportunity_0_100" in out:
        out["tan_window_rank_value"] = num(out, "overall_tan_opportunity_0_100")
        out["tan_window_rank_basis"] = "legacy_composite_overall"
    else:
        confidence = num(out, "tan_forecast_confidence_0_100").fillna(50)
        out["tan_window_rank_value"] = (
            num(out, "tan_score_absolute_0_100") * 0.90 + confidence * 0.10
        )
        out["tan_window_rank_basis"] = "absolute_physics"
    return out.sort_values(["tan_window_rank_value", "tan_score_absolute_0_100"], ascending=False)
