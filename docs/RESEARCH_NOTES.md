# Research notes behind TanScore 3.0

This file records the rationale so future changes do not quietly turn engineering convenience into biological claims.

## Fitzpatrick type

Fitzpatrick skin phototype is useful as a coarse description of sun-reactive phenotype, but it is not a precise dosimeter. Human studies measuring minimal erythema dose (MED) and minimal melanogenesis dose (MMD) show large within-type ranges, and objective skin color/pigmentation can correlate better with measured response.

Useful references:

- Westerhof et al., *The relation between constitutional skin color and photosensitivity estimated from UV-induced erythema and pigmentation dose-response curves*, PMID 2355184.
- Wulf et al., *Minimal erythema dose and minimal melanogenesis dose relate better to objectively measured skin type than to Fitzpatrick's skin type*, PMID 21091784.
- Ravnbak et al., *The minimal melanogenesis dose/minimal erythema dose ratio declines with increasing skin pigmentation...*, PMID 20584251.
- Diffey et al./related human-response work: *The physiological and phenotypic determinants of human tanning...*, PMID 20648713.

Therefore SunStack:

- accepts Fitzpatrick I-VI,
- displays qualitative personal-response/risk context,
- does **not** multiply environmental TanScore by a made-up skin-type coefficient,
- keeps open the option of future objective skin-color or measured MED/MMD inputs.

## UVA, UVB, and tanning

UVA contributes strongly to immediate and persistent pigment darkening; UVB is highly effective at inducing erythema and delayed tanning/new melanogenesis. Mixed solar-spectrum exposure therefore cannot be represented faithfully by UVI alone.

Reference review:

- Mahmoud et al., *Effects of ultraviolet radiation, visible light, and infrared radiation on erythema and pigmentation: a review*, PMID 23111621.

TanScore therefore predicts UVA separately, retains UVI/UVB information, and uses historical UVA/UVB targets rather than converting cloud cover directly into tanning points.

## NASA POWER

NASA POWER's Hourly API provides analysis-ready hourly data. SunStack uses POWER UVA/UVB as historical calibration targets and broadband solar/meteorological fields as model predictors.

Docs: https://power.larc.nasa.gov/docs/services/api/temporal/hourly/

## Open-Meteo archives

- Historical Forecast API: https://open-meteo.com/en/docs/historical-forecast-api
- Previous Runs API: https://open-meteo.com/en/docs/previous-runs-api

Historical Forecast supplies past operational forecasts in a live-API-compatible format. Previous Runs provides fixed lead-time versions (`previous_day1`, etc.), which is appropriate for model-skill analysis by forecast horizon.

## CAMS

CAMS global atmospheric composition forecasts provide ozone, aerosol optical properties and UV-related diagnostics. CAMS documentation lists UV biologically effective dose, clear-sky UV biologically effective dose, downward UV radiation, and numerous spectral aerosol fields.

Docs:

- https://confluence.ecmwf.int/pages/viewpage.action?pageId=347605172
- https://ads.atmosphere.copernicus.eu/

SunStack strict mode requires direct CAMS spectral AOD around the UVA band plus total-column ozone. AOD550 from Open-Meteo remains a fallback/context field, not a substitute for the full spectral tier.

## Outdoor feasibility is not biology

Temperature, rain, snow, thunderstorms, wind, and humidity should not be assigned fake melanogenesis weights simply because they are available.

SunStack therefore keeps two layers:

1. **Environmental TanScore**: radiation/pigmentation potential.
2. **Outdoor feasibility**: whether that predicted radiation is realistically usable outdoors.

The hard rain/snow/temperature rules are user/product rules, not claims that rain or 49°F changes melanocyte sensitivity. This separation is intentional.

## 2026-09-14 — Independent UVA validation (Payerne BSRN, Feb 2025)
Held-out R² 0.999 decomposes as: linear GHI-only OLS already scores R² 0.990
(MAE 0.76); HistGB adds the rest (MAE 0.32 UVA, 0.023 UVB with R² 0.990 — the
trees earn most on UVB, 4x MAE reduction over linear).
Against independent ground truth (Payerne SL-501A biometer, never in training,
with BSRN GHI/DNI/DHI + Brewer Dobson ozone + EAC4 aerosols as inputs): +42%
bias. Plausibly explained by instrument/definition mismatch; unresolved as
independent absolute validation: CERES clear-sky UVA/GHI = 5.02% (n=2925,
tight) vs station 3.5% at matched SZA 60-70. The SL-501
broadband response may underweight band edges vs a true 315-400 integral, but that
remains a hypothesis — the extraction script, response curve, and exact matching
logic needed to reproduce the result are not preserved.
Conclusion: the estimator faithfully reproduces its CERES-anchored training
distribution; absolute radiometric truth needs Brewer spectra (WOUDC), not
biometers. No model change made.

## 2026-09-15 — Train/serve clear-sky seam killed + end-to-end skill bounds
- `clear_ghi` was POWER MERRA clear-sky in training but pvlib Ineichen live
  (median abs diff 58 W/m2, p90 120). Moved one shared `solar_features()`
  (calibrate.py) used by both paths; retrained. Cost: UVA MAE 0.324->0.327,
  UVB 0.023->0.024 — negligible, and live consistency is unmeasurable in
  held-out metrics. Pinned by test_train_and_serve_share_clear_sky.
- Mapping skill (POWER inputs): UVA MAE ~0.30 daylight.
- NWP-fed skill (38k hrs archived-forecast inputs): UVA MAE ~5.8, bias +2.1,
  median 4.8. NOT estimator failure: inputs run ~20% brighter (median ghi
  307 vs 251 on agreement rows); model faithfully converts. BSRN Payerne
  cross-check: NWP-archive GHI +48 W/m2 (+29%) vs CMP22 truth, Feb 2025.
  kt verified TOA-based on both sides (corr 0.998); live kt unchanged.
- UVB shoulder audit: SZA<75 rel err fine (p90 8-22%); SZA 85-90 median
  -30% is noise-floor (UVB~0.005, erythemally nil). No change.
- Displayed confidence already sits 15-40% in exactly these low-trust
  regimes; architecture (separate confidence, not folded in) is the right
  mitigation. Direct UVA verification loop vs POWER is latency-blocked
  (radiation params null for Sep 10+ as of Sep 15; recipe: fetch_nasa_power_history
  start/end window + merge runs' tan_forecast_hourly predicted_uva_wm2 on
  time_utc, bin by tan_forecast_confidence_0_100 and lead_h).
- Brewer/WOUDC absolute probe deferred: scale is CERES-consistent,
  ratios inside literature QC band (0.02-0.08), no evidence justifying days
  of spectral integration. Revisit only if SMARTS offline check disagrees.

## 2026-09-15 — Sub-hourly interpolation grounded in HRRR truth
720 native HRRR 15-min rows (10 runs) vs time-interpolation: pure
interpolation error on daylight :15/:30/:45 slots (n=258) is linear-GHI
MAE 53.8 / median 16.0 / p90 143.8. Clear-sky-index (kt x 1361.1-TOA)
wins: MAE 51.5, median 12.1 (-24%), low-sun MAE 23.3 -> 20.6. The big
errors are cloud-edge passages no interpolator can see (p90 ~140 both).
Shipped in build_30min_forecast for shortwave_radiation_instant only
(the measured quantity): pvlib geometry at :30 stamps with the fixed
mean-distance TOA (never exact), night-zero instead of ghost light,
bounded 0.7-1.3 propagation to UVA/UVB/UVI +
absolute recompute, native-HRRR override keeps precedence. Pinned by
pre-sunrise ghost test (6:30 slot exactly 0) and mocked-TOA kt-plumbing
test (312.5, not linear 250.0).

