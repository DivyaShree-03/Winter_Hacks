"""Deterministic, explainable provisional frost-risk decision engine (Gate 2).

All scoring constants and thresholds in this module are provisional, uncalibrated
assumptions inherited from the Pala baseline specification. Risk indices are
heuristic decision-support indices (0-100), not frost probabilities, and canopy
temperature estimates are uncalibrated assumptions, not physical measurements.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import math
import statistics
from typing import Any

from backend.common.settings import IST_TZ, REQUESTED_MODELS
from backend.common.weather import (
    build_night_window,
    parse_iso_date,
    parse_iso_timestamp_ist,
    resolve_night_date,
)

ALLOWED_DATA_MODES = frozenset({"LIVE", "TEST", "REPLAY"})


@dataclass(frozen=True)
class ScoringConfig:
    """Versioned, configurable parameters for provisional frost-risk scoring."""

    version: str = "v1-provisional-baseline"
    canopy_offset_c: float = 2.5
    cold_upper_c: float = 3.0
    cold_range_c: float = 5.0
    dry_divisor_c: float = 5.0
    clear_threshold_pct: float = 60.0
    base_modifier: float = 0.70
    dry_weight: float = 0.20
    clear_weight: float = 0.10
    wind_calm_max_kmh: float = 2.0
    wind_calm_adj: float = 4.0
    wind_light_max_kmh: float = 10.0
    wind_light_adj: float = 8.0
    wind_moderate_max_kmh: float = 18.0
    wind_moderate_adj: float = 0.0
    wind_high_adj: float = -10.0
    elevated_min_score: float = 70.0
    watch_min_score: float = 45.0
    low_min_score: float = 20.0
    max_age_seconds: float = 6.0 * 3600.0
    min_valid_models: int = 2
    max_model_spread_c: float = 3.0
    required_agreement_models: tuple[str, ...] = REQUESTED_MODELS


DEFAULT_SCORING_CONFIG = ScoringConfig()


def clamp(value: float, low: float, high: float) -> float:
    """Clamp value to the inclusive [low, high] interval."""
    return max(low, min(high, value))


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def wind_adjustment(
    wind_speed_kmh: float,
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> float:
    """Return provisional wind adjustment based on wind speed at coldest hour."""
    if wind_speed_kmh < config.wind_calm_max_kmh:
        return config.wind_calm_adj
    if wind_speed_kmh <= config.wind_light_max_kmh:
        return config.wind_light_adj
    if wind_speed_kmh <= config.wind_moderate_max_kmh:
        return config.wind_moderate_adj
    return config.wind_high_adj


def classify_risk_band(
    score: float,
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> str:
    """Classify an unrounded risk index (0-100) into a provisional risk band."""
    if score >= config.elevated_min_score:
        return "ELEVATED"
    if score >= config.watch_min_score:
        return "WATCH"
    if score >= config.low_min_score:
        return "LOW"
    return "MINIMAL"


def score_single_model(
    model_features: dict[str, Any],
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> dict[str, Any]:
    """Compute provisional frost-risk index and feature components for one model."""
    model_id = str(model_features.get("model_id") or "")
    if model_features.get("status") != "available":
        return {
            "model_id": model_id,
            "status": "unavailable",
            "score": None,
            "risk_band": "UNAVAILABLE",
            "min_temp_c": None,
            "min_temp_at": None,
            "dew_point_at_min_temp_c": None,
            "mean_cloud_cover_pct": None,
            "wind_speed_at_min_temp_kmh": None,
            "canopy_estimate_c": None,
            "components": None,
            "unavailable_reason": model_features.get("unavailable_reason") or "unavailable",
        }

    required_fields = (
        "min_temp_c",
        "dew_point_at_min_temp_c",
        "mean_cloud_cover_pct",
        "wind_speed_at_min_temp_kmh",
    )
    for field in required_fields:
        if not _is_finite_number(model_features.get(field)):
            return {
                "model_id": model_id,
                "status": "unavailable",
                "score": None,
                "risk_band": "UNAVAILABLE",
                "min_temp_c": None,
                "min_temp_at": model_features.get("min_temp_at"),
                "dew_point_at_min_temp_c": None,
                "mean_cloud_cover_pct": None,
                "wind_speed_at_min_temp_kmh": None,
                "canopy_estimate_c": None,
                "components": None,
                "unavailable_reason": f"missing_or_invalid_feature:{field}",
            }

    min_temp_c = float(model_features["min_temp_c"])
    dew_point_c = float(model_features["dew_point_at_min_temp_c"])
    mean_cloud_pct = float(model_features["mean_cloud_cover_pct"])
    wind_kmh = float(model_features["wind_speed_at_min_temp_kmh"])

    # Uncalibrated provisional canopy temperature assumption; not a measurement.
    canopy_estimate_c = min_temp_c - config.canopy_offset_c
    cold = clamp((config.cold_upper_c - canopy_estimate_c) / config.cold_range_c, 0.0, 1.0)
    dry = clamp(-dew_point_c / config.dry_divisor_c, 0.0, 1.0)
    clear = clamp((config.clear_threshold_pct - mean_cloud_pct) / config.clear_threshold_pct, 0.0, 1.0)
    modifier = config.base_modifier + config.dry_weight * dry + config.clear_weight * clear
    wind_adj = wind_adjustment(wind_kmh, config)

    if cold == 0.0:
        score = 0.0
    else:
        score = clamp(100.0 * cold * modifier + wind_adj, 0.0, 100.0)

    band = classify_risk_band(score, config)
    return {
        "model_id": model_id,
        "status": "available",
        "score": score,
        "risk_band": band,
        "min_temp_c": min_temp_c,
        "min_temp_at": model_features.get("min_temp_at"),
        "dew_point_at_min_temp_c": dew_point_c,
        "mean_cloud_cover_pct": mean_cloud_pct,
        "wind_speed_at_min_temp_kmh": wind_kmh,
        "canopy_estimate_c": canopy_estimate_c,
        "components": {
            "cold": cold,
            "dry": dry,
            "clear": clear,
            "modifier": modifier,
            "wind_adjustment": wind_adj,
        },
        "unavailable_reason": None,
    }


def _normalize_models_map(summary: dict[str, Any]) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Validate model uniqueness and return ordered model IDs and map."""
    raw_models = summary.get("models")
    requested = summary.get("requested_models")
    available = summary.get("available_models")

    if requested is not None:
        if not isinstance(requested, list):
            raise ValueError("requested_models must be a list when provided.")
        if len(set(requested)) != len(requested):
            raise ValueError(f"Duplicate model IDs in requested_models: {requested}")

    if available is not None:
        if not isinstance(available, list):
            raise ValueError("available_models must be a list when provided.")
        if len(set(available)) != len(available):
            raise ValueError(f"Duplicate model IDs in available_models: {available}")

    models_map: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []

    if isinstance(raw_models, list):
        for entry in raw_models:
            if not isinstance(entry, dict) or not entry.get("model_id"):
                raise ValueError("Each model entry must be a dict with model_id.")
            mid = str(entry["model_id"])
            if mid in models_map:
                raise ValueError(f"Duplicate model ID in models list: '{mid}'")
            models_map[mid] = entry
            ordered_ids.append(mid)
    elif isinstance(raw_models, dict):
        for key, entry in raw_models.items():
            if not isinstance(entry, dict):
                raise ValueError(f"Model entry for '{key}' must be a dict.")
            entry_id = str(entry.get("model_id") or key)
            if entry_id != key:
                raise ValueError(f"Model key '{key}' does not match model_id '{entry_id}'.")
            if entry_id in models_map:
                raise ValueError(f"Duplicate model ID: '{entry_id}'")
            models_map[entry_id] = entry
            ordered_ids.append(entry_id)
    elif raw_models is not None:
        raise ValueError("summary['models'] must be a mapping or list of model dicts.")

    if requested is not None:
        ordered_ids = list(requested) + [m for m in ordered_ids if m not in requested]

    return ordered_ids, models_map


