"""Historical replay engine using Open-Meteo Single Runs API (Gate 3).

Replay runs are strictly isolated from LIVE execution, preserve present-day
retrieval timestamps separately from simulated decision timestamps, label
archival release availability as an assumption unless proven, and are never
eligible for live alerts.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import time
from typing import Any
import urllib.parse

from backend.common.openmeteo import (
    ForecastFetchError,
    HttpGetFn,
    NowFn,
    OpenMeteoRequest,
    SleepFn,
    default_http_get,
    fetch_raw_forecast,
)
from backend.common.scoring import (
    DEFAULT_SCORING_CONFIG,
    ScoringConfig,
    evaluate_model_entries,
)
from backend.common.settings import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_SECONDS,
    DEFAULT_SNAPSHOT_DIR,
    DEFAULT_TIMEOUT_SECONDS,
    HOURLY_VARIABLES,
    IST_TZ,
    Location,
    REQUESTED_MODELS,
    TEMPERATURE_UNIT,
    TIMEZONE_NAME,
    WIND_SPEED_UNIT,
)
from backend.common.weather import (
    _extract_single_model,
    _parse_hourly_timestamps,
    build_night_window,
    format_night_label,
    parse_iso_timestamp_ist,
    resolve_night_date,
)

SINGLE_RUNS_API_URL = "https://single-runs-api.open-meteo.com/v1/forecast"
SINGLE_RUNS_SOURCE = "open-meteo-single-runs"
SUPPORTED_REPLAY_MODELS: tuple[str, ...] = REQUESTED_MODELS
SUPPORTED_RUN_CYCLES_UTC: tuple[int, ...] = (0, 6, 12, 18)
DEFAULT_MIN_RELEASE_MARGIN_HOURS = 6.0
REPLAY_SNAPSHOT_DIR = DEFAULT_SNAPSHOT_DIR / "replay"


def build_replay_night_slots(night_date: date) -> tuple[datetime, ...]:
    """Return the 14 UTC-aligned hourly slots strictly inside [D 18:00, D+1 08:00] IST.

    Open-Meteo Single Runs API outputs hourly steps on integer UTC hours (00:00Z, 01:00Z, ...),
    which map to :30 minutes in IST (UTC+05:30). Strictly inside D 18:00..D+1 08:00 IST,
    the valid slots are D 18:30+05:30 through D+1 07:30+05:30 (14 slots, zero daytime leakage).
    """
    window_start, window_end, _ = build_night_window(night_date)
    first_utc_aligned_ist = window_start + timedelta(minutes=30)
    slots: list[datetime] = []
    cursor = first_utc_aligned_ist
    while cursor <= window_end:
        slots.append(cursor)
        cursor += timedelta(hours=1)
    return tuple(slots)


def select_archived_run(
    simulated_decision_at: datetime,
    *,
    explicit_run_utc: datetime | None = None,
    min_release_margin_hours: float = DEFAULT_MIN_RELEASE_MARGIN_HOURS,
    allowed_cycles_utc: tuple[int, ...] = SUPPORTED_RUN_CYCLES_UTC,
) -> tuple[datetime, str]:
    """Select and validate an archived model run released before simulated_decision_at."""
    if simulated_decision_at.tzinfo is None or simulated_decision_at.utcoffset() is None:
        raise ValueError("simulated_decision_at must be timezone-aware.")
    if min_release_margin_hours < 0:
        raise ValueError("min_release_margin_hours must be non-negative.")

    decision_utc = simulated_decision_at.astimezone(timezone.utc)
    margin = timedelta(hours=min_release_margin_hours)

    if explicit_run_utc is not None:
        if explicit_run_utc.tzinfo is None or explicit_run_utc.utcoffset() is None:
            raise ValueError("explicit_run_utc must be timezone-aware.")
        run_utc = explicit_run_utc.astimezone(timezone.utc)
        if run_utc.minute != 0 or run_utc.second != 0 or run_utc.microsecond != 0:
            raise ValueError(f"Model run time must be on the hour: {run_utc.isoformat()}")
        if run_utc.hour not in allowed_cycles_utc:
            raise ValueError(
                f"Unsupported run cycle {run_utc.hour:02d}Z. Allowed cycles: {allowed_cycles_utc}"
            )
        if run_utc >= decision_utc:
            raise ValueError(
                f"Future forecast run rejected: run_init={run_utc.isoformat()} is not before "
                f"simulated_decision_at={decision_utc.isoformat()}."
            )
        assumed_available_utc = run_utc + margin
        if assumed_available_utc > decision_utc:
            raise ValueError(
                f"Forecast run {run_utc.isoformat()} rejected: assumed release time "
                f"({assumed_available_utc.isoformat()}, init+{min_release_margin_hours:.1f}h) "
                f"is after simulated_decision_at ({decision_utc.isoformat()})."
            )
    else:
        latest_allowed_init = decision_utc - margin
        candidate = latest_allowed_init.replace(minute=0, second=0, microsecond=0)
        while candidate.hour not in allowed_cycles_utc:
            candidate -= timedelta(hours=1)
        run_utc = candidate

    basis = (
        f"assumed_from_init_plus_margin_hours:{min_release_margin_hours:.1f}h "
        "(estimated global NWP release margin; Open-Meteo Single Runs API does not supply "
        "proven historical publication timestamps)"
    )
    return run_utc, basis


def build_single_run_request(
    *,
    location: Location,
    run_init_utc: datetime,
    models: tuple[str, ...] = SUPPORTED_REPLAY_MODELS,
    base_url: str = SINGLE_RUNS_API_URL,
) -> OpenMeteoRequest:
    """Build deterministic Open-Meteo Single Runs API request (without start_date/end_date)."""
    if not models:
        raise ValueError("At least one model ID is required.")
    if len(set(models)) != len(models):
        raise ValueError(f"Duplicate model IDs are not allowed: {list(models)}")
    if run_init_utc.tzinfo is None or run_init_utc.utcoffset() is None:
        raise ValueError("run_init_utc must be timezone-aware.")

    run_str = run_init_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00")
    params = {
        "latitude": f"{location.lat:.5f}",
        "longitude": f"{location.lon:.5f}",
        "hourly": ",".join(HOURLY_VARIABLES),
        "models": ",".join(models),
        "run": run_str,
        "temperature_unit": TEMPERATURE_UNIT,
        "wind_speed_unit": WIND_SPEED_UNIT,
        "timezone": TIMEZONE_NAME,
    }
    query = urllib.parse.urlencode(params)
    return OpenMeteoRequest(url=f"{base_url}?{query}", params=params)


def extract_replay_night_forecast(
    *,
    payload: Any,
    location_id: str,
    location_label: str,
    night_date: date,
    model_run_initialized_at: datetime,
    forecast_availability_basis: str,
    simulated_decision_at: datetime,
    retrieved_at: datetime,
    source_url: str,
    requested_models: tuple[str, ...] = SUPPORTED_REPLAY_MODELS,
) -> dict[str, Any]:
    """Validate Single Runs API payload and extract historical night features for REPLAY."""
    if not requested_models:
        raise ValueError("requested_models must not be empty.")
    if len(set(requested_models)) != len(requested_models):
        raise ValueError(f"Duplicate model IDs are not allowed: {list(requested_models)}")

    for label, dt in (
        ("model_run_initialized_at", model_run_initialized_at),
        ("simulated_decision_at", simulated_decision_at),
        ("retrieved_at", retrieved_at),
    ):
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError(f"{label} must be timezone-aware.")

    run_utc = model_run_initialized_at.astimezone(timezone.utc)
    decision_ist = simulated_decision_at.astimezone(IST_TZ)
    retrieved_ist = retrieved_at.astimezone(IST_TZ)

    window_start, window_end, _ = build_night_window(night_date)
    replay_slots = build_replay_night_slots(night_date)

    base_meta = {
        "location_id": location_id,
        "location_label": location_label,
        "night_date": night_date.isoformat(),
        "night_label": format_night_label(night_date),
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "window_slot_alignment": "utc_hourly_grid_inside_ist_night_14_slots",
        "expected_hours": len(replay_slots),
        "data_mode": "REPLAY",
        "source": SINGLE_RUNS_SOURCE,
        "source_url": source_url,
        "model_run_initialized_at": run_utc.isoformat(),
        "model_run_initialized_at_ist": run_utc.astimezone(IST_TZ).isoformat(),
        "forecast_availability_basis": forecast_availability_basis,
        "simulated_decision_at": decision_ist.isoformat(),
        "retrieved_at": retrieved_ist.isoformat(),
        "fetched_at": None,
        "issuance_time": run_utc.isoformat(),
        "requested_models": list(requested_models),
    }

    def _all_unavailable(reason: str) -> dict[str, Any]:
        models_out = {
            mid: {
                "model_id": mid,
                "status": "unavailable",
                "source": SINGLE_RUNS_SOURCE,
                "fetched_at": None,
                "issuance_time": run_utc.isoformat(),
                "missing_flags": [reason],
                "unavailable_reason": reason,
            }
            for mid in requested_models
        }
        return {
            **base_meta,
            "available_models": [],
            "unavailable_models": {m: reason for m in requested_models},
            "data_status": "unavailable",
            "error": reason,
            "models": models_out,
        }

    if run_utc >= decision_ist.astimezone(timezone.utc):
        return _all_unavailable("future_model_run_rejected")
    if decision_ist >= window_start:
        return _all_unavailable("simulated_decision_after_night_window_start")
    if not isinstance(payload, dict):
        return _all_unavailable("malformed_payload:not_an_object")
    if payload.get("error") is True:
        return _all_unavailable(f"api_error:{payload.get('reason') or 'api_error_flag'}")

    parsed_times, time_error = _parse_hourly_timestamps(payload)
    if time_error is not None or parsed_times is None:
        return _all_unavailable(time_error or "invalid_hourly_timestamps")

    hourly = payload["hourly"]
    hourly_units = payload.get("hourly_units")
    if not isinstance(hourly_units, dict):
        return _all_unavailable("missing_hourly_units")

    ts_to_index = {ts: idx for idx, ts in enumerate(parsed_times)}
    models_out: dict[str, dict[str, Any]] = {}
    available_models: list[str] = []
    unavailable_models: dict[str, str] = {}

    for model_id in requested_models:
        model_result = _extract_single_model(
            model_id=model_id,
            hourly=hourly,
            hourly_units=hourly_units,
            ts_to_index=ts_to_index,
            total_time_count=len(parsed_times),
            expected_slots=replay_slots,
            requested_models=requested_models,
            fetched_at_iso=retrieved_ist.isoformat(),
            source=SINGLE_RUNS_SOURCE,
            issuance_time_iso=run_utc.isoformat(),
        )
        # Preserve replay separation: historical fetched_at is not fabricated.
        model_result["fetched_at"] = None
        model_result["retrieved_at"] = retrieved_ist.isoformat()
        models_out[model_id] = model_result
        if model_result["status"] == "available":
            available_models.append(model_id)
        else:
            unavailable_models[model_id] = model_result["unavailable_reason"] or "unavailable"

    if len(available_models) == len(requested_models):
        data_status = "ok"
    elif available_models:
        data_status = "partial"
    else:
        data_status = "unavailable"

    return {
        **base_meta,
        "available_models": available_models,
        "unavailable_models": unavailable_models,
        "data_status": data_status,
        "error": None if available_models else "all_models_unavailable",
        "models": models_out,
    }


def score_replay_summary(
    replay_summary: dict[str, Any],
    *,
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> dict[str, Any]:
    """Score a validated REPLAY forecast summary separately from LIVE freshness/alerts."""
    if not isinstance(replay_summary, dict):
        raise ValueError("replay_summary must be a dictionary.")
    if replay_summary.get("data_mode") != "REPLAY":
        raise ValueError(
            f"score_replay_summary requires data_mode='REPLAY', got {replay_summary.get('data_mode')!r}."
        )

    sim_decision_at = parse_iso_timestamp_ist(
        str(replay_summary.get("simulated_decision_at") or ""),
        require_explicit_tz=True,
    )
    run_init = parse_iso_timestamp_ist(
        str(replay_summary.get("model_run_initialized_at") or ""),
        require_explicit_tz=True,
    )
    retrieved_at = parse_iso_timestamp_ist(
        str(replay_summary.get("retrieved_at") or ""),
        require_explicit_tz=True,
    )

    models_map = replay_summary.get("models") or {}
    requested = list(replay_summary.get("requested_models") or models_map.keys())
    forecast_data_status = str(replay_summary.get("data_status") or "unavailable")
    unavailable_reason = (
        f"Replay forecast unavailable: {replay_summary['error']}"
        if forecast_data_status == "unavailable" or replay_summary.get("error")
        else None
    )

    lead_hours = (sim_decision_at - run_init).total_seconds() / 3600.0
    extra_reasons = [
        f"Replay evaluated at simulated_decision_at={sim_decision_at.isoformat()} "
        f"using archived run {run_init.astimezone(timezone.utc).isoformat()} "
        f"(+{lead_hours:.1f}h after init; basis: {replay_summary.get('forecast_availability_basis')}).",
    ]

    decision = evaluate_model_entries(
        ordered_ids=requested,
        models_map=models_map,
        location_id=str(replay_summary.get("location_id") or ""),
        location_label=str(replay_summary.get("location_label") or ""),
        night_date=str(replay_summary.get("night_date") or ""),
        resolved_mode="REPLAY",
        forecast_data_status=forecast_data_status,
        evaluated_at_ist=sim_decision_at,
        fetched_at_value=None,
        age_seconds=None,
        stale=False,
        unavailable_reason=unavailable_reason,
        config=config,
        extra_reasons=extra_reasons,
        live_timing_valid=False,
    )
    decision["alert_eligible"] = False
    decision["model_run_initialized_at"] = replay_summary["model_run_initialized_at"]
    decision["forecast_availability_basis"] = replay_summary["forecast_availability_basis"]
    decision["simulated_decision_at"] = sim_decision_at.isoformat()
    decision["retrieved_at"] = retrieved_at.isoformat()
    decision["source_url"] = replay_summary.get("source_url")
    decision["window_slot_alignment"] = replay_summary.get("window_slot_alignment")
    return decision


def write_replay_snapshot(
    *,
    snapshot_dir: Path,
    location: Location,
    night_date: date,
    request: OpenMeteoRequest,
    model_run_initialized_at: datetime,
    forecast_availability_basis: str,
    simulated_decision_at: datetime,
    retrieved_at: datetime,
    raw_payload: Any,
    raw_error: str | None = None,
) -> Path:
    """Persist raw Single Runs replay response locally under data/forecast/replay/."""
    target_dir = snapshot_dir / night_date.isoformat()
    target_dir.mkdir(parents=True, exist_ok=True)
    run_slug = model_run_initialized_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")
    ret_slug = retrieved_at.astimezone(IST_TZ).strftime("%Y%m%dT%H%M%S_%f%z")
    base_name = f"REPLAY_{location.id}_{run_slug}_{ret_slug}"
    path = target_dir / f"{base_name}.json"
    suffix = 1
    while path.exists():
        path = target_dir / f"{base_name}_{suffix}.json"
        suffix += 1

    record = {
        "data_mode": "REPLAY",
        "source": SINGLE_RUNS_SOURCE,
        "source_url": request.url,
        "request_params": request.params,
        "location_id": location.id,
        "location_label": location.label,
        "night_date": night_date.isoformat(),
        "model_run_initialized_at": model_run_initialized_at.astimezone(timezone.utc).isoformat(),
        "forecast_availability_basis": forecast_availability_basis,
        "simulated_decision_at": simulated_decision_at.astimezone(IST_TZ).isoformat(),
        "retrieved_at": retrieved_at.astimezone(IST_TZ).isoformat(),
        "fetched_at": None,
        "error": raw_error,
        "raw_response": raw_payload,
    }
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def fetch_and_replay_location(
    *,
    location: Location,
    simulated_decision_at: datetime,
    night_date: date | None = None,
    explicit_run_utc: datetime | None = None,
    min_release_margin_hours: float = DEFAULT_MIN_RELEASE_MARGIN_HOURS,
    models: tuple[str, ...] = SUPPORTED_REPLAY_MODELS,
    http_get: HttpGetFn = default_http_get,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    sleep_fn: SleepFn = time.sleep,
    now_fn: NowFn = lambda: datetime.now(IST_TZ),
    snapshot_dir: Path | None = REPLAY_SNAPSHOT_DIR,
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> dict[str, Any]:
    """Run end-to-end historical replay fetch, validation, and scoring for one location."""
    if simulated_decision_at.tzinfo is None or simulated_decision_at.utcoffset() is None:
        raise ValueError("simulated_decision_at must be timezone-aware.")

    target_night = (
        night_date
        if night_date is not None
        else resolve_night_date(reference_dt=simulated_decision_at)
    )
    run_init_utc, availability_basis = select_archived_run(
        simulated_decision_at,
        explicit_run_utc=explicit_run_utc,
        min_release_margin_hours=min_release_margin_hours,
    )
    request = build_single_run_request(
        location=location,
        run_init_utc=run_init_utc,
        models=models,
    )

    raw_payload: Any = None
    fetch_error: str | None = None
    attempts = 0
    try:
        raw_payload, _, attempts = fetch_raw_forecast(
            request,
            http_get=http_get,
            timeout=timeout,
            max_retries=max_retries,
            backoff_seconds=backoff_seconds,
            sleep_fn=sleep_fn,
        )
    except ForecastFetchError as exc:
        fetch_error = str(exc)

    retrieved_at = now_fn()
    if retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None:
        retrieved_at = retrieved_at.replace(tzinfo=IST_TZ)

    snapshot_path: Path | None = None
    if snapshot_dir is not None:
        snapshot_path = write_replay_snapshot(
            snapshot_dir=snapshot_dir,
            location=location,
            night_date=target_night,
            request=request,
            model_run_initialized_at=run_init_utc,
            forecast_availability_basis=availability_basis,
            simulated_decision_at=simulated_decision_at,
            retrieved_at=retrieved_at,
            raw_payload=raw_payload,
            raw_error=fetch_error,
        )

    summary = extract_replay_night_forecast(
        payload=None if fetch_error else raw_payload,
        location_id=location.id,
        location_label=location.label,
        night_date=target_night,
        model_run_initialized_at=run_init_utc,
        forecast_availability_basis=availability_basis,
        simulated_decision_at=simulated_decision_at,
        retrieved_at=retrieved_at,
        source_url=request.url,
        requested_models=models,
    )
    if fetch_error is not None:
        summary["error"] = fetch_error
        summary["data_status"] = "unavailable"

    decision = score_replay_summary(summary, config=config)
    return {
        "summary": summary,
        "decision": decision,
        "attempts": attempts,
        "snapshot_path": str(snapshot_path) if snapshot_path is not None else None,
    }
