"""Lambda handler for fetching Open-Meteo forecasts and persisting snapshots to DynamoDB."""

from __future__ import annotations

from datetime import datetime
import json
import os
from typing import Any, Callable

from backend.aws.dynamo import DynamoPersistenceStore, PersistenceStore, build_deterministic_run_id
from backend.common.openmeteo import HttpGetFn, default_http_get, fetch_and_extract_location
from backend.common.settings import IST_TZ
from backend.common.weather import parse_iso_timestamp_ist, resolve_night_date

InvokeScoreFn = Callable[[dict[str, Any]], None]


def _default_store_from_env() -> DynamoPersistenceStore:
    return DynamoPersistenceStore(
        locations_table_name=os.environ["LOCATIONS_TABLE"],
        forecasts_table_name=os.environ["FORECASTS_TABLE"],
        decisions_table_name=os.environ["DECISIONS_TABLE"],
    )


def _default_invoke_score(function_name: str) -> InvokeScoreFn:
    def _invoke(payload: dict[str, Any]) -> None:
        import boto3  # Imported lazily in Lambda runtime.

        client = boto3.client("lambda")
        client.invoke(
            FunctionName=function_name,
            InvocationType="Event",
            Payload=json.dumps(payload).encode("utf-8"),
        )

    return _invoke


def _resolve_logical_run_at(payload: dict[str, Any], fallback_now_ist: datetime) -> tuple[datetime, bool]:
    """Extract stable logical run timestamp from scheduler/event payload when supplied."""
    for key in ("logical_run_at", "scheduled_time", "time"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip() and not raw.strip().startswith("<"):
            return parse_iso_timestamp_ist(raw.strip(), require_explicit_tz=True), True
    return fallback_now_ist, False


def handle_fetch(
    event: dict[str, Any] | None,
    _context: Any = None,
    *,
    store: PersistenceStore | None = None,
    http_get: HttpGetFn = default_http_get,
    invoke_score: InvokeScoreFn | None = None,
    delivery_enabled: bool | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
) -> dict[str, Any]:
    """Fetch Open-Meteo forecasts without local disk writes and persist to ForecastsTable."""
    payload = event if isinstance(event, dict) else {}
    mode = str(payload.get("mode") or "LIVE").strip().upper()
    if mode not in ("LIVE", "TEST"):
        raise ValueError(f"Fetch handler only supports LIVE or TEST mode, got {mode!r}.")

    now_ist = now_fn()
    if now_ist.tzinfo is None or now_ist.utcoffset() is None:
        now_ist = now_ist.replace(tzinfo=IST_TZ)

    logical_run_at, has_explicit_logical = _resolve_logical_run_at(payload, now_ist)
    night_date = resolve_night_date(
        night_date=payload.get("night_date"),
        reference_dt=logical_run_at,
    )
    run_id = build_deterministic_run_id(
        mode=mode,
        night_date=night_date,
        reference_dt=logical_run_at,
        explicit_run_id=payload.get("run_id") or payload.get("id"),
        logical_run_at=logical_run_at if has_explicit_logical else None,
    )

    active_store = store or _default_store_from_env()
    all_locations = active_store.list_locations()
    filter_ids = payload.get("location_ids")
    if filter_ids is not None:
        allowed = {str(item) for item in filter_ids}
        locations = [loc for loc in all_locations if loc.id in allowed]
        if not locations:
            raise ValueError(f"No matching locations for filter: {sorted(allowed)}")
    else:
        locations = all_locations

    persisted_locations: list[str] = []
    existing_locations: list[str] = []
    unavailable_locations: list[str] = []

    for loc in locations:
        existing_summary = active_store.get_forecast(
            location_id=loc.id,
            night_date=night_date.isoformat(),
            mode=mode,
            run_id=run_id,
        )
        if existing_summary is not None:
            existing_locations.append(loc.id)
            if existing_summary.get("data_status") == "unavailable":
                unavailable_locations.append(loc.id)
            continue

        summary = fetch_and_extract_location(
            location=loc,
            night_date=night_date,
            http_get=http_get,
            now_fn=now_fn,
            snapshot_dir=None,  # No local forecast file writes inside Lambda.
            data_mode=mode,
        )
        wrote = active_store.put_forecast(mode=mode, run_id=run_id, summary=summary)
        if wrote:
            persisted_locations.append(loc.id)
        else:
            existing_locations.append(loc.id)
        if summary.get("data_status") == "unavailable":
            unavailable_locations.append(loc.id)

    is_delivery_enabled = (
        delivery_enabled
        if delivery_enabled is not None
        else os.environ.get("TELEGRAM_DELIVERY_ENABLED", "false").strip().lower() == "true"
    )

    # Retry recovery: invoke scoring if forecasts were persisted now OR if prior forecasts
    # lack a decision for this run_id OR an eligible LIVE alert dispatch has not completed.
    needs_scoring = bool(persisted_locations) or bool(payload.get("force_score"))
    if not needs_scoring and existing_locations:
        for loc in locations:
            dec_record = active_store.get_decision_record(
                night_date=night_date.isoformat(),
                location_id=loc.id,
                data_mode=mode,
            )
            if dec_record is None or dec_record.get("run_id") != run_id:
                needs_scoring = True
                break
            if is_delivery_enabled and mode == "LIVE":
                dec_payload = dec_record.get("decision") or {}
                is_alert_eligible = (
                    dec_record.get("alert_eligible") is True
                    or dec_payload.get("alert_eligible") is True
                )
                if is_alert_eligible and dec_record.get("alert_dispatched_run_id") != run_id:
                    needs_scoring = True
                    break

    score_invoked = False
    if needs_scoring:
        score_payload = {
            "night_date": night_date.isoformat(),
            "mode": mode,
            "run_id": run_id,
            "logical_run_at": logical_run_at.isoformat(),
            "location_ids": [loc.id for loc in locations],
        }
        invoker = invoke_score
        if invoker is None:
            score_fn_name = os.environ.get("SCORE_FUNCTION_NAME", "").strip()
            if score_fn_name:
                invoker = _default_invoke_score(score_fn_name)
        if invoker is not None:
            invoker(score_payload)
            score_invoked = True

    return {
        "status": "ok",
        "night_date": night_date.isoformat(),
        "mode": mode,
        "run_id": run_id,
        "logical_run_at": logical_run_at.isoformat(),
        "persisted_count": len(persisted_locations),
        "duplicate_count": len(existing_locations),
        "unavailable_count": len(unavailable_locations),
        "persisted_locations": persisted_locations,
        "duplicate_locations": existing_locations,
        "unavailable_locations": unavailable_locations,
        "score_invoked": score_invoked,
    }


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint."""
    return handle_fetch(event, context)
