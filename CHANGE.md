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

## 2026-12-17 — Gate 4A: AWS SAM infrastructure preparation (no deployment)
- Confirmed project region `ap-southeast-2` from user preflight instructions; AWS preflight authentication for profile `pala` is pending browser login (`aws login --profile pala --region ap-southeast-2`).
- Created AWS SAM template (`template.yaml`) with three on-demand DynamoDB tables (`LocationsTable`, `ForecastsTable`, `DecisionsTable`), three Python 3.12 Lambda functions (`FetchForecastFunction`, `ScoreForecastFunction`, `ReadDecisionsApiFunction`), 7-day CloudWatch LogGroups, least-privilege IAM roles, and an initially `DISABLED` EventBridge Scheduler (`cron(0 9 * * ? *)`, `Asia/Kolkata`). No public endpoints, Telegram, or subscriber/delivery tables added yet.
- Implemented DynamoDB Decimal serialization and conditional persistence adapters (`backend/aws/dynamo.py`), Lambda handlers (`backend/handlers/fetch_handler.py`, `score_handler.py`, `api_handler.py`), and staged runtime SAM builder (`backend/tools/build_sam.py`) excluding tests, raw snapshots, and docs.
- Added Gate 4A offline tests (`backend/tests/test_aws_handlers.py`); all 44 tests pass and `sam validate`, `sam validate --lint`, and staged `sam build` succeed locally.

## 2026-12-17 — Gate 4A reliability hardening
- Added fetch-to-score retry recovery in `backend/handlers/fetch_handler.py` (reads existing forecasts for `(location_id, night_date, mode, run_id)` before hitting Open-Meteo and re-invokes `ScoreForecastFunction` if any location lacks a decision for `run_id`).
- Prevented missing or `UNAVAILABLE` forecast records in `backend/handlers/score_handler.py` from synthesizing `fetched_at` or overwriting existing/newer decisions (`allow_overwrite=False`).
- Isolated `ForecastsTable` sort keys by mode (`night_date#mode#run_id`) in `backend/aws/dynamo.py`, enforced strongly consistent DynamoDB reads (`ConsistentRead=True`), and rejected mode mismatches across event and stored records.
- Added stable logical run timestamps (`scheduled_time` / `<aws.scheduler.scheduled-time>` -> `logical_run_at`) across retries/hour boundaries so older logical runs never overwrite newer decisions.
- Aligned `FetchForecastFunction` timeout in `template.yaml` to `320s` (exceeding the 6-location `288s` worst-case retry budget + DynamoDB overhead) and restricted `MorningFetchSchedulerRole` trust policy with `aws:SourceAccount` and `aws:SourceArn` (`:schedule-group/default`).
- Hardened `backend/handlers/api_handler.py` to mark malformed or future `fetched_at` timestamps `UNAVAILABLE` with top-level `status: "error"` and stale decisions as `status: "stale"`.
- Added regression tests covering all 8 reliability fixes in `backend/tests/test_aws_handlers.py`.
- Added pre-push Gate 4A fixes: granted scoped `dynamodb:GetItem` on `ForecastsTable` and `DecisionsTable` in `FetchForecastRole` (`template.yaml`), allowed genuinely newer validly timestamped `UNAVAILABLE` forecast records to supersede older decisions while blocking missing/malformed/future/older overwrites (`backend/handlers/score_handler.py`), and added regression tests for both.

