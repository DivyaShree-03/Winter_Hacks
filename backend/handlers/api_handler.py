"""Read-only API Lambda handler reading persisted decisions and locations from DynamoDB."""

from __future__ import annotations

from datetime import datetime
import json
import os
from typing import Any, Callable

from backend.aws.dynamo import DynamoPersistenceStore, PersistenceStore
from backend.common.scoring import DEFAULT_SCORING_CONFIG
from backend.common.settings import IST_TZ
from backend.common.weather import parse_iso_date, parse_iso_timestamp_ist, resolve_night_date


def _default_store_from_env() -> DynamoPersistenceStore:
    return DynamoPersistenceStore(
        locations_table_name=os.environ["LOCATIONS_TABLE"],
        forecasts_table_name=os.environ["FORECASTS_TABLE"],
        decisions_table_name=os.environ["DECISIONS_TABLE"],
    )


def _json_response(status_code: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False),
    }


def _extract_method_and_path(event: dict[str, Any]) -> tuple[str, str, dict[str, str]]:
    req_ctx = event.get("requestContext") or {}
    http_info = req_ctx.get("http") or {}
    method = str(
        http_info.get("method")
        or event.get("httpMethod")
        or "GET"
    ).upper()
    path = str(
        event.get("rawPath")
        or event.get("path")
        or event.get("route")
        or "/health"
    )
    query = event.get("queryStringParameters") or {}
    if not isinstance(query, dict):
        query = {}
    return method, path, {str(k): str(v) for k, v in query.items() if v is not None}


def _apply_live_read_freshness(
    decision: dict[str, Any],
    *,
    now_ist: datetime,
    data_mode: str,
) -> dict[str, Any]:
    """Ensure stale persisted LIVE decisions never masquerade as fresh or low risk on read."""
    if data_mode != "LIVE":
        return decision
    if decision.get("decision_status") in ("STALE", "UNAVAILABLE"):
        return decision
    raw_fetched = decision.get("fetched_at")
    try:
        fetched_ist = parse_iso_timestamp_ist(str(raw_fetched or ""), require_explicit_tz=True)
    except ValueError:
        updated = dict(decision)
        updated["decision_status"] = "UNAVAILABLE"
        updated["risk_band"] = "UNAVAILABLE"
        updated["score"] = None
        updated["alert_eligible"] = False
        return updated

    age_seconds = (now_ist - fetched_ist).total_seconds()
    if age_seconds > DEFAULT_SCORING_CONFIG.max_age_seconds:
        updated = dict(decision)
        updated["decision_status"] = "STALE"
        updated["risk_band"] = "STALE"
        updated["score"] = None
        updated["alert_eligible"] = False
        updated["forecast_age_seconds"] = round(age_seconds, 3)
        updated["advisory"] = (
            "Forecast data is older than 6 hours (stale); refresh forecast before making decisions. "
            "Check official local guidance."
        )
        return updated
    return decision


def _public_decision_card(decision: dict[str, Any]) -> dict[str, Any]:
    """Return public-safe fields matching ARCHITECTURE.md API contract."""
    return {
        "location_id": decision.get("location_id"),
        "location_label": decision.get("location_label"),
        "night_date": decision.get("night_date"),
        "data_mode": decision.get("data_mode"),
        "decision_status": decision.get("decision_status"),
        "risk_band": decision.get("risk_band"),
        "score": decision.get("score"),
        "candidate_score": decision.get("candidate_score"),
        "model_spread_c": decision.get("model_spread_c"),
        "available_models": decision.get("available_models"),
        "missing_models": decision.get("missing_models"),
        "reasons": decision.get("reasons"),
        "advisory": decision.get("advisory"),
        "fetched_at": decision.get("fetched_at"),
        "evaluated_at": decision.get("evaluated_at"),
    }


def handle_api(
    event: dict[str, Any] | None,
    _context: Any = None,
    *,
    store: PersistenceStore | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
) -> dict[str, Any]:
    """Handle read-only decision/location/health queries from DynamoDB only."""
    payload = event if isinstance(event, dict) else {}
    method, path, query = _extract_method_and_path(payload)
    if method != "GET":
        return _json_response(405, {"status": "error", "error": "Method not allowed; read-only API."})

    now_ist = now_fn()
    if now_ist.tzinfo is None or now_ist.utcoffset() is None:
        now_ist = now_ist.replace(tzinfo=IST_TZ)

    if path == "/health":
        return _json_response(
            200,
            {
                "status": "ok",
                "service": "pala-read-api",
                "timestamp": now_ist.isoformat(),
            },
        )

    active_store = store or _default_store_from_env()

    if path == "/locations":
        locs = active_store.list_locations()
        return _json_response(
            200,
            {
                "status": "ok",
                "locations": [
                    {"id": loc.id, "label": loc.label, "district": loc.district, "state": loc.state}
                    for loc in locs
                ],
            },
        )

    raw_mode = query.get("mode", "LIVE").upper()
    if raw_mode not in ("LIVE", "TEST", "REPLAY"):
        return _json_response(400, {"status": "error", "error": f"Invalid mode '{raw_mode}'."})

    raw_date = query.get("night_date")
    try:
        night_date = (
            parse_iso_date(raw_date)
            if raw_date is not None
            else resolve_night_date(reference_dt=now_ist)
        )
    except ValueError as exc:
        return _json_response(400, {"status": "error", "error": str(exc)})

    if path == "/decisions":
        decisions_raw = active_store.query_decisions_for_night(
            night_date=night_date.isoformat(),
            data_mode=raw_mode,
        )
        decisions = [
            _public_decision_card(
                _apply_live_read_freshness(d, now_ist=now_ist, data_mode=raw_mode)
            )
            for d in decisions_raw
        ]
        if not decisions:
            overall_status = "pending"
        elif any(d["decision_status"] == "STALE" for d in decisions):
            overall_status = "stale"
        elif all(d["decision_status"] == "UNAVAILABLE" for d in decisions):
            overall_status = "error"
        else:
            overall_status = "ok"

        return _json_response(
            200,
            {
                "night_date": night_date.isoformat(),
                "mode": raw_mode,
                "generated_at": now_ist.isoformat(),
                "status": overall_status,
                "decisions": decisions,
            },
        )

    if path.startswith("/location/"):
        slug = path[len("/location/") :].strip("/")
        if not slug:
            return _json_response(400, {"status": "error", "error": "Location slug is required."})
        valid_ids = {loc.id for loc in active_store.list_locations()}
        if slug not in valid_ids:
            return _json_response(404, {"status": "error", "error": f"Unknown location '{slug}'."})
        dec = active_store.get_decision(
            night_date=night_date.isoformat(),
            location_id=slug,
            data_mode=raw_mode,
        )
        if dec is None:
            return _json_response(
                200,
                {
                    "night_date": night_date.isoformat(),
                    "mode": raw_mode,
                    "generated_at": now_ist.isoformat(),
                    "status": "pending",
                    "decision": None,
                },
            )
        checked = _public_decision_card(
            _apply_live_read_freshness(dec, now_ist=now_ist, data_mode=raw_mode)
        )
        return _json_response(
            200,
            {
                "night_date": night_date.isoformat(),
                "mode": raw_mode,
                "generated_at": now_ist.isoformat(),
                "status": "stale" if checked["decision_status"] == "STALE" else "ok",
                "decision": checked,
            },
        )

    return _json_response(404, {"status": "error", "error": f"Unknown route '{path}'."})


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint."""
    return handle_api(event, context)