## 2026-09-16 — UV/broadband input-coherence flag
best_match is per-variable: only GFS provides UVI while GHI comes from the
hourly winner. On convective days the parts disagree (Sep-16 14:00: GHI 641
+ cloud 100% + UVI 0.65 in one row; GFS alone read 131/1.45/100%,
self-consistent). Response, truth-first: no values touched. New
uv_input_disagree flag (SZA<65, TOA>100, |clear-sky-index gap| with dead
band; twilight/night/NaN never flag) halves confidence and prints a visible
note in both tables. Thresholds are heuristic priors, not fitted.

## 2026-09-18 — Six straight publish failures (uv.lock drift, not science)
All Sep-17 runs (00:23 through 13:23 slots) computed fine — 36/36 feeds,
CAMS cycles resolved — then died at `git pull --rebase` with exit 128
("unstaged changes"). Root cause: the community-files commit dropped
`requires-python` from pyproject.toml, so setup-uv fell back to latest and
rewrote uv.lock mid-run; the dirty lock blocked the rebase. Fix: restored
`requires-python`, pinned `[tool.uv] required-version ==0.12.15` + explicit
setup-uv `version`, `uv sync --locked` (fail loudly instead of rewriting),
publish discards uv.lock churn and falls back to `-X theirs` on mid-run
local pushes. Workflow test now pins all of it.

## 2026-09-22 — Sun-position lay guidance (context, not scoring)
New columns sun_compass / torso_lift_deg / sun_posture_guidance from pvlib
geometry already in the feature frame: 16-point compass from azimuth,
torso lift = 90 - elevation (None below horizon), three-band guidance
(flat >= 55°, flat-or-lift 30-55°, face-and-lift < 30°). Half-hours
recompute from interpolated geometry rather than nearest-filling text.
UI gains a sun-arc SVG + stick figure (legs flat, torso lifts toward the
sun side) with click-any-row and a time dropdown. No score touched.

## 2026-09-22 — Multi-location support (registry + per-site runs + intake)
locations.yaml is the single registry (South Bend default; Palisades test
site appended). config.use_site scopes LAT/LON/TZ per block with restore;
_calibration_paths/run_live/bootstrap namespace to data/sites/<slug> while
the default keeps the legacy layout. UI/API/export/calendar carry location
(South Bend default; per-site UIDs; per-site ICS timezone). Public intake:
location_request template + location-intake workflow (pull_request_target
on BASE commit, no secrets) validates append-only proposals and comments a
plan; owner merge required before any calibration runs. Workflow exports
per-site dirs and publishes data/sites calibration.

## 2026-09-22 — Per-site alternating publish; cold sites skip (zero quality change)
Forecast job alternates run→export→publish per site (run_one_site) instead
of run-all→publish-all: South Bend publishes its own commit before Palisades
starts, so a slow/failing second site can never take down fresh SB data.
Cold sites raise _SiteSkipped (warning, not failure); location-calibrate owns
bootstrap. Identical code path per site, strict on, no fallback tiers —
quality cannot regress by construction. 502s in the Sep-22 log are ADS
queue saturation (Bad Gateway from the retrieve proxy, retried after 120s),
not request-shape errors; the 400s are the unpublished newest cycle.

## 2026-09-23 — Photobiology v4 (action-spectrum TanScore + TanDose)

Replaces the heuristic 55/30/15 Absolute (55% UVI + 30% UVA + 15%
sqrt(UVIxUVA)) with a wavelength/action-spectrum model:

- `E_mel = integral E_lambda S_mel dlambda` (Parrish-approximated provisional
  spectrum, log-space interpolation, 280-400 nm @1 nm); Absolute =
  100*E_mel/1.6 (global-mel-ref-v1-provisional, 99.9th percentile).
- Tier-C broadband runtime mapping derives band weights from the spectrum
  itself (w_uvb~0.57, w_uva~0.005); wavelength-additive by construction, no
  sqrt interaction (Keong 1990 photoaddition, PMID 2103131; Wolber 2008 kept
  as downstream-response evidence only).
- TanDose = trapezoidal integral of E_mel with gap splitting
  (SUNSTACK_TANDOSE_MAX_GAP_S); SED = integral(E_ery)/100 independent channel
  that never increases scores; UVA/UVB physical doses diagnostic only.
- Direct CAMS UVBED/clear-sky/downward UV plus all spectral aerosol optics
  (340/355/380/400) propagated; CAMS UVI = 40*UVBED; CAMS/OM disagreement
  reduces confidence only. Validation on the Palisades latest run shows a
  ~4-5 h CAMS-vs-OM diurnal phase offset (MAE ~3.2 UVI) under investigation;
  the disagreement penalty is the correct architectural response.
- Local reference rebuilt with v4 scores (legacy kept as diagnostic column
  `legacy_absolute_tan_score_55_30_15` for one migration version).
- Human-literature aggregates encoded in data/research/exposure_studies.json
  (no fabricated subject data); TanResponse stays interface-only until a
  fitted model beats cumulative dose on held-out studies.
- Primary references: Parrish 1982 (PMID 7122713), Keong 1990 (PMID 2103131),
  Ravnbak & Wulf 2007 (PMID 17256147), Miller 2008 (PMID 18616777), Ravnbak
  2009 (PMID 19688146), Ravnbak 2010 (PMID 20584251), Wolber 2008
  (PMID 18627527), MITF timer mechanistic prior (PMID 30401431).

## 2026-09-23 (follow-up) — v4 references rebuilt, stratified validation, literature gates

- Rebuilt `local_reference` (south-bend 108744 rows, pacific-palisades 111696
  rows) with v4 action-spectrum scores via `scripts/rebuild_v4_references.py`
  (legacy kept as diagnostic column only). Empirical grounding: pooled
  daylight Tier-C E_mel p99.9 = 1.522 W/m^2 across both sites' NASA POWER
  climatology; adopted reference 1.6 retains ~5% headroom for unsampled
  equatorial/high-altitude extremes (recorded in reference.json, value unchanged).
- `docs/validation/external_validation.md` now stratifies holdout UVA/UVB
  errors and CAMS-closure error by SZA/cloud/season/AOD340/ozone. Closure bias
  concentrates at high sun (SZA 30-50, bias -4.4) with near-zero CAMS values
  at Open-Meteo peak — consistent with a ~4-5 h decoded-valid-time phase
  offset, not a scale error; UVI-disagreement confidence penalty is the
  correct response pending a fix in CAMS time decoding.
- `scripts/check_literature.py` -> `docs/validation/literature_sanity.md`:
  all gates pass (Parrish UVB/UVA 1146x, Keong photoaddition exact,
  erythema/melanogenesis separation S_mel/S_ery 1.49 @300 / 1.65 @320 /
  1.57 @340 / 1.77 @365 nm, IPD UVA-dominant/UVB-silent, SED/TanDose
  divergence 5.40 vs 2374).
  Two provisional-shape bugs caught by the gates and fixed: IPD Gaussian was
  too broad shortward (added 312 nm logistic cutoff), and the assumed
  erythema>>melanogenesis ordering at 320 nm was backwards (spectra cross).
- Migration report gains UVA-rich vs UVB-rich divergence quintiles: most
  UVB-rich +9.8, most UVA-rich -0.7 under v4 — the intended reordering.
- Tier-B path scaffolded: `scripts/build_spectral_corpus.py` (stratified
  design over SZA/ozone/altitude/aerosol/albedo/cloud ranges, DRAFT uvspec
  template, manifest with checksums; runs uvspec only when installed) plus a
  strict `validate_tierB_manifest` contract in spectral.py.
- Remainders wired: per-30-minute `calendar-30min.ics` export, pigment-channel
  CSV columns, Visible-Darkening Potential in the UI dose row,
  personalization columns in live outputs (NaN until measured MMD supplied),
  broadband sqrt-correction rationale documented (sublinear broadband
  response, not a scoring weight).