def _build_advisory(
    *,
    decision_status: str,
    risk_band: str,
    location_label: str,
    has_band_conflict: bool,
    spread_exceeded: bool,
) -> str:
    """Return conservative advisory wording aligned with PROJECT.md."""
    if decision_status == "UNAVAILABLE":
        return (
            "Forecast data is currently unavailable; do not treat as low risk. "
            "Check official local guidance."
        )
    if decision_status == "STALE":
        return (
            "Forecast data is older than 6 hours (stale); refresh forecast before making decisions. "
            "Check official local guidance."
        )
    if decision_status == "UNCERTAIN":
        if has_band_conflict or spread_exceeded:
            return "Forecasts disagree; check official local guidance."
        return "Insufficient valid model agreement in available forecasts; check official local guidance."
    if risk_band == "ELEVATED":
        return (
            f"Elevated frost risk tonight in {location_label}. "
            "Check your local agricultural advisory and prepare accordingly."
        )
    if risk_band == "WATCH":
        return (
            f"Frost-watch conditions in available forecast for {location_label}; "
            "conditions can change. Check your local agricultural advisory."
        )
    return "Lower frost risk in the available forecast; conditions can change."


def _config_snapshot(config: ScoringConfig) -> dict[str, Any]:
    data = asdict(config)
    data["required_agreement_models"] = list(config.required_agreement_models)
    data["disclaimer"] = (
        "Provisional uncalibrated heuristic baseline; score is a 0-100 index (not a probability) "
        "and canopy estimate is an assumption (not measured)."
    )
    return data


