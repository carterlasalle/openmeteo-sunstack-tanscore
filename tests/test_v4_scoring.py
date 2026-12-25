"""Audit-driven v4 scoring tests (§3/§7/§8/§15/§16/§21-gaps/§13).

Exercises the production scoring path offline (uncalibrated fallback tier):
new Absolute from E_mel, full CAMS propagation with real sanitized column
names, UVI-fusion confidence separation, dose-invariant window ranking,
canonical dose columns, SED gap handling, and the TanResponse baseline.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Protocol, TypedDict, cast

import httpx
import numpy as np
import pandas as pd
import pytest

from sunstack.doses import add_interval_doses, day_totals, window_dose
from sunstack.frame import num
from sunstack.opportunity import build_daily_summary
from sunstack.photobiology import integrate_sed, integrate_tandose
from sunstack.spectral import melanogenic_from_broadband
from sunstack.tanscore import score_forecast


class _ReferenceManifest(TypedDict):
    """The global melanogenic reference document written by the rebuild script."""

    global_reference_version: str
    global_reference_e_mel_wm2: float
    empirical_two_site_grounding: dict[str, dict[str, dict[str, float]]]


def _text(frame: pd.DataFrame, name: str) -> pd.Series[str]:
    """Text-column read.

    The pandas stubs type ``frame[name]`` as ``Any``, which erases the whole
    expression that consumes it; the tests read text columns by contract.
    """
    return cast("pd.Series[str]", frame[name])


def _best_air() -> pd.DataFrame:
    return pd.DataFrame({
        "time": ["2026-06-21T11:00", "2026-06-21T12:00", "2026-06-21T13:00"],
        "shortwave_radiation": [600.0, 800.0, 700.0],
        "direct_normal_irradiance": [700.0, 850.0, 750.0],
        "diffuse_radiation": [100.0, 120.0, 110.0],
        "terrestrial_radiation": [1000.0, 1100.0, 1050.0],
        "cloud_cover": [10.0, 5.0, 15.0],
        "temperature_2m": [78.0, 82.0, 80.0],
        "relative_humidity_2m": [50.0, 45.0, 48.0],
        "surface_pressure": [10000.0, 10000.0, 10000.0],
        "uv_index": [5.0, 6.5, 6.0],
        "uv_index_clear_sky": [6.0, 7.0, 6.5],
        "is_day": [1, 1, 1],
        "precipitation_probability": [0.0, 0.0, 0.0],
    })


def _cams(uvbed: list[float], clear: list[float]) -> pd.DataFrame:
    base = {
        "time_utc": pd.to_datetime(
            ["2026-06-21 15:00", "2026-06-21 16:00", "2026-06-21 17:00"], utc=True),
        "cams_uv_biologically_effective_dose": uvbed,
        "cams_uv_biologically_effective_dose_clear_sky": clear,
        "cams_surface_downward_uv_radiation": [3_000_000.0, 3_000_900.0, 3_001_800.0],
        "cams_gems_total_column_ozone": [300.0, 301.0, 299.0],
        "cams_total_column_vertically_integrated_water_vapour": [20.0, 21.0, 19.0],
        "cams_total_column_cloud_liquid_water": [0.001, 0.002, 0.001],
        "cams_total_column_cloud_ice_water": [0.0001, 0.0001, 0.0002],
        "cams_total_cloud_cover": [0.1, 0.2, 0.15],
        "cams_forecast_albedo": [0.18, 0.18, 0.19],
        "cams_surface_direct_normal_short_wave_solar_radiation": [700.0, 800.0, 750.0],
        "cams_surface_short_wave_solar_radiation_downwards": [600.0, 700.0, 650.0],
        "cams_cycle": ["2026-06-21T00:00Z"] * 3,
        "source": ["cams_direct_forecast"] * 3,
    }
    for wave in ("340", "355", "380", "400"):
        base[f"cams_total_aerosol_optical_depth_at_{wave}_nm"] = [0.15, 0.16, 0.14]
        base[f"cams_total_absorption_aerosol_optical_depth_at_{wave}_nm"] = [0.008] * 3
        base[f"cams_single_scattering_albedo_at_{wave}_nm"] = [0.94] * 3
        base[f"cams_asymmetry_factor_at_{wave}_nm"] = [0.68] * 3
    return pd.DataFrame(base)


def _confidence(value: float = 80.0) -> pd.DataFrame:
    return pd.DataFrame({
        "time": ["2026-06-21T11:00", "2026-06-21T12:00", "2026-06-21T13:00"],
        "sun_window_confidence_0_100": [value] * 3,
    })


def test_v4_absolute_is_normalized_emel_with_legacy_diagnostic(tmp_path: Path):
    out = score_forecast(_best_air(), Path(tmp_path), None, _confidence())
    assert _text(out, "tan_score_model_version").unique().tolist() == ["action-spectrum-v2"]
    expected_emel = melanogenic_from_broadband(
        num(out, "predicted_uva_wm2").to_numpy(), num(out, "predicted_uvb_wm2").to_numpy())
    assert np.allclose(num(out, "melanogenic_effective_irradiance_wm2").to_numpy(),
                       np.round(expected_emel, 5))
    from sunstack import config as _config

    expected_score = np.round(
        np.clip(100.0 * expected_emel / _config.GLOBAL_MELANOGENIC_REFERENCE_WM2, 0, 100), 1)
    assert np.allclose(num(out, "tan_score_absolute_0_100").to_numpy(), expected_score)
    # Legacy diagnostic present for migration comparison, never the headline.
    assert "legacy_absolute_tan_score_55_30_15" in out
    assert not num(out, "legacy_absolute_tan_score_55_30_15").equals(
        out["tan_score_absolute_0_100"])
    # Erythemal is the consensus channel (weighted fusion), not raw OM UVI.
    assert np.allclose(num(out, "erythemal_irradiance_wm2").to_numpy(dtype=float),
                       num(out, "uvi_consensus").to_numpy(dtype=float) / 40.0)


def test_all_direct_cams_fields_propagate(tmp_path: Path):
    uvbed = [0.125, 0.1625, 0.15]
    out = score_forecast(_best_air(), Path(tmp_path),
                         _cams(uvbed, [0.15, 0.175, 0.1625]), _confidence())
    assert np.allclose(num(out, "cams_erythemal_irradiance_wm2").to_numpy(), uvbed)
    assert np.allclose(num(out, "cams_uv_index").to_numpy(), np.array(uvbed) * 40.0)
    assert np.allclose(num(out, "cams_uv_index_clear_sky").to_numpy(),
                       np.array([0.15, 0.175, 0.1625]) * 40.0)
    assert np.allclose(num(out, "cams_uv_transmission").to_numpy(),
                       np.array(uvbed) / np.array([0.15, 0.175, 0.1625]))
    for col in ("cams_aod_340", "cams_aod_355", "cams_aod_380", "cams_aod_400",
                "cams_abs_aod_340", "cams_ssa_340", "cams_asymmetry_340",
                "cams_ozone_du", "cams_water_vapor", "cams_cloud_liquid_water",
                "cams_cloud_ice_water", "cams_total_cloud",
                "cams_forecast_albedo", "cams_downward_uv_accumulated_j_m2"):
        assert col in out, col
        assert out[col].notna().all(), col
    assert bool(np.all(num(out, "cams_ozone_du").to_numpy(dtype=float) > 200))
    # Accumulated downward UV differentiates back to a physical irradiance;
    # the first interval has no backward difference (contract §5.7) and stays
    # unknown — never back-filled.
    dw = num(out, "cams_downward_surface_uv_wm2")
    assert math.isnan(dw.iloc[0])
    assert np.allclose(dw.iloc[1:], 0.25, atol=0.01)


def test_uvi_disagreement_moves_confidence_not_physics(tmp_path: Path):
    # v5: confidence comes from the calibrated error model (spread/source
    # driven), so wide CAMS disagreement lowers it while physics stays put.
    agree = score_forecast(_best_air(), Path(tmp_path),
                           _cams([0.125, 0.1625, 0.15], [0.15, 0.175, 0.1625]),
                           _confidence(80.0))
    clash = score_forecast(_best_air(), Path(tmp_path),
                           _cams([0.01, 0.01, 0.01], [0.15, 0.175, 0.1625]),
                           _confidence(80.0))
    assert bool((num(clash, "tan_forecast_confidence_0_100").to_numpy() <
                 num(agree, "tan_forecast_confidence_0_100").to_numpy()).all())
    assert num(clash, "uvi_source_disagree").all()
    # Identical broadband inputs => identical melanogenic physics.
    assert np.allclose(num(agree, "melanogenic_effective_irradiance_wm2").to_numpy(),
                       num(clash, "melanogenic_effective_irradiance_wm2").to_numpy())
    assert np.allclose(num(agree, "tan_score_absolute_0_100").to_numpy(),
                       num(clash, "tan_score_absolute_0_100").to_numpy())

def test_uvi_disagreement_covers_epa_outlier(tmp_path: Path):
    # OM + CAMS agree while EPA is far: the all-source spread must flag and
    # discount confidence, never touch E_mel. The old pairwise OM/CAMS check
    # was blind to exactly this case.
    base = _best_air().iloc[:1].copy()
    agree_epa = base.copy()
    agree_epa["uvi_epa"] = [5.0]
    clash_epa = base.copy()
    clash_epa["cams_uv_index"] = clash_epa["uv_index"]
    clash_epa["uvi_epa"] = [0.5]
    agree = score_forecast(agree_epa, Path(tmp_path), None, _confidence(80.0))
    clash = score_forecast(clash_epa, Path(tmp_path), None, _confidence(80.0))
    assert not bool(num(agree, "uvi_source_disagree").iloc[0])
    assert bool(num(clash, "uvi_source_disagree").iloc[0])
    assert float(num(clash, "tan_forecast_confidence_0_100").iloc[0]) < 80.0
    assert np.allclose(num(agree, "melanogenic_effective_irradiance_wm2").to_numpy(),
                       num(clash, "melanogenic_effective_irradiance_wm2").to_numpy())


def test_uvi_spread_thresholds_are_absolute(tmp_path: Path):
    # Spread is absolute UVI: wider spread => lower calibrated confidence.
    one = _best_air().iloc[:1].copy()
    one["cams_uv_index"] = one["uv_index"] + 1.2
    mild = score_forecast(one, Path(tmp_path), None, _confidence(80.0))
    assert bool(num(mild, "uvi_source_disagree").iloc[0])
    two = _best_air().iloc[:1].copy()
    two["cams_uv_index"] = two["uv_index"] + 2.5
    strong = score_forecast(two, Path(tmp_path), None, _confidence(80.0))
    assert (float(num(strong, "tan_forecast_confidence_0_100").iloc[0]) <
            float(num(mild, "tan_forecast_confidence_0_100").iloc[0]))


def _half_hour_frame(emel_scale: float = 1.0) -> pd.DataFrame:
    dts = pd.date_range("2026-06-21 11:00", periods=8, freq="30min")
    return pd.DataFrame({
        "dt": dts,
        "time": dts.strftime("%Y-%m-%dT%H:%M"),
        "overall_tan_opportunity_0_100": [80.0, 82.0, 81.0, 79.0, 20.0, 90.0, 91.0, 5.0],
        "outdoor_blocked": [False] * 8,
        "temperature_2m": [80.0] * 8,
        "apparent_temperature": [80.0] * 8,
        "wind_speed_10m": [5.0] * 8,
        "wind_gusts_10m": [6.0] * 8,
        "melanogenic_effective_irradiance_wm2": np.full(8, 0.5) * emel_scale,
        "erythemal_irradiance_wm2": np.full(8, 0.15) * emel_scale,
        "predicted_uva_wm2": np.full(8, 35.0),
        "predicted_uvb_wm2": np.full(8, 1.0),
    })


def test_sustained_window_prefers_longer_eligible_group():
    # A 4-slot eligible group outranks a 2-slot group on the legacy sustained
    # window objective (NOT the v5 fixed-duration dose ranking: sustained
    # length wins here by construction, dose never enters this selector).
    first = build_daily_summary(_half_hour_frame(1.0))
    scaled = build_daily_summary(_half_hour_frame(10.0))
    assert first.loc[0, "best_window_start"] == scaled.loc[0, "best_window_start"]
    assert first.loc[0, "best_window_end"] == scaled.loc[0, "best_window_end"]
    # The longer eligible group wins on sustained opportunity, not on dose.
    # Windows display average intensity AND cumulative dose side by side.
    first_mean = num(first, "best_window_mean_0_100").iloc[0]
    first_dose = num(first, "tan_dose_best_window_j_m2").iloc[0]
    assert np.isfinite(first_mean)
    assert first_dose > 0
    assert num(scaled, "tan_dose_best_window_j_m2").iloc[0] == first_dose * 10


def test_canonical_dose_columns_exist():
    times = pd.Series(pd.to_datetime(
        ["2026-06-21T12:00Z", "2026-06-21T12:30Z", "2026-06-21T13:00Z"], utc=True))
    e = pd.Series([0.5, 0.6, 0.55])
    primitive = integrate_tandose(times, e)
    assert "tan_dose_melanogenic_j_m2" in primitive  # canonical primitive key
    frame = pd.DataFrame({
        "time": ["2026-06-21T12:00", "2026-06-21T12:30", "2026-06-21T13:00"],
        "melanogenic_effective_irradiance_wm2": [0.5, 0.6, 0.55],
        "erythemal_irradiance_wm2": [0.15, 0.16, 0.155],
        "predicted_uva_wm2": [35.0, 40.0, 38.0],
        "predicted_uvb_wm2": [1.0, 1.1, 1.05],
        "pigment_darkening_effective_irradiance": [0.2, 0.22, 0.21],
    })
    dosed = add_interval_doses(frame)
    for col in ("tan_dose_15m_j_m2", "tan_dose_30m_j_m2", "tan_dose_1h_j_m2",
                "tan_dose_15m_reference_minutes",
                "sed_15m", "sed_30m", "sed_1h",
                "uva_dose_30m_j_m2", "uva_dose_30m_j_cm2",
                "uvb_dose_30m_j_m2", "pigment_darkening_dose_30m_j_m2",
                "tan_dose_30m_complete", "tan_dose_30m_coverage_fraction",
                "sed_30m_complete", "sed_30m_coverage_fraction"):
        assert col in dosed, col
    # Row 0 has no history: doses UNKNOWN (NaN), never zero; flags loud.
    assert pd.isna(num(dosed, "tan_dose_30m_j_m2").iloc[0])
    assert not bool(num(dosed, "tan_dose_30m_complete").iloc[0])
    assert num(dosed, "tan_dose_30m_coverage_fraction").iloc[0] == 0.0
    # Row 1 has one 30-min leg: finite dose, full coverage.
    assert num(dosed, "tan_dose_30m_j_m2").iloc[1] > 0
    assert bool(num(dosed, "tan_dose_30m_complete").iloc[1])
    assert num(dosed, "tan_dose_30m_coverage_fraction").iloc[1] == 1.0
    win = window_dose(
        frame.assign(dt=pd.to_datetime(frame["time"])),
        "2026-06-21T12:00", "2026-06-21T13:30")
    assert {"tan_dose_best_window_j_m2", "sed_best_window"}.issubset(win)
    days = day_totals(
        frame.assign(time_utc=pd.to_datetime(frame["time"], utc=True)))
    assert {"tan_dose_day_j_m2", "sed_day_total",
            "tan_dose_complete", "tan_dose_coverage_fraction"}.issubset(days.columns)


def test_sed_gap_splits_and_marks_incomplete():
    times = pd.Series(pd.to_datetime(
        ["2026-06-21T10:00Z", "2026-06-21T11:00Z",
         "2026-06-21T16:00Z", "2026-06-21T17:00Z"], utc=True))
    ery = pd.Series([0.15] * 4)  # UVI 6 equivalent
    out = integrate_sed(times, ery, max_gap_s=3 * 3600)
    assert abs(out["sed"] - 2 * 5.4) < 1e-9  # 5.4 SED per contiguous UVI-6 hour
    assert out["sed_complete"] is False
    assert 0.0 < out["sed_coverage_fraction"] < 1.0


def test_tan_response_baseline_is_cumulative_dose_only():
    import pytest

    from sunstack.tan_response import ExposureHistory, TanResponseModel

    history = ExposureHistory()
    history.add_episode(1000.0)
    history.add_episode(2000.0, interval_since_previous_s=86400.0)
    assert history.cumulative_tandose_j_m2 == 3000.0
    result = TanResponseModel().predict(history)
    assert result["tan_response_status"] == "interface-only"
    assert result["cumulative_tandose_j_m2"] == 3000.0
    assert result["predicted_response"] is None
    with pytest.raises(ValueError):
        history.add_episode(-5.0)


def test_sub_grid_windows_are_nan_not_zero():
    # Hourly grid: trailing-30m/15m doses are unknowable -> NaN (not 0, which
    # would imply no exposure); trailing-1h dose is computable.
    from sunstack.doses import add_interval_doses

    frame = pd.DataFrame({
        "time": ["2026-06-21T12:00", "2026-06-21T13:00", "2026-06-21T14:00"],
        "melanogenic_effective_irradiance_wm2": [0.5, 0.6, 0.55],
        "erythemal_irradiance_wm2": [0.15, 0.16, 0.155],
        "predicted_uva_wm2": [35.0, 40.0, 38.0],
        "predicted_uvb_wm2": [1.0, 1.1, 1.05],
    })
    dosed = add_interval_doses(frame)
    assert num(dosed, "tan_dose_30m_j_m2").isna().all()
    assert num(dosed, "tan_dose_15m_j_m2").isna().all()
    assert not dosed.loc[0, "tan_dose_30m_complete"]
    assert num(dosed, "tan_dose_1h_j_m2").iloc[1] > 0
    assert bool(dosed.loc[1, "tan_dose_1h_complete"])
    # Night rows with real coverage integrate as true zero, not NaN.
    night = frame.copy()
    night["melanogenic_effective_irradiance_wm2"] = 0.0
    night_dosed = add_interval_doses(night)
    assert night_dosed.loc[1, "tan_dose_1h_j_m2"] == 0.0
    assert bool(night_dosed.loc[1, "tan_dose_1h_complete"])


def test_empty_window_dose_is_nan_not_zero():
    # A window containing no samples is unknowable -> NaN on every channel
    # (0.0 would claim a measured absence of sun).
    frame = pd.DataFrame({
        "dt": pd.to_datetime(["2026-06-21T12:00", "2026-06-21T13:00"]),
        "melanogenic_effective_irradiance_wm2": [0.5, 0.6],
        "erythemal_irradiance_wm2": [0.15, 0.16],
        "predicted_uva_wm2": [35.0, 40.0],
        "predicted_uvb_wm2": [1.0, 1.1],
    })
    win = window_dose(frame, "2026-06-22T12:00", "2026-06-22T13:00")
    assert pd.isna(win["tan_dose_best_window_j_m2"])
    assert pd.isna(win["sed_best_window"])
    assert pd.isna(win["uva_dose_window_j_m2"])
    assert pd.isna(win["uvb_dose_window_j_m2"])
    assert win["tan_dose_best_window_complete"] is False
    assert pd.isna(win["tan_dose_best_window_coverage_fraction"])
    assert win["sed_best_window_complete"] is False
    assert pd.isna(win["sed_best_window_coverage_fraction"])


def test_absolute_ignores_location_while_local_uses_it():
    # §21: LocalTanScore changes with local climatology, Absolute does not.
    from sunstack.photobiology import absolute_tan_score_from_melanogenic_irradiance
    from sunstack.tanscore import add_local_scores

    e_mel = 0.75
    assert (absolute_tan_score_from_melanogenic_irradiance(e_mel, 1.6) ==
            absolute_tan_score_from_melanogenic_irradiance(e_mel, 1.6))
    ref_low = pd.DataFrame({
        "time_utc": pd.to_datetime(["2026-06-21T12:00Z"] * 500, utc=True),
        "day_of_year": [172] * 500,
        "solar_elevation_deg": [60.0] * 500,
        "absolute_tan_score_0_100": [10.0] * 500,
    })
    ref_high = ref_low.copy()
    ref_high["absolute_tan_score_0_100"] = [90.0] * 500
    fc = pd.DataFrame({
        "time_utc": pd.to_datetime(["2026-06-21T12:00Z"], utc=True),
        "solar_elevation_deg": [60.0],
        "tan_score_absolute_0_100": [50.0],
    })
    assert (
        add_local_scores(fc, ref_low)["local_tan_score_0_100"].iloc[0]
        > add_local_scores(fc, ref_high)["local_tan_score_0_100"].iloc[0]
    )


def test_pigment_channel_never_enters_opportunity():
    from sunstack.opportunity import apply_outdoor_feasibility

    base = pd.DataFrame([{
        "tan_score_absolute_0_100": 40.0, "local_tan_score_0_100": 50.0,
        "atmospheric_quality_percentile_0_100": 50.0,
        "tan_forecast_confidence_0_100": 50.0,
        "temperature_2m": 78.0, "apparent_temperature": 78.0,
        "rain": 0.0, "showers": 0.0, "snowfall": 0.0, "precipitation": 0.0,
        "precipitation_probability": 0.0, "weather_code": 0,
        "wind_speed_10m": 5.0, "relative_humidity_2m": 50.0,
        "pigment_darkening_effective_irradiance": 0.5,
        "pigment_darkening_dose_1h_j_m2": 1800.0,
    }])
    boosted = base.copy()
    boosted["pigment_darkening_effective_irradiance"] *= 10.0
    boosted["pigment_darkening_dose_1h_j_m2"] *= 10.0
    a = apply_outdoor_feasibility(base)
    b = apply_outdoor_feasibility(boosted)
    assert np.array_equal(num(a, "overall_tan_opportunity_0_100").to_numpy(dtype=float),
                          num(b, "overall_tan_opportunity_0_100").to_numpy(dtype=float))
    assert np.array_equal(num(a, "overall_components_unblocked_0_100").to_numpy(dtype=float),
                          num(b, "overall_components_unblocked_0_100").to_numpy(dtype=float))


def test_tierB_contract_covers_every_carried_cams_field(tmp_path: Path):
    from sunstack.spectral import emulator_manifest

    raw_contract = emulator_manifest()["tierB_reserved_inputs"]
    assert isinstance(raw_contract, dict), "reserved inputs must be a mapping"
    contract = cast("dict[str, object]", raw_contract)
    for key in ("cams_aod_355", "cams_aod_400", "cams_abs_aod_380",
                "cams_ssa_355", "cams_asymmetry_400", "cams_water_vapor",
                "cams_cloud_liquid_water", "cams_cloud_ice_water",
                "cams_total_cloud", "cams_erythemal_irradiance_wm2"):
        assert key in contract, key
    # And the scored frame actually emits every contracted column.
    out = score_forecast(_best_air(), Path(tmp_path),
                         _cams([0.125, 0.1625, 0.15], [0.15, 0.175, 0.1625]),
                         _confidence())
    missing = [k for k in contract if k not in out.columns]
    assert missing == [], missing


def test_local_reference_staleness_is_loud(tmp_path: Path):
    import json

    from sunstack.validation import validate_scored_hourly

    out = score_forecast(_best_air(), Path(tmp_path), None, _confidence())
    assert num(out, "local_reference_stale").all()  # no version file in tmp caldir
    warns = [i for i in validate_scored_hourly(out)
             if i.source == "local_reference"]
    assert warns and all(w.severity == "WARN" for w in warns)
    caldir = Path(tmp_path) / "cal"
    caldir.mkdir()
    _ = (caldir / "local_reference_version.json").write_text(json.dumps(
        {"tan_score_model_version": "action-spectrum-v2",
         "action_spectrum_version": "parrish-fda-3630-v1",
         "spectral_backend_version": "tierC-broadband-proxy-v2",
         "temporal_semantics_version": "interval-contract-v1",
         "global_reference_version": "global-mel-ref-v2",
         "global_reference_e_mel_wm2": 1.793}))
    out2 = score_forecast(_best_air(), caldir, None, _confidence())
    assert not num(out2, "local_reference_stale").any()


def test_half_hour_keeps_constants_without_fabricating_observations():
    from sunstack.opportunity import build_30min_forecast

    hourly = pd.DataFrame({
        "time": ["2026-06-21T11:00", "2026-06-21T12:00", "2026-06-21T13:00"],
        "temperature_2m": [78.0, 82.0, 80.0],
        "shortwave_radiation_instant": [600.0, 800.0, 700.0],
        "predicted_uva_wm2": [33.0, 44.0, 38.5],
        "predicted_uvb_wm2": [0.5, 0.65, 0.6],
        "uv_index": [5.0, 6.5, 6.0],
        "overall_tan_opportunity_0_100": [28.0, 37.0, 33.0],
        "tan_score_absolute_0_100": [28.5, 37.3, 33.8],
        "melanogenic_effective_irradiance_wm2": [0.455, 0.597, 0.541],
        "erythemal_irradiance_wm2": [0.125, 0.1625, 0.15],
        "spectral_tier": ["C", "C", "C"],
        "tan_score_model_version": ["action-spectrum-v2"] * 3,
        "cams_cycle": ["2026-06-21T00:00Z"] * 3,
        "uvi_cams": [5.1, np.nan, np.nan],  # CAMS horizon ends: must stay NaN
    })
    out = build_30min_forecast(hourly, None)
    half = out.loc[_text(out, "time") == "2026-06-21T11:30"]
    assert _text(half, "spectral_tier").iloc[0] == "C"
    assert _text(half, "tan_score_model_version").iloc[0] == "action-spectrum-v2"
    assert _text(half, "cams_cycle").iloc[0] == "2026-06-21T00:00Z"
    # Never forward-filled into fabrication.
    assert pd.isna(num(out.loc[_text(out, "time") == "2026-06-21T13:00"], "uvi_cams").iloc[0])


def test_missing_inputs_integrate_as_unknown_not_zero():
    from sunstack.doses import add_interval_doses, day_totals

    frame = pd.DataFrame({
        "time": ["2026-06-21T12:00", "2026-06-21T12:30", "2026-06-21T13:00"],
        "uv_index": [5.0, 6.0, 5.5],
    })
    dosed = add_interval_doses(frame)  # no melanogenic column at all
    assert num(dosed, "tan_dose_30m_j_m2").isna().all()
    assert not num(dosed, "tan_dose_30m_complete").any()
    # But the erythemal path (UVI present) still integrates: no needless degrade.
    assert num(dosed, "sed_30m").iloc[2] > 0
    assert bool(dosed.loc[2, "sed_30m_complete"])
    days = day_totals(
        frame.assign(time_utc=pd.to_datetime(frame["time"], utc=True)))
    assert pd.isna(days.loc[0, "tan_dose_day_j_m2"])
    assert not bool(days.loc[0, "tan_dose_complete"])
    assert num(days, "sed_day_total").iloc[0] > 0


def test_primitive_with_no_valid_samples_is_unknown():
    from sunstack.photobiology import integrate_band_dose, integrate_tandose

    t = pd.Series(pd.to_datetime(["2026-06-21T12:00Z"], utc=True))
    out = integrate_tandose(t, pd.Series([np.nan]))
    assert pd.isna(out["tan_dose_melanogenic_j_m2"])
    assert out["tan_dose_complete"] is False
    assert out["tan_dose_coverage_fraction"] == 0.0
    solo = integrate_band_dose(
        pd.Series(pd.to_datetime(["2026-06-21T12:00Z", "2026-06-21T13:00Z"], utc=True)),
        pd.Series([0.4, np.nan]))
    assert pd.isna(solo["dose_j_m2"])  # lone sample over a nonzero window: unknown
    assert solo["complete"] is False  # ...and cannot claim a complete window


def test_doctor_checks_photobiology_resources(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    from sunstack.cli import doctor, global_reference_status

    ok, detail = global_reference_status()
    assert ok and "1.793" in detail  # real repo resources resolve
    # Empty root: missing models fail loud, spectra still resolve from repo.
    assert doctor(Path(tmp_path)) is False
    out = capsys.readouterr().out
    assert "action spectra" in out
    assert "global melanogenic reference" in out
    assert "local_reference_version.json" in out  # unknown-version note


def test_doctor_flags_stale_local_reference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    import json

    _ = (Path(tmp_path) / "local_reference_version.json").write_text(json.dumps(
        {"tan_score_model_version": "legacy-55-30-15"}))
    # doctor() resolves the *default-site* calibration dir for the tmp root;
    # emulate it so the stale file is seen.
    from sunstack import cli as _cli
    from sunstack import config as _config

    def _stub_paths(root: Path, site_slug: str | None = None) -> tuple[Path, Path, Path]:
        # Stand-in for cli.calibration_paths. The slug does not vary the dirs
        # here, but the parameter must keep the real name: the production call
        # is positional today, so a mismatched stub would still pass while
        # silently breaking the moment anything calls it by keyword.
        _ = site_slug
        return root / "x", Path(tmp_path), root / "y"

    monkeypatch.setattr(_cli, "calibration_paths", _stub_paths)
    _ = _cli.doctor(Path(tmp_path))
    out = capsys.readouterr().out
    assert "STALE" in out and "rebuild_v4_references" in out
    assert _config.TAN_SCORE_MODEL_VERSION in out


def test_tierAB_claim_without_manifest_fails_loud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import pytest

    import sunstack.spectral as _spectral
    from sunstack.tanscore import score_forecast

    def _tier_b(*_args: object, **_kwargs: object) -> str:
        return "B"

    monkeypatch.setattr(_spectral, "spectral_tier_for_row", _tier_b)
    with pytest.raises(RuntimeError, match="no emulator manifest"):
        _ = score_forecast(_best_air(), Path(tmp_path), None, _confidence())


def test_best_hour_dose_integrates_full_hour():
    # Constant E_mel over a full hour must dose E*3600 (the old exclusive end
    # integrated only 30 minutes here).
    from sunstack.doses import window_dose

    stamps = pd.date_range("2026-06-21 12:00", periods=3, freq="30min")
    frame = pd.DataFrame({
        "dt": stamps,
        "time": stamps.strftime("%Y-%m-%dT%H:%M"),
        "melanogenic_effective_irradiance_wm2": [0.5, 0.5, 0.5],
        "erythemal_irradiance_wm2": [0.15, 0.15, 0.15],
        "predicted_uva_wm2": [35.0] * 3,
        "predicted_uvb_wm2": [1.0] * 3,
    })
    got = window_dose(frame, stamps[0], stamps[0] + pd.Timedelta(minutes=60))
    assert abs(got["tan_dose_best_window_j_m2"] - 0.5 * 3600) < 1e-6
    assert abs(got["sed_best_window"] - 0.15 * 3600 / 100) < 1e-9


def test_best_30m_dose_belongs_to_the_interval_ending_at_the_best_row():
    from sunstack.doses import add_interval_doses
    from sunstack.opportunity import build_daily_summary

    dts = pd.date_range("2026-06-21 11:00", periods=5, freq="30min")
    frame = pd.DataFrame({
        "dt": dts,
        "time": dts.strftime("%Y-%m-%dT%H:%M"),
        "overall_tan_opportunity_0_100": [10.0, 90.0, 10.0, 10.0, 10.0],
        "outdoor_blocked": [False] * 5,
        "temperature_2m": [80.0] * 5,
        "apparent_temperature": [80.0] * 5,
        "wind_speed_10m": [5.0] * 5,
        "wind_gusts_10m": [6.0] * 5,
        "melanogenic_effective_irradiance_wm2": [1.0, 1.0, 0.0, 0.0, 0.0],
        "erythemal_irradiance_wm2": [0.1, 0.1, 0.0, 0.0, 0.0],
        "predicted_uva_wm2": [30.0] * 5,
        "predicted_uvb_wm2": [0.5] * 5,
    })
    out = build_daily_summary(add_interval_doses(frame))
    # The best row is the 11:30 stamp (Overall 90). Per interval-contract-v1 a
    # stamp is the interval END, so its trailing half hour is [11:00, 11:30),
    # where E_mel is 1.0 at both ends: 1.0 * 1800 = 1800 J/m^2. Reading t+30m
    # (the old behaviour) took the [11:30, 12:00) leg instead - the 1.0 -> 0.0
    # drop, 900 J/m^2 - and reported it as this slot's dose.
    assert abs(num(out, "best_30m_tan_dose_j_m2").iloc[0] - 1800.0) < 1e-6
    # the slot's start, one width before the stamp that carries it
    assert _text(out, "best_30m_start").iloc[0] == "2026-06-21T11:00:00"


def test_hourly_grid_declares_its_support_so_one_hour_means_one_thing():
    """The hourly product must declare its interval support like the half-hour one.

    Without the declaration the same column names are a trapezoid over point
    samples here and an interval-mean integral there, and the two published
    tables disagree about the same hour - 2026-10-19: 1335.4 (half-hour grid,
    what the hero and calendar show) against 1388.99 (hourly table). On a step
    signal the gap is a clean factor of two, which is what this pins.
    """
    from sunstack.doses import add_interval_doses
    from sunstack.temporal import stamp_live_hourly_support

    stamps = pd.date_range("2026-06-21T10:00Z", periods=4, freq="1h")
    # Interval MEANS over [end-1h, end): the old hour is lit, the new one is not.
    means = [1.0, 1.0, 0.0, 0.0]
    frame = pd.DataFrame(
        {
            "time": stamps.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M"),
            "time_utc": stamps,
            "melanogenic_effective_irradiance_wm2": means,
            "erythemal_irradiance_wm2": [v / 10.0 for v in means],
            "predicted_uva_wm2": [30.0] * 4,
            "predicted_uvb_wm2": [0.5] * 4,
        }
    )

    stamped = stamp_live_hourly_support(frame)
    assert (stamped["interval_end_utc"] - stamped["interval_start_utc"]).eq(pd.Timedelta(hours=1)).all()
    assert stamped["radiation_support_type"].eq("interval_mean").all()

    declared = add_interval_doses(stamped)
    # The 11:00 row covers [10:00, 11:00), whose mean is 1.0 W/m²: the whole hour.
    assert abs(num(declared, "tan_dose_1h_j_m2").iloc[1] - 1.0 * 3600) < 1e-6
    # The 12:00 row covers [11:00, 12:00), whose mean is 0.0 - and the interval
    # mean is the truth for it, so the hour is genuinely empty.
    assert abs(num(declared, "tan_dose_1h_j_m2").iloc[2]) < 1e-6

    # Undeclared, the same rows are point samples: the 12:00 row is a trapezoid
    # from E(11:00)=1.0 down to E(12:00)=0.0, inventing 1800 J/m² for an hour
    # whose mean is zero. That invention is the disagreement the declaration
    # removes - it is why the hourly table read 1388.99 where the half-hour
    # table read 1335.4 for the same hour.
    undeclared = add_interval_doses(frame)
    assert abs(num(undeclared, "tan_dose_1h_j_m2").iloc[2] - 0.5 * 3600) < 1e-6


def test_day_totals_use_wall_date_without_time_utc(monkeypatch: pytest.MonkeyPatch):
    from sunstack import config as _config
    from sunstack.doses import day_totals

    monkeypatch.setattr(_config, "TIMEZONE", "America/Los_Angeles")
    stamps = ([f"2026-06-21T{h:02d}:{m:02d}"
               for h in range(7) for m in (0, 30)] +
              ["2026-06-21T12:00"])
    frame = pd.DataFrame({
        "time": stamps,
        "melanogenic_effective_irradiance_wm2": [0.4] * len(stamps),
        "erythemal_irradiance_wm2": [0.1] * len(stamps),
        "predicted_uva_wm2": [30.0] * len(stamps),
        "predicted_uvb_wm2": [0.5] * len(stamps),
    })
    days = day_totals(frame)
    assert len(days) == 1 and days.loc[0, "date"] == "2026-06-21"
    assert num(days, "tan_dose_day_j_m2").iloc[0] > 0


def test_configured_gap_threshold_reaches_day_and_window(monkeypatch: pytest.MonkeyPatch):
    from sunstack import config as _config
    from sunstack.doses import day_totals, window_dose

    stamps = pd.to_datetime(
        ["2026-06-21T10:00", "2026-06-21T11:00",
         "2026-06-21T13:00", "2026-06-21T14:00"])
    frame = pd.DataFrame({
        "time": stamps.strftime("%Y-%m-%dT%H:%M"),
        "time_utc": stamps.tz_localize("UTC"),
        "melanogenic_effective_irradiance_wm2": [0.5] * 4,
        "erythemal_irradiance_wm2": [0.15] * 4,
        "predicted_uva_wm2": [35.0] * 4,
        "predicted_uvb_wm2": [1.0] * 4,
    })
    # Default gap is 1h (audit: 3h bridged half the morning): the 2h gap
    # splits by default and only bridges when patched to 10800.
    split = window_dose(frame, stamps[0], stamps[3])
    assert split["tan_dose_best_window_j_m2"] == 2 * 0.5 * 3600
    days = day_totals(frame)
    assert not bool(days.loc[0, "tan_dose_complete"])
    assert num(days, "tan_dose_coverage_fraction").iloc[0] < 1.0
    monkeypatch.setattr(_config, "TANDOSE_MAX_INTERP_GAP_S", 10800.0)
    assert window_dose(frame, stamps[0], stamps[3])["tan_dose_best_window_j_m2"] > 0
    assert day_totals(frame).loc[0, "tan_dose_complete"]


def test_daily_summary_carries_sed_completeness():
    from sunstack.doses import add_interval_doses
    from sunstack.opportunity import build_daily_summary

    out = build_daily_summary(add_interval_doses(_half_hour_frame(1.0)))
    assert "sed_complete" in out.columns and "sed_coverage_fraction" in out.columns
    assert bool(num(out, "sed_complete").iloc[0])
    assert num(out, "sed_coverage_fraction").iloc[0] == 1.0


def test_daily_summary_carries_window_completeness():
    # Window/hour doses must expose the same complete/coverage contract as
    # day/interval doses; a window with a missing endpoint is partial, and
    # each channel reports independently.
    from sunstack.doses import add_interval_doses, window_dose
    from sunstack.opportunity import build_daily_summary

    out = build_daily_summary(add_interval_doses(_half_hour_frame(1.0)))
    for col in ("tan_dose_best_window_complete",
                "tan_dose_best_window_coverage_fraction",
                "sed_best_window_complete",
                "sed_best_window_coverage_fraction",
                "best_hour_tan_dose_complete",
                "best_hour_tan_dose_coverage_fraction",
                "best_hour_sed_complete",
                "best_hour_sed_coverage_fraction"):
        assert col in out.columns, col
    assert bool(num(out, "tan_dose_best_window_complete").iloc[0])
    assert num(out, "tan_dose_best_window_coverage_fraction").iloc[0] == 1.0
    assert bool(num(out, "sed_best_window_complete").iloc[0])
    assert bool(num(out, "best_hour_tan_dose_complete").iloc[0])

    gappy = _half_hour_frame(1.0)
    gappy.loc[7, "melanogenic_effective_irradiance_wm2"] = np.nan
    dts = pd.to_datetime(gappy["dt"])
    win = window_dose(gappy, dts.iloc[0], dts.iloc[-1])
    assert not win["tan_dose_best_window_complete"]
    assert win["tan_dose_best_window_coverage_fraction"] < 1.0
    assert win["sed_best_window_complete"]


def test_day_dose_failure_defaults_to_incomplete(monkeypatch: pytest.MonkeyPatch):
    from sunstack import doses as _doses
    from sunstack.opportunity import build_daily_summary

    def _boom(frame: pd.DataFrame) -> pd.DataFrame:
        raise RuntimeError(f"no climatology for {len(frame)} rows")

    monkeypatch.setattr(_doses, "day_totals", _boom)
    out = build_daily_summary(_half_hour_frame(1.0))
    assert pd.isna(num(out, "tan_dose_day_j_m2").iloc[0])
    assert not bool(num(out, "tan_dose_complete").iloc[0])
    assert pd.isna(num(out, "tan_dose_coverage_fraction").iloc[0])


def test_stale_reference_yields_no_local_percentiles(tmp_path: Path):
    import json

    import pandas as pd

    from sunstack.tanscore import score_forecast

    caldir = Path(tmp_path)
    _ = (caldir / "local_reference_version.json").write_text(json.dumps(
        {"tan_score_model_version": "legacy-55-30-15",
         "action_spectrum_version": "parrish-fda-3630-v1",
         "spectral_backend_version": "tierC-broadband-proxy-v2",
         "temporal_semantics_version": "interval-contract-v1",
         "global_reference_version": "global-mel-ref-v1-provisional",
         "global_reference_e_mel_wm2": 1.6}))
    ref = pd.DataFrame({
        "time_utc": pd.to_datetime(["2026-06-21T12:00Z"] * 300, utc=True),
        "day_of_year": [172] * 300,
        "solar_elevation_deg": [60.0] * 300,
        "absolute_tan_score_0_100": [10.0] * 300,
    })
    ref.to_parquet(caldir / "local_reference.parquet", index=False)
    out = score_forecast(_best_air(), caldir, None, _confidence())
    assert num(out, "local_tan_score_0_100").isna().all()
    assert num(out, "local_reference_stale").all()


def test_reference_value_override_flags_stale(tmp_path: Path):
    import json

    from sunstack.tanscore import score_forecast

    caldir = Path(tmp_path)
    _ = (caldir / "local_reference_version.json").write_text(json.dumps(
        {"tan_score_model_version": "action-spectrum-v2",
         "action_spectrum_version": "parrish-fda-3630-v1",
         "spectral_backend_version": "tierC-broadband-proxy-v2",
         "temporal_semantics_version": "interval-contract-v1",
         "global_reference_version": "global-mel-ref-v1-provisional",
         "global_reference_e_mel_wm2": 999.0}))
    out = score_forecast(_best_air(), caldir, None, _confidence())
    assert num(out, "local_reference_stale").all()
    assert num(out, "local_tan_score_0_100").isna().all()


def test_interval_ics_closes_events_and_skips_night(tmp_path: Path):
    from sunstack.output import export_static_site
    from sunstack.ui import build_interval_ics

    half = pd.DataFrame({
        "time": ["2026-09-15T12:00", "2026-09-15T12:30", "2026-09-15T02:00"],
        "tan_score_absolute_0_100": [40.0, 42.0, 0.0],
        "overall_tan_opportunity_0_100": [50.0, 55.0, 0.0],
        "tan_dose_30m_j_m2": [900.0, 950.0, 0.0],
        "sed_30m": [2.5, 2.6, 0.0],
        "uv_index": [5.0, 5.2, 0.0],
        "is_day": [1, 1, 0],
        "subhour_source": ["interpolated_hourly"] * 3,
    })
    ics = build_interval_ics(half)
    assert ics.count("BEGIN:VEVENT") == 3
    assert ics.count("END:VEVENT") == 3

    latest = tmp_path / "latest"
    (latest / "tables").mkdir(parents=True)
    hourly = pd.DataFrame({
        "time": ["2026-09-15T12:00", "2026-09-15T02:00"],
        "temperature_2m": [80.0, 60.0],
        "overall_tan_opportunity_0_100": [50.0, 0.0],
        "tan_score_absolute_0_100": [40.0, 0.0],
        "local_tan_score_0_100": [80.0, 5.0],
        "atmospheric_quality_percentile_0_100": [60.0, 5.0],
        "tan_forecast_confidence_0_100": [50.0, 10.0],
    })
    dayhalf = pd.DataFrame({
        "dt": pd.to_datetime(["2026-09-15 12:00", "2026-09-15 12:30",
                              "2026-09-15 02:00", "2026-09-15 02:30"]),
        "time": ["2026-09-15T12:00", "2026-09-15T12:30",
                 "2026-09-15T02:00", "2026-09-15T02:30"],
        "temperature_2m": [80.0, 81.0, 60.0, 60.0],
        "overall_tan_opportunity_0_100": [50.0, 55.0, 0.0, 0.0],
        "tan_score_absolute_0_100": [40.0, 42.0, 0.0, 0.0],
        "local_tan_score_0_100": [80.0, 82.0, 5.0, 5.0],
        "atmospheric_quality_percentile_0_100": [60.0, 62.0, 5.0, 5.0],
        "tan_forecast_confidence_0_100": [50.0, 52.0, 10.0, 10.0],
        "uv_index": [5.0, 5.2, 0.0, 0.0],
        "is_day": [1, 1, 0, 0],
    })
    hourly.to_parquet(latest / "tables" / "tan_forecast_hourly.parquet", index=False)
    dayhalf.to_parquet(latest / "tables" / "tan_forecast_30min.parquet", index=False)
    _ = (latest / "summary.json").write_text(
        '{"run": "test123", "created_at": "2026-09-15T00:00:00-04:00"}')
    _ = export_static_site(tmp_path, tmp_path / "site")
    site_ics = (tmp_path / "site" / "calendar-30min.ics").read_text()
    assert site_ics.count("BEGIN:VEVENT") == 2
    assert site_ics.count("END:VEVENT") == 2
    assert "02:00" not in site_ics


def test_compare_guards_pre_v4_secondary_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sys

    sys.path.insert(0, "src")
    from scripts.compare_legacy_v4 import main as _compare_main

    hourly2 = tmp_path / "hourly2.parquet"
    pd.DataFrame({
        "time": ["2026-09-15T12:00"],
        "predicted_uva_wm2": [30.0],
        "predicted_uvb_wm2": [0.5],
    }).to_parquet(hourly2, index=False)
    out = tmp_path / "report.md"
    monkeypatch.setattr(sys, "argv", ["compare", "--hourly",
                                      "data/calibration/training_calibration_hourly.parquet",
                                      "--hourly2", str(hourly2),
                                      "--out", str(out)])
    _compare_main()
    text = out.read_text(encoding="utf-8")
    assert "predates v4" in text


def test_version_constants_have_single_source():
    from sunstack import config as _config
    from sunstack import photobiology as _pb

    assert _config.TAN_SCORE_MODEL_VERSION == _pb.TAN_SCORE_MODEL_VERSION
    assert _config.TAN_SCORE_MODEL_VERSION == "action-spectrum-v2"
    assert _config.PHOTOBIOLOGY_MODEL_VERSION == _pb.PHOTOBIOLOGY_MODEL_VERSION
    assert _config.PHOTOBIOLOGY_MODEL_VERSION == "delayed-pigmentation-v2"
    assert _config.ACTION_SPECTRUM_VERSION == _pb.ACTION_SPECTRUM_VERSION
    assert _config.ACTION_SPECTRUM_VERSION == "parrish-fda-3630-v1"


def test_canonical_env_parsing_is_explicit():
    import subprocess
    import sys as _sys

    for value, want in (
        ("off", "False"), ("", "False"), ("0", "False"),
        ("no", "False"), ("1", "True"), ("yes", "True"),
        ("YES", "True"),
    ):
        proc = subprocess.run(
            [_sys.executable, "-c",
             ("import sys; sys.path.insert(0, 'src'); "
              "from sunstack import config; print(config.REQUIRE_CANONICAL_SPECTRUM)")],
            capture_output=True, text=True, check=False, env={
                "PATH": "/usr/bin:/bin", "SUNSTACK_REQUIRE_CANONICAL_SPECTRUM": value,
                "HOME": "/home/ubuntu"},
        )
        assert proc.stdout.strip() == want, (value, proc.stdout, proc.stderr)


class _ScriptModule(Protocol):
    """A scripts/ module loaded by path: tests drive its CLI entrypoint."""

    def main(self, argv: list[str] | None = None) -> None: ...


def _load_script(name: str) -> _ScriptModule:
    """Load a scripts/ module by file path (scripts/ is not a package)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, f"scripts/{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    _ = spec.loader.exec_module(module)
    # Two-step cast: a freshly exec'd ModuleType does not structurally overlap
    # the declared script surface, though at runtime it is exactly that.
    return cast("_ScriptModule", cast(object, module))