## 2026-09-23 (follow-up 2) — CAMS time-decoder hardening + offline v4 re-score

- CAMS time-axis audit: the decoded `cams_direct_forecast` grid is correctly
  spaced (121 hourly rows) so the ~4-5 h CAMS-vs-OM diurnal offset is a phase
  anchoring question, not a collapse; raw netCDFs are not retained locally so
  the decode source cannot be re-examined here. Hardened
  `history._dataset_time_column` with `_cams_step_delta`: bare numeric steps
  are read as hours (CAMS leadtime_hour convention) instead of falling into
  `pd.to_timedelta`'s nanosecond default, which would collapse a forecast onto
  its reference time. Locked with `tests/test_cams_time_decode.py` (6 tests:
  valid_time passthrough, reference/timedelta, reference/numeric-hours,
  time/timedelta, time-only fallback, no-time empty, all through real .nc
  files via `normalize_cams_netcdf_zip`).
- Offline end-to-end v4 re-score (`scripts/rescore_latest_v4.py`) of the real
  Palisades latest run: 336 hourly -> 671 half-hours -> 14 days with ZERO
  photobiology/scoring validation errors; v4 max 68.9 at E_mel 1.10 (below
  the 1.6 global ref, correct for a temperate-September peak); daily TanDose
  15.6-22.5 kJ mel with complete coverage; 14 daily + 671 interval ICS
  events. Local scores 100% non-null against the rebuilt v4 reference.
  Report: `docs/validation/v4_rescore_verification.md` (artifacts in scratch).

## 2026-09-23 (follow-up 3) — audit-driven scoring tests

- New `tests/test_v4_scoring.py` (7 tests) pins previously untested
  production behavior offline: v4 Absolute equals 100*E_mel/E_ref with the
  legacy value present-but-unused; all 16 direct CAMS fields propagate with
  real sanitized column names (UVBED->erythemal, CAMS UVI = 40x,
  transmission, downward-UV differentiation to ~0.25 W/m^2); strong
  CAMS/Open-Meteo disagreement discounts confidence 80->52 while E_mel and
  Absolute stay bit-identical; window selection is dose-invariant (photon
  scaling x10 selects identical windows, doses x10); canonical dose columns
  exist at primitive/interval/window/day levels; SED gaps split with
  complete=false; TanResponse baseline returns cumulative dose only.
- Window-ranking semantics confirmed and documented: eligible groups (within
  12 of peak opportunity) prefer sustained length; TanDose never enters
  ranking. Fixed two of my own test expectations (hourly UVI-6 SED is 5.4,
  not 2.7; eligibility threshold is inclusive).

## 2026-09-23 (follow-up 4) — audit: honest unknown doses + row-level gap flags

- Found by audit: `_rolling_dose` returned 0.0 when NO timestamps fell in a
  trailing window (e.g. trailing-30m dose on an hourly grid) — 0 implies no
  exposure, but the truth is unknown. Now returns NaN with
  `tan_dose_{15m,30m,1h}_complete=false` and coverage 0; night rows with real
  coverage still integrate as true zero. Row-level
  `tan_dose_*/sed_*_complete` + `coverage_fraction` flags added per §1.3
  (timestamp-only, shared across dose families; SED carries its own pair).
- Pinned: sub-grid windows are NaN-not-zero, night-zero stays complete,
  Absolute is location-independent while Local percentiles move with the
  reference climatology (§21 invariant).

## 2026-09-23 (follow-up 5) — full §§1-27 completion audit

- Verified with evidence: spectrum metadata complete + checksums OK (all 4);
  global manifest carries all 10 required fields; summary writer emits all
  §20 keys; daily summaries carry every §18 field; snow still hard-blocks
  opportunity while albedo stays in physics.
- Fixed: Tier-B reserved-input contract (`emulator_manifest`
  `tierB_reserved_inputs`) now names a consumer for every carried-but-unused
  CAMS field, closing §7's fetch-and-drop gap; local-reference version +
  stale flag on every scored row with a validation WARN on mismatch (§10
  loudness); duplicate-wavelength diagnostics now precede monotonicity so the
  error names the actual defect (§19).
- Pinned: spectrum rejection paths (negative/non-monotonic/duplicated/
  truncated/missing), impossible-irradiance rejection, manifest metadata
  contract, pigment/opportunity separation — 88 tests passing.
- Honestly remaining (need network, raw files, or libRadtran): live-run
  refresh of committed `latest/` tables, raw-CAMS phase-anchor trace,
  equatorial/high-altitude corpus + Tier-B training, TanResponse fitting
  (spec-gated), South-Bend-specific run inspection (no SB latest locally).

## 2026-09-23 (follow-up 6) — first live v4 South Bend run (Open-Meteo live, CAMS absent)

- Ran `sunstack run --site south-bend --allow-degraded` (no ADS credentials
  in this environment, so direct CAMS was empty and the tier system behaved
  as designed: `tan_calibration_tier=nasa_power_ml`, spectral tier C,
  UVI-agreement confidence path idle). 336 hourly -> full 30-min/daily chain
  with all v4 columns, `local_reference_stale=false`, local scores 100%
  against the rebuilt reference, daily TanDose complete coverage.
- Headline SB question answered on live late-September data: peak hour
  Absolute 47.8 / Local 91.8 (UVI 5.35, UVA 43.7) — excellent locally without
  becoming globally near-100. v4 mean/max 8.8/47.8 vs legacy 9.3/43.2,
  Spearman 0.989; divergence bins on live data repeat the climatology result
  (most UVB-rich +3.1, most UVA-rich -2.9).
- Export pipeline verified end-to-end on the live run: `docs/data.json`
  payload carries v4 columns + full §20 summary keys, `calendar.ics` 13
  daily events, new `calendar-30min.ics` 671 interval events.
- The run's auto-publish commit was reverted to keep generated docs out of
  the feature PR (publishing belongs to the scheduled workflow); run tables
  remain locally under data/ (gitignored) for inspection.

## 2026-09-23 (follow-up 7) — live export surface verified to scratch

- `sunstack export --site south-bend` against the live v4 run: payload
  complete at all levels, §20 summary keys present with honestly degraded
  CAMS fields (`direct_cams_used=false`, `cams_cycle=null`,
  `calibration_tier=nasa_power_ml`), CAMS ERROR retained in
  `validation_issues`, 13 daily + 671 interval calendar events, all UI
  anchors present. Details: `docs/validation/live_export_verification.md`.
  Export wrote only the scratch dir; committed docs untouched.

## 2026-09-23 (follow-up 8) — migration report answers §25 on live SB data

- `docs/migration/legacy_vs_v4_comparison.md` gains a live-South-Bend section
  (336 hourly rows, dual-scored in production, not recomputed): peak Absolute
  47.8 at Local 91.8 (CONFIRMED excellent-locally/not-globally-near-100);
  confidence/lead Spearman -0.43 vs Absolute/lead -0.00 (CONFIRMED separate).
- Cloud-cover proxy check came back INCONCLUSIVE rather than forced:
  matched-level deltas (-0.8 cloudy vs -1.3 clear, n=41/44) slightly favor
  clear, because this run's cloudy sample is small and low-sun. The
  UVA/UVB-ratio bins — the direct mechanism test — confirm strongly in the
  same data (+3.1 most UVB-rich to -2.9 most UVA-rich), so the report says
  exactly that instead of laundering a weak proxy into a pass.

## 2026-09-23 (follow-up 9) — degrade loud, never needlessly, never silently

