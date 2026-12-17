"""Pure canonical time helpers, response validation, and night feature extraction."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import math
import re
from typing import Any

from backend.common.settings import (
    CANONICAL_UNITS,
    EXPECTED_NIGHT_HOURS,
    EXPECTED_UNITS,
    HOURLY_VARIABLES,
    IST_OFFSET_SECONDS,
    IST_TZ,
    NIGHT_START_HOUR,
    REQUESTED_MODELS,
    SOURCE_NAME,
    TIMEZONE_NAME,
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_iso_date(value: str) -> date:
    """Strictly parse a YYYY-MM-DD calendar date."""
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value.strip()):
        raise ValueError(f"Invalid date '{value}'. Expected YYYY-MM-DD format.")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid calendar date '{value}': {exc}") from exc


def resolve_night_date(
    night_date: str | date | None = None,
    reference_dt: datetime | None = None,
) -> date:
    """Resolve canonical night_date (D+1 morning date for tonight's D 18:00 - D+1 08:00 window)."""
    if night_date is not None:
        if isinstance(night_date, datetime):
            raise ValueError("night_date must be a date or YYYY-MM-DD string, not datetime.")
        if isinstance(night_date, date):
            return night_date
        return parse_iso_date(night_date)

    ref = reference_dt if reference_dt is not None else datetime.now(IST_TZ)
    if ref.tzinfo is None or ref.utcoffset() is None:
        raise ValueError("reference_dt must be timezone-aware.")
    ist_now = ref.astimezone(IST_TZ)
    return ist_now.date() + timedelta(days=1)


def build_night_window(night_date: date) -> tuple[datetime, datetime, tuple[datetime, ...]]:
    """Return (window_start, window_end, expected_hourly_slots) in IST for night_date."""
    evening_date = night_date - timedelta(days=1)
    start = datetime(
        evening_date.year,
        evening_date.month,
        evening_date.day,
        NIGHT_START_HOUR,
        0,
        tzinfo=IST_TZ,
    )
    slots = tuple(start + timedelta(hours=offset) for offset in range(EXPECTED_NIGHT_HOURS))
    return start, slots[-1], slots


def format_night_label(night_date: date) -> str:
    """Return UI/CLI night label: 'Tonight: D evening - D+1 morning'."""
    evening_date = night_date - timedelta(days=1)
    return f"Tonight: {evening_date.isoformat()} evening - {night_date.isoformat()} morning"


def parse_iso_timestamp_ist(value: str, require_explicit_tz: bool = False) -> datetime:
    """Parse an ISO timestamp string and normalize to IST (+05:30)."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timestamp must be a non-empty ISO string.")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None or dt.utcoffset() is None:
        if require_explicit_tz:
            raise ValueError(f"Timestamp '{value}' is missing timezone offset.")
        return dt.replace(tzinfo=IST_TZ)
    return dt.astimezone(IST_TZ)


def _validate_response_timezone(payload: dict[str, Any], has_naive_timestamps: bool) -> str | None:
    """Verify response timezone matches IST when timestamps omit explicit offsets."""
    if not has_naive_timestamps:
        return None
    utc_offset = payload.get("utc_offset_seconds")
    tz_name = payload.get("timezone")
    if utc_offset is not None and utc_offset != IST_OFFSET_SECONDS:
        return f"unexpected_timezone_offset:{utc_offset}"
    if tz_name is not None and tz_name not in (TIMEZONE_NAME, "IST"):
        return f"unexpected_timezone:{tz_name}"
    if utc_offset is None and tz_name is None:
        return "missing_timezone_metadata"
    return None


def _parse_hourly_timestamps(payload: dict[str, Any]) -> tuple[list[datetime] | None, str | None]:
    """Parse and validate strictly increasing hourly timestamps in IST."""
    hourly = payload.get("hourly")
    if not isinstance(hourly, dict):
        return None, "missing_hourly_object"
    raw_times = hourly.get("time")
    if not isinstance(raw_times, list) or not raw_times:
        return None, "missing_hourly_time"

    parsed: list[datetime] = []
    has_naive = False
    for raw in raw_times:
        if not isinstance(raw, str) or not raw.strip():
            return None, "invalid_timestamp_entry"
        try:
            normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            return None, f"malformed_timestamp:{raw}"
        if dt.tzinfo is None or dt.utcoffset() is None:
            has_naive = True
            dt = dt.replace(tzinfo=IST_TZ)
        else:
            dt = dt.astimezone(IST_TZ)
        parsed.append(dt)

    tz_err = _validate_response_timezone(payload, has_naive)
    if tz_err is not None:
        return None, tz_err

    for idx in range(1, len(parsed)):
        if parsed[idx] == parsed[idx - 1]:
            return None, f"duplicate_timestamp:{parsed[idx].isoformat()}"
        if parsed[idx] < parsed[idx - 1]:
            return None, f"unsorted_timestamps:{parsed[idx].isoformat()}"

    return parsed, None


def _is_valid_number(val: Any) -> bool:
    """Return True if val is a finite real number (excluding bool)."""
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _resolve_model_variable_keys(
    hourly: dict[str, Any],
    hourly_units: dict[str, Any],
    model_id: str,
    requested_models: tuple[str, ...],
) -> tuple[dict[str, str] | None, list[str]]:
    """Resolve Open-Meteo keys for a specific model (multi-model suffixed or exact single-model)."""
    suffixed = {var: f"{var}_{model_id}" for var in HOURLY_VARIABLES}
    if all(key in hourly for key in suffixed.values()):
        return suffixed, []

    if len(requested_models) == 1 and requested_models[0] == model_id:
        unsuffixed = {var: var for var in HOURLY_VARIABLES}
        if all(key in hourly for key in unsuffixed.values()):
            return unsuffixed, []

    missing = [
        var
        for var in HOURLY_VARIABLES
        if f"{var}_{model_id}" not in hourly
        and not (len(requested_models) == 1 and requested_models[0] == model_id and var in hourly)
    ]
    return None, [f"missing_variable:{var}" for var in missing]


def _extract_single_model(
    *,
    model_id: str,
    hourly: dict[str, Any],
    hourly_units: dict[str, Any],
    ts_to_index: dict[datetime, int],
    total_time_count: int,
    expected_slots: tuple[datetime, ...],
    requested_models: tuple[str, ...],
    fetched_at_iso: str,
    source: str,
    issuance_time_iso: str | None,
) -> dict[str, Any]:
    """Validate and extract night features for a single model."""
    base_unavailable = {
        "model_id": model_id,
        "status": "unavailable",
        "source": source,
        "fetched_at": fetched_at_iso,
        "issuance_time": issuance_time_iso,
        "missing_flags": [],
        "unavailable_reason": None,
    }

    var_keys, key_flags = _resolve_model_variable_keys(
        hourly, hourly_units, model_id, requested_models
    )
    if var_keys is None:
        base_unavailable["missing_flags"] = key_flags
        base_unavailable["unavailable_reason"] = ", ".join(key_flags)
        return base_unavailable

    verified_units: dict[str, str] = {}
    for var, key in var_keys.items():
        unit = hourly_units.get(key)
        if unit not in EXPECTED_UNITS[var]:
            flag = f"unexpected_unit:{var}={unit!r}"
            base_unavailable["missing_flags"] = [flag]
            base_unavailable["unavailable_reason"] = flag
            return base_unavailable
        verified_units[var] = CANONICAL_UNITS[var]

        series = hourly.get(key)
        if not isinstance(series, list) or len(series) != total_time_count:
            flag = f"series_length_mismatch:{var}"
            base_unavailable["missing_flags"] = [flag]
            base_unavailable["unavailable_reason"] = flag
            return base_unavailable

    missing_slots = [slot.isoformat() for slot in expected_slots if slot not in ts_to_index]
    if missing_slots:
        flag = f"incomplete_night_window:missing_{len(missing_slots)}_hours"
        base_unavailable["missing_flags"] = [flag]
        base_unavailable["unavailable_reason"] = flag
        return base_unavailable

    night_indices = [ts_to_index[slot] for slot in expected_slots]
    night_hourly: dict[str, list[float]] = {var: [] for var in HOURLY_VARIABLES}
    invalid_flags: list[str] = []

    for slot, idx in zip(expected_slots, night_indices):
        for var, key in var_keys.items():
            raw_val = hourly[key][idx]
            if not _is_valid_number(raw_val):
                invalid_flags.append(f"null_or_invalid:{var}@{slot.isoformat()}")
                continue
            val = float(raw_val)
            if var in ("relative_humidity_2m", "cloud_cover") and not (0.0 <= val <= 100.0):
                invalid_flags.append(f"out_of_range:{var}={val}@{slot.isoformat()}")
                continue
            if var == "wind_speed_10m" and val < 0.0:
                invalid_flags.append(f"out_of_range:{var}={val}@{slot.isoformat()}")
                continue
            night_hourly[var].append(val)

    if invalid_flags:
        base_unavailable["missing_flags"] = invalid_flags
        base_unavailable["unavailable_reason"] = invalid_flags[0]
        return base_unavailable

    temps = night_hourly["temperature_2m"]
    dew_points = night_hourly["dew_point_2m"]
    rhs = night_hourly["relative_humidity_2m"]
    clouds = night_hourly["cloud_cover"]
    winds = night_hourly["wind_speed_10m"]

    min_temp_idx = min(range(len(temps)), key=lambda i: temps[i])
    min_dew_idx = min(range(len(dew_points)), key=lambda i: dew_points[i])
    timestamps_iso = [slot.isoformat() for slot in expected_slots]

    return {
        "model_id": model_id,
        "status": "available",
        "source": source,
        "fetched_at": fetched_at_iso,
        "issuance_time": issuance_time_iso,
        "units": verified_units,
        "timestamps": timestamps_iso,
        "hourly": night_hourly,
        "min_temp_c": temps[min_temp_idx],
        "min_temp_at": timestamps_iso[min_temp_idx],
        "dew_point_at_min_temp_c": dew_points[min_temp_idx],
        "relative_humidity_at_min_temp_pct": rhs[min_temp_idx],
        "wind_speed_at_min_temp_kmh": winds[min_temp_idx],
        "min_dew_point_c": dew_points[min_dew_idx],
        "min_dew_point_at": timestamps_iso[min_dew_idx],
        "mean_cloud_cover_pct": round(sum(clouds) / len(clouds), 3),
        "missing_flags": [],
        "unavailable_reason": None,
    }


def extract_night_forecast(
    *,
    payload: Any,
    location_id: str,
    location_label: str,
    night_date: date,
    fetched_at: datetime,
    requested_models: tuple[str, ...] = REQUESTED_MODELS,
    source: str = SOURCE_NAME,
    issuance_time: datetime | None = None,
) -> dict[str, Any]:
    """Validate an Open-Meteo Forecast payload and extract night-time features per model."""
    if not requested_models:
        raise ValueError("requested_models must not be empty.")
    if len(set(requested_models)) != len(requested_models):
        raise ValueError(f"Duplicate model IDs are not allowed: {list(requested_models)}")

    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must be timezone-aware.")
    fetched_at_iso = fetched_at.astimezone(IST_TZ).isoformat()

    issuance_iso: str | None = None
    if issuance_time is not None:
        if issuance_time.tzinfo is None or issuance_time.utcoffset() is None:
            raise ValueError("issuance_time must be timezone-aware when supplied.")
        issuance_iso = issuance_time.astimezone(IST_TZ).isoformat()

    window_start, window_end, expected_slots = build_night_window(night_date)

    def _all_unavailable(reason: str) -> dict[str, Any]:
        models_out = {
            model_id: {
                "model_id": model_id,
                "status": "unavailable",
                "source": source,
                "fetched_at": fetched_at_iso,
                "issuance_time": issuance_iso,
                "missing_flags": [reason],
                "unavailable_reason": reason,
            }
            for model_id in requested_models
        }
        return {
            "location_id": location_id,
            "location_label": location_label,
            "night_date": night_date.isoformat(),
            "night_label": format_night_label(night_date),
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "expected_hours": EXPECTED_NIGHT_HOURS,
            "source": source,
            "fetched_at": fetched_at_iso,
            "issuance_time": issuance_iso,
            "requested_models": list(requested_models),
            "available_models": [],
            "unavailable_models": {m: reason for m in requested_models},
            "data_status": "unavailable",
            "error": reason,
            "models": models_out,
        }

    if not isinstance(payload, dict):
        return _all_unavailable("malformed_payload:not_an_object")
    if payload.get("error") is True:
        reason = str(payload.get("reason") or "api_error_flag")
        return _all_unavailable(f"api_error:{reason}")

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
            expected_slots=expected_slots,
            requested_models=requested_models,
            fetched_at_iso=fetched_at_iso,
            source=source,
            issuance_time_iso=issuance_iso,
        )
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
        "location_id": location_id,
        "location_label": location_label,
        "night_date": night_date.isoformat(),
        "night_label": format_night_label(night_date),
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "expected_hours": EXPECTED_NIGHT_HOURS,
        "source": source,
        "fetched_at": fetched_at_iso,
        "issuance_time": issuance_iso,
        "requested_models": list(requested_models),
        "available_models": available_models,
        "unavailable_models": unavailable_models,
        "data_status": data_status,
        "error": None if available_models else "all_models_unavailable",
        "models": models_out,
    }
