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


def _mark_unavailable(decision: dict[str, Any], reason: str) -> dict[str, Any]:
    updated = dict(decision)
    updated["decision_status"] = "UNAVAILABLE"
    updated["risk_band"] = "UNAVAILABLE"
    updated["score"] = None
    updated["alert_eligible"] = False
    updated["advisory"] = (
        "Forecast data is currently unavailable; do not treat as low risk. "
        "Check official local guidance."
    )
    reasons = list(updated.get("reasons") or [])
    if reason not in reasons:
        reasons.insert(0, reason)
    updated["reasons"] = reasons
    return updated


def _apply_live_read_freshness(
    decision: dict[str, Any],
    *,
    now_ist: datetime,
    data_mode: str,
) -> dict[str, Any]:
    """Enforce read-time freshness and reject malformed or future forecast timestamps."""
    if data_mode == "REPLAY":
        return decision
    if decision.get("decision_status") == "UNAVAILABLE":
        return decision

    raw_fetched = decision.get("fetched_at")
    if not isinstance(raw_fetched, str) or not raw_fetched.strip():
        return _mark_unavailable(decision, "Missing fetch timestamp (fetched_at) on persisted decision.")

    try:
        fetched_ist = parse_iso_timestamp_ist(raw_fetched, require_explicit_tz=True)
    except ValueError as exc:
        return _mark_unavailable(decision, f"Malformed fetch timestamp '{raw_fetched}': {exc}")

    age_seconds = (now_ist - fetched_ist).total_seconds()
    if age_seconds < 0:
        return _mark_unavailable(
            decision,
            f"Future fetch timestamp ({fetched_ist.isoformat()}) relative to read time ({now_ist.isoformat()}).",
        )

    if data_mode in ("LIVE", "TEST") and (
        decision.get("decision_status") == "STALE"
        or age_seconds > DEFAULT_SCORING_CONFIG.max_age_seconds
    ):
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

    updated = dict(decision)
    updated["forecast_age_seconds"] = round(age_seconds, 3)
    return updated


_PUBLIC_MODEL_FIELDS = (
    "model_id",
    "status",
    "score",
    "risk_band",
    "min_temp_c",
    "min_temp_at",
    "dew_point_at_min_temp_c",
    "mean_cloud_cover_pct",
    "wind_speed_at_min_temp_kmh",
    "unavailable_reason",
)


def _public_individual_models(raw_models: Any) -> dict[str, dict[str, Any]]:
    """Allowlist only public-safe per-model fields from persisted scoring results."""
    if not isinstance(raw_models, dict):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for model_id, entry in raw_models.items():
        if not isinstance(entry, dict):
            continue
        cleaned[str(model_id)] = {
            field: entry.get(field) for field in _PUBLIC_MODEL_FIELDS if field in entry
        }
    return cleaned


def _public_coldest_model(raw_coldest: Any) -> dict[str, Any] | None:
    if not isinstance(raw_coldest, dict):
        return None
    allowed = ("model_id", "min_temp_c", "min_temp_at", "score", "risk_band")
    return {field: raw_coldest.get(field) for field in allowed if field in raw_coldest}


def _public_source_provenance(decision: dict[str, Any]) -> tuple[str, str]:
    """Resolve honest persisted source attribution without fabrications."""
    raw_source = str(decision.get("source") or "").strip()
    explicit_prov = str(decision.get("source_provenance") or "").strip()
    reasons_text = " ".join(str(r) for r in (decision.get("reasons") or []))

    if "SYNTHETIC" in reasons_text.upper() or raw_source == "synthetic-test-fixture":
        return raw_source or "synthetic-test-fixture", "synthetic_fixture"
    if explicit_prov in ("actual_open_meteo", "synthetic_fixture", "unknown"):
        return raw_source or "unknown", explicit_prov
    if raw_source in ("open-meteo-forecast", "open-meteo-single-runs"):
        return raw_source, "actual_open_meteo"
    if raw_source:
        return raw_source, "unknown"
    return "unknown", "unknown"


def _public_decision_card(decision: dict[str, Any]) -> dict[str, Any]:
    """Return explicitly allowlisted public-safe fields matching ARCHITECTURE.md API contract."""
    data_mode = decision.get("data_mode")
    source_name, source_provenance = _public_source_provenance(decision)
    card: dict[str, Any] = {
        "location_id": decision.get("location_id"),
        "location_label": decision.get("location_label"),
        "night_date": decision.get("night_date"),
        "data_mode": data_mode,
        "decision_status": decision.get("decision_status"),
        "risk_band": decision.get("risk_band"),
        "score": decision.get("score"),
        "candidate_score": decision.get("candidate_score"),
        "min_model_temp_c": decision.get("min_model_temp_c"),
        "max_model_temp_c": decision.get("max_model_temp_c"),
        "model_spread_c": decision.get("model_spread_c"),
        "coldest_model": _public_coldest_model(decision.get("coldest_model")),
        "available_models": decision.get("available_models"),
        "missing_models": decision.get("missing_models"),
        "individual_models": _public_individual_models(decision.get("individual_models")),
        "reasons": decision.get("reasons"),
        "advisory": decision.get("advisory"),
        "fetched_at": decision.get("fetched_at"),
        "evaluated_at": decision.get("evaluated_at"),
        "forecast_age_seconds": decision.get("forecast_age_seconds"),
        "scoring_config_version": decision.get("scoring_config_version"),
        "source": source_name,
        "source_provenance": source_provenance,
    }
    if data_mode == "REPLAY":
        for replay_key in (
            "model_run_initialized_at",
            "forecast_availability_basis",
            "simulated_decision_at",
            "retrieved_at",
            "source_url",
        ):
            if replay_key in decision:
                card[replay_key] = decision.get(replay_key)
    return card


def _aggregate_read_status(cards: list[dict[str, Any]]) -> str:
    if not cards:
        return "pending"
    if any(c["decision_status"] == "STALE" for c in cards):
        return "stale"
    if all(c["decision_status"] == "UNAVAILABLE" for c in cards):
        return "error"
    return "ok"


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
                    {
                        "id": loc.id,
                        "label": loc.label,
                        "district": loc.district,
                        "state": loc.state,
                        "coordinate_source": loc.coordinate_source,
                    }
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
        return _json_response(
            200,
            {
                "night_date": night_date.isoformat(),
                "mode": raw_mode,
                "generated_at": now_ist.isoformat(),
                "status": _aggregate_read_status(decisions),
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
        single_status = _aggregate_read_status([checked])
        return _json_response(
            200,
            {
                "night_date": night_date.isoformat(),
                "mode": raw_mode,
                "generated_at": now_ist.isoformat(),
                "status": single_status,
                "decision": checked,
            },
        )

    return _json_response(404, {"status": "error", "error": f"Unknown route '{path}'."})


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint."""
    return handle_api(event, context)