- Missing inputs now integrate as UNKNOWN (NaN + incomplete) at every level:
  `_trapezoidal_dose` returns NaN/False/0.0 on zero valid samples and
  0.0/False/0.0 on a lone sample; `add_interval_doses` no longer `fillna(0)`s
  absent irradiance (only measured night zeros integrate as zero);
  `day_totals`/`window_dose` treat missing columns as NaN; interior NaN
  samples are skipped as absent rather than zeroed. SED still derives from
  UVI when erythemal is absent (data we have), via shared `_ery_or_uvi`.
- No-extrapolation rule in the 30-min resample: pandas time-interpolation
  forward-fills trailing NaNs, which flatlined every CAMS column across the
  9 days past the 5-day CAMS horizon. Stamps outside each column's hourly
  valid span now revert to NaN; interior interpolation kept. Run-constant
  tier/version metadata (spectral_tier, model versions, cams_cycle, …) is
  carried forward instead — data we have, kept; observations we lack, never
  fabricated. Time-varying CAMS fields are explicitly excluded from carrying.

## 2026-09-23 (follow-up 10) — no-extrapolation verified on real CAMS data

- Re-ran the Palisades v4 re-score post-hardening: 30-min `uvi_cams` is valid
  on exactly the hourly valid span (ends 06:00 local 9/27) with zero stamps
  fabricated past the CAMS horizon, while `spectral_tier=C`,
  `tan_score_model_version`, and `cams_cycle` carry through all 671 rows and
  the new 30-min complete/coverage flags populate (mean coverage 0.999).
- Near-miss documented: scratch analysis initially read a 7-hour discrepancy
  into the tails by parsing tz-naive local `dt` strings as UTC. The pipeline
  was correct; the notebook was wrong. Timezone-naive wall times must never
  be compared against UTC stamps without localization — added here so the
  next audit does not re-litigate it.

## 2026-09-23 (follow-up 11) — dashboard JS proven, dose-row labels fixed

- The inline dashboard script is invisible to ruff, so it was checked with
  `node --check` (parses clean) and executed headlessly: full page script
  evaluated with a stub DOM against the live South Bend `data.json`, then
  `renderDoses()` driven for a mid-forecast day. Row renders with real values
  and no NaN/undefined leaks (peak-30m 1299 J mel, best-window 8571 J,
  day 15463 J / 161 ref-min, SED 27.54, IPD ~3x TanDose as expected from the
  spectra). Harness was /tmp scratch (no node infra in repo); method kept
  here for repeatability.
- Label bug fixed by that exercise: the row showed the day's first two
  (midnight) rows under "this 30 min / next hour" headings. It now reads
  peak-30m (with timestamp), best-hour (with timestamp), best-window, and
  day values, with Visible-Darkening Potential computed as the day's max
  30-min IPD dose.

## 2026-09-23 (follow-up 12) — provenance fallback mislabel fixed

- Executing the dashboard against a simulated pre-v4 payload showed the
  provenance line claiming action-spectrum-v1/Tier-C/global-ref-1.6 for
  legacy-55/30/15 data (missing-key fallbacks defaulted to v4 names), while
  the dose row honestly showed em-dashes. Fallbacks now read
  legacy-55-30-15 / pre-v4 legacy / pre-v4 broadband / pre-v4 / n/a, verified
  by re-execution on both payload shapes plus `node --check`.

## 2026-09-23 (follow-up 13) — re-read + reskin proof

- Re-read `doses.py` after three rewrites: removed the dead `uv_cm2` kind
  branch (cm2 is computed inline) and sharpened the `_window_flags`
  docstring. No semantic changes; suite green.
- `sunstack reskin` proven against the real committed pre-v4 docs (both
  sites, to scratch): run tags preserved, current build SHA stamped,
  calendar.ics untouched at 13 events, and the reskinned page executed
  headlessly shows legacy provenance with em-dash doses — the fallback fix
  holds on the genuine reskin path, not just synthetic payloads.

## 2026-09-23 (follow-up 14) — doctor pre-flights the photobiology core

- `sunstack doctor` now checks action spectra (all three endpoints, with the
  canonical-tier gate when configured) and the versioned global reference
  (located, parsed, value sanity-checked) as hard pre-flight gates, plus a
  loud STALE/unknown warning for mismatched local-reference versions.
  Verified against live workspace data and pinned with tests; no CI workflow
  changes (test-pinned workflow files deliberately untouched).

## 2026-09-23 (follow-up 16) — Tier-B gate wired + reskin on v4 data

- `validate_tierB_manifest` had no production caller (tested but dead). It is
  now enforced in `score_forecast`: any tier A/B claim requires
  `SUNSTACK_TIERB_MANIFEST` to point at a manifest passing the contract;
  with it unset (current state), claiming A/B raises loudly instead of
  scoring Tier-C physics under a Tier-B label. Pinned with a monkeypatched
  tier test. `doctor --probe` also smoke-tested live (3/3 feeds OK).
- Reskin proven on v4-shaped data: reskinned the live South Bend export to
  scratch (run tag preserved, build SHA restamped to current commit) and
  executed the page — v4 provenance plus real dose values render. A missing
  second site page fails the reskin loudly (FileNotFoundError, non-zero
  exit) instead of publishing a half-reskinned site, which is the correct
  behavior.

## 2026-09-23 (follow-up 17) — reproducibility battery, all stable

- `build_action_spectra.py` rerun byte-stable (no drift in data files).
- `check_literature.py`: 6/6 PASS. `validate_external.py` reruns clean
  against SB calibration + live latest. `compare_legacy_v4.py` regenerates
  the committed migration report byte-identically. `rescore_latest_v4.py`
  reproduces its verification report byte-identically.
- `SUNSTACK_TIERB_MANIFEST` documented in `.env.example` (was code-only).
  (`rebuild_v4_references.py` intentionally not rerun: it date-stamps the
  reference manifest and rewrites large calibration tables.)

## 2026-09-23 (follow-up 18) — 30 review comments worked (CodeRabbit + Codex)

- Real bugs fixed, all verified: window doses dropped the final trapezoid
  leg (`< end` on instantaneous samples — best-hour doses were 30-min doses;
  now inclusive, rescore report regenerated: day-1 window 9610->10854 J);
  `day_totals` grouped naive local wall times as UTC, leaking dawn hours out
  of day totals at non-UTC sites (wall dates now used when `time_utc` is
  absent); daily rows defaulted to complete/coverage-1.0 on dose failure
  (now False/NaN); SED day coverage was dropped (now carried end to end);
  both ICS builders emitted unterminated VEVENTs (daily one predated v4);
  interval calendar spammed ~48 events/day incl. nights (daylight filter).
- Loudness hardened per review: stale local references are rejected BEFORE
  percentiles (NaN, never mixed into overall); reference value overrides
  trip staleness; Tier A/B claims need a manifest; missing bands stay NaN
  through recompute; dose failures log + re-raise in strict; canonical-tier
  rule unified (`!= canonical`); version strings single-sourced via config
  with a consistency test; explicit env truthy sets; assert-to-SystemExit in
  the rescore gate; empty-uvspec crash fixed; compare script uses configured
  reference and guards pre-v4 secondary inputs; validation closure requires
  canonical UTC with a single month derivation (phase attribution now marked
  unconfirmed pending measurement); wheel force-includes spectra + global
  reference with importlib.resources resolution and repo fallback.
- Rebuild script restructured adopt-first so manifest, version files, and
  local references can never disagree; tests pin the ordering (including a
  sensitivity guard proving the adopted ref actually scored the references).
- Review items verified and escalated honestly: the crude cloud-cover split
  stays INCONCLUSIVE in the migration report (mechanism-level ratio bins
  carry the claim); `_utc_seconds` naive handling documented as DST-limited
  only for relative seconds.

## 2026-09-23 (follow-up 19) — post-review consolidation verified

