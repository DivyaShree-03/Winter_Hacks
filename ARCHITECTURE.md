# Pala — Technical architecture
Version 3.0 draft; supersedes conflicting parts of the original v2 design.

## Stack
Python 3.12 (explicit interpreter on Windows), standard library for weather and pure scoring; boto3 for AWS integration. AWS SAM, Lambda, EventBridge Scheduler, DynamoDB, Amplify Hosting; React + TypeScript + Vite for the web when that phase starts. Region proposed ap-south-1, verify availability under the account's free plan before provisioning. No Docker required for the initial local tests. No Bedrock requirement.

## Main flow
Open-Meteo -> scheduled fetch -> feature/score -> persisted decision -> notification to consenting Telegram test subscribers.
Web -> read-only API -> persisted decision, never a new forecast call.
Telegram -> secret-verified webhook -> subscriber settings; /tonight reads current persisted decision.
A replay runner is isolated from LIVE and cannot send Telegram notifications.
First make the pure local pipeline pass tests. Only then deploy.

## Canonical time contract
- time zone: IST (UTC+05:30); parse/emit offset-aware ISO timestamps for storage.
- `night_date` is the date of the following morning. At 09:00 on D, the target is D+1. Use that everywhere: API, screen, bot, jobs and keys. UI label: "Tonight: D evening – D+1 morning".
- Night feature window: D 18:00 through D+1 08:00 inclusive, 15 expected hourly slots. Missing/null/invalid data: unavailable for that model, not zero; reject duplicated timestamps or missing hours rather than silently filling.
- Primary scheduled job 09:00 IST, optional refresh 15:00 IST, only for the upcoming night and within allowed alert window. No 07:00 feedback scheduling in core scope.
- Store actual fetch, compute and delivery times independently. Never manufacture 09:15. At more than six hours since fetch mark live data stale; no stale alerts. A replay has its own reference time and is not shown as a live run.

## Weather module contract (first implementation)
Fixture-proven parser and injected HTTP fetcher (timeouts, bounded retry, no credentials). Call Open-Meteo Forecast API using documented model IDs and hourly temperature_2m, dew_point_2m, relative_humidity_2m, cloud_cover, wind_speed_10m, explicit Celsius and km/h, timezone Asia/Kolkata. Verify model availability, exact response keys and forecast horizon from actual responses rather than assuming model IDs work. Prefer four requested candidates from v2 (JMA, ECMWF, ICON, GFS), but record unavailable models and never silently substitute. Start with one location, then six; limit calls and retry only transient errors.
For each location/model/night retain timestamps, hourly values, min temp and its timestamp, dew point/RH/wind at the SAME coldest hour, minimum night dew point as a separate feature, mean cloud cover, actual model identifier and units, fetched_at, source, missing data flags. Record issuance only when supplied/verified (fetch time is NOT issue time). Keep raw forecast response snapshots with request parameters for reproducibility. Use fixtures for offline tests labelled synthetic. No scoring in weather phase.
Coordinates from supplied v2 planning document (verify before real-world use):
| id | label | lat | lon |
|---|---|---:|---:|
| fatehpur-sikar | Fatehpur | 27.99486 | 74.95628 |
| harsawa-bara-sikar | Harsawa Bara | 27.91682 | 74.98514 |
| bharatpur-bharatpur | Bharatpur | 27.21731 | 77.49009 |
| churu-churu | Churu | 28.30415 | 74.96718 |
| jhunjhunu-jhunjhunu | Jhunjhunu | 28.12559 | 75.39797 |
| nagaur-nagaur | Nagaur | 27.20201 | 73.73394 |