## 2026-12-17 — Gate 4B: controlled AWS deployment and cloud smoke test
- Deployed staged SAM build (`.aws-sam/build/template.yaml`, from Gate 4A commit `add698b`) to CloudFormation stack `pala-dev` in `ap-southeast-2` via reviewed change set with `CAPABILITY_IAM`, rollback protection enabled, and `SchedulerState=DISABLED`.
- Verified `CREATE_COMPLETE` across 3 DynamoDB tables (`pala-dev-locations`, `pala-dev-forecasts`, `pala-dev-decisions`, `PAY_PER_REQUEST`), 3 Python 3.12 Lambdas (`pala-dev-fetch-forecast`, `pala-dev-score-forecast`, `pala-dev-read-api`), 3 CloudWatch LogGroups (`RetentionInDays=7`), 4 IAM roles, and `pala-dev-morning-fetch-0900-ist` (`State=DISABLED`, `cron(0 9 * * ? *)`, `Asia/Kolkata`).
- Seeded the 6 unverified demonstration locations idempotently into `pala-dev-locations`.
- Executed live Open-Meteo `TEST` pipeline smoke test (`run_id=gate4b-smoke-20261217T2211IST`, `night_date=2026-12-18`, `logical_run_at=2026-12-17T22:11:00+05:30`): persisted 6 `ForecastsTable` records (`issuance_time=null`), asynchronously invoked `pala-dev-score-forecast`, and wrote 6 `TEST#2026-12-18` decisions (`alert_eligible=False`).
- Verified duplicate protection (`persisted_count=0`, `duplicate_count=6`, `score_invoked=false` on repeat invoke), direct read-only API Lambda routes (`/health`, `/locations`, `/decisions`, `/location/fatehpur-sikar` with `LIVE` returning `pending` isolated from `TEST`), and CloudWatch logs with 0 errors across all 3 functions.

## 2026-12-17 — Gate 5A: local Telegram bot, alert delivery, and SAM preparation (not deployed)
- Implemented `backend/aws/telegram_client.py` (SSM Parameter Store `SecureString` runtime secret loader, bounded Telegram HTTP POST sender, `429` `retry_after` handling, `403` opt-out detection, and `UNKNOWN` hold on read timeouts / `5xx` ambiguity).
- Extended `backend/aws/dynamo.py` with `SubscribersTable` (with `by-location` GSI) and `DeliveriesTable` adapters: webhook `update_id` deduplication, per-recipient conditional `SENDING` lease claims, expired-lease transition to `UNKNOWN`, and strongly consistent `/stop` checks prior to sending.
- Implemented `backend/handlers/telegram_webhook.py` (`/start`, `/location`, `/tonight`, `/stop`, `/help`, constant-time `hmac.compare_digest` webhook secret verification, private-chat enforcement, explicit opt-in consent, and developer-only `/testalert` gated by consent + `DEVELOPER_TEST_CHAT_IDS` with `[TEST - NOT A LIVE FROST ALERT]` label).
- Implemented `backend/handlers/alert_handler.py` and gated `ScoreForecastFunction` chaining (`TELEGRAM_DELIVERY_ENABLED` defaulting to `"false"`), enforcing `LIVE`-only, `alert_eligible=true`, `OK`/`ELEVATED`, non-stale, and pre-night-start checks.
- Prepared `template.yaml` with `SubscribersTable`, `DeliveriesTable`, `TelegramAlertFunction`, `TelegramWebhookFunction` (`POST /telegram/webhook`), scoped IAM/SSM permissions, and `TelegramDeliveryEnabled=false` default. Not deployed in Gate 5A.
- Added offline Gate 5A tests (`backend/tests/test_telegram.py`).

## 2026-12-18 — Gate 5A pre-push reliability, privacy, and deployment guard hardening
- Fixed score-to-alert retry recovery across `backend/aws/dynamo.py`, `backend/handlers/score_handler.py`, `backend/handlers/fetch_handler.py`, `backend/handlers/alert_handler.py`, and `template.yaml`:
  - `score_handler` now re-reads the authoritative persisted decision with `ConsistentRead=True` before dispatching alerts so duplicate same-run retries (`wrote=False`) still recover alert dispatch while superseded runs (`run_id != current`) never dispatch alerts.
  - Added conditional `mark_alert_dispatched` (`run_id = :run_id`) on `DecisionsTable`, checked by `fetch_handler` (via `TELEGRAM_DELIVERY_ENABLED`) when automatic delivery is enabled so failed score-to-alert calls recover on fetch retries with zero duplicate forecast HTTP calls.
  - `alert_handler` verifies `expected_decision_run_id` when supplied by `score_handler`, preserves per-recipient conditional claims, and never auto-retries `UNKNOWN` sends.