- All review-driven behavior changes re-exercised end to end: rescore,
  validation, migration, and literature scripts rerun green with committed
  reports byte-identical (window-dose correction already captured in the
  regenerated rescore doc); suite 113 passing; no caller breakage from the
  `window_dose` signature extension or broadened dose-failure handlers.

## 2026-09-23 (follow-up 20) — merged CSV export executed, no new reviews

- Upstream's all-days CSV export merged with the v4-extended column sets and
  executed headlessly against both live-v4 and simulated pre-v4 payloads: 3
  CSVs (196 hourly + 392 half-hour + 14 day rows), v4 headers present, and
  missing keys render as blanks (never "undefined"). No new bot comments
  since the review round; branch mergeable clean.

## 2026-09-23 (follow-up 22) — personal MMD inputs reach the CLI

- `sunstack run/setup` accept `--personal-mmd` (melanogenic-effective J/m²)
  plus `--personal-mmd-basis MEASURED|OBJECTIVE_ESTIMATE|COARSE_ESTIMATE`,
  threaded run stafette→run→summary so `personal_mmd_fraction` and its basis
  land in hourly/30-min tables and the run manifest. Proven on the live SB
  hourly table (99.7% finite fractions at 12 kJ, physics byte-identical) and
  pinned with parser-threading tests; README documents scope (CLI today,
  dashboard/API inputs follow-up).

## 2026-09-23 (follow-up 23) — dashboard/API personal-MMD inputs

- `/api/data` + `/api/refresh` accept `personal_mmd`/`personal_mmd_basis`
  (400 on unlabeled/invalid values; parsing factored into testable
  `_parse_personal_mmd`), threaded through `_filtered_payload` and refresh
  runs; the dashboard gains My-MMD + basis inputs and a day-max fraction
  segment in the dose row; static export accepts and bakes the same options
  (default: no personal data). Shared calendar stays environmental-only.
- Headless execution caught a null-coercion bug first: JSON null fractions
  read as 0.00 instead of absent. Max-filters now exclude null/undefined/""
  before numeric coercion (also applied to the IPD peak), verified on
  MMD-bearing, MMD-absent, and pre-v4 payloads.

## 2026-09-23 (follow-up 27) — wheel packaging proven installed

- Built the wheel with hatchling: all 9 runtime data files land under
  `sunstack/_data/` (4 spectra + 4 metadata + global reference manifest).
  Installed with `--target` into an isolated dir and imported from outside
  the repo: the melanogenesis spectrum loads with the released checksum
  (0eccdc6ff267) and evaluates E_mel. The P1 install failure is closed, not
  just addressed.

## 2026-09-23 (follow-up 30) — full dashboard render proven headlessly

- Beyond single-function harnesses: the entire `render()` path (hero, day
  strip, hourly + 30-min tables, sun figure, dose row, provenance, debug
  dump) now executes under node with a stub DOM against both the live v4
  payload and the simulated pre-v4 payload. All seven render targets
  populate; no throws; both payloads select the same best day (shared score
  columns, as expected). Method: full page script minus auto-`init()`,
  chainable element stubs (`appendChild`/`createElementNS` return elements).

## 2026-09-23 (follow-up 31) — committed references reproduce byte-identically

- Ran `rebuild_v4_references.py` (no-adopt path) against an isolated skeleton
  with symlinked training tables: all six outputs (both sites'
  local_reference.parquet/.csv and local_reference_version.json) are
  byte-identical to the committed files. The rebuild path is deterministic;
  the committed climatology provably comes from current code.

## 2026-09-23 (follow-up 34) — cloudy-day ratio divergence confirmed

- A second live South Bend run under real overcast (day cloud mean 74,
  UVI max 2.35) confirms the mechanism at low absolute levels: same-day
  UVA/UVB-ratio quintiles run +2.77 → +2.30 → -0.20 → -0.90 → -1.07
  (n=12 daylight hours), monotonic in the predicted direction, while the
  crude cloud_cover split stays uninformative (n=1 clear row). The
  migration report's live section now cites this run; its verdicts
  (CONFIRMED peak scaling, CONFIRMED confidence separation, INCONCLUSIVE
  cloud proxy) are unchanged.
- Auto-published docs churn reverted again (publishing belongs to the
  scheduled workflow); run tables retained locally.

## 2026-09-23 (follow-up 36) — loud paths proven at the real CLI

- Strict `run` without ADS credentials fails immediately with the exact
  remediation (`DataValidationError` + FATAL banner + log path), before any
  network or scoring — no silent degraded run possible by accident.
- `doctor` exits 2 with CAMS setup guidance when credentials are absent.
- `--personal-mmd` without `--personal-mmd-basis` exits 2 with usage at
  parse time, before any pipeline work.

## 2026-09-23 (re-verify) — wheel packaging still proven from current tree

- Rebuilt the wheel from the current tree and re-verified: 9 runtime data
  files under `sunstack/_data/`, isolated install imports cleanly outside
  the repo, spectrum checksum matches the released value (0eccdc6ff267).

## 2026-09-23 (follow-up 41) — current tree re-verified on a fresh live run

- Fresh South Bend live run against all review-round code: 336 hourly rows
  carry every v4 column with `local_reference_stale=false` and 100% local
  coverage; 30-min rows carry tier/model/cycle metadata plus the new
  complete flags; daily rows carry SED completeness/coverage. Peak Absolute
  48.7 / Local 83.2 on 9/25 — still moderate globally. Auto-publish churn
  reverted as usual.

## 2026-09-23 (follow-up 42) — OPEN: E_mel/E_ery falls with SZA on live data

- Live SB run: Tier-C E_mel over Open-Meteo-erythemal irradiance runs 5.7 at
  SZA 30-50 down to 1.9 at SZA 80-95 (Spearman -0.87, n=151 daylight rows).
  Per-wavelength endpoint logic says the ratio should RISE as the spectrum
  reddens (spectra cross near 300-320 nm; longer wavelengths favor
  melanogenesis). Leading hypothesis: Tier-C uniform UVB weighting overstates
  midday E_mel (68% of it comes from the UVB term while real solar UVB
  concentrates at 305-315 nm), and the bias shrinks as UVB fades — matching
  the observed fall. Confounders not ruled out: ML UVA/UVB SZA biases, OM
  UVI low-sun floors, twilight noise (weak-sun E_mel spans 0.006-0.18).
  Deliberately NOT used to retune weights. Resolution: Tier-B spectral shape
  with held-out validation, which must reproduce the SZA-ratio curve.

## 2026-09-23 (follow-up 43) — SZA-ratio fall attributed, Tier-C exonerated

- Three-way disentangling of the E_mel/E_ery SZA fall, all on committed data:
  (1) Tier C on measured POWER broadband gives a FLAT ratio ~7.4 across SZA
  0-80° (Spearman +0.94 with SZA) — the uniform-band shape does not produce
  the fall; (2) ML mapping skill on POWER inputs holds UVA +1% and UVB
  +3-8% flat to SZA 80 (only flipping -5% past 80) — the estimator does not
  produce it either; (3) archived Open-Meteo UVI vs POWER truth runs +5.9%
  at 30-50°, +51% at 50-65°, +175% at 65-80° — the E_ery denominator is
  inflated exactly where the live ratio falls. Primary driver: forecast-UVI
  high-sun bias (corroborated by the +29% BSRN NWP-brightness finding);
  POWER truth is itself modeled, so corroborating, not definitive. No
  weights were touched at any point in this investigation.

## 2026-09-23 (follow-up 45) — degraded bootstrap completes end to end