## Decision phase (not implemented yet)
Keep the original v2 risk formulation as a candidate baseline, NOT validated science. Use same-hour dew point cross-check against same-hour temperature and RH (Magnus), not a different hour's minimum. Do not clamp measured dew point to an estimated canopy temperature. Compare candidate coldest-model, median and individual-model outputs; never claim the minimum ensemble is more accurate from one night. Canopy offset, crop injury cutoff, risk-band thresholds and model-spread threshold must be explicit configuration with rationale/version; do not mark uncalibrated values as measured. Do not use crop injury override until a validated mustard threshold and consistent temperature basis are selected. A provisional disagreement threshold can be tested (e.g. >3°C) but is not a scientific threshold. If fewer than two valid models or large disagreement, report UNCERTAIN (no automatic high-risk notification); unavailable when none. Keep score (0–100 index, not a probability), risk band, confidence/data status, reasons, model spread and the action message separate. No claims of crop protection efficacy. Tests must cover disagreements and missing inputs. Retain original raw values for explainability.
Replay: use Open-Meteo Single Runs API selecting an issuance available BEFORE the simulated 09:00 IST decision, not the stitched Historical Forecast API. If run or observation cannot be verified, label synthetic fixture and make no accuracy claim. Validate on available observed nights with consistent observation basis, timestamps, lead times and station metadata. Report hits, misses, false alarms, correct negatives, missing/unmatched count, recall and precision where defined. Do not tune and claim held-out metrics on the same examples.
Sources: https://open-meteo.com/en/docs ; https://open-meteo.com/en/docs/single-runs-api ; https://open-meteo.com/en/docs/previous-runs-api ; https://open-meteo.com/en/docs/historical-forecast-api

## AWS design (planned, not deployed)
Five Lambda responsibilities: fetch, score, alert, read-only API, bot webhook. Chain asynchronous stages with explicit night_date, mode, run_id; no default to today's date. Handle duplicated events and failures; consider CloudWatch logs/dead-letter queue or failure destination, capped retries and timeouts. Use least privilege and grant only needed table/index access; no public writes. One SAM stack, five core tables:
1. locations: pk location_id, coordinates, verified metadata.
2. forecasts: pk location_id, sk night_date#run_id; append-only snapshots; source, issuance if verified, fetched_at.
3. decisions: pk night_date, sk location_id for latest live decision, fields run_id, features, score, status, reason, computed_at, fetched_at. Replay decisions isolated from live keys. Use version-aware conditional update so an older retry cannot overwrite a newer run.
4. subscribers: pk chat_id, selected location_id, enabled; by-location index. Minimal personal data, opt-in and opt-out.
5. deliveries: pk night_date#location_id, sk chat_id. Per-recipient conditional claim, attempt status PENDING/SENDING/SENT/FAILED/UNKNOWN, lease expiry, accepted timestamp if confirmed. A crash after Telegram accepts but before storage creates ambiguity, not exactly-once delivery. Hold UNKNOWN for review, do not auto-resend. For a definite pre-send failure allow bounded retry; no repeat send after SENT. A 403 disables the chat. Honor Telegram rate limits and /stop before sending.
Run logging via CloudWatch; feedback table/scheduler can be added only after MVP. Do not double-count as core resources.
Use secret-safe Telegram token handling, webhook secret verification (constant-time comparison), do not expose chat IDs, tokens, internal logs or write paths via public API. No AWS credentials in source or prompts; no root access keys. Confirm deployment and cost constraints before provisioning.

## API contract (later)
GET /decisions?night_date=YYYY-MM-DD (default tomorrow in IST); returns night_date, mode, generated_at, status (ok/pending/stale/error), decisions[] with location_id, model summary, risk_band, data_status, score nullable, reason, advisory, fetched_at. Stale/unknown response cannot masquerade as low risk.
GET /locations, GET /location/{id}?night_date=..., GET /health (public-safe response only). Validate date and slug, explicit 400/404/500 responses. GET-only public API, exact allowed frontend origin, modest rate/concurrency bounds; CORS is not authentication.
POST /telegram/webhook: authorized by configured secret; deduplicate update_id; /start, select location, /tonight, /stop. Avoid unsolicited messages.