- Fixed Telegram privacy & error redaction in `backend/handlers/alert_handler.py`, `backend/handlers/telegram_webhook.py`, and `backend/aws/telegram_client.py`:
  - Removed raw `chat_id` and per-recipient arrays from `handle_alert` return payloads, reporting aggregate counts (`outcome_counts`, `location_outcomes`) and exception class names only.
  - Added `sanitize_telegram_error` and SSM loader error wrapping so bot tokens, webhook secrets, and raw chat IDs cannot appear in returned errors, exception messages, or persisted delivery error strings.
- Added documented Gate 5B deployment guard (`backend/tools/deploy_guard.py`, `BUILD.md`) that keeps `template.yaml` `SchedulerState=DISABLED` default for new stacks, requires preserving `SchedulerState=ENABLED` on existing `pala-dev` updates, enforces `TelegramDeliveryEnabled=false` for initial Gate 5B deploy, and requires `.aws-sam/build/template.yaml`.
- Added individual regression tests in `backend/tests/test_telegram.py`; all 59 tests, `sam validate`, `sam validate --lint`, and staged `build_sam` pass locally without deployment.

## 2026-12-18 — Gate 5A webhook/alert hardening & Phase 2 local SQLite demonstration environment
- **Gate 5A hardening (Phase 1):**
  - `backend/aws/dynamo.py` & `backend/handlers/telegram_webhook.py`: Replaced permanent single-shot `WEBHOOK_UPDATE` claim with recoverable `PROCESSING` leases (`claim_webhook_update`, `complete_webhook_update`, `release_webhook_update` using `dynamodb:PutItem`-only IAM) so transient state-write failures during `/stop` or `/location` release the lease for retry recovery. Added monotonic `(last_event_at, last_update_id)` subscriber ordering using Telegram `message.date` / `edit_date` so delayed older `/location` or `/stop` webhook updates cannot overwrite newer subscription state.
  - `backend/handlers/alert_handler.py`: Revalidates current subscriber `enabled`, `consent_given`, `chat_type`, and `location_id == loc.id` plus strongly consistent `get_decision_record` eligibility, `run_id`, freshness (`<= 6h`), and pre-night-start cutoff both before claiming and immediately before Telegram `sendMessage`, aborting stale/superseded/moved sends cleanly (`FAILED`) without leaving dangling `SENDING` leases.
  - `backend/aws/telegram_client.py`: Restricted `_is_pre_send_network_error` strictly to `socket.gaierror` and `ConnectionRefusedError` so `ConnectionResetError`, `BrokenPipeError`, `ConnectionAbortedError`, `TimeoutError`, and generic `OSError`/`URLError` resolve immediately to `UNKNOWN` with zero retries. Updated `429` `retry_after` handling to reject oversized delays (`> max_retry_delay`, 10s default) instead of sleeping short and violating Telegram's backoff, and enforced cumulative `max_total_retry_delay` (15s default).
  - Added regression tests in `backend/tests/test_telegram.py` covering recoverable `/stop`, delayed updates, location/consent/freshness revalidation, ambiguous connection errors, and bounded `429` delays.
