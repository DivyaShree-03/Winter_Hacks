"""Lambda handler for scoring persisted forecasts and conditionally updating DecisionsTable."""

from __future__ import annotations

from datetime import datetime
import json
import os
from typing import Any, Callable

from backend.aws.dynamo import ALLOWED_MODES, DynamoPersistenceStore, PersistenceStore, utc_version_stamp
from backend.common.replay import score_replay_summary
from backend.common.scoring import score_weather_summary
from backend.common.settings import IST_TZ, REQUESTED_MODELS
from backend.common.weather import parse_iso_date, parse_iso_timestamp_ist

InvokeAlertFn = Callable[[dict[str, Any]], None]


def _default_store_from_env() -> DynamoPersistenceStore:
    return DynamoPersistenceStore(
        locations_table_name=os.environ["LOCATIONS_TABLE"],
        forecasts_table_name=os.environ["FORECASTS_TABLE"],
        decisions_table_name=os.environ["DECISIONS_TABLE"],
    )


def _default_invoke_alert(function_name: str) -> InvokeAlertFn:
    def _invoke(payload: dict[str, Any]) -> None:
        import boto3  # Imported lazily in Lambda runtime.

        client = boto3.client("lambda")
        client.invoke(
            FunctionName=function_name,
            InvocationType="Event",
            Payload=json.dumps(payload).encode("utf-8"),
        )

    return _invoke


def _decision_version_for_summary(
    *,
    summary: dict[str, Any],
    logical_run_at: datetime | None,
    fallback_dt: datetime,
) -> tuple[str, bool]:
    """Compute monotonic UTC version stamp and whether overwriting a newer/existing decision is allowed.

    Ordering uses logical_run_at first when supplied (so late retries of an older logical
    run never overwrite a newer logical run), followed by forecast fetch time.
    Missing/malformed summaries without a valid fetch time never overwrite existing decisions.
    """
    raw_fetched = summary.get("fetched_at") or summary.get("retrieved_at")
    fetched_stamp: str | None = None
    if isinstance(raw_fetched, str) and raw_fetched.strip():
        try:
            fetched_dt = parse_iso_timestamp_ist(raw_fetched, require_explicit_tz=True)
            if fetched_dt <= fallback_dt:
                fetched_stamp = utc_version_stamp(fetched_dt)
        except ValueError:
            fetched_stamp = None

    if fetched_stamp is None:
        base_stamp = utc_version_stamp(logical_run_at) if logical_run_at is not None else utc_version_stamp(fallback_dt)
        return f"{base_stamp}|invalid_or_missing_fetch", False

    if logical_run_at is not None:
        return f"{utc_version_stamp(logical_run_at)}|{fetched_stamp}", True
    return f"{fetched_stamp}|{fetched_stamp}", True


