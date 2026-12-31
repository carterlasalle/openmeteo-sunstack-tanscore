"""Artifact validator tests (v5 contract §22, §24.9).

Generate a complete fixture artifact, serialize JSON, reload it, and run the
same validator used before publish — on passing and failing fixtures. The
fixture publishes the v5 canonical twins next to the legacy names; both the
twin equality rule and the legacy-only migration window are covered.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any, Protocol, cast

import pandas as pd
import pytest


class _ValidatorModule(Protocol):
    # The gate list is part of the module's surface: the test asserts the report
    # matches it, so the stub has to declare it or the check types as a stranger.
    FATAL_CHECKS: list[str]

    def validate_artifact(self, data_path: Path) -> dict[str, object]: ...


class _CaptureLog(Protocol):
    text: str


def _load_validator() -> _ValidatorModule:
    spec = importlib.util.spec_from_file_location(
        "validate_published_artifact", "scripts/validate_published_artifact.py")
    assert spec is not None and spec.loader is not None
    raw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(raw)
    return cast(_ValidatorModule, cast(object, raw))


def _floats(frame: pd.DataFrame, name: str) -> list[float]:
    return cast("list[float]", frame[name].tolist())


def _bools(frame: pd.DataFrame, name: str) -> list[bool]:
    return cast("list[bool]", frame[name].tolist())


def _counts(manifest: dict[str, object]) -> dict[str, int]:
    raw = cast(dict[str, object], manifest["row_counts"])
    out: dict[str, int] = {}
    for key, value in raw.items():
        assert isinstance(value, int)
        out[key] = value
    return out


_TIMES = ("2026-06-21T12:00", "2026-06-21T12:30", "2026-06-21T13:00")
_E_MEL = (0.4, 0.6, 0.5)
_UVI = (4.0, 6.0, 5.0)


def _trailing_30m(i: int) -> float:
    """Trapezoid over the 30-min leg ending at row i (the published dose)."""
    return 0.5 * (_E_MEL[i - 1] + _E_MEL[i]) * 1800.0


def _good_artifact() -> dict[str, object]:
    import math as _math

    rows: list[dict[str, object]] = []
    for i, (t, u, e) in enumerate(zip(_TIMES, _UVI, _E_MEL)):
        _err = round(0.5 + 0.1 * i, 3)
        _conf = round(min(100.0, max(1.0, 100.0 * _math.exp(-_err / 1.2))), 1)
        row: dict[str, object] = {
            "time": t,
            "uv_index": u, "uvi_cams": u + 0.5, "uvi_epa": u - 0.5,
            "uvi_consensus": u, "uvi_consensus_sources": 3,
            "erythemal_irradiance_wm2": round(u / 40.0, 5),
            "melanogenic_effective_irradiance_wm2": e,
            "delayed_pigmentation_effective_irradiance_horizontal_wm2": e,
            "tan_score_absolute_0_100": 30.0 + i,
            "local_tan_score_0_100": 50.0 + i,
            "tan_forecast_confidence_0_100": _conf,
            "uvi_expected_abs_error": _err,
            "confidence_version": "heuristic-reliability-v1",
            "temperature_2m": 70.0 + i,
            "precipitation_probability": float(i),
            "tan_score_model_version": "action-spectrum-v2",
            "spectral_backend": "tierC-broadband-proxy-v2",
            "action_spectrum_version": "parrish-fda-3630-v1",
            "tan_calibration_tier": "nasa_power_ml_plus_cams_spectral",
            "local_reference_stale": False,
            "is_day": 1,
            "outdoor_feasibility_0_100": 90.0,
            "outdoor_feasibility_complete": True,
        }
        if i:
            dose = round(_trailing_30m(i), 3)
            row["sed_30m"] = round(0.5 * (_UVI[i - 1] + u) / 40.0 * 1800.0 / 100.0, 6)
            row["tan_dose_30m_j_m2"] = dose
            row["delayed_pigmentation_dose_30m_j_m2"] = dose
        rows.append(row)
    day_dose = round(_trailing_30m(1) + _trailing_30m(2), 3)
    return {
        "summary": {
            "schema_version": "sunstack-output-v5",
            "tan_score_model_version": "action-spectrum-v2",
            "photobiology_model_version": "delayed-pigmentation-v2",
            "action_spectrum_version": "parrish-fda-3630-v1",
            "fusion_version": "calibrated-uvi-fusion-v2",
            "confidence_version": "heuristic-reliability-v1",
            "window_rank_version": "fixed-duration-dose-v2",
            "spectral_backend": "tierC-broadband-proxy-v2",
            "exposure_basis": "environmental_horizontal",
            "deprecated_fields": ["overall_tan_opportunity_0_100"],
            "deprecated_aliases": {"melanogenic_effective_irradiance_wm2": "delayed_pigmentation_effective_irradiance_horizontal_wm2"},
            "score_semantics": {
                "tan_score_model_version": "action-spectrum-v2",
                "photobiology_model_version": "delayed-pigmentation-v2",
                "action_spectrum_version": "parrish-fda-3630-v1",
                "fusion_version": "calibrated-uvi-fusion-v2",
                "confidence_version": "heuristic-reliability-v1",
                "window_rank_version": "fixed-duration-dose-v2",
                "spectral_backend_strict": "tierB-libradtran-emulator-v1",
                "spectral_backend_degraded": "tierC-broadband-proxy-v2",
            },
        },
        "hourly": [],
        "half_hour": rows,
        "daily": [{
            "date": "2026-06-21",
            "day_absolute_peak_0_100": 32.0,
            "day_local_peak_0_100": 52.0,
            # Values at the selected best 30-min interval (12:30 row), never
            # another metric's peak.
            "day_local_at_best_usable_30m_0_100": 51.0,
            "day_confidence_at_peak_0_100": 60.7,
            "uvi_at_best": 6.0,
            "temperature_at_best_f": 71.0,
            "precip_at_best_pct": 1.0,
            "best_30m_start": "2026-06-21T12:30:00",
            "best_usable_30m_start": "2026-06-21T12:00:00",
            "best_usable_30m_end": "2026-06-21T12:30:00",
            "best_usable_30m_dose_j_m2": round(_trailing_30m(1), 3),
            "best_window_start": "2026-06-21T12:00:00",
            "best_window_end": "2026-06-21T13:00:00",
            "tan_dose_best_window_j_m2": day_dose,
            "delayed_pigmentation_dose_best_window_j_m2": day_dose,
            "tan_dose_best_window_complete": True,
            "delayed_pigmentation_dose_best_window_complete": True,
            "tan_dose_day_j_m2": day_dose,
            "delayed_pigmentation_dose_day_j_m2": day_dose,
            "tan_dose_complete": True,
            "delayed_pigmentation_dose_complete": True,
            "window_rank_version": "fixed-duration-dose-v2",
            "window_rank_key": "tan_dose_30m_j_m2",
            "exposure_basis": "environmental_horizontal",
        }],
    }


def _validate(module: _ValidatorModule, tmp_path: Path,
              doc: dict[str, object], name: str = "data.json") -> dict[str, object]:
    p = tmp_path / name
    _ = p.write_text(json.dumps(doc), encoding="utf-8")
    return module.validate_artifact(p)


def _failures(out: dict[str, object]) -> dict[str, object]:
    failures = out["failures"]
    assert isinstance(failures, dict)
    return cast(dict[str, object], failures)


def _row(doc: dict[str, object], i: int) -> dict[str, object]:
    rows = doc["half_hour"]
    assert isinstance(rows, list)
    raw = cast(list[object], rows)[i]
    assert isinstance(raw, dict)
    return cast(dict[str, object], raw)


def _day(doc: dict[str, object]) -> dict[str, object]:
    daily = doc["daily"]
    assert isinstance(daily, list)
    raw = cast(list[object], daily)[0]
    assert isinstance(raw, dict)
    return cast(dict[str, object], raw)


def test_validator_passes_clean_fixture(tmp_path: Path) -> None:
    module = _load_validator()
    out = _validate(module, tmp_path, _good_artifact())
    assert out["passed"] is True, out["failures"]
    checks = out["checks"]
    assert isinstance(checks, list)
    # The gate list is a contract: silently dropping a declared check is the
    # regression this pin exists for, so compare against the module's own list
    # rather than a magic number (which would also fail on every addition).
    assert set(cast(list[str], checks)) == set(module.FATAL_CHECKS), checks
    assert len(cast(list[object], checks)) == len(module.FATAL_CHECKS), checks
    assert "time_utc_is_true_utc" in cast(list[str], checks)
    assert "min_temp_threshold_finite" in cast(list[str], checks)
    assert "uvi_headline_matches_its_source" in cast(list[str], checks)


def test_validator_fails_headline_that_disagrees_with_its_named_source(
    tmp_path: Path,
) -> None:
    """§5: the headline names its source, so it must equal that source.

    A page that says "Open-Meteo best match" while showing the fused number is
    a mislabel - the exact failure mode that made the old fusion a regression.
    """
    module = _load_validator()
    bad = _good_artifact()
    row = _row(bad, 1)
    row["uvi_headline_source"] = "openmeteo_best_match"
    row["uvi_openmeteo"] = 4.0
    row["uvi_consensus"] = 5.5  # not the best match
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "uvi_headline_matches_its_source" in _failures(out)

    # A fused headline must equal the published fused value instead.
    row["uvi_headline_source"] = "fusion"
    row["uvi_fusion"] = 5.5
    ok = _validate(module, tmp_path, bad)
    assert "uvi_headline_matches_its_source" not in _failures(ok)


def test_validator_fails_row_without_action_spectrum_identity(tmp_path: Path) -> None:
    """§3/§28: a row that cannot name the spectrum its scores were convolved
    against is not publishable. Absence is fatal, not merely a mismatch - the
    carry-out whitelist dropped these columns once without any other check
    noticing (RESEARCH_NOTES defect E)."""
    module = _load_validator()
    bad = _good_artifact()
    _ = _row(bad, 1).pop("action_spectrum_version")
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "row_action_spectrum_identity" in _failures(out)


def test_validator_fails_when_time_utc_is_local_clock_stamped_z(tmp_path: Path) -> None:
    """F-29: a field named `*_utc` must be a true UTC instant. The shipped
    defect was local wall clock with a `Z` appended, which left the half-hour
    frame four hours off its own interval bounds and off the hourly frame."""
    module = _load_validator()
    bad = _good_artifact()
    row = _row(bad, 1)
    row["interval_start_utc"] = "2026-09-15T11:30:00.000Z"
    row["interval_end_utc"] = "2026-09-15T12:00:00.000Z"
    row["time_utc"] = "2026-09-15T08:00:00.000Z"  # local clock, mislabelled
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "time_utc_is_true_utc" in _failures(out)


def test_validator_fails_when_applied_threshold_is_not_finite(tmp_path: Path) -> None:
    """F-37: `temp < nan` is never true, so a non-finite threshold silently
    disables the cold floor while the run summary still reports the configured
    one - a blocked hour reads 100 % feasible."""
    module = _load_validator()
    bad = _good_artifact()
    _row(bad, 1)["minimum_tan_temperature_f"] = float("nan")
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "min_temp_threshold_finite" in _failures(out)


def test_validator_fails_row_with_divergent_action_spectrum(tmp_path: Path) -> None:
    """A row must not claim a different spectrum than the summary it ships under."""
    module = _load_validator()
    bad = _good_artifact()
    _row(bad, 2)["action_spectrum_version"] = "some-other-spectrum-v9"
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "row_action_spectrum_identity" in _failures(out)


def test_validator_fails_diverged_fixture(tmp_path: Path) -> None:
    module = _load_validator()
    bad = _good_artifact()
    first = _row(bad, 0)
    first["erythemal_irradiance_wm2"] = 0.999  # != UVI/40
    first["uvi_consensus_sources"] = 7  # > providers
    out = _validate(module, tmp_path, bad, "bad.json")
    assert out["passed"] is False
    failures = _failures(out)
    assert "ery_equals_uvi_over_40" in failures
    assert "source_counts_bounded" in failures or "unique_uvi_source_count" in failures


def test_validator_fails_night_row_in_daylight_payload(tmp_path: Path) -> None:
    module = _load_validator()
    bad = _good_artifact()
    _row(bad, 1)["is_day"] = 0  # night row would enter Fit's denominator
    out = _validate(module, tmp_path, bad, "night.json")
    assert out["passed"] is False
    assert "daylight_fit_denominator" in _failures(out)
    module = _load_validator()
    bad = _good_artifact()
    _row(bad, 1)["delayed_pigmentation_dose_30m_j_m2"] = 123.0
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "dp_dose_recomputes" in _failures(out)


def test_validator_fails_dose_that_does_not_recompute(tmp_path: Path) -> None:
    module = _load_validator()
    bad = _good_artifact()
    _row(bad, 2)["tan_dose_30m_j_m2"] = 4321.0
    _row(bad, 2)["delayed_pigmentation_dose_30m_j_m2"] = 4321.0
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "dp_dose_recomputes" in _failures(out)


def test_validator_accepts_legacy_only_artifact(tmp_path: Path) -> None:
    """Migration window: legacy names without twins still validate."""
    module = _load_validator()
    legacy = _good_artifact()
    for i in range(len(_TIMES)):
        row = _row(legacy, i)
        _ = row.pop("delayed_pigmentation_dose_30m_j_m2", None)
        _ = row.pop("delayed_pigmentation_effective_irradiance_horizontal_wm2", None)
    day = _day(legacy)
    for key in [k for k in day if k.startswith("delayed_pigmentation")]:
        _ = day.pop(key)
    out = _validate(module, tmp_path, legacy)
    assert out["passed"] is True, out["failures"]


def test_validator_fails_at_best_from_wrong_row(tmp_path: Path) -> None:
    module = _load_validator()
    bad = _good_artifact()
    _day(bad)["day_absolute_at_best_usable_30m_0_100"] = 30.0  # 12:00 row, not the selected 12:30
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "at_best_from_window" in _failures(out)


def test_validator_accepts_the_interval_start_reading(tmp_path: Path) -> None:
    """`best_30m_start` names the interval's start, never the carrying stamp.

    interval-contract-v1 stamps a row with its interval END, so the row that
    carries the selected interval is stamped one width later - the same row the
    daily dose comes from. This is the shape the scheduled run publishes; read
    as if the label were the carrying stamp, the check failed on every day and
    the publish gate aborted.
    """
    module = _load_validator()
    artifact = _good_artifact()
    day = _day(artifact)
    carrying = _row(artifact, 1)  # the 12:30 row carries [12:00, 12:30)
    day["best_30m_tan_dose_j_m2"] = carrying["tan_dose_30m_j_m2"]
    day["best_30m_start"] = "2026-06-21T12:00:00"  # the interval's own start
    out = _validate(module, tmp_path, artifact)
    assert out["passed"] is True, out["failures"]


def test_validator_fails_at_best_from_a_row_the_day_does_not_name(
        tmp_path: Path) -> None:
    """The row must be one the daily row names, not any row of the day."""
    module = _load_validator()
    bad = _good_artifact()
    day = _day(bad)
    day["best_30m_tan_dose_j_m2"] = _row(bad, 1)["tan_dose_30m_j_m2"]
    day["best_30m_start"] = "2026-06-21T12:00:00"
    day["day_absolute_at_best_usable_30m_0_100"] = 32.0  # the 13:00 row
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "at_best_from_window" in _failures(out)


def test_validator_fails_deprecated_ranking_key(tmp_path: Path) -> None:
    module = _load_validator()
    bad = _good_artifact()
    _day(bad)["window_rank_key"] = "overall_tan_opportunity_0_100"
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "no_deprecated_ranking_key" in _failures(out)


def test_validator_fails_manifest_disagreement(tmp_path: Path) -> None:
    module = _load_validator()
    bad = _good_artifact()
    summary_raw = bad["summary"]
    assert isinstance(summary_raw, dict)
    summary = cast(dict[str, object], summary_raw)
    semantics_raw = summary["score_semantics"]
    assert isinstance(semantics_raw, dict)
    semantics = cast(dict[str, object], semantics_raw)
    semantics["fusion_version"] = "other-fusion-v9"
    out = _validate(module, tmp_path, bad)
    assert out["passed"] is False
    assert "manifests_compatible" in _failures(out)


def _reference_forecast(rows: int) -> pd.DataFrame:
    times = pd.date_range("2026-06-21 13:00", periods=rows, freq="h")
    return pd.DataFrame({
        "time": times.strftime("%Y-%m-%dT%H:%M"),
        "shortwave_radiation": 600.0,
        "direct_normal_irradiance": 500.0,
        "diffuse_radiation": 100.0,
        "terrestrial_radiation": 800.0,
        "cloud_cover": 20.0,
        "uv_index": 5.0,
        "is_day": 1,
    })


def _write_serving_hindcasts(previous_runs_dir: Path) -> None:
    from sunstack import config

    previous_runs_dir.mkdir(parents=True)
    rows = 32
    frame: dict[str, object] = {
        "time_utc": pd.date_range("2026-06-21T17:00:00Z", periods=rows, freq="min"),
        "elevation_m": [220.0] * rows,
    }
    uv_by_lead = {
        0: (0.0, 0.0), 1: (0.0, 0.0),
        2: (1000.0, 100.0), 3: (1000.0, 100.0),
        4: (0.0, 0.0), 5: (0.0, 0.0), 6: (0.0, 0.0), 7: (0.0, 0.0),
    }
    for lead, (uva, uvb) in uv_by_lead.items():
        suffix = "" if lead == 0 else f"_previous_day{lead}"
        for column, value in {
            "cloud_cover": 20.0,
            "shortwave_radiation": 600.0,
            "diffuse_radiation": 100.0,
            "direct_normal_irradiance": 500.0,
            "uv_index": 5.0,
            "uva": uva,
            "uvb": uvb,
        }.items():
            frame[f"{column}{suffix}"] = [value] * rows
    for model in config.PREVIOUS_RUN_MODELS:
        _ = pd.DataFrame(frame).to_parquet(
            previous_runs_dir / f"previous_runs__{model}.parquet",
            index=False,
        )


def _serving_band_path(calibration_dir: Path, manifest: dict[str, object], band: str) -> Path:
    generation = manifest.get("generation")
    base = calibration_dir
    if isinstance(generation, str) and generation:
        base = calibration_dir / "serving_reference_generations" / generation
    return base / f"local_reference_serving_{band}.parquet"


def _write_legacy_reference(calibration_dir: Path) -> None:
    from sunstack import config

    calibration_dir.mkdir(parents=True, exist_ok=True)
    _ = pd.DataFrame({
        "day_of_year": [172] * 300,
        "solar_elevation_deg": [60.0] * 300,
        "absolute_tan_score_0_100": [0.0] * 300,
    }).to_parquet(calibration_dir / "local_reference.parquet", index=False)
    _ = (calibration_dir / "local_reference_version.json").write_text(json.dumps({
        "tan_score_model_version": config.TAN_SCORE_MODEL_VERSION,
        "action_spectrum_version": config.ACTION_SPECTRUM_VERSION,
        "spectral_backend_version": config.SPECTRAL_DEGRADED_BACKEND,
        "temporal_semantics_version": config.TEMPORAL_SEMANTICS_VERSION,
        "global_reference_version": config.GLOBAL_MELANOGENIC_REFERENCE_VERSION,
        "global_reference_e_mel_wm2": config.GLOBAL_MELANOGENIC_REFERENCE_WM2,
    }), encoding="utf-8")


def test_serving_reference_preferred_by_forecast_lead(tmp_path: Path) -> None:
    from sunstack.calibrate import build_serving_reference
    from sunstack.tanscore import score_forecast

    calibration_dir = tmp_path / "calibration"
    previous_runs_dir = tmp_path / "previous_runs"
    _write_serving_hindcasts(previous_runs_dir)
    refs = build_serving_reference(
        previous_runs_dir,
        calibration_dir,
        "America/Indiana/Indianapolis",
    )

    manifest = cast(dict[str, object], json.loads(
        (calibration_dir / "lead_reference_manifest.json").read_text(encoding="utf-8")
    ))
    bands_raw = cast(list[object], manifest["bands"])
    assert all(isinstance(b, str) for b in bands_raw)
    bands = cast(list[str], bands_raw)
    row_counts = _counts(manifest)
    assert set(bands) == set(refs)
    assert all(band in row_counts and row_counts[band] > 0 for band in refs)
    assert all(
        _serving_band_path(calibration_dir, manifest, band).exists()
        for band in refs
    )

    out = score_forecast(_reference_forecast(169), calibration_dir)
    assert not _bools(out, "local_reference_fallback")[0]
    assert not _bools(out, "local_reference_fallback")[24]
    assert _bools(out, "local_reference_fallback")[168]
    assert _floats(out, "local_tan_score_0_100")[0] == 100.0
    assert _floats(out, "local_tan_score_0_100")[24] == 0.0


def test_bootstrap_builds_serving_references_from_previous_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sunstack import cli, config

    def _previous_runs(source_dir: Path, _cache_dir: Path, force: bool = False) -> pd.DataFrame:
        _ = force
        _write_serving_hindcasts(source_dir / "tables" / "openmeteo_previous_runs")
        return pd.DataFrame({"time_utc": [pd.Timestamp("2026-06-21T17:00:00Z")]})

    monkeypatch.setattr(cli, "fetch_nasa_power_history", lambda *a, **k: pd.DataFrame({"x": [1]}))
    monkeypatch.setattr(
        cli, "fetch_openmeteo_historical_forecast", lambda *a, **k: pd.DataFrame({"x": [1]})
    )
    monkeypatch.setattr(cli, "fetch_openmeteo_previous_runs", _previous_runs)
    monkeypatch.setattr(cli, "cds_credentials_present", lambda: False)
    monkeypatch.setattr(
        cli, "build_training_dataset", lambda *a, **k: pd.DataFrame({"x": [1]})
    )
    monkeypatch.setattr(
        cli, "prepare_nasa_training", lambda *a, **k: pd.DataFrame({"x": [1]})
    )
    monkeypatch.setattr(cli, "train_uv_models", lambda *a, **k: {"rows": 1})
    monkeypatch.setattr(
        cli, "build_local_reference", lambda *a, **k: pd.DataFrame({"x": [1]})
    )
    monkeypatch.setattr(
        cli, "compute_openmeteo_model_skill", lambda *a, **k: pd.DataFrame({"x": [1]})
    )

    with config.use_site(config.default_site()):
        _ = cli._bootstrap_inner(tmp_path, strict=False)

    calibration_dir = tmp_path / "calibration"
    manifest = cast(
        dict[str, object],
        json.loads((calibration_dir / "lead_reference_manifest.json").read_text(encoding="utf-8")),
    )
    bands_raw = cast(list[object], manifest["bands"])
    assert all(isinstance(band, str) for band in bands_raw)
    bands = cast(list[str], bands_raw)
    assert bands, "bootstrap must build lead-band serving references from fetched previous runs"
    assert all(
        _serving_band_path(calibration_dir, manifest, band).exists()
        for band in bands
    )


def test_serving_reference_uses_celsius_previous_run_temperature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import numpy as np

    from sunstack import calibrate, config

    previous_runs_dir = tmp_path / "previous_runs"
    previous_runs_dir.mkdir()
    rows = 32
    frame = {
        "time_utc": pd.date_range("2026-06-21T17:00:00Z", periods=rows, freq="min"),
        "elevation_m": [220.0] * rows,
        "cloud_cover": [20.0] * rows,
        "shortwave_radiation": [600.0] * rows,
        "diffuse_radiation": [100.0] * rows,
        "direct_normal_irradiance": [500.0] * rows,
        "terrestrial_radiation": [800.0] * rows,
        "uv_index": [5.0] * rows,
        "temperature_2m": [20.0] * rows,
        "relative_humidity_2m": [50.0] * rows,
        "surface_pressure": [1010.0] * rows,
    }
    for model in config.PREVIOUS_RUN_MODELS:
        _ = pd.DataFrame(frame).to_parquet(
            previous_runs_dir / f"previous_runs__{model}.parquet", index=False
        )

    class _TempModel:
        def predict(self, x: pd.DataFrame) -> np.ndarray:
            return x["temp_c"].to_numpy() * 0.1

    class _ConstModel:
        def predict(self, x: pd.DataFrame) -> np.ndarray:
            return np.full(len(x), 0.5)

    bundle = {
        "features": ["temp_c"],
        "uva_model": _TempModel(),
        "uvb_model": _ConstModel(),
        "manifest": {"model_version": config.TAN_SCORE_MODEL_VERSION},
    }
    calibration_dir = tmp_path / "calibration"
    calibration_dir.mkdir()
    _ = (calibration_dir / "uva_uvb_models.joblib").write_bytes(b"fake")
    monkeypatch.setattr(calibrate.joblib, "load", lambda _path: bundle)

    refs = calibrate.build_serving_reference(
        previous_runs_dir, calibration_dir, "America/Indiana/Indianapolis"
    )
    assert refs
    for frame_ref in refs.values():
        # 20 C -> 2.0 UVA; the old Fahrenheit conversion produced -6.7 C and 0.
        assert _floats(frame_ref, "uva")[0] == pytest.approx(2.0)


def test_serving_reference_failed_band_write_keeps_previous_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sunstack.calibrate import build_serving_reference
    from sunstack.tanscore import score_forecast

    calibration_dir = tmp_path / "calibration"
    previous_runs_dir = tmp_path / "previous_runs"
    _write_serving_hindcasts(previous_runs_dir)
    _ = build_serving_reference(
        previous_runs_dir, calibration_dir, "America/Indiana/Indianapolis"
    )
    manifest_path = calibration_dir / "lead_reference_manifest.json"
    before = manifest_path.read_text(encoding="utf-8")
    generations_dir = calibration_dir / "serving_reference_generations"
    old_generations = {p.name for p in generations_dir.iterdir()}

    original = pd.DataFrame.to_parquet

    def _fail_second_band(self: pd.DataFrame, path: Any, *args: Any, **kwargs: Any) -> None:
        if str(path).endswith("local_reference_serving_24_72h.parquet"):
            raise OSError("disk full")
        _ = original(self, path, *args, **kwargs)

    monkeypatch.setattr(pd.DataFrame, "to_parquet", _fail_second_band)
    with pytest.raises(OSError, match="disk full"):
        _ = build_serving_reference(
            previous_runs_dir, calibration_dir, "America/Indiana/Indianapolis"
        )

    assert manifest_path.read_text(encoding="utf-8") == before
    assert {p.name for p in generations_dir.iterdir()} == old_generations
    out = score_forecast(_reference_forecast(169), calibration_dir)
    assert not _bools(out, "local_reference_fallback")[0]


def test_calibrate_missing_sites_rejects_incomplete_serving_references(tmp_path: Path) -> None:
    import importlib.util
    import sys

    import joblib
    import sklearn

    from sunstack import config
    from sunstack.calibrate import build_serving_reference, training_code_fingerprint

    spec = importlib.util.spec_from_file_location(
        "calibrate_missing_sites", "scripts/calibrate_missing_sites.py"
    )
    assert spec is not None and spec.loader is not None
    raw = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = raw
    spec.loader.exec_module(raw)

    class _CalibrationScript(Protocol):
        def _calibration_complete(self, calibration_dir: Path) -> bool: ...

    script = cast(_CalibrationScript, cast(object, raw))

    calibration_dir = tmp_path / "calibration"
    previous_runs_dir = tmp_path / "previous_runs"
    _write_serving_hindcasts(previous_runs_dir)
    _ = build_serving_reference(
        previous_runs_dir, calibration_dir, "America/Indiana/Indianapolis"
    )
    _write_legacy_reference(calibration_dir)
    _ = joblib.dump(
        {
            "manifest": {
                "model_version": config.TAN_SCORE_MODEL_VERSION,
                "training_code_sha256": training_code_fingerprint(),
                "sklearn_version": sklearn.__version__,
            }
        },
        calibration_dir / "uva_uvb_models.joblib",
    )

    assert script._calibration_complete(calibration_dir) is True

    manifest_path = calibration_dir / "lead_reference_manifest.json"
    manifest = cast(dict[str, object], json.loads(manifest_path.read_text(encoding="utf-8")))
    _ = manifest_path.write_text(json.dumps({**manifest, "bands": []}), encoding="utf-8")
    assert script._calibration_complete(calibration_dir) is False

    _ = manifest_path.write_text(json.dumps({**manifest, "generation": "missing"}), encoding="utf-8")
    assert script._calibration_complete(calibration_dir) is False

    _ = manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    version_path = calibration_dir / "local_reference_version.json"
    version = cast(dict[str, object], json.loads(version_path.read_text(encoding="utf-8")))
    _ = version_path.write_text(
        json.dumps({**version, "tan_score_model_version": "stale"}), encoding="utf-8"
    )
    assert script._calibration_complete(calibration_dir) is False


def test_calibrate_missing_sites_rebuilds_only_serving_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    import sys

    import joblib
    import sklearn
    from sklearn.dummy import DummyRegressor

    from sunstack import config
    from sunstack.calibrate import training_code_fingerprint

    spec = importlib.util.spec_from_file_location(
        "calibrate_missing_sites", "scripts/calibrate_missing_sites.py"
    )
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = script
    spec.loader.exec_module(script)

    site = config.default_site()
    monkeypatch.chdir(tmp_path)
    calibration_dir = tmp_path / "data" / "calibration"
    calibration_dir.mkdir(parents=True)
    _write_legacy_reference(calibration_dir)
    constant = DummyRegressor(strategy="constant", constant=1.0).fit([[0.0]], [1.0])
    _ = joblib.dump(
        {
            "features": ["sza"],
            "uva_model": constant,
            "uvb_model": constant,
            "manifest": {
                "model_version": config.TAN_SCORE_MODEL_VERSION,
                "training_code_sha256": training_code_fingerprint(),
                "sklearn_version": sklearn.__version__,
            },
        },
        calibration_dir / "uva_uvb_models.joblib",
    )

    def _fetch(out_dir: Path, cache_dir: Path) -> None:
        _write_serving_hindcasts(out_dir / "tables" / "openmeteo_previous_runs")

    def _no_bootstrap(*args: object, **kwargs: object) -> None:
        raise AssertionError("a serving-only gap must not run a full bootstrap")

    monkeypatch.setattr(config, "active_sites", lambda: [site])
    monkeypatch.setattr(script, "fetch_openmeteo_previous_runs", _fetch)
    monkeypatch.setattr(script.subprocess, "run", _no_bootstrap)
    monkeypatch.setattr(sys, "argv", ["calibrate_missing_sites.py"])

    assert script.main() == 0
    assert (calibration_dir / "lead_reference_manifest.json").is_file()


def test_serving_reference_absence_falls_back_to_legacy(
    tmp_path: Path,
    caplog: _CaptureLog,
) -> None:
    from sunstack.tanscore import score_forecast

    calibration_dir = tmp_path / "calibration"
    _write_legacy_reference(calibration_dir)

    out = score_forecast(_reference_forecast(1), calibration_dir)
    assert _bools(out, "local_reference_fallback")[0]
    assert _floats(out, "local_tan_score_0_100")[0] == 100.0
    assert "Serving local references unavailable" in caplog.text