def _resolve_safe_data_mode(
    original_mode: Any,
    override_mode: str | None,
) -> tuple[str, list[str]]:
    """Resolve data_mode safely without allowing TEST/REPLAY/missing/unknown promotion to LIVE."""
    notes: list[str] = []
    if override_mode is not None and override_mode not in ALLOWED_DATA_MODES:
        raise ValueError(
            f"Invalid data_mode '{override_mode}'. Expected one of {sorted(ALLOWED_DATA_MODES)}."
        )

    if original_mode is None or (isinstance(original_mode, str) and not original_mode.strip()):
        if override_mode == "LIVE":
            raise ValueError(
                "Missing original data_mode cannot be promoted to LIVE."
            )
        if override_mode is not None:
            return override_mode, notes
        notes.append("Original data_mode was missing; defaulted safely to TEST.")
        return "TEST", notes

    if not isinstance(original_mode, str) or original_mode not in ALLOWED_DATA_MODES:
        if override_mode == "LIVE":
            raise ValueError(
                f"Unknown original data_mode '{original_mode}' cannot be promoted to LIVE."
            )
        raise ValueError(
            f"Invalid original data_mode '{original_mode}'. Expected one of {sorted(ALLOWED_DATA_MODES)}."
        )

    if override_mode is None or override_mode == original_mode:
        return original_mode, notes

    if original_mode in ("TEST", "REPLAY") and override_mode == "LIVE":
        raise ValueError(
            f"Cannot promote {original_mode} data_mode to LIVE."
        )
    if original_mode in ("TEST", "REPLAY") and override_mode != original_mode:
        raise ValueError(
            f"Cannot change {original_mode} data_mode to {override_mode}."
        )
    # Only LIVE -> TEST or LIVE -> REPLAY downgrade is permitted when explicitly overridden.
    return override_mode, notes