- **Local demonstration environment (Phase 2, AWS suspended workaround):**
  - Preserved `template.yaml` and existing AWS Lambda handlers/packages unchanged so AWS deployment can resume once AWS access is restored.
  - Checked local SAM tooling: `SAM CLI 1.175.0` and `C:\Program Files\Docker\Docker\resources\bin\docker.exe` are installed, but Docker Desktop engine (`//./pipe/dockerDesktopLinuxEngine`) is not running, so `sam local` container execution is unavailable without starting Docker Desktop.
  - Implemented standard-library SQLite persistence adapter (`backend/local/sqlite_store.py`, `SQLitePersistenceStore` matching `PersistenceStore` keys, mode isolation, conditional writes, monotonic subscriber updates, and delivery claim leases; ignored local DBs via `.gitignore` `data/local/`, `*.sqlite3`, `*.db`).
  - Implemented localhost-only read-only API server & pipeline runner (`backend/local/demo_server.py`, `backend/tools/local_demo.py`) reusing `handle_fetch`, `handle_score`, `handle_api`, and offline-mocked `handle_alert`. Binds strictly to loopback hosts (`127.0.0.1` / `localhost` / `::1`) and labels every HTTP response `local_demo: true` / `environment: "local-demo-sqlite"` while isolating `LIVE`, `TEST`, and `REPLAY`.
  - Startup commands:
    - Fetch + score six Rajasthan locations locally (`TEST` mode, Open-Meteo): `py -3.12 -m backend.tools.local_demo run --mode TEST`
    - Start localhost read-only API server: `py -3.12 -m backend.tools.local_demo serve --host 127.0.0.1 --port 8000`
  - Verified local integration test (2026-12-18 08:16 IST, real Open-Meteo `TEST` fetch for `night_date=2026-12-19` persisted in `data/local/pala_demo.sqlite3`): `fetch_persisted=6`, 4/4 models available per location; Bharatpur (`UNCERTAIN`, spread `3.7°C`), Churu (`UNCERTAIN`, spread `6.1°C`), Fatehpur (`UNCERTAIN`, spread `8.3°C`), Harsawa Bara (`UNCERTAIN`, spread `8.3°C`), Jhunjhunu (`UNCERTAIN`, spread `5.6°C`), Nagaur (`OK / MINIMAL`, score `0.0`, spread `2.7°C`); localhost routes `/health`, `/locations`, `/decisions?mode=TEST`, `/decisions?mode=LIVE` (`pending`), and `/location/fatehpur-sikar?mode=TEST` returned expected isolated responses.
  - Limitations: Local demo runs SQLite + mocked Telegram delivery only; real Telegram bot/SSM secrets and live AWS updates remain deferred until AWS access is restored.

## 2026-12-18 — Gate 6: mobile-first React + TypeScript + Vite web application
- **Read-only API & replay import extensions:**
  - `backend/handlers/api_handler.py`: Extended `_apply_live_read_freshness` to compute `forecast_age_seconds` on fresh as well as stale cards, extended `/locations` with `coordinate_source`, and extended `_public_decision_card` with strictly allowlisted non-sensitive fields (`individual_models`, `min_model_temp_c`, `max_model_temp_c`, `coldest_model`, `forecast_age_seconds`, `scoring_config_version`, `source`, and `REPLAY` provenance fields) without modifying scoring formulas or thresholds.
  - `backend/local/demo_server.py` & `backend/tools/local_demo.py`: Added `import_replay_snapshot_file` and CLI `import-replay` command to load validated Gate 3 Open-Meteo Single Runs snapshots into SQLite `REPLAY` mode; imported saved `2026-12-15`, `2026-12-16`, and `2026-12-17` snapshots for Fatehpur and Churu cleanly.
- **Frontend application (`frontend/`):**
  - Scaffolded React 19 + TypeScript 5.7 + Vite 6 application (`frontend/package.json`, `frontend/package-lock.json`, `frontend/vite.config.ts`, `frontend/tsconfig.json`, `frontend/index.html`) with loopback-only server (`127.0.0.1:5173`) and Vite proxy forwarding `/health`, `/locations`, `/decisions`, and `/location` to `http://127.0.0.1:8000`.
  - Built mobile-first agricultural UI (`frontend/src/App.tsx`, `frontend/src/api.ts`, `frontend/src/types.ts`, `frontend/src/styles.css`, `frontend/src/components/StatusBadge.tsx`, `LocationCard.tsx`, `LocationDetailSheet.tsx`, `ReplayNotice.tsx`): warm off-white surfaces, forest-green primary palette, accessible risk states (`MINIMAL`, `LOW`, `WATCH`, `ELEVATED`, `UNCERTAIN`, `STALE`, `UNAVAILABLE`, `PENDING`), loading/API-failure states, explicit `TEST` / `LIVE` / `REPLAY` isolation (defaulting to `TEST`), canonical `D 18:00 IST – D+1 08:00 IST` window labels, candidate index withholding on unresolved states, distinct `0.0 / 100` vs `null` score display, per-model breakdown modal, Gate 3 replay view with accuracy disclaimer, and unavailable/simulated Telegram status box.
