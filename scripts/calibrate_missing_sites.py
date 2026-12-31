"""Bootstrap calibration for registry sites missing artifacts.

Post-merge automation only: runs on main with secrets after owner approval.
An enabled site with no current model bundle or local reference, or whose
models were trained without CAMS history, runs
`sunstack bootstrap --site <slug>` (full NASA POWER + Open-Meteo history +
CAMS EAC4 + model training). A site lacking only the lead-aware serving
references rebuilds them from Open-Meteo Previous Runs, without CAMS history.
Calibrated sites are skipped, so normal registry edits cost nothing and a new
location self-provisions on merge.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import SupportsFloat, cast

import joblib

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sunstack import config
from sunstack.calibrate import (
    SERVING_REFERENCE_BANDS,
    build_serving_reference,
    training_code_fingerprint,
)
from sunstack.cli import calibration_is_approximate, calibration_paths
from sunstack.history import fetch_openmeteo_previous_runs


def _versions_ok(manifest: dict[str, object]) -> bool:
    ref_value = manifest.get("global_reference_e_mel_wm2")
    try:
        ref_value_ok = (
            ref_value is not None
            and float(cast(SupportsFloat, ref_value))
            == float(config.GLOBAL_MELANOGENIC_REFERENCE_WM2)
        )
    except (TypeError, ValueError):
        ref_value_ok = False
    return bool(
        manifest.get("tan_score_model_version") == config.TAN_SCORE_MODEL_VERSION
        and manifest.get("action_spectrum_version") == config.ACTION_SPECTRUM_VERSION
        and manifest.get("spectral_backend_version") == config.SPECTRAL_DEGRADED_BACKEND
        and manifest.get("temporal_semantics_version") == config.TEMPORAL_SEMANTICS_VERSION
        and manifest.get("global_reference_version")
        == config.GLOBAL_MELANOGENIC_REFERENCE_VERSION
        and ref_value_ok
    )


def _bundle_complete(calibration_dir: Path) -> bool:
    path = calibration_dir / "uva_uvb_models.joblib"
    if not path.is_file():
        return False
    try:
        loaded = cast(object, joblib.load(path))
    except Exception:  # noqa: BLE001 - corrupt/unreadable bundle is incomplete
        return False
    if not isinstance(loaded, dict):
        return False
    raw_manifest = cast("dict[str, object]", loaded).get("manifest")
    if not isinstance(raw_manifest, dict):
        return False
    manifest = cast("dict[str, object]", raw_manifest)
    try:
        import sklearn as _sk

        sklearn_version = _sk.__version__
    except ImportError:
        sklearn_version = "unknown"
    return bool(
        manifest.get("model_version") == config.TAN_SCORE_MODEL_VERSION
        and manifest.get("training_code_sha256") == training_code_fingerprint()
        and manifest.get("sklearn_version") == sklearn_version
    )


def _local_reference_complete(calibration_dir: Path) -> bool:
    if not (calibration_dir / "local_reference.parquet").is_file():
        return False
    version_path = calibration_dir / "local_reference_version.json"
    if not version_path.is_file():
        return False
    try:
        raw = cast(object, json.loads(version_path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict) and _versions_ok(cast("dict[str, object]", raw))


def _serving_references_complete(calibration_dir: Path) -> bool:
    manifest_path = calibration_dir / "lead_reference_manifest.json"
    if not manifest_path.is_file():
        return False
    try:
        raw = cast(object, json.loads(manifest_path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    manifest = cast("dict[str, object]", raw)
    if not _versions_ok(manifest):
        return False
    raw_bands = manifest.get("bands")
    if not isinstance(raw_bands, list) or not all(isinstance(b, str) for b in raw_bands):
        return False
    bands = cast("list[str]", raw_bands)
    if not set(SERVING_REFERENCE_BANDS).issubset(set(bands)):
        return False
    raw_row_counts = manifest.get("row_counts")
    if not isinstance(raw_row_counts, dict):
        return False
    row_counts = cast("dict[str, object]", raw_row_counts)
    base = calibration_dir
    generation = manifest.get("generation")
    if isinstance(generation, str) and generation:
        if generation in {".", ".."} or Path(generation).name != generation:
            return False
        base = calibration_dir / "serving_reference_generations" / generation
    for band in SERVING_REFERENCE_BANDS:
        band_path = base / f"local_reference_serving_{band}.parquet"
        if not band_path.is_file() or band_path.stat().st_size == 0:
            return False
        count = row_counts.get(band)
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            return False
    return True


def _calibration_complete(calibration_dir: Path) -> bool:
    return bool(
        _bundle_complete(calibration_dir)
        and _local_reference_complete(calibration_dir)
        and _serving_references_complete(calibration_dir)
    )


def _approximate(site_slug: str | None) -> bool:
    _, calibration_dir, _ = calibration_paths(Path("data"), site_slug)
    return calibration_is_approximate(calibration_dir)


def _missing(site_slug: str | None) -> bool:
    _, calibration_dir, _ = calibration_paths(Path("data"), site_slug)
    return not _calibration_complete(calibration_dir)


def _rebuild_serving_references(site: config.Site, site_slug: str | None) -> None:
    source_dir, calibration_dir, cache_dir = calibration_paths(Path("data"), site_slug)
    with config.use_site(site):
        _ = fetch_openmeteo_previous_runs(source_dir, cache_dir)
        _ = build_serving_reference(
            source_dir / "tables" / "openmeteo_previous_runs",
            calibration_dir,
            config.TIMEZONE,
        )


def _parse_args(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Bootstrap missing site calibrations")
    _ = parser.parse_args(argv)


def main() -> int:
    _parse_args()
    sites = config.active_sites()
    default_slug = config.default_site().slug
    # An approximate calibration stays pending until the full one replaces it.
    pending = [
        s for s in sites
        if _missing(slug_ := None if s.slug == default_slug else s.slug) or _approximate(slug_)
    ]
    if not pending:
        print("All enabled sites already calibrated; nothing to do.")
        return 0
    print(f"Calibrating {len(pending)} site(s): {', '.join(s.slug for s in pending)}")
    failed: list[str] = []
    for site in pending:
        slug = None if site.slug == default_slug else site.slug
        _, calibration_dir, _ = calibration_paths(Path("data"), slug)
        if (
            not calibration_is_approximate(calibration_dir)
            and _bundle_complete(calibration_dir)
            and _local_reference_complete(calibration_dir)
        ):
            print(f"--- serving references for {site.slug} ({site.name}) ---", flush=True)
            try:
                _rebuild_serving_references(site, slug)
            except Exception as exc:  # noqa: BLE001 - one site must not stop the others
                print(f"FAILED serving references for {site.slug}: {exc}")
                failed.append(site.slug)
                continue
        else:
            print(f"--- bootstrap --site {site.slug} ({site.name}) ---", flush=True)
            proc = subprocess.run(
                ["uv", "run", "sunstack", "bootstrap", "--site", site.slug],
                check=False,
            )
            if proc.returncode != 0:
                print(f"FAILED calibration for {site.slug} (exit {proc.returncode})")
                failed.append(site.slug)
                continue
        if _missing(slug):
            print(f"FAILED calibration for {site.slug}: artifacts still incomplete")
            failed.append(site.slug)
    if failed:
        print(f"Calibration failed for: {failed}")
        return 1
    print("All pending site calibrations complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
