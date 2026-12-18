# Pala — Build gates

Each gate is scoped. If time slips, drop optional features rather than validation. A gate passes only with the evidence in TEST.md.

| Gate | Deliverable | Exit evidence |
|---|---|---|
| 0 | Owner reviews docs; fresh public repo | Clean docs-only first commit; remote is expected; no secrets |
| 1 | Local forecast engine | Fixture tests plus actual Open-Meteo snapshot (or honestly reported network blocker) and six-location feature summary |
| 2 | Pure risk engine | Configurable candidate model strategy; test results for high/low/uncertain/unavailable; explainable decision; no unvalidated action claims |
| 3 | Replay + limited evaluation | Correct issuance, observation provenance, separated modes, metrics and known gaps; no accuracy claim if data insufficient |
| 4 | AWS infrastructure | Owner approval then SAM validation/build/deploy, actual scheduler/pipeline run and DynamoDB decisions; no secret leaked |
| 5 | Telegram opt-in test | Bot webhook and real consenting test delivery, correct /tonight, /stop, per-recipient send protection |
| 6 | Web UI | Mobile first; one decision card per location; timestamp, reason, source/uncertainty, failure states; actual backend not mock for live demo |
| 7 | Hardening/submission | Tests, public README and source attribution, under 3-minute YouTube demo; verify signed-out access; submit early by internal target |

## Gate 1 scope only
Create backend package with pure weather parsing, night feature extraction, data validation, and a local CLI.
- backend/__init__.py
- backend/common/__init__.py
- backend/common/settings.py
- backend/common/openmeteo.py
- backend/common/weather.py
- backend/seed/locations.json
- backend/tools/__init__.py
- backend/tools/fetch_forecast.py
- backend/tests/test_weather.py
- backend/tests/fixtures/ (small labelled synthetic or permitted recorded responses)
- data/forecast/ (local raw snapshots; not committed; no personal data)
Use argparse, urllib/request, json, datetime, math, unittest and pathlib; no pip dependencies. Inject fetch function for testability. A local command such as `py -3.12 -m backend.tools.fetch_forecast --location fatehpur-sikar` must show source, model, night_date, minimum temperature, same-hour dew point, data status and snapshot path. Add documented `--all` for six. Pass an explicit date option, reject incomplete forecast windows. Use `py -3.12 -m unittest discover -s backend/tests -v`. Do not write scoring, cloud resources, frontend, replay or bot in Gate 1.

## First demo beats
Problem and target user (20s); live decision and reasons (45s); opt-in alert (30s); replay and honest validation (35s); AWS actual execution evidence (30s); limitations and close (15s). Target ~2:55. If live weather is warm, show live low/uncertain and an explicitly labelled test/replay separately. Never claim a replay message was received by a real farmer.

## Cut order
Extra pages, long forecast strip, feedback, additional crop types, extra locations if truly needed, visual polish. Do not cut freshness/error handling, an actual AWS run, core message path, or evidence integrity.

## Gate 5B deployment guard
`template.yaml` retains `SchedulerState=DISABLED` and `TelegramDeliveryEnabled="false"` as safe defaults for new stacks. Before updating the running `pala-dev` stack (whose `SchedulerState` is `ENABLED`), run `py -3.12 -m backend.tools.build_sam` followed by `py -3.12 -m backend.tools.deploy_guard --stack-name pala-dev --region ap-southeast-2 --profile pala` to verify that `SchedulerState=ENABLED` is explicitly preserved, `TelegramDeliveryEnabled=false` remains enforced for initial Gate 5B deployment, and only `.aws-sam/build/template.yaml` is used with `--no-execute-changeset` change-set review.