- **Startup commands:**
  - Terminal 1 (local read-only API): `py -3.12 -m backend.tools.local_demo serve --host 127.0.0.1 --port 8000`
  - Terminal 2 (Vite dev server): `cd frontend; npm run dev` (opens `http://127.0.0.1:5173/`)
- **Verification & limitations:**
  - Backend unit tests (`backend/tests`): 65 passed, 0 failed, 0 skipped (including new allowlist/privacy and replay-import regression test in `backend/tests/test_local_demo.py`).
  - Frontend typecheck (`npm run typecheck`) and production build (`npm run build`): passed cleanly (`34 modules transformed`).
  - End-to-end Chrome verification across desktop (`1280x900`), tablet (`768x1024`), and mobile (`390x844`): verified all 6 `TEST` cards (`2026-12-19`), Fatehpur `individual_models` breakdown (`JMA 1.9°C / 71.6`, `ECMWF 9.9°C / 0.0`, `ICON 9.3°C / 0.0`, `GFS 10.2°C / 0.0`, spread `8.3°C`), `LIVE` (`PENDING` isolation), `REPLAY` (`2026-12-15` Fatehpur/Churu `UNCERTAIN` + accuracy disclaimer), and explicit API failure alert banner when backend is stopped.
  - Limitations: Local demo relies on SQLite + mocked Telegram status; `LIVE` mode in SQLite stays `pending` until explicitly fetched via `local_demo run --mode LIVE`; Gate 3 replay archive currently covers Fatehpur and Churu for Dec 15–17 and lacks verified field frost labels.

## 2026-12-18 — Gate 6 pre-push verification fixes
- `backend/handlers/api_handler.py`, `frontend/src/App.tsx`, `frontend/src/components/LocationCard.tsx`, `frontend/src/components/LocationDetailSheet.tsx`: Extended `_apply_live_read_freshness` and UI defense-in-depth guards so `TEST` mode decisions older than 6 hours (in addition to `LIVE`, leaving `REPLAY` untouched) transition to `STALE` with `score=None` and trigger the top `Stale Forecast Warning` alert banner.
- `backend/local/demo_server.py`: Hardened `import_replay_snapshot_file` to reject malformed JSON, non-`REPLAY` data modes, unknown `location_id`s, missing required provenance fields, and future/post-window `model_run_initialized_at` or `simulated_decision_at` timestamps.
- `frontend/src/components/LocationDetailSheet.tsx` & `frontend/src/styles.css`: Added `Escape`-key and backdrop dismissal, initial dialog focus management and focus restoration on close, `overflow-x: clip`, and scrollable mobile `.model-table` (`min-width: 560px` inside `.table-scroll`) without horizontal page overflow.
- `backend/tests/test_local_demo.py`: Expanded tests to cover `/decisions` and `/location/{id}` allowlist filtering on `coldest_model` and `individual_models`, `TEST`-mode `>6h` `STALE` enforcement, and `import_replay_snapshot_file` validation rejections.
- Verified with an isolated synthetic fixture SQLite DB across `ELEVATED`, `WATCH`, `LOW`, `MINIMAL` (`0.0`), `STALE` (`>6h`), `UNAVAILABLE`, and `REPLAY` cards plus mobile (`390x844`) and keyboard navigation (`Tab`/`Enter`/`Escape`); `template.yaml` and `backend/common/scoring.py` remain unchanged from `1f1c662`.