- A CAMS-less bootstrap previously crashed inside sklearn binning
  (all-NaN atmospheric columns) instead of producing the documented lower
  tier. Training now drops constant/NaN feature columns loudly (logged +
  recorded in bundle/metrics) and a scratch `--allow-degraded
  --skip-cams-history` bootstrap completes: 12-feature bundle, v4 model
  block + deprecated-labeled legacy block in the calibration summary, fresh
  local reference + version file. Proven with a synthetic degraded-training
  test and the full scratch run; committed calibration untouched.

## 2026-09-23 (follow-up 45) — full render re-proven; harness korsakoff caught

- Re-established the full-render headless proof on the current template
  (post-MMD-controls, dose segment, export merge): all seven render targets
  populate on live-v4 and simulated pre-v4 payloads with no throws.
- Debugging detour worth recording: the run first failed inside drawSunFig
  with `appendChild` resolving to an empty-bodied stub. Systematic
  elimination (chain semantics OK in isolation, method identity checks,
  source inspection) proved the dashboard code innocent — the scratch
  harness itself had regressed (`()=>{}` instead of `()=>mkEl()`), dropping
  chainability. The rig gets the same suspicion as the product: verify the
  test setup independently before "fixing" passing code.

## 2026-09-23 (follow-up 47) — JS battery re-greened on current template

- Rebuilt the headless harness against the current dashboard template and
  ran render + dose-row + 3-file CSV export across live-v4, pre-v4, and
  MMD-bearing payloads: all seven render targets populate, no unrendered
  values leak, three CSVs emit per payload. Covers UI edits since the last
  battery (MMD controls/segment, merged export, provenance fallbacks).

## 2026-09-23 (follow-ups 48-50) — audit-found gaps fixed, pinned, live-proven

- Full 30-comment bot-review audit against the tree: 29 verified fixed;
  one live gap (follow-up 48): both sub-hour broadband-correction sites
  recomputed v4 channels but dropped `pigment_darkening_effective_irradiance`
  from the copy-back list, leaving corrected rows with pre-correction
  pigment doses. Fixed + pinned (fails pre-fix, passes post-fix).
- Follow-up 49: `window_dose` on a sample-free window returned 0.0 on every
  channel; now NaN per the unknown-vs-zero contract + pinned.
- Follow-up 50: `window_dose` computed complete/coverage in its primitives
  but dropped them, so daily rows published best-window/best-hour doses with
  no partial-vs-whole signal. Flags now flow primitive -> window dict ->
  daily row -> all-days CSV (`dHead` carries the four window flags);
  TANDOSE documents the per-level contract; pinned (clean grid complete 1.0,
  missing-endpoint window incomplete with diluted coverage, SED independent).
- Live re-verification (`run --site south-bend --allow-degraded`,
  data/runs/20260923_100038, 336 hourly / 671 half-hour / 14 daily):
  window flags present on all 14 daily rows (complete, coverage 1.0);
  pigment exact (0.0 diff) on all 36 native-HRRR corrected rows —
  the follow-up-48 fix confirmed on real data. Interpolated rows show
  sub-1e-3 diffs vs channel-from-bands for BOTH pigment (3.2e-4 max) and
  E_mel (3e-5 max): pure interpolation nonlinearity, identical treatment
  per channel, worst at low sun — architecture-consistent, not a defect.
  Headline unchanged: peak Absolute 47.8 / Local 91.8; stale flags false;
  spectral tier C throughout (no CAMS credentials in this environment).

- Addendum: wheel re-proven on the post-fix tree (fresh `python -m build`,
  isolated `--target` install, no repo `_data` fallback present): all 4
  spectra + global reference resolve from the wheel payload, scoring and the
  new window-flag keys work from the installed artifact. Palisades live run
  (`--allow-degraded`, 336 hourly / 671 half-hour / 14 daily): window flags
  present + complete, pigment exact on all 36 native rows, peak Absolute
  66.1 / Local 91.5 — same healthy locally-excellent pattern at the sunnier
  site. Both runs' schedule-published generated docs reverted off the
  feature branch per standing rule.

- Addendum (validation reproducibility on current tree): `check_literature`
  6/6 PASS; `compare_legacy_v4` on the fresh SB live hourly reproduces the
  documented signature (most-UVB-rich +3.2, most-UVA-rich -2.9);
  `validate_external` reproduces the stratified POWER holdout (UVA R² 0.9989,
  UVB R² 0.9894, full SZA/cloud/season/AOD/ozone strata). CAMS-closure
  sections skip loudly — the run's tables contain no
  `cams_direct_forecast.parquet` because this environment has no ADS
  credentials (degraded mode by design), and the script says so instead of
  passing silently.

- Addendum (reference reproducibility re-proven on current tree): ran
  `rebuild_v4_references.py` (no adopt) — pooled p99.9 = 1.522 reconfirmed,
  all 6 committed local_reference.* files (both sites, csv+parquet+version)
  byte-identical to the rebuild output; manifest value/version untouched,
  only `code_git_sha` provenance advanced (refreshed to HEAD, sole consumer
  is the rebuild script itself).

- Addendum (doctor gate semantics re-probed, pipefail lesson): `doctor`
  returns False -> CLI exit 2 on any failed check, and the default
  `REQUIRE_DIRECT_CAMS=1` keeps no-credential environments failing loudly
  (explicit `--allow-degraded` opts out; the empty-string edge keeps the
  secure/loud side, unlike the canonical-spectrum var where it broke runs).
  Canonical-strict names the defect precisely
  (`...but parrish_delayed_melanogenesis tier is 'provisional'`). Caution:
  `sunstack doctor ... | tail` always reports EXIT 0 — `$?` reads `tail`,
  not sunstack. Measure exits without pipes.

- Addendum (personalization separation on live SB tables, offline):
  `attach_personalization` with MEASURED MMD 2000 J/m² over the 336 live
  hourly rows labels basis MEASURED throughout, yields 335 finite fractions
  (0.0–1.35; >1 = over-threshold exposure, unclamped by design), and leaves
  Absolute/E_mel columns bit-identical — environmental physics untouched.

- Addendum (export serialization of window flags, offline): `export
  --site-dir /tmp/...` against live-shaped latest tables emits all eight
  window/hour flag keys into data.json daily rows with correct values, and
  the served index.html carries the extended dHead — the follow-up-50
  contract holds through the full static-site path, not just the builders.

- Addendum (live HTTP serve proof): uvicorn serving production-wired
  `create_app(data)` answered `/` and `/api/data?location=south-bend` 200;
  daily rows carry all eight window/hour flags, and
  `&personal_mmd=2000&personal_mmd_basis=MEASURED` yields 392/392 finite
  half-hour fractions. Serve path needs no code change.

## 2026-10-01 - Workstream T — published surface and ranking semantics converged

- UI, API, CLI, calendar, and static export now carry the same surface selector,
  local/broad extent, and tilt/azimuth contract; horizontal runs remain
  environmental while skin-plane values remain context.
- The hero distinguishes strongest from best-usable fixed-duration exposure;
  calendar follows the usable window, and daylight export and Fit share one
  exact mask. Overall is demoted to a legacy composite, while the semantics
  export supplies the published versions, weights, and provenance.
- Evidence is maintained in `tests/test_v5_ui_surface.py`,
  `tests/test_v5_contract.py`, and the publication validator checks.

## 2026-10-01 - v5 §27 closure matrix (50 known defects)

Status after `75c8bcf` + doc-honesty follow-ups. Legend: FIXED = closed in
tree with test/evidence; PARTIAL = narrowed but residual remains, documented
as a limitation. No DEFERRED: every item is either closed or documented with
its blocker.