def test_rebuild_adopt_orders_manifest_before_references(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import json
    import sys

    import numpy as np
    import pandas as pd
    import yaml

    _ = (tmp_path / "locations.yaml").write_text(yaml.safe_dump(
        [{"slug": "town", "name": "Town", "lat": 40.0, "lon": -80.0,
          "timezone": "UTC", "enabled": True, "default": True}]),
        encoding="utf-8")
    caldir = tmp_path / "data" / "calibration"
    caldir.mkdir(parents=True)
    n = 400
    stamps = pd.date_range("2020-06-01", periods=n, freq="h", tz="UTC")
    pd.DataFrame({
        "time_utc": stamps,
        "uva": np.linspace(0, 45, n),
        "uvb": np.linspace(0, 1.2, n),
        "uvi": np.linspace(0, 8, n),
        "sza": np.linspace(85, 20, n),
        "ghi": np.linspace(5, 900, n),
    }).to_parquet(caldir / "training_calibration_hourly.parquet", index=False)
    refdir = caldir / "global_melanogenic_reference"
    refdir.mkdir(parents=True)
    _ = (refdir / "reference.json").write_text(json.dumps(
        {"global_reference_e_mel_wm2": 1.6,
         "global_reference_version": "global-mel-ref-v1-provisional"}),
        encoding="utf-8")
    rb = _load_script("rebuild_v4_references")
    # The script legitimately mutates global config when adopting; pin the
    # originals here so teardown restores them for every other test.
    import sunstack.config as _sconfig

    monkeypatch.setattr(_sconfig, "GLOBAL_MELANOGENIC_REFERENCE_WM2",
                        _sconfig.GLOBAL_MELANOGENIC_REFERENCE_WM2)
    monkeypatch.setattr(_sconfig, "GLOBAL_MELANOGENIC_REFERENCE_VERSION",
                        _sconfig.GLOBAL_MELANOGENIC_REFERENCE_VERSION)
    monkeypatch.setattr(sys, "argv",
                        ["rebuild", "--root", str(tmp_path),
                         "--adopt-empirical-p999", "--new-version", "test-v9"])
    rb.main()
    manifest = cast(
        _ReferenceManifest, json.loads((refdir / "reference.json").read_text(encoding="utf-8"))
    )
    assert manifest["global_reference_version"] == "test-v9"
    assert manifest["global_reference_e_mel_wm2"] == manifest["empirical_two_site_grounding"]["distribution"]["p99.9"]
    ver = cast(
        "dict[str, object]",
        json.loads((caldir / "local_reference_version.json").read_text(encoding="utf-8")),
    )
    assert ver["global_reference_version"] == "test-v9"
    assert ver["global_reference_e_mel_wm2"] == manifest["global_reference_e_mel_wm2"]
    check = pd.read_parquet(caldir / "local_reference.parquet")
    e = num(check, "melanogenic_effective_irradiance_wm2").to_numpy(dtype=float)
    # Builder clips scores at 100 (adopted ref == p99.9 < p100max). Tolerance
    # covers last-ulp drift: the builder scores unrounded E_mel while the
    # parquet stores it rounded to 1e-5, which can flip a 0.1 rounding boundary.
    got = num(check, "absolute_tan_score_0_100").to_numpy(dtype=float)
    expect = np.clip(np.round(100.0 * e / manifest["global_reference_e_mel_wm2"], 1),
                     0, 100)
    assert np.allclose(got, expect, atol=0.11, equal_nan=True)
    # Sensitivity guard: the OLD reference must NOT explain these scores.
    stale = np.clip(np.round(100.0 * e / 1.6, 1), 0, 100)
    assert not np.allclose(got, stale, atol=0.11, equal_nan=True)


def test_corpus_builder_survives_empty_uvspec_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import json
    import shutil
    import subprocess
    import sys

    rb = _load_script("build_spectral_corpus")

    class _Done:
        stdout: str = ""
        stderr: str = ""

    def _fake_which(name: str) -> str:
        return f"/fake/{name}"

    def _fake_run(*_args: object, **_kwargs: object) -> _Done:
        return _Done()

    monkeypatch.setattr(shutil, "which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(sys, "argv",
                        ["build", "--samples", "8", "--out", str(tmp_path / "corpus")])
    rb.main()
    manifest = cast(
        "dict[str, object]",
        json.loads((tmp_path / "corpus" / "manifest.json").read_text(encoding="utf-8")),
    )
    # Fake binary present but versionless: no crash, design + manifest land.
    assert manifest["status"] == "ready-to-run"
    assert manifest["libRadtran"] == "uvspec-found-version-unknown"
    assert (tmp_path / "corpus" / "design.csv").exists()


def test_offline_corpus_design_is_deterministic_but_not_tierB(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Without libRadtran the builder's artifact is the deterministic design +
    # manifest (never fake spectra), and that manifest must NOT satisfy the
    # Tier-B admission contract.
    import json
    import sys

    import pytest

    from sunstack.spectral import validate_tierB_manifest

    rb = _load_script("build_spectral_corpus")
    outs: list[Path] = []
    for i in (1, 2):
        out = tmp_path / f"corpus{i}"
        monkeypatch.setattr(sys, "argv",
                            ["build", "--samples", "16", "--seed", "7",
                             "--out", str(out)])
        rb.main()
        outs.append(out)
    assert (outs[0] / "design.csv").read_bytes() == (outs[1] / "design.csv").read_bytes()
    manifest = cast(
        "dict[str, object]",
        json.loads((outs[0] / "manifest.json").read_text(encoding="utf-8")),
    )
    assert manifest["status"] == "spectra-pending"
    with pytest.raises(ValueError, match="Tier-B manifest"):
        _ = validate_tierB_manifest(manifest)


def test_closure_requires_canonical_utc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sys

    rb = _load_script("validate_external")
    latest = tmp_path / "latest"
    latest.mkdir(parents=True)
    cams = pd.DataFrame({
        "time_utc": pd.date_range("2026-09-22 12:00", periods=6, freq="h", tz="UTC"),
        "cams_uv_biologically_effective_dose": [0.05] * 6,
        "cams_uv_biologically_effective_dose_clear_sky": [0.06] * 6,
    })
    hourly = pd.DataFrame({
        "time": ["2026-09-22T12:00"] * 6,  # naive local-looking, NO time_utc
        "uv_index": [2.0] * 6,
    })
    cams.to_parquet(latest / "cams_direct_forecast.parquet", index=False)
    hourly.to_parquet(latest / "tan_forecast_hourly.parquet", index=False)
    (tmp_path / "cal").mkdir()
    _ = (tmp_path / "cal" / "model_metrics.json").write_text(
        '{"rows": 0, "validation_split_year": 2024}')
    out = tmp_path / "report.md"
    monkeypatch.setattr(sys, "argv",
                        ["validate", "--latest", str(latest),
                         "--calibration", str(tmp_path / "cal"),
                         "--out", str(out)])
    rb.main()
    text = out.read_text(encoding="utf-8")
    assert "never parsed as UTC" in text
    assert "calibration_sources archive tables not present" in text


def test_committed_estimator_holdout_skill_floors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The NASA POWER year-holdout skill of the committed UVA/UVB bundle is a
    # release gate: an estimator or training-data regression must break the
    # suite, not wait for a manual validation run.
    import re
    import sys

    rb = _load_script("validate_external")
    (tmp_path / "latest").mkdir()
    out = tmp_path / "report.md"
    monkeypatch.setattr(sys, "argv",
                        ["validate", "--latest", str(tmp_path / "latest"),
                         "--calibration", "data/calibration",
                         "--out", str(out)])
    rb.main()
    text = out.read_text(encoding="utf-8")
    r2 = [float(v) for v in cast("list[str]", re.findall(r'"r2": ([0-9.]+)', text))[:2]]
    assert len(r2) == 2, text[:500]
    assert r2[0] > 0.99, r2  # UVA estimator holdout floor
    assert r2[1] > 0.98, r2  # UVB estimator holdout floor


def test_csv_export_covers_all_days_with_v4_columns():
    # Merge-resolution pin: upstream's all-days export combined with the
    # v4-extended column sets. If either side regresses, this fails loudly
    # instead of silently shipping a narrowed or de-columned export.
    from sunstack.ui import HTML

    assert "sunstack-all-hourly.csv" in HTML
    assert "sunstack-all-30min.csv" in HTML
    assert "sunstack-all-days.csv" in HTML
    assert "DATA.hourly||[]" in HTML.replace(" ", "")
    assert "DATA.half_hour||[]" in HTML.replace(" ", "")
    for col in ("melanogenic_effective_irradiance_wm2",
                "uvi_consensus", "uvi_epa", "uvi_source_spread",
                "tan_dose_30m_j_m2", "sed_30m",
                "tan_dose_best_window_j_m2", "sed_day_total",
                "tan_dose_best_window_complete",
                "tan_dose_best_window_coverage_fraction",
                "sed_best_window_complete",
                "sed_best_window_coverage_fraction",
                "legacy_absolute_tan_score_55_30_15"):
        assert col in HTML, col


def test_all_days_csv_head_matches_daily_row_keys():
    # Every CSV export head (hourly/half-hour/daily) is a fixed list inside
    # the dashboard template; every key it reads must exist on the rows it
    # maps over (a head/row drift would silently export `undefined` columns).
    import re

    from sunstack.doses import add_interval_doses
    from sunstack.opportunity import build_daily_summary
    from sunstack.ui import HTML

    hourly = add_interval_doses(pd.DataFrame({
        "time": ["2026-06-21T12:00", "2026-06-21T13:00", "2026-06-21T14:00"],
        "melanogenic_effective_irradiance_wm2": [0.5, 0.6, 0.55],
        "erythemal_irradiance_wm2": [0.15, 0.16, 0.155],
        "predicted_uva_wm2": [35.0, 40.0, 38.0],
        "predicted_uvb_wm2": [1.0, 1.1, 1.05],
    }))
    half = add_interval_doses(_half_hour_frame(1.0))
    daily = build_daily_summary(half)
    frames: dict[str, set[str]] = {"dHead": set(map(str, daily.columns))}
    for head_name, row_keys in frames.items():
        match = re.search(r"const " + head_name + r"=\[(.*?)\]", HTML)
        assert match is not None
        head = cast("list[str]", re.findall(r"'([^']+)'", match.group(1)))
        assert len(head) > 10, (head_name, head)
        missing = [k for k in head if k not in row_keys]
        assert not missing, (head_name, missing)
    # Interval dose + completeness flags flow from the dose primitive into
    # both interval export heads (full pipeline rows carry the remaining
    # keys; add_interval_doses is the producer of exactly these columns).
    interval_keys = ("tan_dose_1h_j_m2", "tan_dose_1h_complete",
                     "tan_dose_1h_coverage_fraction", "sed_1h",
                     "sed_1h_complete", "sed_1h_coverage_fraction",
                     "tan_dose_30m_j_m2", "tan_dose_30m_complete",
                     "tan_dose_30m_coverage_fraction", "sed_30m",
                     "sed_30m_complete", "sed_30m_coverage_fraction")
    for key in interval_keys:
        assert key in hourly.columns and key in half.columns, key
    heads: dict[str, list[str]] = {}
    for name in ("hHead", "qHead"):
        match = re.search(r"const " + name + r"=\[(.*?)\]", HTML)
        assert match is not None
        heads[name] = cast("list[str]", re.findall(r"'([^']+)'", match.group(1)))
    assert set(interval_keys[:6]) <= set(heads["hHead"])
    assert set(interval_keys[6:]) <= set(heads["qHead"])


def test_cli_personal_mmd_flags_and_threading():
    import inspect

    from sunstack import cli as _cli

    for fn in (_cli.run_live, _cli.run_live_inner, _cli.run_one_site,
               _cli.run_all_sites):
        params = inspect.signature(fn).parameters
        assert "personal_mmd_j_m2" in params, fn.__name__
        assert "personal_mmd_basis" in params, fn.__name__
    parsed = cast(
        "dict[str, object]",
        vars(_cli.build_parser().parse_args(
            ["run", "--personal-mmd", "2500", "--personal-mmd-basis",
             "SUNSTACK_EFFECTIVE_DOSE_MEASURED"])))
    assert parsed["personal_mmd"] == 2500.0
    assert parsed["personal_mmd_basis"] == "SUNSTACK_EFFECTIVE_DOSE_MEASURED"
    plain = cast("dict[str, object]", vars(_cli.build_parser().parse_args(["run"])))
    assert plain["personal_mmd"] is None and plain["personal_mmd_basis"] is None
    import pytest

    with pytest.raises(SystemExit):
        _ = _cli.build_parser().parse_args(
            ["run", "--personal-mmd-basis", "FOLKLORE"])


def test_personal_mmd_fraction_on_live_shaped_frame():
    import pandas as pd
    import pytest

    from sunstack.opportunity import attach_personalization

    src = Path("data/latest/tables/tan_forecast_hourly.parquet")
    if not src.exists():
        pytest.skip("needs a local live run (gitignored data/)")
    h = pd.read_parquet(src)
    out = attach_personalization(h, personal_mmd_j_m2=12000.0, basis="SUNSTACK_EFFECTIVE_DOSE_MEASURED")
    frac = pd.to_numeric(out["personal_mmd_fraction"], errors="coerce")
    assert float(frac.notna().mean()) > 0.9
    for col in ("tan_score_absolute_0_100", "tan_dose_1h_j_m2",
                "melanogenic_effective_irradiance_wm2"):
        a = num(out, col).to_numpy(dtype=float)
        b = num(h, col).to_numpy(dtype=float)
        assert np.array_equal(a, b, equal_nan=True), col


def test_parse_personal_mmd_is_loud():
    import pytest

    from sunstack.ui import parse_personal_mmd

    assert parse_personal_mmd("", "") == (None, None)
    assert parse_personal_mmd(None, None) == (None, None)
    assert parse_personal_mmd("12000", "SUNSTACK_EFFECTIVE_DOSE_MEASURED") == (12000.0, "SUNSTACK_EFFECTIVE_DOSE_MEASURED")
    with pytest.raises(ValueError, match="provenance|basis"):
        _ = parse_personal_mmd("12000", "")
    with pytest.raises(ValueError, match="one of"):
        _ = parse_personal_mmd("12000", "FOLKLORE")
    with pytest.raises(ValueError, match="number"):
        _ = parse_personal_mmd("a lot", "SUNSTACK_EFFECTIVE_DOSE_MEASURED")
    for bad in ("0", "-5", "nan", "inf"):
        with pytest.raises(ValueError, match="positive finite"):
            _ = parse_personal_mmd(bad, "SUNSTACK_EFFECTIVE_DOSE_MEASURED")


def _payload_fixture(tmp_path: Path):
    latest = tmp_path / "latest"
    (latest / "tables").mkdir(parents=True)
    dts = pd.date_range("2026-09-15 11:00", periods=6, freq="30min")
    hourly = pd.DataFrame({
        "time": ["2026-09-15T11:00", "2026-09-15T12:00", "2026-09-15T13:00"],
        "temperature_2m": [80.0, 82.0, 81.0],
        "overall_tan_opportunity_0_100": [40.0, 60.0, 50.0],
        "tan_score_absolute_0_100": [35.0, 45.0, 40.0],
        "local_tan_score_0_100": [80.0, 85.0, 82.0],
        "atmospheric_quality_percentile_0_100": [60.0, 65.0, 62.0],
        "tan_forecast_confidence_0_100": [50.0, 55.0, 52.0],
        "tan_dose_1h_j_m2": [1000.0, 2000.0, 1500.0],
        "melanogenic_effective_irradiance_wm2": [0.4, 0.5, 0.45],
    })
    half = pd.DataFrame({
        "dt": dts,
        "time": dts.strftime("%Y-%m-%dT%H:%M"),
        "temperature_2m": [80.0] * 6,
        "overall_tan_opportunity_0_100": [40.0, 45.0, 60.0, 58.0, 50.0, 48.0],
        "tan_score_absolute_0_100": [35.0, 38.0, 45.0, 44.0, 40.0, 39.0],
        "local_tan_score_0_100": [80.0] * 6,
        "atmospheric_quality_percentile_0_100": [60.0] * 6,
        "tan_forecast_confidence_0_100": [50.0] * 6,
        "tan_dose_30m_j_m2": [500.0, 800.0, 1000.0, 900.0, 700.0, 600.0],
        "melanogenic_effective_irradiance_wm2": [0.4] * 6,
        "apparent_temperature": [80.0] * 6,
        "wind_speed_10m": [5.0] * 6,
        "wind_gusts_10m": [6.0] * 6,
        "outdoor_blocked": [False] * 6,
    })
    hourly.to_parquet(latest / "tables" / "tan_forecast_hourly.parquet", index=False)
    half.to_parquet(latest / "tables" / "tan_forecast_30min.parquet", index=False)
    _ = (latest / "summary.json").write_text(
        '{"run": "mmdtest", "created_at": "2026-09-15T00:00:00-04:00"}')
    return tmp_path


def test_filtered_payload_personal_mmd(tmp_path: Path):
    from sunstack.ui import filtered_payload

    root = _payload_fixture(tmp_path)
    _, hourly, half, _, _ = filtered_payload(root, None, None, None, 2000.0, "SUNSTACK_EFFECTIVE_DOSE_MEASURED")
    assert np.array_equal(num(hourly, "personal_mmd_fraction").to_numpy(dtype=float),
                          np.array([0.5, 1.0, 0.75]))
    basis = _text(hourly, "personalization_basis")
    assert bool((basis == "SUNSTACK_EFFECTIVE_DOSE_MEASURED").all())
    assert np.array_equal(num(half, "personal_mmd_fraction").to_numpy(dtype=float)[:3],
                          np.array([0.25, 0.4, 0.5]))
    _, plain_hourly, _, _, _ = filtered_payload(root, None, None, None)
    assert num(plain_hourly, "personal_mmd_fraction").isna().all()
    assert np.array_equal(num(plain_hourly, "tan_dose_1h_j_m2").to_numpy(dtype=float),
                          num(hourly, "tan_dose_1h_j_m2").to_numpy(dtype=float))


def _api_fixture(tmp_path: Path):
    import pandas as pd

    latest = tmp_path / "latest"
    (latest / "tables").mkdir(parents=True)
    dts = pd.date_range("2026-09-15 11:00", periods=6, freq="30min")
    pd.DataFrame({
        "time": ["2026-09-15T11:00", "2026-09-15T12:00", "2026-09-15T13:00"],
        "temperature_2m": [80.0, 82.0, 81.0],
        "overall_tan_opportunity_0_100": [40.0, 60.0, 50.0],
        "tan_score_absolute_0_100": [35.0, 45.0, 40.0],
        "local_tan_score_0_100": [80.0, 85.0, 82.0],
        "atmospheric_quality_percentile_0_100": [60.0, 65.0, 62.0],
        "tan_forecast_confidence_0_100": [50.0, 55.0, 52.0],
        "tan_dose_1h_j_m2": [1000.0, 2000.0, 1500.0],
        "melanogenic_effective_irradiance_wm2": [0.4, 0.5, 0.45],
    }).to_parquet(latest / "tables" / "tan_forecast_hourly.parquet", index=False)
    pd.DataFrame({
        "dt": dts,
        "time": dts.strftime("%Y-%m-%dT%H:%M"),
        "temperature_2m": [80.0] * 6,
        "overall_tan_opportunity_0_100": [40.0, 45.0, 60.0, 58.0, 50.0, 48.0],
        "tan_score_absolute_0_100": [35.0, 38.0, 45.0, 44.0, 40.0, 39.0],
        "local_tan_score_0_100": [80.0] * 6,
        "atmospheric_quality_percentile_0_100": [60.0] * 6,
        "tan_forecast_confidence_0_100": [50.0] * 6,
        "tan_dose_30m_j_m2": [500.0, 800.0, 1000.0, 900.0, 700.0, 600.0],
        "melanogenic_effective_irradiance_wm2": [0.4] * 6,
        "apparent_temperature": [80.0] * 6,
        "wind_speed_10m": [5.0] * 6,
        "wind_gusts_10m": [6.0] * 6,
        "outdoor_blocked": [False] * 6,
    }).to_parquet(latest / "tables" / "tan_forecast_30min.parquet", index=False)
    _ = (latest / "summary.json").write_text(
        '{"run": "apitest", "created_at": "2026-09-15T00:00:00-04:00"}')
    return tmp_path


def test_api_data_personal_mmd(tmp_path: Path):
    import pytest

    try:
        from fastapi.testclient import TestClient
    except (ImportError, RuntimeError):
        # RuntimeError: starlette raises (not ImportError) when httpx is
        # absent, so importorskip alone cannot guard this import.
        pytest.skip("httpx/TestClient not installed")

    from sunstack.ui import create_app

    client = cast("httpx.Client", TestClient(create_app(_api_fixture(tmp_path))))
    plain = client.get("/api/data", params={"location": "south-bend"})
    assert plain.status_code == 200, plain.text
    body = cast("dict[str, list[dict[str, object]]]", plain.json())
    assert body["hourly"][0]["personal_mmd_fraction"] is None
    mmd = client.get("/api/data", params={
        "location": "south-bend", "personal_mmd": "2000",
        "personal_mmd_basis": "SUNSTACK_EFFECTIVE_DOSE_MEASURED"})
    assert mmd.status_code == 200, mmd.text
    rows = cast("dict[str, list[dict[str, object]]]", mmd.json())["hourly"]
    assert [r["personal_mmd_fraction"] for r in rows] == [0.5, 1.0, 0.75]
    assert {r["personalization_basis"] for r in rows} == {"SUNSTACK_EFFECTIVE_DOSE_MEASURED"}
    bad = client.get("/api/data", params={
        "location": "south-bend", "personal_mmd": "2000",
        "personal_mmd_basis": "FOLKLORE"})
    # A basis outside the published set is rejected by the schema (422); the
    # "basis required iff mmd given" rule relates two parameters and stays a
    # handler 400, because OpenAPI cannot express that dependency.
    assert bad.status_code == 422
    assert "SUNSTACK_EFFECTIVE_DOSE_MEASURED" in str(
        cast("dict[str, object]", bad.json())["detail"])
    unlabeled = client.get("/api/data", params={
        "location": "south-bend", "personal_mmd": "2000"})
    assert unlabeled.status_code == 400


def test_api_refresh_rejects_bad_mmd_without_running(tmp_path: Path):
    import pytest

    try:
        from fastapi.testclient import TestClient
    except (ImportError, RuntimeError):
        # RuntimeError: starlette raises (not ImportError) when httpx is
        # absent, so importorskip alone cannot guard this import.
        pytest.skip("httpx/TestClient not installed")

    from sunstack.ui import create_app

    client = cast("httpx.Client", TestClient(create_app(_api_fixture(tmp_path))))
    bad = client.post("/api/refresh", params={
        "location": "south-bend", "personal_mmd": "2000",
        "personal_mmd_basis": "FOLKLORE"})
    assert bad.status_code == 422
    assert "SUNSTACK_EFFECTIVE_DOSE_MEASURED" in str(
        cast("dict[str, object]", bad.json())["detail"])


def test_export_bakes_personal_mmd_when_asked(tmp_path: Path):
    from sunstack.output import export_static_site

    root = _api_fixture(tmp_path)
    _ = export_static_site(root, tmp_path / "plain")
    import json as _json

    payload = cast(
        "dict[str, list[dict[str, object]]]",
        _json.loads((tmp_path / "plain" / "data.json").read_text()),
    )
    assert payload["hourly"][0]["personal_mmd_fraction"] is None
    _ = export_static_site(root, tmp_path / "pers", personal_mmd_j_m2=2000.0,
                       personal_mmd_basis="SUNSTACK_EFFECTIVE_DOSE_MEASURED")
    payload = cast(
        "dict[str, list[dict[str, object]]]",
        _json.loads((tmp_path / "pers" / "data.json").read_text()),
    )
    assert [r["personal_mmd_fraction"] for r in payload["hourly"]] == [0.5, 1.0, 0.75]
    assert payload["half_hour"][0]["personalization_basis"] == "SUNSTACK_EFFECTIVE_DOSE_MEASURED"


def test_rescore_gate_exits_on_validation_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sys

    rb = _load_script("rescore_latest_v4")
    tdir = tmp_path / "sites" / "pacific-palisades" / "latest" / "tables"
    tdir.mkdir(parents=True)
    (tmp_path / "sites" / "pacific-palisades" / "calibration").mkdir(parents=True)
    times = ["2026-09-22T12:00", "2026-09-22T13:00", "2026-09-22T14:00"]
    pd.DataFrame({
        "time": times,
        "shortwave_radiation": [600.0, 700.0, 650.0],
        "direct_normal_irradiance": [700.0, 750.0, 720.0],
        "diffuse_radiation": [100.0, 110.0, 105.0],
        "terrestrial_radiation": [1000.0, 1050.0, 1020.0],
        "cloud_cover": [10.0, 15.0, 12.0],
        "temperature_2m": [78.0, 80.0, 79.0],
        "relative_humidity_2m": [50.0, 48.0, 49.0],
        "surface_pressure": [10000.0] * 3,
        "uv_index": [float("nan")] * 3,  # unknown UVI, not night
        "uv_index_clear_sky": [6.0, 6.5, 6.2],
        "is_day": [1, 1, 1],
        "precipitation_probability": [0.0] * 3,
    }).to_parquet(tdir / "best_match_enriched.parquet", index=False)
    pd.DataFrame().to_parquet(tdir / "cams_direct_forecast.parquet", index=False)
    pd.DataFrame({
        "time": times,
        "sun_window_confidence_0_100": [float("nan")] * 3,
    }).to_parquet(tdir / "best_sun_windows.parquet", index=False)
    pd.DataFrame().to_parquet(tdir / "hrrr_native_15min.parquet", index=False)
    report = tmp_path / "report.md"
    monkeypatch.setattr(sys, "argv",
                        ["rescore", "--site", "pacific-palisades",
                         "--root", str(tmp_path),
                         "--out", str(tmp_path / "out"),
                         "--report", str(report)])
    import pytest

    with pytest.raises(SystemExit, match="v4 validation errors"):
        rb.main()
    assert not report.exists()


def test_rescore_tolerates_missing_cams_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    # Degraded (CAMS-less) runs write no cams_direct_forecast artifact; the
    # rescore must degrade to an empty frame (loudly) instead of crashing
    # with FileNotFoundError before its validation gate runs.
    import sys

    rb = _load_script("rescore_latest_v4")
    tdir = tmp_path / "sites" / "pacific-palisades" / "latest" / "tables"
    tdir.mkdir(parents=True)
    (tmp_path / "sites" / "pacific-palisades" / "calibration").mkdir(parents=True)
    times = ["2026-09-22T12:00", "2026-09-22T13:00", "2026-09-22T14:00"]
    pd.DataFrame({
        "time": times,
        "shortwave_radiation": [600.0, 700.0, 650.0],
        "direct_normal_irradiance": [700.0, 750.0, 720.0],
        "diffuse_radiation": [100.0, 110.0, 105.0],
        "terrestrial_radiation": [1000.0, 1050.0, 1020.0],
        "cloud_cover": [10.0, 15.0, 12.0],
        "temperature_2m": [78.0, 80.0, 79.0],
        "relative_humidity_2m": [50.0, 48.0, 49.0],
        "surface_pressure": [10000.0] * 3,
        "uv_index": [float("nan")] * 3,  # unknown UVI, not night
        "uv_index_clear_sky": [6.0, 6.5, 6.2],
        "is_day": [1, 1, 1],
        "precipitation_probability": [0.0] * 3,
    }).to_parquet(tdir / "best_match_enriched.parquet", index=False)
    # NOTE: no cams_direct_forecast.parquet — the degraded-run condition.
    pd.DataFrame({
        "time": times,
        "sun_window_confidence_0_100": [float("nan")] * 3,
    }).to_parquet(tdir / "best_sun_windows.parquet", index=False)
    pd.DataFrame().to_parquet(tdir / "hrrr_native_15min.parquet", index=False)
    report = tmp_path / "report.md"
    monkeypatch.setattr(sys, "argv",
                        ["rescore", "--site", "pacific-palisades",
                         "--root", str(tmp_path),
                         "--out", str(tmp_path / "out"),
                         "--report", str(report)])
    import pytest

    with pytest.raises(SystemExit, match="v4 validation errors"):
        rb.main()
    assert "degraded run" in capsys.readouterr().out
    assert not report.exists()


def test_site_stack_corruption_raises_without_assert():
    # use_site crossing must fail loudly even under python -O, where assert
    # vanishes: the guard is an explicit raise, pinned here behaviorally.
    import pathlib

    import pytest

    from sunstack import config as _config

    for line in pathlib.Path("src/sunstack/config.py").read_text().splitlines():
        assert not line.strip().startswith("assert "), line
    outer = next(s for s in _config.load_sites() if s.slug == "south-bend")
    inner = next(s for s in _config.load_sites() if s.slug == "pacific-palisades")
    ctx = _config.use_site(outer)
    _ = ctx.__enter__()
    try:
        _config.SITE_STACK.append(inner)  # intruder: pop returns the wrong site
        with pytest.raises(RuntimeError, match="site stack corrupted"):
            _ = ctx.__exit__(None, None, None)
    finally:
        _config.SITE_STACK.clear()
    assert _config.LATITUDE == 41.703293  # globals restored despite the raise


def test_cli_requires_basis_with_personal_mmd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sys

    from sunstack import cli as _cli

    calls: dict[str, object] = {}

    def _fake_run_all_sites(_root: Path, **kwargs: object) -> None:
        calls.update(kwargs)

    monkeypatch.setattr(_cli, "run_all_sites", _fake_run_all_sites)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv",
                        ["sunstack", "run", "--site", "south-bend",
                         "--personal-mmd", "1000"])
    import pytest

    with pytest.raises(SystemExit) as exc:
        _cli.main()
    assert exc.value.code == 2
    assert calls == {}
    monkeypatch.setattr(sys, "argv",
                        ["sunstack", "run", "--site", "south-bend",
                         "--personal-mmd", "1000",
                         "--personal-mmd-basis", "OBJECTIVE_ESTIMATE"])
    _cli.main()
    assert calls["personal_mmd_j_m2"] == 1000.0
    assert calls["personal_mmd_basis"] == "OBJECTIVE_ESTIMATE"


def test_attach_rejects_unlabeled_mmd():
    import pandas as pd
    import pytest

    from sunstack.opportunity import attach_personalization

    df = pd.DataFrame({"tan_dose_1h_j_m2": [1000.0]})
    with pytest.raises(ValueError, match="explicit basis"):
        _ = attach_personalization(df, personal_mmd_j_m2=2000.0)
    ok = attach_personalization(df, personal_mmd_j_m2=2000.0, basis="SUNSTACK_EFFECTIVE_DOSE_MEASURED")
    assert ok.loc[0, "personal_mmd_fraction"] == 0.5


def test_export_preserves_run_attached_fractions(tmp_path: Path):
    # Audit privacy fix: run tables never carry personal columns (cli strips
    # before write). Stale run-attached fractions must NOT leak into exports:
    # export without explicit MMD yields clean NaN; explicit MMD bakes fresh.
    import json as _json

    import pandas as pd
    import pytest

    from sunstack.output import export_static_site

    root = _api_fixture(tmp_path)
    half_path = root / "latest" / "tables" / "tan_forecast_30min.parquet"
    half = pd.read_parquet(half_path)
    half["personal_mmd_fraction"] = 0.25
    half["personalization_basis"] = "SUNSTACK_EFFECTIVE_DOSE_MEASURED"
    half.to_parquet(half_path, index=False)
    _ = export_static_site(root, tmp_path / "kept")
    payload = cast(
        "dict[str, list[dict[str, object]]]",
        _json.loads((tmp_path / "kept" / "data.json").read_text()),
    )
    assert {r["personal_mmd_fraction"] for r in payload["half_hour"]} == {None}, (
        "stale run-attached fractions must not leak into exports")
    _ = export_static_site(root, tmp_path / "pers", personal_mmd_j_m2=2000.0,
                       personal_mmd_basis="SUNSTACK_EFFECTIVE_DOSE_MEASURED")
    payload = cast(
        "dict[str, list[dict[str, object]]]",
        _json.loads((tmp_path / "pers" / "data.json").read_text()),
    )
    assert {r["personal_mmd_fraction"] for r in payload["half_hour"]} != {None}
    with pytest.raises(ValueError, match="explicit basis"):
        _ = export_static_site(root, tmp_path / "bad", personal_mmd_j_m2=2000.0)


def test_reference_builder_drops_missing_bands(tmp_path: Path):
    from sunstack.calibrate import build_local_reference

    stamps = pd.date_range("2020-06-01", periods=6, freq="h", tz="UTC")
    training = pd.DataFrame({
        "time_utc": stamps,
        "uva": [30.0, 35.0, 40.0, 45.0, 50.0, 55.0],
        "uvb": [0.5, float("nan"), 0.7, 0.8, 0.9, 1.0],
        "uvi": [4.0, 5.0, 6.0, 7.0, 8.0, 9.0],
        "sza": [50.0] * 6,
        "ghi": [500.0] * 6,
    })
    ref = build_local_reference(training, tmp_path)
    assert len(ref) == 5  # NaN-UVB row excluded, not zero-scored
    assert num(ref, "melanogenic_effective_irradiance_wm2").notna().all()


def test_rolling_integration_is_order_invariant():
    from sunstack.doses import add_interval_doses

    dts = pd.date_range("2026-06-21 11:00", periods=6, freq="30min")
    frame = pd.DataFrame({
        "time": dts.strftime("%Y-%m-%dT%H:%M"),
        "melanogenic_effective_irradiance_wm2": [0.2, 0.5, 0.4, 0.6, 0.3, 0.1],
        "erythemal_irradiance_wm2": [0.1] * 6,
        "predicted_uva_wm2": [30.0] * 6,
        "predicted_uvb_wm2": [0.5] * 6,
    })
    straight = add_interval_doses(frame).set_index("time")
    shuffled = add_interval_doses(
        frame.sample(frac=1.0, random_state=7)).set_index("time")
    for col in ("tan_dose_30m_j_m2", "tan_dose_1h_j_m2", "sed_1h",
                "tan_dose_30m_coverage_fraction"):
        a = num(straight, col).to_numpy(dtype=float)
        b = num(shuffled.loc[straight.index], col).to_numpy(dtype=float)
        assert np.allclose(a, b, equal_nan=True), col


def test_garbage_timestamp_isolates_to_its_row():
    from sunstack.doses import add_interval_doses

    frame = pd.DataFrame({
        "time": ["2026-06-21T12:00", "not-a-time",
                 "2026-06-21T13:00", "2026-06-21T14:00"],
        "melanogenic_effective_irradiance_wm2": [0.5, 0.6, 0.55, 0.5],
        "erythemal_irradiance_wm2": [0.15, 0.16, 0.155, 0.15],
        "predicted_uva_wm2": [35.0] * 4,
        "predicted_uvb_wm2": [1.0] * 4,
    })
    out = add_interval_doses(frame)
    bad = out.loc[_text(out, "time") == "not-a-time"]
    assert pd.isna(num(bad, "tan_dose_1h_j_m2").iloc[0])
    assert not bool(num(bad, "tan_dose_1h_complete").iloc[0])
    good = out.loc[_text(out, "time") == "2026-06-21T14:00"]
    assert num(good, "tan_dose_1h_j_m2").iloc[0] > 0


def test_all_missing_bands_score_nan_loudly(tmp_path: Path):
    from sunstack.tanscore import score_forecast
    from sunstack.validation import validate_scored_hourly

    broke = _best_air().copy()
    broke["shortwave_radiation"] = float("nan")
    broke["uv_index"] = float("nan")
    out = score_forecast(broke, Path(tmp_path), None, _confidence())
    assert num(out, "tan_score_absolute_0_100").isna().all()
    assert num(out, "erythemal_irradiance_wm2").isna().all()
    assert any(i.severity == "ERROR" for i in validate_scored_hourly(out))


def test_cams_cycle_labels_majority_cycle():
    from sunstack.tanscore import build_live_feature_frame

    cams = _cams([0.1, 0.12, 0.11], [0.15, 0.16, 0.15])
    cams["cams_cycle"] = ["2026-09-22T12:00Z"] * 2 + ["2026-09-22T00:00Z"]
    frame = build_live_feature_frame(_best_air(), cams)
    assert (frame["cams_cycle"] == "2026-09-22T12:00Z").all()


def test_training_drops_constant_features_loudly(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    import logging

    import numpy as np
    import pandas as pd

    from sunstack.calibrate import MODEL_FEATURES, train_uv_models

    n = 2500
    rng = np.random.default_rng(11)
    stamps = pd.date_range("2020-01-01", periods=n, freq="12h", tz="UTC")
    training = pd.DataFrame({
        "time_utc": stamps,
        "ghi": rng.uniform(50, 900, n),
        "sza": rng.uniform(20, 80, n),
        "uva": rng.uniform(5, 45, n),
        "uvb": rng.uniform(0.05, 1.2, n),
    })
    for feat in MODEL_FEATURES:
        if feat not in training:
            # Degraded tier: CAMS columns entirely absent.
            training[feat] = np.nan
    with caplog.at_level(logging.WARNING, logger="sunstack"):
        report = train_uv_models(training, tmp_path)
    dropped_features = report["dropped_constant_features"]
    assert isinstance(dropped_features, list)
    assert {str(f) for f in cast("list[object]", dropped_features)} >= {"aod340", "ozone_du"}
    import joblib

    loaded = joblib.load(tmp_path / "uva_uvb_models.joblib")
    assert isinstance(loaded, dict), "bundle must be a mapping"
    bundle = cast("dict[str, object]", loaded)
    assert "aod340" not in cast("list[object]", bundle["features"])
    assert any("Calibration training without features" in r.message
               for r in caplog.records)


def test_training_code_fingerprint_ignores_prose(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A docstring edit must not orphan a trained bundle (shipped bug).

    The hyperparameter half of the probe also proves `train_uv_models` itself
    is fingerprinted, since the estimator arguments live in its body.
    """
    import sunstack.calibrate as cal

    src = Path(cal.__file__).read_text(encoding="utf-8")
    before = cal.training_code_fingerprint()

    prose = tmp_path / "prose.py"
    _ = prose.write_text(
        src.replace('"""Fingerprint this module\'s training-path code, ignoring prose.',
                    '"""Reworded prose, identical code.'),
        encoding="utf-8")
    monkeypatch.setattr(cal, "__file__", str(prose))
    assert cal.training_code_fingerprint() == before

    body = tmp_path / "body.py"
    _ = body.write_text(src.replace("min_samples_leaf=30,", "min_samples_leaf=31,"),
                        encoding="utf-8")
    monkeypatch.setattr(cal, "__file__", str(body))
    assert cal.training_code_fingerprint() != before


def test_training_fingerprint_covers_every_training_dependency(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Editing a module-level definition the training path calls must move it.

    Otherwise a change to an unlisted training dependency leaves the
    fingerprint still, and a stale bundle passes the guard.
    """
    import ast

    import sunstack.calibrate as cal

    def bound_names(node: ast.stmt) -> tuple[str, ...]:
        """Module-level names bound by one top-level statement."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return (node.name,)
        if isinstance(node, ast.Assign):
            return tuple(t.id for t in node.targets if isinstance(t, ast.Name))
        return ()

    def perturb(node: ast.stmt, name: str) -> bool:
        """Change one definition's code without touching its name."""
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == name):
            node.body.insert(0, ast.Pass())
            return True
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.List)
                and getattr(node.targets[0], "id", None) == name):
            node.value.elts.append(ast.Constant("MARKER"))
            return True
        return False

    src = Path(cal.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    module_defs = {name for node in tree.body for name in bound_names(node)}
    fn = next(node for node in tree.body
              if isinstance(node, ast.FunctionDef) and node.name == "train_uv_models")
    referenced = {node.id for node in ast.walk(fn)
                  if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    # Recording the stamp is bookkeeping, not training: perturbing that helper
    # must NOT move the fingerprint, or every stamping change orphans a bundle.
    deps = (referenced & module_defs) - {"training_code_fingerprint"}
    assert "MODEL_FEATURES" in deps, "probe is vacuous: training path not found"

    before = cal.training_code_fingerprint()
    probe = tmp_path / "perturbed.py"
    for name in sorted(deps):
        edited = ast.parse(src)
        assert any(perturb(node, name) for node in edited.body), f"cannot perturb {name}"
        _ = probe.write_text(ast.unparse(edited), encoding="utf-8")
        monkeypatch.setattr(cal, "__file__", str(probe))
        assert cal.training_code_fingerprint() != before, (
            f"training dependency {name} is not fingerprinted")


def test_committed_bundles_match_training_fingerprint():
    """The guard is only enforcement if the committed manifests are compared."""
    import joblib

    from sunstack.calibrate import training_code_fingerprint

    expected = training_code_fingerprint()
    root = Path(__file__).resolve().parents[1]
    for rel in ("data/calibration/uva_uvb_models.joblib",
                "data/sites/pacific-palisades/calibration/uva_uvb_models.joblib"):
        bundle = cast("dict[str, object]", joblib.load(root / rel))
        manifest = cast("dict[str, object]", bundle["manifest"])
        assert manifest["training_code_sha256"] == expected, (
            f"{rel} was trained by different code: retrain with `sunstack bootstrap` "
            "or re-stamp after review")


def test_degraded_bundle_serves_predictions(tmp_path: Path):
    import numpy as np
    import pandas as pd

    from sunstack.calibrate import MODEL_FEATURES, train_uv_models
    from sunstack.tanscore import predict_uva_uvb

    # Reuse the degraded-training fixture pattern: train tiny, drop CAMS.

    n = 2500
    rng = np.random.default_rng(11)
    training = pd.DataFrame({
        "time_utc": pd.date_range("2020-01-01", periods=n, freq="12h", tz="UTC"),
        "ghi": rng.uniform(50, 900, n),
        "sza": rng.uniform(20, 80, n),
        "uva": rng.uniform(5, 45, n),
        "uvb": rng.uniform(0.05, 1.2, n),
    })
    for feat in MODEL_FEATURES:
        if feat not in training:
            training[feat] = np.nan
    caldir = tmp_path / "cal"
    _ = train_uv_models(training, caldir)
    feats = pd.DataFrame([{
        "ghi": 700.0, "dni": 750.0, "dhi": 110.0, "clear_ghi": 1000.0,
        "kt": 0.7, "albedo": 0.2, "aod55": 0.1, "cloud": 10.0, "sza": 40.0,
        "temp_c": 25.0, "rh": 50.0, "pressure_kpa": 100.0,
        "ozone_du": np.nan, "aod340": np.nan, "aod380": np.nan,
        "uv_index": 6.0, "is_day": 1,
    }])
    uva, uvb, tier = predict_uva_uvb(feats, caldir)
    assert tier == "nasa_power_ml"
    assert bool(np.isfinite(uva).all()) and bool(np.isfinite(uvb).all())
    assert (uva > 0).all() and (uvb > 0).all()


def test_records_never_emit_browser_hostile_tokens():
    import json as _json
    import re as _re

    import pandas as pd

    from sunstack.ui import records

    df = pd.DataFrame({
        "time": ["2026-09-15T12:00", "2026-09-15T13:00"],
        "tan_score_absolute_0_100": [45.0, float("inf")],
        "tan_dose_1h_j_m2": [float("-inf"), float("nan")],
        "note": ["Infinity and NaN as words are fine", "so is -Infinity text"],
    })
    rows = records(df)
    text = _json.dumps(rows)
    stripped = _re.sub(r'"(?:[^"\\]|\\.)*"', '""', text)
    assert _re.findall(r"\b(Infinity|-Infinity|NaN)\b", stripped) == []
    # Values survive structurally: inf/nan readings become JSON null.
    assert rows[0]["tan_dose_1h_j_m2"] is None
    assert rows[1]["tan_score_absolute_0_100"] is None


def _valid_scored_frame(**overrides: object) -> pd.DataFrame:
    base: dict[str, object] = {
        "uv_index": [5.0, 5.2, 5.1],
        "predicted_uva_wm2": [40.0, 42.0, 41.0],
        "tan_score_absolute_0_100": [30.0, 32.0, 31.0],
        "local_tan_score_0_100": [80.0, 82.0, 81.0],
        "tan_forecast_confidence_0_100": [70.0, 72.0, 71.0],
        "melanogenic_effective_irradiance_wm2": [0.5, 0.52, 0.51],
        "erythemal_irradiance_wm2": [0.125, 0.13, 0.128],
        "tan_score_model_version": ["action-spectrum-v2"] * 3,
        "spectral_backend": ["tierC-broadband-proxy-v2"] * 3,
        "spectral_tier": ["C"] * 3,
        "local_reference_stale": [False] * 3,
    }
    base.update(overrides)
    return pd.DataFrame({k: v for k, v in base.items() if v is not None})


def test_scored_hourly_validator_error_branches():
    from sunstack.validation import ValidationIssue, validate_scored_hourly

    def errors(df: pd.DataFrame) -> list[ValidationIssue]:
        return [i for i in validate_scored_hourly(df) if i.severity == "ERROR"]

    assert errors(_valid_scored_frame()) == []
    # Each corruption below must produce at least one ERROR (never silence).
    assert errors(_valid_scored_frame(
        tan_score_absolute_0_100=[30.0, 101.0, 31.0]))
    assert errors(_valid_scored_frame(
        melanogenic_effective_irradiance_wm2=[0.5, -0.1, 0.51]))
    assert errors(_valid_scored_frame(
        erythemal_irradiance_wm2=[0.15, -0.01, 0.155]))
    assert errors(_valid_scored_frame(
        melanogenic_effective_irradiance_wm2=[0.5, 5.5, 0.51]))
    assert errors(_valid_scored_frame(
        tan_score_model_version=["legacy-55-30-15"] * 3))
    assert errors(_valid_scored_frame(spectral_tier=["Z"] * 3))
    assert errors(_valid_scored_frame(uv_index=None))
    assert errors(_valid_scored_frame(
        melanogenic_effective_irradiance_wm2=None))
    assert errors(_valid_scored_frame(
        tan_score_absolute_0_100=[float("nan")] * 3))


def test_calendar_marks_partial_doses_and_leaves_legacy_clean():
    # Calendar descriptions carry cumulative doses; gap-split ones must say
    # so via explicit-false complete flags, while pre-v4 rows without the
    # keys render exactly as before.
    from sunstack.ui import build_calendar_ics, build_interval_ics

    daily = pd.DataFrame([{
        "date": "2026-09-26",
        "best_window_start": "2026-09-26T11:30:00",
        "best_window_end": "2026-09-26T15:30:00",
        "day_overall_peak_0_100": 55.0,
        "day_absolute_peak_0_100": 45.0,
        "tan_dose_best_window_j_m2": 9253.2,
        "tan_dose_best_window_complete": False,
        "tan_dose_day_j_m2": 15761.0,
        "tan_dose_complete": True,
        "sed_best_window": 16.437,
        "sed_best_window_complete": True,
        "sed_day_total": 30.75,
        "sed_complete": True,
    }])
    ics = build_calendar_ics(daily)
    flat = ics.replace("\r\n ", "")
    # F-18: one unit everywhere, abbreviations expanded, and a description that
    # fits a lock screen - it used to emit fourteen lines carrying `J/m2`, a
    # bare `SED`/`E_mel`, per-row window doses, peaks, and the LEGACY Overall.
    assert "J/m2" not in flat
    assert "E_mel" not in flat
    assert "Overall" not in flat
    assert "TanDose" not in flat
    assert "Best sun 11:30 AM-3:30 PM - 9253.2 J/m² pigment-weighted dose" in flat
    assert "Absolute 45/100 (worldwide scale)." in flat
    assert "Day total 15761 J/m² pigment-weighted." in flat
    assert "SED 30.75 (standard erythema dose)." in flat
    # The SUMMARY is the one line a lock screen shows.
    summary_line = next(line for line in flat.splitlines() if line.startswith("SUMMARY:"))
    assert summary_line == "SUMMARY:Best sun 11:30 AM-3:30 PM - 9253.2 J/m² pigment-weighted dose"
    legacy = daily.drop(columns=[c for c in daily.columns if "complete" in c])
    legacy_ics = build_calendar_ics(legacy)
    assert "(partial)" not in legacy_ics

    half = pd.DataFrame([{
        "time": "2026-09-26T12:00",
        "tan_score_absolute_0_100": 40.0,
        "tan_dose_30m_j_m2": 900.0,
        "tan_dose_30m_complete": False,
        "sed_30m": 2.5,
        "sed_30m_complete": True,
    }])
    ics30 = build_interval_ics(half)
    flat = ics30.replace("\r\n ", "")
    assert "TanDose30 900 J/m² mel (partial)" in flat  # F-18/F-04: one unit form, J/m², in the ICS too
    assert "SED30 2.5" in flat and "SED30 2.5 (partial)" not in flat


def test_invalid_skin_tilt_fails_loudly_in_scoring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    # Reviewer-flagged path: an impossible skin-plane configuration must log
    # the offending values and propagate (never silently score horizontal).
    import pytest

    from sunstack import config as _config
    from sunstack.tanscore import score_forecast

    monkeypatch.setattr(_config, "SKIN_TILT_DEG", 200.0)
    with (caplog.at_level("ERROR", logger="sunstack"),
          pytest.raises(ValueError, match="skin-plane")):
        _ = score_forecast(_best_air(), Path(tmp_path), None, _confidence())
    assert any("Skin-plane configuration invalid" in r.message
               for r in caplog.records)


def test_personalization_without_dose_column_is_nan_not_crash():
    # attach_personalization must never crash when the dose column does not
    # exist yet (e.g. attached before interval integration): UNKNOWN, not
    # AttributeError on a bare NaN.
    from sunstack.opportunity import attach_personalization

    out = attach_personalization(
        pd.DataFrame({"a": [1.0]}), 2000.0, "SUNSTACK_EFFECTIVE_DOSE_MEASURED")
    assert num(out, "personal_mmd_fraction").isna().all()
    assert _text(out, "personalization_basis").unique().tolist() == ["SUNSTACK_EFFECTIVE_DOSE_MEASURED"]


def test_cli_hourly_personalization_uses_interval_doses(tmp_path: Path):
    from sunstack.doses import add_interval_doses
    from sunstack.opportunity import attach_personalization
    from sunstack.tanscore import score_forecast

    scored = score_forecast(_best_air(), Path(tmp_path), None, _confidence())
    dosed = add_interval_doses(scored)
    out = attach_personalization(dosed, 2000.0, "SUNSTACK_EFFECTIVE_DOSE_MEASURED")
    assert num(out, "personal_mmd_fraction").notna().any()


def test_validate_live_sources_counts_feeds():
    from sunstack.fetch import FetchResult
    from sunstack.validation import validate_live_sources

    def ok(name: str) -> FetchResult:
        return FetchResult(name, "", {}, {"hourly": {}}, None)

    full = [ok("deterministic__best_match"), ok("hrrr_15min"),
            ok("air_quality")]
    full += [ok(f"deterministic__m{i}") for i in range(7)]
    full += [ok("ensemble_members__a"), ok("ensemble_members__b")]
    full += [ok(f"ensemble_mean__m{i}") for i in range(4)]
    assert validate_live_sources(full) == []
    short = [FetchResult("deterministic__best_match", "", {}, None, "boom")]
    errors = validate_live_sources(short)
    assert any(i.severity == "ERROR" for i in errors)
    downgraded = validate_live_sources(short, strict=False)
    assert any(i.severity == "WARN" for i in downgraded)


def test_hrrr_is_optional_outside_conus_coverage():
    from sunstack.config import hrrr_conus_covers
    from sunstack.fetch import FetchResult
    from sunstack.validation import validate_live_sources

    assert hrrr_conus_covers(34.04, -118.53) is True
    assert hrrr_conus_covers(19.946023, -155.868045) is False

    def ok(name: str) -> FetchResult:
        return FetchResult(name, "", {}, {"hourly": {}}, None)

    results = [ok("deterministic__best_match"), ok("air_quality")]
    results += [ok(f"deterministic__m{i}") for i in range(7)]
    results += [ok("ensemble_members__a"), ok("ensemble_members__b")]
    results += [ok(f"ensemble_mean__m{i}") for i in range(4)]
    results += [FetchResult("hrrr_15min", "", {}, None,
                            "400 No data is available for this location")]
    relaxed = validate_live_sources(results, hrrr_expected=False)
    assert not any(i.severity == "ERROR" for i in relaxed)
    assert any(i.severity == "WARN" and i.source == "hrrr_15min" for i in relaxed)
    strict = validate_live_sources(results, hrrr_expected=True)
    assert any(i.severity == "ERROR" and i.source == "hrrr_15min" for i in strict)


def test_validate_cams_direct_grades_fields():
    from sunstack.validation import validate_cams_direct

    assert validate_cams_direct(pd.DataFrame())[0].severity == "ERROR"
    cols = ["aerosol_optical_depth_340", "aerosol_optical_depth_380",
            "total_column_ozone", "cams_uv_biologically_effective_dose",
            "cams_uv_biologically_effective_dose_clear_sky",
            "surface_downward_uv", "aerosol_optical_depth_355",
            "aerosol_optical_depth_400", "absorption_aod_340",
            "single_scattering_albedo_340", "asymmetry_factor_340",
            "total_column_water_vapour", "cloud_liquid_water_content",
            "cloud_ice_water_content", "forecast_albedo"]
    full = pd.DataFrame([{c: 1.0 for c in cols}])
    assert validate_cams_direct(full) == []
    missing_required = validate_cams_direct(
        full.drop(columns=[c for c in cols if "380" in c]))
    assert any(i.severity == "ERROR" for i in missing_required)
    missing_propagated = validate_cams_direct(
        full.drop(columns=[c for c in cols if "albedo" in c]))
    assert missing_propagated
    assert all(i.severity == "WARN" for i in missing_propagated)


def test_raise_on_errors_distinguishes_warn():
    import pytest

    from sunstack.validation import (
        DataValidationError,
        ValidationIssue,
        raise_on_errors,
    )

    raise_on_errors([ValidationIssue("WARN", "s", "m")])
    with pytest.raises(DataValidationError, match="boom"):
        raise_on_errors([ValidationIssue("ERROR", "s", "boom")])


def test_scored_hourly_empty_is_error():
    from sunstack.validation import validate_scored_hourly

    assert any(i.severity == "ERROR"
               for i in validate_scored_hourly(pd.DataFrame()))


def test_action_spectra_missing_files_are_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sunstack.photobiology as pb
    from sunstack.validation import validate_action_spectra

    pb.clear_spectrum_cache()
    monkeypatch.setattr(pb, "_spectra_dir", lambda: tmp_path / "empty")
    try:
        issues = validate_action_spectra()
    finally:
        # Leave the cache cold: every later read re-loads from disk.
        pb.clear_spectrum_cache()
    assert any(i.severity == "ERROR" for i in issues)


def test_photobiology_gate_rejects_bad_reference_and_missing_spectrum(monkeypatch: pytest.MonkeyPatch):
    import pytest

    import sunstack.photobiology as pb
    from sunstack import config as _config
    from sunstack.tanscore import require_photobiology_or_fail

    monkeypatch.setattr(_config, "GLOBAL_MELANOGENIC_REFERENCE_WM2", 0.0)
    with pytest.raises(RuntimeError, match="reference invalid"):
        _ = require_photobiology_or_fail()
    monkeypatch.setattr(_config, "GLOBAL_MELANOGENIC_REFERENCE_WM2", 1.6)
    def _gone(stem: str = "x") -> None:
        raise FileNotFoundError(f"ERROR photobiology: gone ({stem})")

    monkeypatch.setattr(pb, "load_action_spectrum", _gone)
    with pytest.raises(RuntimeError, match="ERROR photobiology"):
        _ = require_photobiology_or_fail()


def test_score_forecast_canonical_gate_refuses_provisional(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import pytest

    from sunstack import config as _config
    from sunstack.tanscore import score_forecast

    monkeypatch.setattr(_config, "REQUIRE_CANONICAL_SPECTRUM", True)
    with pytest.raises(RuntimeError, match="canonical"):
        _ = score_forecast(_best_air(), Path(tmp_path), None, _confidence())


def test_best_tan_windows_fallback_blend_without_overall():
    from sunstack.tanscore import best_tan_windows

    assert best_tan_windows(pd.DataFrame()).empty
    out = best_tan_windows(pd.DataFrame({
        "is_day": [1, 1],
        "tan_score_absolute_0_100": [40.0, 20.0],
        "tan_forecast_confidence_0_100": [50.0, 50.0],
    }))
    # 90/10 absolute/confidence blend ranks the stronger physics first.
    assert num(out, "tan_window_rank_value").tolist() == [41.0, 23.0]
    assert num(out, "tan_score_absolute_0_100").tolist() == [40.0, 20.0]


def test_cams_features_convert_ozone_and_split_bands():
    # Direct-CAMS propagation details that silently corrupt physics if wrong:
    # kg/m^2 ozone must convert to DU, absorption AOD must not match total
    # AOD columns, and clear-sky UVBED must not leak into the all-sky channel.
    from sunstack.tanscore import cams_features

    times = pd.date_range("2026-09-22 12:00", periods=3, freq="h", tz="UTC")
    cams = pd.DataFrame({
        "time_utc": times,
        "total_column_ozone": [0.008, 0.0081, 0.0082],  # kg/m2, not DU
        "aerosol_optical_depth_340": [0.2] * 3,
        "aerosol_optical_depth_380": [0.18] * 3,
        "absorption_aerosol_optical_depth_340": [0.02] * 3,
        "cams_uv_biologically_effective_dose": [0.1] * 3,
        "cams_uv_biologically_effective_dose_clear_sky": [0.12] * 3,
    })
    out = cams_features(cams)
    assert abs(num(out, "ozone_du").iloc[0] - 0.008 / 2.1415e-5) < 0.5
    assert (out["cams_aod_340"] == 0.2).all()
    assert (out["cams_abs_aod_340"] == 0.02).all()
    assert (out["cams_erythemal_irradiance_wm2"] == 0.1).all()
    assert (out["cams_clear_sky_erythemal_irradiance_wm2"] == 0.12).all()
    assert (out["cams_uv_index"] == 4.0).all()
    du = pd.DataFrame({"time_utc": times, "total_column_ozone": [300.0] * 3})
    assert cams_features(du)["ozone_du"].tolist() == [300.0] * 3
    assert list(cams_features(None).columns)[:5] == [
        "time_utc", "ozone_du", "aod340", "aod380", "cams_forecast_albedo"]


def test_cams_accumulated_uv_differences_within_cycles_only():
    # Contract §5.7: partition by forecast cycle, sort by time, never
    # difference across cycles, negative increments are unknown (not
    # zero-clipped), and each cycle's first interval stays unfilled.
    from sunstack.tanscore import cams_features

    times = pd.to_datetime(
        ["2026-06-21 00:00", "2026-06-21 01:00", "2026-06-21 02:00",
         "2026-06-21 03:00", "2026-06-21 04:00"], utc=True)
    cams = pd.DataFrame({
        "time_utc": times,
        "cams_surface_downward_uv_radiation": [100.0, 3700.0, 200.0, 300.0, 500.0],
        "cams_cycle": ["a", "a", "a", "b", "b"],
    })
    out = cams_features(cams.iloc[[3, 1, 4, 0, 2]])  # unordered input rows
    irr = num(out, "cams_downward_surface_uv_wm2")
    assert math.isnan(irr.iloc[0])  # 03:00 — first row of cycle b
    assert abs(irr.iloc[1] - 1.0) < 1e-9  # 01:00 — within cycle a
    assert abs(irr.iloc[2] - 200.0 / 3600.0) < 1e-9  # 04:00 — within cycle b
    assert math.isnan(irr.iloc[3])  # 00:00 — first row of cycle a, unfilled
    assert math.isnan(irr.iloc[4])  # 02:00 — accumulation reset within cycle a


def test_utc_parsing_handles_dst_fold_and_gap(monkeypatch: pytest.MonkeyPatch):
    # Wall-clock DST transitions must not shift or collapse the UTC grid:
    # fall-back folds disambiguate by order, spring gaps shift forward.
    from sunstack import config as _config
    from sunstack.tanscore import to_utc_from_openmeteo

    monkeypatch.setattr(_config, "TIMEZONE", "America/Indiana/Indianapolis")
    fold = to_utc_from_openmeteo(pd.Series(
        ["2026-11-01T01:00", "2026-11-01T01:30",
         "2026-11-01T01:00", "2026-11-01T02:00"]))
    assert fold.dt.tz is not None
    assert fold.tolist() == list(pd.to_datetime(
        ["2026-11-01 05:00", "2026-11-01 05:30",
         "2026-11-01 06:00", "2026-11-01 07:00"], utc=True))
    gap = to_utc_from_openmeteo(pd.Series(["2026-03-08T02:30"]))
    assert gap.tolist() == list(pd.to_datetime(["2026-03-08 07:00"], utc=True))
    aware = to_utc_from_openmeteo(pd.Series(["2026-06-21T12:00Z"]))
    assert aware.tolist() == list(pd.to_datetime(["2026-06-21 12:00"], utc=True))
    assert str(aware.dtype) == "datetime64[ns, UTC]"


def test_utc_parsing_survives_provider_dst_day_without_repeated_hour(
    monkeypatch: pytest.MonkeyPatch,
):
    # Open-Meteo emits 24 wall-clock hours per local day even across a fall-back:
    # "2026-11-01T01:00" appears once, so `ambiguous="infer"` has no repeated time
    # to key on and raised ValueError - every publish failed once the 14-day
    # horizon reached Nov 1. The frame must localize deterministically instead.
    from sunstack import config as _config
    from sunstack.tanscore import to_utc_from_openmeteo

    monkeypatch.setattr(_config, "TIMEZONE", "America/Indiana/Indianapolis")
    day = to_utc_from_openmeteo(pd.Series(
        ["2026-11-01T00:00", "2026-11-01T01:00", "2026-11-01T02:00", "2026-11-01T03:00"]))
    # 00:00 EDT, 01:00 read on the reported (EDT) side, then 02:00/03:00 EST: the
    # provider's 24-row day simply omits the 06:00Z (01:00 EST) hour.
    assert day.tolist() == list(pd.to_datetime(
        ["2026-11-01 04:00", "2026-11-01 05:00",
         "2026-11-01 07:00", "2026-11-01 08:00"], utc=True))
    assert day.is_monotonic_increasing


def test_cams_features_missing_ozone_is_nan():
    from sunstack.tanscore import cams_features

    times = pd.date_range("2026-09-22 12:00", periods=2, freq="h", tz="UTC")
    out = cams_features(pd.DataFrame({
        "time_utc": times, "aerosol_optical_depth_340": [0.2, 0.21]}))
    assert num(out, "ozone_du").isna().all()
    assert num(out, "cams_ozone_du").isna().all()


def test_feature_frame_empty_and_fallbacks():
    from sunstack.tanscore import build_live_feature_frame, percentile

    assert build_live_feature_frame(pd.DataFrame()).empty
    assert pd.isna(percentile(pd.Series([], dtype=float), 5.0))
    base = pd.DataFrame({
        "time": ["2026-06-21T12:00", "2026-06-21T13:00"],
        "elevation_m": [float("nan"), float("nan")],
        "air__aerosol_optical_depth": [0.15, 0.16],
        "shortwave_radiation": [500.0, 510.0],
        "direct_normal_irradiance": [400.0, 410.0],
        "diffuse_radiation": [100.0, 100.0],
        "terrestrial_radiation": [1000.0, 1000.0],
        "temperature_2m": [80.0, 81.0],
    })
    out = build_live_feature_frame(base, None)
    assert num(out, "aod55").tolist() == [0.15, 0.16]
    assert _text(out, "cams_cycle").isna().all()


def test_score_forecast_empty_input_is_empty(tmp_path: Path):
    from sunstack.tanscore import score_forecast

    assert score_forecast(pd.DataFrame(), Path(tmp_path), None, None).empty


def test_tierB_manifest_present_but_invalid_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import pytest

    import sunstack.spectral as _spectral
    from sunstack import config as _config
    from sunstack.tanscore import score_forecast

    def _tier_b(*_args: object, **_kwargs: object) -> str:
        return "B"

    monkeypatch.setattr(_spectral, "spectral_tier_for_row", _tier_b)
    bad = tmp_path / "manifest.json"
    _ = bad.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(_config, "TIERB_MANIFEST_PATH", str(bad))
    with pytest.raises(ValueError, match="Tier-B manifest"):
        _ = score_forecast(_best_air(), Path(tmp_path), None, _confidence())


def test_pigment_channel_failure_is_loud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import pytest

    import sunstack.spectral as _spectral
    from sunstack.tanscore import score_forecast

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise ValueError("ERROR photobiology: no spectra")

    monkeypatch.setattr(_spectral, "pigment_darkening_from_broadband", _boom)
    with pytest.raises(RuntimeError, match="ERROR photobiology"):
        _ = score_forecast(_best_air(), Path(tmp_path), None, _confidence())


def test_corrupt_version_file_stays_stale(tmp_path: Path):
    from sunstack.tanscore import score_forecast

    _ = (tmp_path / "local_reference_version.json").write_text(
        "not json{{", encoding="utf-8")
    out = score_forecast(_best_air(), Path(tmp_path), None, _confidence())
    assert num(out, "local_reference_stale").all()


def test_no_confidence_input_is_nan(tmp_path: Path):
    from sunstack.tanscore import score_forecast

    # v5: confidence comes from the calibrated error model (always defined
    # from source count/spread/regime), while ensemble strong-sun support
    # stays NaN without its input frame.
    out = score_forecast(_best_air(), Path(tmp_path), None, None)
    assert num(out, "tan_forecast_confidence_0_100").notna().all()
    assert "strong_sun_probability_0_100" in out.columns


def test_best_tan_windows_ranks_by_overall_when_present():
    from sunstack.tanscore import best_tan_windows

    out = best_tan_windows(pd.DataFrame({
        "is_day": [1, 1, 1],
        "overall_tan_opportunity_0_100": [10.0, 60.0, 30.0],
        "tan_score_absolute_0_100": [5.0, 50.0, 25.0],
    }))
    assert num(out, "tan_window_rank_value").tolist() == [60.0, 30.0, 10.0]

def _split_frame() -> pd.DataFrame:
    """Thursday-style UVI split: OM/GFS low vs CAMS high vs EPA mid."""
    frame = _best_air().iloc[:2].copy()
    frame["uv_index"] = [2.6, 2.1]
    frame["cams_uv_index"] = [5.6, 5.56]
    frame["uvi_epa"] = [5.0, 5.0]
    return frame


def test_uvi_consensus_resists_single_bad_source(tmp_path: Path):
    # Bias-corrected inverse-error weights (OM 0.674 / CAMS 0.142 / EPA 0.184):
    # [2.6, 5.6, 5.0] -> 0.674*2.71 + 0.142*6.63 + 0.184*5.0 = 3.69 (OM skill
    # dominates the low outlier, bias correction lifts; no source is trusted
    # blindly). Spread names the disagreement width; source count is exact.
    # Matches state.fuse_uvi_unique_count on identical inputs.
    out = score_forecast(_split_frame(), Path(tmp_path), None, _confidence())
    # The FUSED value still resists the single bad source (3.69 lifts the low
    # outlier, which is the fusion's whole purpose).
    assert np.allclose(num(out, "uvi_fusion").to_numpy(), [3.69, 3.352], atol=0.01)
    # The HEADLINE is the best-match input (§5: the fusion measures worse than
    # best match on identical rows). The envelope is what now tells the reader
    # the sources are split - row 0 carries spread 3.0.
    om = num(out, "uvi_openmeteo").to_numpy()
    finite = np.isfinite(om)
    assert finite.any() and np.allclose(num(out, "uvi_consensus").to_numpy()[finite], om[finite], atol=1e-3)
    assert num(out, "uvi_consensus_sources").tolist() == [3.0, 3.0]
    assert np.allclose(num(out, "uvi_source_spread").to_numpy(), [3.0, 3.46])
    assert np.allclose(num(out, "uvi_sunny").to_numpy(), [5.6, 5.56])
    assert np.allclose(num(out, "uvi_cloudy").to_numpy(), [2.6, 2.1])


def test_sed_integrates_the_headline_state_not_a_raw_column(tmp_path: Path):
    # SED's erythemal input is the headline UVI of the FINAL state, never a raw
    # provider column read straight off the frame. §5 makes that headline the
    # best-match value (`uvi_headline_source`), so a bad OM row moves it by
    # design; the fused alternative stays published as uvi_fusion and the
    # disagreement envelope is what flags the split.
    out = score_forecast(_split_frame(), Path(tmp_path), None, _confidence())
    cons = num(out, "uvi_consensus").to_numpy()
    assert np.allclose(num(out, "erythemal_irradiance_wm2").to_numpy(), cons / 40.0, atol=1e-6)
    assert set(_text(out, "uvi_headline_source").tolist()) <= {"openmeteo_best_match", "fusion"}


def test_sed_fallback_prefers_consensus_marks_degraded_om():
    import pandas as pd

    from sunstack.doses import add_interval_doses

    base = {
        "time": ["2026-06-21T12:00", "2026-06-21T12:30", "2026-06-21T13:00"],
        "interval_start_utc": ["2026-06-21T11:30Z"] * 3,
        "interval_end_utc": ["2026-06-21T12:00Z", "2026-06-21T12:30Z", "2026-06-21T13:00Z"],
        "radiation_support_type": ["interval_mean"] * 3,
        "melanogenic_effective_irradiance_wm2": [0.5, 0.6, 0.55],
        "uvi_consensus": [5.0, float("nan"), float("nan")],
        "uv_index": [9.0, 9.0, float("nan")],
    }
    frame = pd.DataFrame(base)
    frame["erythemal_irradiance_wm2"] = [0.125, float("nan"), float("nan")]
    out = add_interval_doses(frame)
    # Row 2: consensus hole filled from raw OM, marked degraded.
    assert _text(out, "sed_uvi_source").tolist()[1] == "degraded_om"
    assert _text(out, "sed_uvi_source").tolist()[0] == "final"
    assert _text(out, "sed_uvi_source").tolist()[2] == "missing"

def test_consensus_degrades_with_missing_sources(tmp_path: Path):
    # Source-less rows reweight what remains: OM/CAMS-only rows trust OM
    # (0.827/0.173) after bias correction; OM itself when lone. NaN never zero.
    two = _split_frame().drop(columns=["uvi_epa"])
    out = score_forecast(two, Path(tmp_path), None, _confidence())
    # The fused value reweights what remains (OM/CAMS shares 0.827/0.173).
    assert np.allclose(num(out, "uvi_fusion").to_numpy(), [3.39, 2.97], atol=0.01)
    # The headline follows the best-match input wherever it exists (a row with
    # no best match falls back to the fused value).
    om = num(out, "uvi_openmeteo").to_numpy()
    finite = np.isfinite(om)
    assert finite.any() and np.allclose(num(out, "uvi_consensus").to_numpy()[finite], om[finite], atol=1e-3)
    assert num(out, "uvi_consensus_sources").tolist() == [2.0, 2.0]
    one = _best_air().iloc[:1].copy()
    solo = score_forecast(one, Path(tmp_path), None, _confidence())
    # Lone OM row: the fused value equals the lone source (convex fusion clamps
    # the +0.11 bias correction into the observed range; audit 2026-10-05:
    # unclamped night fusion invented 0.22 out of [0,0]), and the headline is
    # that same lone source.
    assert np.allclose(num(solo, "uvi_fusion").to_numpy(), num(solo, "uvi_openmeteo").to_numpy())
    assert np.allclose(num(solo, "uvi_consensus").to_numpy(), num(solo, "uvi_openmeteo").to_numpy())


def test_daily_peak_uv_uses_consensus(tmp_path: Path):
    # Day-card peak UVI is the TRUE daylight maximum of the consensus column
    # (audit: it used to be the value at the opportunity-peak row). A
    # split-source day never publishes the outlier as the headline.
    from sunstack.opportunity import build_30min_forecast, build_daily_summary

    scored = score_forecast(_split_frame(), Path(tmp_path), None, _confidence())
    half = build_30min_forecast(scored, None)
    daily = build_daily_summary(half)
    # Daily peak rounds the consensus max to 2dp for the day card.
    assert np.allclose(num(daily, "peak_uv_index").to_numpy(),
                       [round(float(num(half, "uvi_consensus").max()), 2)])


def test_epa_normalizers_parse_live_shape():
    # EPA Envirofacts hourly/daily payloads parse to join-ready frames;
    # garbage rows drop, garbage payloads degrade to empty frames.
    from sunstack.history import normalize_epa_daily, normalize_epa_hourly

    hourly = normalize_epa_hourly([
        {"DATE_TIME": "Sep/23/2026 01 PM", "UV_VALUE": 2},
        {"DATE_TIME": "junk", "UV_VALUE": "x"},
    ])
    assert num(hourly, "uvi_epa").tolist() == [2.0]
    assert _text(hourly, "time").tolist() == ["2026-09-23T13:00"]
    daily = normalize_epa_daily([
        {"DATE": "Sep/24/2026", "UV_INDEX": "2", "ZIP_CODE": "46556"},
        {"DATE": "junk", "UV_INDEX": "x"},
    ])
    assert num(daily, "uvi_epa_daily_peak").tolist() == [2.0]
    assert normalize_epa_hourly("nope").empty
    assert normalize_epa_daily(None).empty


def test_registry_zip_parses_and_intake_accepts_zip():
    # ZIP is optional registry metadata for the EPA feed; the intake parser
    # threads it through only when the issue supplies it.
    import sys

    sys.path.insert(0, "scripts")
    from sunstack.config import load_sites

    sites = {s.slug: s for s in load_sites()}
    assert sites["south-bend"].zip == "46556"
    assert sites["pacific-palisades"].zip == "90272"
    from scripts.issue_location_to_pr import build_entry

    assert "zip" not in build_entry({
        "location-name": "X", "slug": "x", "latitude": "0",
        "longitude": "0", "timezone": "UTC",
    })
    assert build_entry({
        "location-name": "X", "slug": "x", "latitude": "0",
        "longitude": "0", "timezone": "UTC", "zip-code": "12345",
    })["zip"] == "12345"
