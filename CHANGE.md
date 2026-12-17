# Pala — Change log

## 2026-12-17 — bootstrap specification (planned)
- User-reported Windows tool setup: Python 3.12.10 alongside preserved 3.13.7, AWS CLI 2.44.2, SAM 1.175.0, Node 24.11.1, npm 11.6.2, Git 2.51.0. No AWS resources created.
- Proposed mustard-first scope and six demo locations; not verified field user adoption.
- Correct historical replay by using time-selected model runs, preserving actual issuance and observations; no archive leakage.
- Canonical next-morning date, same-hour forecast feature pairing, explicit model uncertainty, no stale/no-data success.
- Separate delivery records per recipient, no exact-once claim, optional feedback outside core, consistent schedule/table definitions.
- Replace unconditional agronomic prescriptions with risk decision support; domain review needed before agricultural recommendations.
- No implementation, successful forecast test, deployed AWS infrastructure or bot delivery has been verified by these docs.
- Owner to review the draft and approve next gate. Use this log for actual changes, dates, evidence and reasons.

## 2026-12-17 — Gate 0 & Gate 1: local Open-Meteo weather engine
- Created documentation-only Gate 0 initial commit (`f5b0f50`) with the eight starter files.
- Implemented standard-library Python 3.12 weather ingestion package (`backend/common/settings.py`, `backend/common/weather.py`, `backend/common/openmeteo.py`), six seeded Rajasthan demonstration locations (`backend/seed/locations.json`), and local CLI (`backend/tools/fetch_forecast.py`).
- Verified Open-Meteo Forecast API model IDs (`jma_seamless`, `ecmwf_ifs025`, `icon_seamless`, `gfs_seamless`), explicit `celsius`/`kmh` units, `Asia/Kolkata` timezone, and 15-hour night window (`D 18:00` through `D+1 08:00` IST). Open-Meteo `/v1/forecast` does not provide verified model run issuance timestamps in the payload, so `issuance_time` is preserved as `None`/`unknown` rather than copied from `fetched_at`.
- Added offline Gate 1 acceptance tests (`backend/tests/test_weather.py`, `backend/tests/fixtures/synthetic_openmeteo_multi.json`) covering W01–W12 and recorded local raw snapshots under `data/forecast/` (gitignored).

## 2026-12-17 — Gate 2: pure frost-risk decision engine
- Hardened Gate 1 duplicate model ID rejection (`weather.py`, `openmeteo.py`, `fetch_forecast.py`), microsecond/collision-safe snapshot filenames, and explicit `TEST` prefix/mode for test-generated snapshots.
- Implemented versioned, configurable provisional scoring engine (`backend/common/scoring.py`, `ScoringConfig` `v1-provisional-baseline`) with uncalibrated canopy assumption (`min_temp_c - 2.5`), wind tiers, unrounded band thresholds (`ELEVATED >= 70`, `WATCH >= 45`, `LOW >= 20`, `MINIMAL < 20`), median candidate aggregation, and safety rules (`UNAVAILABLE`, `STALE > 6h`, `UNCERTAIN` on `< 2` models / `> 3°C` spread / band conflict, `alert_eligible` only when `LIVE` and all 4 default models agree on `ELEVATED`).
- Added local scoring CLI (`backend/tools/score_forecast.py`) supporting explicit `--snapshot` or `--summary` files without network, AWS, or Telegram calls.
- Added Gate 2 test suite (`backend/tests/test_scoring.py`) and verified all 25 tests across Gate 1 and Gate 2 plus scoring of the six saved `2026-12-18` Open-Meteo snapshots.

## 2026-12-17 — Gate 2 safety hardening & Gate 3 historical replay + limited evaluation
- Fixed Gate 2 safety gaps in `backend/common/scoring.py` and `backend/tools/score_forecast.py`:
  - Blocked promoting `TEST`, `REPLAY`, missing, or unknown `data_mode` to `LIVE` via overrides.
  - Enforced `UNAVAILABLE` when `data_status == "unavailable"` or `error` is set, even if leftover model entries exist.
  - Restricted `LIVE` `alert_eligible` to valid upcoming `night_date` matching IST evaluation date and evaluated strictly before `D 18:00` IST.
- Implemented historical replay engine (`backend/common/replay.py`, `backend/tools/replay_forecast.py`) using `https://single-runs-api.open-meteo.com/v1/forecast` (without `start_date`/`end_date`, validating the 14 UTC-aligned hourly slots inside `[D 18:00, D+1 08:00]` IST, enforcing conservative `6.0h` assumed release margin, preserving `retrieved_at` separately from `simulated_decision_at` without fabricating historical `fetched_at`, and blocking `alert_eligible`).
- Implemented primary WMO SYNOP parser and strategy evaluation (`backend/common/evaluation.py`) comparing JMA, ECMWF, ICON, GFS, median ensemble, coldest-model, and Pala uncertainty-aware decisions against OGIMET WMO SYNOP observations (`42170` Churu co-located, `42249` Sikar proximal district station). Genuine field frost labels are unavailable in WMO SYNOP feeds, so frost classification accuracy cannot yet be evaluated on real observations.
- Added Gate 3 unit tests (`backend/tests/test_replay.py`, `backend/tests/test_evaluation.py`) and Part A regression tests; all 38 tests pass.
