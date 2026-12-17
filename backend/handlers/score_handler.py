"""Lambda handler for scoring persisted forecasts and conditionally updating DecisionsTable."""

from __future__ import annotations

from datetime import datetime
import os
from typing import Any, Callable

from backend.aws.dynamo import DynamoPersistenceStore, PersistenceStore, utc_version_stamp
from backend.common.replay import score_replay_summary
from backend.common.scoring import score_weather_summary
from backend.common.settings import IST_TZ, REQUESTED_MODELS
from backend.common.weather import parse_iso_date, parse_iso_timestamp_ist

ALLOWED_MODES = frozenset({"LIVE", "TEST", "REPLAY"})


def _default_store_from_env() -> DynamoPersistenceStore:
    return DynamoPersistenceStore(
        locations_table_name=os.environ["LOCATIONS_TABLE"],
        forecasts_table_name=os.environ["FORECASTS_TABLE"],
        decisions_table_name=os.environ["DECISIONS_TABLE"],
    )


def _decision_version_for_summary(summary: dict[str, Any], fallback_dt: datetime) -> str:
    """Derive monotonic UTC version stamp from forecast fetch time so older retries cannot overwrite newer runs."""
    raw_fetched = summary.get("fetched_at") or summary.get("retrieved_at")
    if isinstance(raw_fetched, str) and raw_fetched.strip():
        try:
            dt = parse_iso_timestamp_ist(raw_fetched, require_explicit_tz=True)
            return utc_version_stamp(dt)
        except ValueError:
            pass
    return utc_version_stamp(fallback_dt)


def handle_score(
    event: dict[str, Any] | None,
    _context: Any = None,
    *,
    store: PersistenceStore | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
) -> dict[str, Any]:
    """Read persisted forecast snapshots for (night_date, run_id) and persist decisions."""
    if not isinstance(event, dict):
        raise ValueError("Score event must be a JSON object with explicit night_date and run_id.")

    raw_night = event.get("night_date")
    raw_run_id = event.get("run_id")
    if not isinstance(raw_night, str) or not raw_night.strip():
        raise ValueError("Explicit 'night_date' is required for scoring handler.")
    if not isinstance(raw_run_id, str) or not raw_run_id.strip():
        raise ValueError("Explicit 'run_id' is required for scoring handler.")

    night_date = parse_iso_date(raw_night)
    run_id = raw_run_id.strip()
    mode = str(event.get("mode") or "LIVE").strip().upper()
    if mode not in ALLOWED_MODES:
        raise ValueError(f"Unsupported mode {mode!r}. Expected one of {sorted(ALLOWED_MODES)}.")

    eval_dt = now_fn()
    if eval_dt.tzinfo is None or eval_dt.utcoffset() is None:
        eval_dt = eval_dt.replace(tzinfo=IST_TZ)

    active_store = store or _default_store_from_env()
    all_locations = active_store.list_locations()
    filter_ids = event.get("location_ids")
    if filter_ids is not None:
        allowed = {str(item) for item in filter_ids}
        locations = [loc for loc in all_locations if loc.id in allowed]
    else:
        locations = all_locations

    updated: list[str] = []
    skipped_stale_or_duplicate: list[str] = []
    statuses: dict[str, str] = {}

    for loc in locations:
        summary = active_store.get_forecast(
            location_id=loc.id,
            night_date=night_date.isoformat(),
            run_id=run_id,
        )
        if summary is None:
            summary = {
                "location_id": loc.id,
                "location_label": loc.label,
                "night_date": night_date.isoformat(),
                "data_mode": mode,
                "data_status": "unavailable",
                "fetched_at": eval_dt.isoformat(),
                "error": f"missing_forecast_record:{night_date.isoformat()}#{run_id}",
                "requested_models": list(REQUESTED_MODELS),
                "available_models": [],
                "models": {
                    mid: {"model_id": mid, "status": "unavailable", "unavailable_reason": "missing_forecast_record"}
                    for mid in REQUESTED_MODELS
                },
            }

        if mode == "REPLAY" or summary.get("data_mode") == "REPLAY":
            decision = score_replay_summary(summary)
        else:
            decision = score_weather_summary(summary, evaluated_at=eval_dt, data_mode=mode)

        version_stamp = _decision_version_for_summary(summary, eval_dt)
        wrote = active_store.put_decision(
            run_id=run_id,
            decision_version=version_stamp,
            decision=decision,
        )
        statuses[loc.id] = f"{decision['decision_status']}/{decision['risk_band']}"
        if wrote:
            updated.append(loc.id)
        else:
            skipped_stale_or_duplicate.append(loc.id)

    return {
        "status": "ok",
        "night_date": night_date.isoformat(),
        "mode": mode,
        "run_id": run_id,
        "updated_count": len(updated),
        "skipped_count": len(skipped_stale_or_duplicate),
        "updated_locations": updated,
        "skipped_locations": skipped_stale_or_duplicate,
        "statuses": statuses,
    }


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint."""
    return handle_score(event, context)