def evaluate_model_entries(
    *,
    ordered_ids: list[str],
    models_map: dict[str, dict[str, Any]],
    location_id: str,
    location_label: str,
    night_date: str,
    resolved_mode: str,
    forecast_data_status: str,
    evaluated_at_ist: datetime,
    fetched_at_value: Any,
    age_seconds: float | None,
    stale: bool,
    unavailable_reason: str | None,
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
    extra_reasons: list[str] | None = None,
    live_timing_valid: bool = False,
) -> dict[str, Any]:
    """Shared deterministic model aggregation, uncertainty rules, and decision builder."""
    individual_models: dict[str, dict[str, Any]] = {}
    valid_entries: list[dict[str, Any]] = []
    missing_models: dict[str, str] = {}

    for model_id in ordered_ids:
        raw_entry = models_map.get(model_id)
        if raw_entry is None:
            scored = {
                "model_id": model_id,
                "status": "unavailable",
                "score": None,
                "risk_band": "UNAVAILABLE",
                "min_temp_c": None,
                "min_temp_at": None,
                "dew_point_at_min_temp_c": None,
                "mean_cloud_cover_pct": None,
                "wind_speed_at_min_temp_kmh": None,
                "canopy_estimate_c": None,
                "components": None,
                "unavailable_reason": "missing_from_models",
            }
        else:
            scored = score_single_model(raw_entry, config)
        individual_models[model_id] = scored
        if scored["status"] == "available":
            valid_entries.append(scored)
        else:
            missing_models[model_id] = str(scored.get("unavailable_reason") or "unavailable")

    available_models = [entry["model_id"] for entry in valid_entries]

    candidate_score: float | None = None
    coldest_model: dict[str, Any] | None = None
    min_model_temp_c: float | None = None
    max_model_temp_c: float | None = None
    model_spread_c: float | None = None
    model_bands: dict[str, str] = {entry["model_id"]: entry["risk_band"] for entry in valid_entries}

    if valid_entries:
        scores = [float(entry["score"]) for entry in valid_entries]
        candidate_score = float(statistics.median(scores))
        temps = [float(entry["min_temp_c"]) for entry in valid_entries]
        min_model_temp_c = min(temps)
        max_model_temp_c = max(temps)
        model_spread_c = round(max_model_temp_c - min_model_temp_c, 4)
        coldest_entry = min(valid_entries, key=lambda item: float(item["min_temp_c"]))
        coldest_model = {
            "model_id": coldest_entry["model_id"],
            "min_temp_c": coldest_entry["min_temp_c"],
            "min_temp_at": coldest_entry["min_temp_at"],
            "score": coldest_entry["score"],
            "risk_band": coldest_entry["risk_band"],
        }

    spread_exceeded = model_spread_c is not None and model_spread_c > config.max_model_spread_c
    unique_bands = {entry["risk_band"] for entry in valid_entries}
    band_conflict = len(unique_bands) > 1
    reasons: list[str] = list(extra_reasons or [])

    if unavailable_reason is not None:
        decision_status = "UNAVAILABLE"
        risk_band = "UNAVAILABLE"
        final_score: float | None = None
        candidate_out: float | None = None
        reasons.append(unavailable_reason)
    elif not valid_entries:
        decision_status = "UNAVAILABLE"
        risk_band = "UNAVAILABLE"
        final_score = None
        candidate_out = None
        reasons.append("No valid weather models available for evaluation.")
    elif stale:
        decision_status = "STALE"
        risk_band = "STALE"
        final_score = None
        candidate_out = candidate_score
        age_hours = (age_seconds or 0.0) / 3600.0
        reasons.append(
            f"Forecast is {age_hours:.2f} hours old (exceeds 6.0-hour freshness limit)."
        )
    elif len(valid_entries) < config.min_valid_models:
        decision_status = "UNCERTAIN"
        risk_band = "UNCERTAIN"
        final_score = None
        candidate_out = candidate_score
        reasons.append(
            f"Only {len(valid_entries)} valid model(s) available ({available_models[0]}); "
            f"at least {config.min_valid_models} required for confident classification."
        )
    elif spread_exceeded:
        decision_status = "UNCERTAIN"
        risk_band = "UNCERTAIN"
        final_score = None
        candidate_out = candidate_score
        reasons.append(
            f"Model minimum temperature spread is {model_spread_c:.1f}°C "
            f"({min_model_temp_c:.1f}°C to {max_model_temp_c:.1f}°C), exceeding "
            f"{config.max_model_spread_c:.1f}°C threshold."
        )
        if band_conflict:
            band_desc = ", ".join(f"{mid}={b}" for mid, b in model_bands.items())
            reasons.append(f"Model risk bands disagree: {band_desc}.")
    elif band_conflict:
        decision_status = "UNCERTAIN"
        risk_band = "UNCERTAIN"
        final_score = None
        candidate_out = candidate_score
        band_desc = ", ".join(f"{mid}={b}" for mid, b in model_bands.items())
        reasons.append(
            f"Model temperature spread is {model_spread_c:.1f}°C, but model risk bands conflict "
            f"({band_desc})."
        )
    else:
        decision_status = "OK"
        final_score = candidate_score
        candidate_out = candidate_score
        risk_band = classify_risk_band(final_score, config)
        reasons.append(
            f"All {len(valid_entries)} valid models agree on {risk_band} band "
            f"(median candidate index {final_score:.1f}/100, spread {model_spread_c:.1f}°C)."
        )
        if coldest_model is not None:
            reasons.append(
                f"Coldest model is {coldest_model['model_id']} at "
                f"{coldest_model['min_temp_c']:.1f}°C (index {coldest_model['score']:.1f})."
            )

    if missing_models and decision_status != "UNAVAILABLE":
        reasons.append(
            "Missing/unavailable models: " + ", ".join(sorted(missing_models.keys())) + "."
        )

    all_four_default_elevated = (
        decision_status == "OK"
        and risk_band == "ELEVATED"
        and len(valid_entries) == len(config.required_agreement_models)
        and set(available_models) == set(config.required_agreement_models)
    )
    alert_eligible = (
        resolved_mode == "LIVE"
        and live_timing_valid
        and all_four_default_elevated
    )

    if decision_status == "OK" and risk_band == "ELEVATED" and not all_four_default_elevated:
        reasons.append(
            "Automatic high-risk alert prohibited: requires all four default models "
            f"({', '.join(config.required_agreement_models)}) to agree on ELEVATED."
        )
    if resolved_mode != "LIVE":
        reasons.append(f"Data mode is {resolved_mode}; live delivery alerts are prohibited.")

    advisory = _build_advisory(
        decision_status=decision_status,
        risk_band=risk_band,
        location_label=location_label,
        has_band_conflict=band_conflict,
        spread_exceeded=spread_exceeded,
    )

    return {
        "location_id": location_id,
        "location_label": location_label,
        "night_date": night_date,
        "data_mode": resolved_mode,
        "fetched_at": fetched_at_value,
        "evaluated_at": evaluated_at_ist.isoformat(),
        "forecast_age_seconds": round(age_seconds, 3) if age_seconds is not None else None,
        "forecast_data_status": forecast_data_status,
        "decision_status": decision_status,
        "score": final_score,
        "candidate_score": candidate_out,
        "risk_band": risk_band,
        "individual_models": individual_models,
        "coldest_model": coldest_model,
        "min_model_temp_c": min_model_temp_c,
        "max_model_temp_c": max_model_temp_c,
        "model_spread_c": model_spread_c,
        "available_models": available_models,
        "missing_models": missing_models,
        "disagreement_details": {
            "has_disagreement": bool(spread_exceeded or band_conflict),
            "spread_exceeded": bool(spread_exceeded),
            "band_conflict": bool(band_conflict),
            "model_bands": model_bands,
        },
        "reasons": reasons,
        "advisory": advisory,
        "alert_eligible": alert_eligible,
        "scoring_config_version": config.version,
        "scoring_config": _config_snapshot(config),
    }