def handle_score(
    event: dict[str, Any] | None,
    _context: Any = None,
    *,
    store: PersistenceStore | None = None,
    invoke_alert: InvokeAlertFn | None = None,
    delivery_enabled: bool | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
) -> dict[str, Any]:
    """Read persisted forecast snapshots for (night_date, mode, run_id) and persist decisions."""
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

    raw_logical = event.get("logical_run_at")
    logical_run_at: datetime | None = (
        parse_iso_timestamp_ist(str(raw_logical), require_explicit_tz=True)
        if isinstance(raw_logical, str) and raw_logical.strip()
        else None
    )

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
    alert_eligible_locations: list[str] = []

    for loc in locations:
        summary = active_store.get_forecast(
            location_id=loc.id,
            night_date=night_date.isoformat(),
            mode=mode,
            run_id=run_id,
        )
        missing_record = summary is None
        if summary is None:
            summary = {
                "location_id": loc.id,
                "location_label": loc.label,
                "night_date": night_date.isoformat(),
                "data_mode": mode,
                "data_status": "unavailable",
                "fetched_at": None,  # Never synthesize a fresh fetch timestamp for missing records.
                "error": f"missing_forecast_record:{night_date.isoformat()}#{mode}#{run_id}",
                "requested_models": list(REQUESTED_MODELS),
                "available_models": [],
                "models": {
                    mid: {"model_id": mid, "status": "unavailable", "unavailable_reason": "missing_forecast_record"}
                    for mid in REQUESTED_MODELS
                },
            }
        else:
            stored_mode = summary.get("data_mode")
            if stored_mode != mode:
                raise ValueError(
                    f"Stored forecast data_mode {stored_mode!r} does not match event mode {mode!r} "
                    f"for location '{loc.id}'."
                )

        if mode == "REPLAY":
            decision = score_replay_summary(summary)
        else:
            decision = score_weather_summary(summary, evaluated_at=eval_dt, data_mode=mode)

        if "source" in summary and summary.get("source"):
            decision["source"] = summary["source"]
        if "source_provenance" in summary and summary.get("source_provenance"):
            decision["source_provenance"] = summary["source_provenance"]
        elif missing_record:
            decision["source"] = "unknown"
            decision["source_provenance"] = "unknown"

        version_stamp, allow_overwrite = _decision_version_for_summary(
            summary=summary,
            logical_run_at=logical_run_at,
            fallback_dt=eval_dt,
        )
        if missing_record:
            # Missing forecast records must never overwrite an existing decision.
            allow_overwrite = False

        wrote = active_store.put_decision(
            run_id=run_id,
            decision_version=version_stamp,
            decision=decision,
            allow_overwrite=allow_overwrite,
        )
        statuses[loc.id] = f"{decision['decision_status']}/{decision['risk_band']}"
        if wrote:
            updated.append(loc.id)
        else:
            skipped_stale_or_duplicate.append(loc.id)

        # Re-read the authoritative persisted decision with strong consistency before alert dispatch:
        # allows same-run recovery after duplicate write rejection, while never dispatching superseded runs.
        auth_record = active_store.get_decision_record(
            night_date=night_date.isoformat(),
            location_id=loc.id,
            data_mode=mode,
        )
        if auth_record is not None and auth_record.get("run_id") == run_id:
            auth_dec = auth_record.get("decision") or {}
            not_yet_dispatched = (
                auth_record.get("alert_dispatched_run_id") != run_id
                or bool(event.get("force_alert"))
            )
            if (
                mode == "LIVE"
                and auth_dec.get("data_mode") == "LIVE"
                and auth_dec.get("alert_eligible") is True
                and not_yet_dispatched
            ):
                alert_eligible_locations.append(loc.id)

    alert_invoked = False
    is_delivery_enabled = (
        delivery_enabled
        if delivery_enabled is not None
        else os.environ.get("TELEGRAM_DELIVERY_ENABLED", "false").strip().lower() == "true"
    )
    if is_delivery_enabled and mode == "LIVE" and alert_eligible_locations:
        alert_payload = {
            "night_date": night_date.isoformat(),
            "mode": "LIVE",
            "run_id": run_id,
            "expected_decision_run_id": run_id,
            "location_ids": alert_eligible_locations,
        }
        invoker = invoke_alert
        if invoker is None:
            alert_fn_name = os.environ.get("ALERT_FUNCTION_NAME", "").strip()
            if score_fn_name := alert_fn_name:
                invoker = _default_invoke_alert(score_fn_name)
        if invoker is not None:
            invoker(alert_payload)
            alert_invoked = True
            dispatched_at = eval_dt.isoformat()
            for loc_id in alert_eligible_locations:
                active_store.mark_alert_dispatched(
                    night_date=night_date.isoformat(),
                    location_id=loc_id,
                    data_mode="LIVE",
                    run_id=run_id,
                    dispatched_at=dispatched_at,
                )

    return {
        "status": "ok",
        "night_date": night_date.isoformat(),
        "mode": mode,
        "run_id": run_id,
        "updated_count": len(updated),
        "skipped_count": len(skipped_stale_or_duplicate),
        "updated_locations": updated,
        "skipped_locations": skipped_stale_or_duplicate,
        "alert_eligible_locations": alert_eligible_locations,
        "alert_invoked": alert_invoked,
        "statuses": statuses,
    }


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint."""
    return handle_score(event, context)