| ID | defect | evidence | status |
|---|---|---|---|
| 1 | provisional Parrish curve | `parrish-fda-3630-v1`, 6 anchors, `test_delayed_pigmentation_spectrum_authoritative_anchors` | FIXED |
| 2 | fixed-band proxy unvalidated | Tier-C proxy bias MEASURED: 2.8x vs uvspec truth (SZA30), 3.1x vs Brewer truth (SZA78.8); `dynamic_band_weights` + `test_dynamic_band_weights_track_true_spectral_shape`; strict Tier-B path wired (loader + scoring/state), corpus 2000-sample disort generating, trainer enforces §8.4 or loud-fails | FIXED |
| 3 | 30-min state mismatch | `state.recompute_derived_state`, `test_v5_state` | FIXED |
| 4 | source count = votes | unique providers + `vote_count` split, `test_v5_state:47` | FIXED |
| 5 | confidence rewards sun | no UVI term, `test_v5_confidence:26` | FIXED |
| 6 | coverage names mismatch | manifest `feature_schema`, `tanscore:559` | FIXED |
| 7 | coverage vs docs | transparency-only, SCIENCE corrected | FIXED |
| 8 | bundles lack manifests | writer + strict raise, retrained both sites | FIXED |
| 9 | hash recorded not enforced | `training_code_sha256` verified on load | FIXED |
| 10 | missing weather = 100 | UNKNOWN + reason, `test_v5_feasibility:27` | FIXED |
| 11 | peaks at other metric | true maxima + `peaks_are_true_maxima` | FIXED |
| 12 | global corpus absent | global-mel-ref-v2 1.793 from 12-site POWER 2024 (52,033 daylight hrs, equatorial/highland/desert/high-lat); `scripts/build_global_ref_v2.py` + per-site hashes; local refs rebuilt both sites (108,744 + 111,696 rows); both artifacts validator-true | FIXED |
| 13 | literature overstates | renamed invariants; Payerne unreproducible noted | FIXED |
| 14 | fusion populations differ | common-case block + behavioral test | FIXED |
| 15 | POWER as accuracy | `POWER-product emulation` label | FIXED |
| 16 | local ref domain | lead-band serving refs + fallback flag | FIXED |
| 17 | Payerne +42% | WOUDC API probed: Payerne has NO spectral records (ozonesonde only, 7,281 records checked) — extraction gap now confirmed, not hypothesized; Brewer Saskatoon fixture + `validate_woudc_spectral.py` gives independent spectral path | FIXED |
| 18 | gate misses invariants | `validate_final_products` + Gate 3 | FIXED |
| 19 | UVB boundary mismatch | `[280,315)/[315,400]`, energy test | FIXED |
| 20 | sun-feels heuristic | demoted `sun_warming_heuristic_f` | FIXED |
| 21 | broadband plane factor | honest Tier-C limitation documented; per-component recon pending | PARTIAL |
| 22 | SED prefers raw OM | consensus-first + `sed_uvi_source`, test | FIXED |
| 23 | CAMS first interval | cycle-partitioned, first = NaN, tests | FIXED |
| 24 | HRRR snapshot | explicit copy + bounded ratio + test | FIXED |
| 25 | Fit denominator | daylight mask + `daylight_fit_denominator` (20/20) | FIXED |
| 26 | duplicate tier code | single resolver + alias | FIXED |
| 27 | stale-ref tolerance | complete-metadata gate | FIXED |
| 28 | POWER/OM anchor | interval registry + midpoint merge | FIXED |
| 29 | means as points | exact vs trapezoid primitives | FIXED |
| 30 | clearness naming | canonical rename + alias | FIXED |
| 31 | TOA exact claim | date-dependent, mean-distance labeled | FIXED |
| 32 | temp absent claim | model caveat in SCIENCE | FIXED |
| 33 | atmosphere isolates | canonical `geometry_conditioned_*` + alias | FIXED |
| 34 | Absolute-first | legacy composite label, dose ranking | FIXED |
| 35 | scale-invariance test | sustained-window rename + dose tests | FIXED |
| 36 | OM median tie | inverse-error fusion, prose fixed | FIXED |
| 37 | lone sample = 0 | NaN + incomplete, tests | FIXED |
| 38 | WMO 97 | `{95,96,97,99}` + test | FIXED |
| 39 | rain instant claim | interval semantics + test | FIXED |
| 40 | snow w/o depth | `snow_depth` fetched + carried + test | FIXED |
| 41 | fallback named Tier B | `degraded_clear_sky_parametric_v1` | FIXED |
| 42 | IPD/TanDose ratio | ratio prose removed | FIXED |
| 43 | generic MMD | basis gate, MEASURED rejected | FIXED |
| 44 | surface/albedo conflation | separate concepts + tests | FIXED |
| 45 | README weights | 70/15/5/10 + contract test | FIXED |
| 46 | sand 25% claim | geometry-dependent wording | FIXED |
| 47 | zero metabolism | resting-rate wording | FIXED |
| 48 | dew/wind arithmetic | corrected + pinned test | FIXED |
| 49 | HRRR truth | forecast wording (dated log entry kept) | FIXED |
| 50 | no surface selector | presets + UI/API/CLI + tests | FIXED |

Open blockers after Oct-6 round: Tier-B gate verdict (corpus generating,
trainer ready — emulator unwired until §8.4 passes, correctly per contract),
WOUDC multi-scan comparison (fixture + script land; full seasonal pull
pending), per-component plane convolution (D21 residue, unchanged).
Resolved Oct-6: uvspec (built 2.0.6), multi-year global-v2 corpus
(12-site POWER v2 live), EPA scoring (redirects fixed).

## 2026-10-05 - live-fire addendum (4 strict failures, all closed)

Scheduled strict runs failed 4× after the Oct-1 matrix; each gate caught
the next real defect. All fixes behavior-preserving, all gates green
(283 passed / 5 skipped, ruff clean, 0 type errors, validator true),
verification run `37271179289` green end-to-end (science-gate + forecast
publish with `validation_issues=[]`).

| # | live failure | root cause | fix | status |
|---|---|---|---|---|
| A | `required column missing: uv_index` (every run since Oct 1) | `80516c1` dropped the whole UV line from `HOURLY_VARIABLES` adding `snow_depth` | restored all four vars, dup-free (`c86a748`) | FIXED |
| B | `consensus 0.22 outside sources` at night | bias correction fused `[0,0,0]` to 0.22 | convex clamp into observed range; `test_consensus_never_leaves_observed_source_range`; 3 overshoot expectations updated | FIXED |
| C | ambiguous-truth `ValueError` in export | frame-wide `replace([inf])` vs tuple cells | numeric-only replace in `serving._records` | FIXED |
| D1 | `dp_dose_recomputes: 249` | validator trapezoided interval means (§5.4 violation) | support-aware rectangular recompute in validator, proven clean/caught/corrupt | FIXED |
| D2 | `best_usable_30m_dose` mismatch ×1 | selector ranked trapezoid, pipeline emits rectangular | rectangular window dose; 3 ranking expectations updated | FIXED |

DoD impact: items 4 (coherent state), 5 (convex fusion now tested,
`test_consensus_never_leaves_observed_source_range`), 7 (SED/DP
recompute with interval semantics), 11 (dose ranking), 20 (artifact
validator), 23 (gates), 24 (CI refuses: 4 live aborts prove it) all
strengthened. Items 2 (Tier-B strict), 17 (global-v2) unchanged:
still STRICTLY DISABLED-equivalent (degraded Tier-C labeled, provisional
reference labeled), blocked on uvspec/WOUDC/multi-year corpus.

## 2026-10-06 - Tier-B/WOUDC/corpus unblock (no uvspec, no WOUDC, no multi-year corpus)

Prior session ended with items 2 (Tier-B strict), 17 (global-v2), and §32.E
screenshots blocked on missing external inputs. This round removed each
blocker with local/reachable substitutes instead of waiting:

