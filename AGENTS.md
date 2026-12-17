# Antigravity working rules

1. Read PROJECT.md, ARCHITECTURE.md, BUILD.md, TEST.md, CHANGE.md before any changes. They are the source of truth unless the owner approves an amendment. The draft scope needs owner review.
2. Only work on the requested phase. Plan briefly, list files you will edit, then implement and run acceptance tests. Do not proceed automatically.
3. Use Python 3.12 explicitly (`py -3.12` or approved exact interpreter path on Windows). Do not upgrade/remove installed Python 3.13, Node.js or npm. Use standard library unless approved. Make reproducible setup calls; pin other dependencies when introduced.
4. Do not introduce AWS services, build UI, create Telegram bot, configure AWS credentials, deploy, or incur costs without the owner's approval for that phase.
5. Treat forecasts and observations as evidence; never invent values, timestamps, model availability, test outputs or users. Mark fixtures TEST and historical data REPLAY. API outages and missing data must not become a low-risk decision or previous-night data.
6. Preserve the canonical night_date convention and units. Keep IO separate from deterministic calculations. Use small tests before adding features.
7. Protect credentials: never read/expose unrelated secrets, token or chat IDs in logs; never commit .env/.aws or service tokens. No destructive commands, blanket permissions, unapproved package installs, remote changes, force pushes or history rewrites.
8. On failures, show exact errors, actual command output and smallest safe fix. Do not hide failed tests. Record meaningful changes in CHANGE.md and document tradeoffs.
9. Make real, small commits only after tests pass; first check git status, staged diff and secret exposure. User approves each push. No fake history/backdating. Document AI assistance.
10. Report phase, new/changed files, test command, passed/failed/skipped counts, manual integration evidence, remaining issues and next step, then stop.