def score_weather_summary(
    summary: dict[str, Any],
    *,
    evaluated_at: datetime | None = None,
    data_mode: str | None = None,
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> dict[str, Any]:
    """Evaluate a validated Gate 1 weather summary into a deterministic frost-risk decision."""
    if not isinstance(summary, dict):
        raise ValueError("Weather summary must be a dictionary.")

    eval_dt = evaluated_at if evaluated_at is not None else datetime.now(IST_TZ)
    if eval_dt.tzinfo is None or eval_dt.utcoffset() is None:
        raise ValueError("evaluated_at must be timezone-aware.")
    eval_ist = eval_dt.astimezone(IST_TZ)

    resolved_mode, mode_notes = _resolve_safe_data_mode(summary.get("data_mode"), data_mode)

    ordered_ids, models_map = _normalize_models_map(summary)

    location_id = str(summary.get("location_id") or "")
    location_label = str(summary.get("location_label") or location_id or "this location")
    night_date = str(summary.get("night_date") or "")
    forecast_data_status = str(summary.get("data_status") or "unavailable")
    explicit_unavailable = forecast_data_status.strip().lower() == "unavailable" or bool(
        summary.get("error")
    )

    parsed_night_date = None
    night_date_error: str | None = None
    try:
        parsed_night_date = parse_iso_date(night_date)
    except ValueError as exc:
        night_date_error = f"Invalid or missing night_date '{night_date}': {exc}"

    raw_fetched_at = summary.get("fetched_at")
    fetched_ist: datetime | None = None
    fetch_ts_error: str | None = None
    if not isinstance(raw_fetched_at, str) or not raw_fetched_at.strip():
        fetch_ts_error = "Missing fetch timestamp (fetched_at)."
    else:
        try:
            fetched_ist = parse_iso_timestamp_ist(raw_fetched_at, require_explicit_tz=True)
        except ValueError as exc:
            fetch_ts_error = f"Malformed or timezone-naive fetch timestamp '{raw_fetched_at}': {exc}"

    age_seconds: float | None = None
    if fetched_ist is not None:
        age_seconds = (eval_ist - fetched_ist).total_seconds()
        if age_seconds < 0:
            fetch_ts_error = (
                f"Fetch timestamp ({fetched_ist.isoformat()}) is in the future relative to "
                f"evaluation time ({eval_ist.isoformat()})."
            )

    unavailable_reason: str | None = None
    if night_date_error is not None:
        unavailable_reason = night_date_error
    elif explicit_unavailable:
        if summary.get("error"):
            unavailable_reason = f"Forecast marked unavailable due to error: {summary['error']}"
        else:
            unavailable_reason = "Forecast summary data_status is explicitly unavailable."
    elif fetch_ts_error is not None:
        unavailable_reason = fetch_ts_error

    extra_reasons = list(mode_notes)
    live_timing_valid = False
    if resolved_mode == "LIVE" and parsed_night_date is not None:
        expected_live_night = resolve_night_date(reference_dt=eval_ist)
        window_start, _, _ = build_night_window(parsed_night_date)
        if parsed_night_date != expected_live_night:
            extra_reasons.append(
                f"Live alert ineligible: night_date {parsed_night_date.isoformat()} does not match "
                f"upcoming IST night_date {expected_live_night.isoformat()}."
            )
        elif eval_ist >= window_start:
            extra_reasons.append(
                f"Live alert ineligible: evaluated_at ({eval_ist.isoformat()}) is not before "
                f"night window start ({window_start.isoformat()})."
            )
        else:
            live_timing_valid = True

    return evaluate_model_entries(
        ordered_ids=ordered_ids,
        models_map=models_map,
        location_id=location_id,
        location_label=location_label,
        night_date=night_date,
        resolved_mode=resolved_mode,
        forecast_data_status=forecast_data_status,
        evaluated_at_ist=eval_ist,
        fetched_at_value=fetched_ist.isoformat() if fetched_ist is not None else raw_fetched_at,
        age_seconds=age_seconds,
        stale=bool(age_seconds is not None and age_seconds > config.max_age_seconds),
        unavailable_reason=unavailable_reason,
        config=config,
        extra_reasons=extra_reasons,
        live_timing_valid=live_timing_valid,
    )