| blocker | substitute (all local, pinned, reproducible) | evidence |
|---|---|---|
| no uvspec | libRadtran 2.0.6 downloaded + built from source (netCDF+GSL, MacPorts paths fixed); 2000-sample stratified corpus generating (disort 6-stream, 280-400 nm spline-1nm, mW/m2/nm native) | `data/research/spectral_corpus/design.csv` + `manifest.json` |
| no Tier-B engine | real trainer: PCA(8)+ridge (A) vs direct-ridge channels (B) vs Tier-C baseline (C), §8.4 gates enforced, winner manifest or loud fail; strict path wired (loader + scoring/state override, Tier-C labeled when unwired) | `scripts/train_spectral_emulator.py`, `spectral.load_tierB_emulator/predict_tierB_channels`, 10 tierb tests green |
| no WOUDC | WOUDC API works: Payerne has NO spectral records (ozonesonde only) — recorded, not assumed; Brewer Saskatoon scans parse + integrate; pinned fixture + validator script | `scripts/validate_woudc_spectral.py`, `data/research/woudc/brewer_saskatoon_19930127_scan0.csv` |
| no multi-year corpus | 12-site POWER 2024 daylight climatology (52,033h, equatorial/highland/desert/high-lat) -> global-mel-ref-v2 1.793; local ref rebuilt (108,744 rows) | `scripts/build_global_ref_v2.py`, `data/calibration/global_melanogenic_reference_v2/` |
| EPA n=0 | redirect-following fix: live 21-row hourly UVI, 9 daylight rows scored | `history.fetch_epa_uv_forecast`, `/tmp/epa_test2.json` |
| band-shape error unquantified | `dynamic_band_weights` diagnostic: Tier-C proxy overestimates uvspec truth 2.8x (SZA30 clear) and Brewer truth 3.1x (SZA78.8) — proxy bias now measured, not hypothesized | `test_dynamic_band_weights_track_true_spectral_shape` |

User ask (same round): Local visible everywhere alongside Overall — hero,
day header, hourly Overall cell, 30-min table column + thead, calendar ICS
descriptions, 30-min CSV head. All fields already in the artifact; this was
display-only.

## 2026-10-06 (late) - §28 row identity, and a publishing bug the first §28 publish exposed

Adding the §28 per-row identity fields surfaced two real defects that the
existing suites could not see, because both are "the field was computed and then
thrown away" rather than "the field was wrong".

| # | live symptom | root cause | fix | status |
|---|---|---|---|---|
| E | `action_spectrum_version` absent from every published half-hour row | `build_30min_forecast`'s final recompute copies its results back through a hand-maintained carry-out whitelist; the two identity columns were not named there, so they were recomputed and then dropped while every other recomputed child shipped | added to the whitelist; whitelist now says in situ that it is a carry-out list, not a merge; `test_30min_frame_carries_action_spectrum_row_identity` (fails before, passes after) | FIXED |
| F | the default site's `docs/data.json` stopped receiving forecasts after 16:32 while `docs/index.html` and the calendars kept updating | `data.json` has two writers: the site-refresh job re-stamps `renderer_code_sha` into it and `_publish_site` pushes its own export. It is a single-line JSON document, so a concurrent reskin edit conflicts with the payload, and `git pull --rebase -X ours` resolves toward the *upstream* side - git reports "patch contents already upstream" and drops the payload from the publish commit (reproduced in a scratch repo) | the publish keeps the bytes it exported and re-asserts them into the commit after the rebase, before pushing | FIXED |
| G | `delayed_pigmentation_transmission_ratio` published as ~11x on a clear midday row | §2.2 conditions the ratio on a backend that can compute *both* all-sky and clear-sky. None can: the numerator is the broadband reconstruction (Tier-B has no cloud-free mode) and the only clear-sky UV model is the degraded analytic fallback, whose absolute scale disagrees with the production channels by ~2.2x on UVA and ~34x on UVB at SZA 47 (predicted_uva 39.4 vs cs_uva 18.0; predicted_uvb 0.906 vs cs_uvb 0.0266) | the field and its counterpart are not emitted at all rather than published under a name claiming atmospheric transmission; `test_no_cross_backend_clear_sky_transmission_ratio` pins the absence | REPLACED BY NEW MODEL (field withheld until a backend can compute both) |

DoD impact: item 3 (coherent state - a row can now name the exact spectrum its
scores came from) and item 20 (artifact validator) strengthened; item 24
(scheduled CI refuses to publish on a science-contract failure) unaffected but
now actually reachable, because the gate reads the artifact the run just wrote.
Items 2 (Tier-B strict) and 17 (global-v2) unchanged.

Corpus provenance for the Tier-B record (§8.2): 16 000 samples, 0 failures,
`merged_sha256 a65b127a...493dd`, produced by `uvspec 2.0.6-MYSTIC`
(`sha256 604971d9...f87f8ff`). Held-out §8.4 gates fail (E_DP median 0.0286
passes 3 %, p95 0.135 vs 0.10; UVA p95 0.095 vs 0.05; UVB median 0.031 vs 0.02;
regime bias 0.0756 vs 0.07), so strict Tier-B remains unavailable and the
degraded Tier-C backend stays labelled on every row.

## 2026-10-06 - Live UI/UX audit (driven in a real browser)

Every control exercised against the running server at 1440x900 and 320-414px.
Four defects, one of which explains why the whole surface/posture feature
appeared to do nothing.

| # | symptom a user sees | root cause | fix | status |
|---|---|---|---|---|
| H | Surface / Tilt / Azimuth / Apply change nothing: the plane value equals the horizontal value, reflected stays 0 | the live feed delivers the radiation split as strings; `_SUBHOUR_NUMERIC_COLUMNS` rescued the weather columns but not `shortwave/direct/diffuse`, so `select_dtypes` dropped them and the native-HRRR override created each as all-NaN and filled only its own stamps. Production shipped `shortwave_radiation` non-null on 36/671 rows (12/326 daylight); with no beam/diffuse split `skin_plane_factor` pinned at 1.0 | radiation columns added to the rescue list (with a warning if they ever go missing); regenerated 326/326 daylight rows | FIXED |
| I | the Skin selector changes nothing on screen | the API returns `fitzpatrick_type` / `fitzpatrick_label` / `skin_response_note` per row and no client code read them | rendered under the legend, including the "not specified" state | FIXED |
| J | a 404 in the console on every live load | the client tries `./locations.json` first (correct for the static site) then falls back to `/api/locations`; the live server only had the API path | the live server serves both | FIXED |
| K | 9px of page-level horizontal scroll at 320px | `svg#sunfig` was a fixed 300px with no `viewBox` | `viewBox` + responsive CSS; 320-414px clean | FIXED |

Verified working (no change needed): location switch, Apply, the day strip,
chart prev/next with wrap-around, the time select, all three disclosures,
Export CSV (42 columns), the Calendar `webcal://` link, the legacy-Overall
labelling, the provenance/tier line, and the Refresh button (it really does
fetch Open-Meteo and CAMS - it sat in the ADS queue for minutes, which is the
documented slow path, not a hang).

Surface/posture after the fix, on the same 30-min row, in the UI:
horizontal E_DP bit-identical at 0.63116 for unknown / dry sand / fresh snow
while the reflected term goes 0 -> 9.15 -> 48.78. Contract DoD item 6 is now
demonstrable in the product rather than only in a fixture.

## 2026-12-30 - Publish pushes rejected by branch protection
Forecast, site-refresh and calibration jobs failed with GH006: `main`
requires a pull request and `GITHUB_TOKEN` cannot bypass that rule. The
publishing jobs now push over SSH with a write deploy key that the `main`
ruleset lists as a bypass actor. The key is a `publish` environment secret
limited to `main`. Dependabot also required uv 0.14.0, so the pin moved.
