# Pala — Acceptance tests
Planned tests, not results. Offline deterministic tests use labelled fixtures. Live checks save actual evidence separately. No test can pass solely because implementation is described.

## Gate 1: weather ingestion
| ID | Test | Expected |
|---|---|---|
| W01 | 09:00 IST on D | Night date D+1; start D 18:00, end D+1 08:00 |
| W02 | day boundary and month/year rollover | Correct target; no UTC date confusion |
| W03 | complete hourly window with colder daytime outlier | Exactly 15 night hours; daytime excluded |
| W04 | min temperature at one hour; min dew point elsewhere | Same-hour fields and separate night-min dew point correctly retained |
| W05 | null temperature / dew point or missing hourly timestamp | Model marked unavailable, never treated as zero |
| W06 | duplicate/unsorted timestamps or unexpected units | Reject invalid data or explicitly normalize verified units |
| W07 | one model missing, other valid | Record requested vs available model IDs and missing status; no fabricated value |
| W08 | all missing or malformed JSON | Explicit unavailable/error, no fabricated forecast |
| W09 | simulated timeout/transient HTTP failure | Bounded timeout+retry; no stale reuse or real network in unit tests |
| W10 | valid live request | Exact request parameters, actual fetch timestamp and raw snapshot; show six locations via --all or explicit errors |
| W11 | model/API provenance | Unknown issue time remains unknown; forecast fetched_at is not issuance |
| W12 | invalid location/date | CLI clear error, no network call |

## Gate 2: decisions
Warm model-consensus, cold consensus, strong disagreement, one model only, no models, stale/missing values, deterministic repeated input, reasons consistent with inputs, no definitive no-frost claims. Compare candidate baseline variants only after configuration rationale is recorded. Score never treated as percentage likelihood.

## Gate 3: replay/evaluation
Replay issuance before decision time; observation timestamp and type documented, no leakage; replay cannot trigger live notification. Missing labels counted/excluded without imputing actual values. Report confusion matrix and denominators; avoid unsupported performance claims. Preserve raw-source evidence and distinguish real from synthetic.

## Gate 4: cloud
SAM validates and builds; deploy only approved, eligible resources; correct IST schedule; actual Lambda invocation and CloudWatch log; persistent read verified; rerun/older event cannot overwrite newer live decision; stale data yields no send; API invalid dates and outages clear. No credentials in Git or logs.

## Gate 5: bot
Authorized webhook only; unsubscribe prevents sending; duplicate invocation sends no second confirmed success; distinct recipients tracked independently; one failed recipient does not block another; ambiguous delivery held; 403 disables, 429 bounded retry; dry-run and replay never trigger live delivery. Actual opted-in test chat only.

## Gate 6: UI
Small/large viewport, loading, pending, unavailable, uncertain, stale, error and success. API failure never shows a confident low-risk card. No secret/customer data exposure. Correct IST evening/morning labels. Demo displays live data provenance and replay label.

## Pass report format
- gate and git commit SHA (if committed)
- test commands and actual pass/fail/skip numbers
- live verification status and evidence file path
- blockers/limitations and next gate
