"""Open-Meteo Forecast API client with injected HTTP fetcher, bounded retries, and snapshot logging."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import socket
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from backend.common.settings import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_SECONDS,
    DEFAULT_SNAPSHOT_DIR,
    DEFAULT_TIMEOUT_SECONDS,
    HOURLY_VARIABLES,
    IST_TZ,
    Location,
    OPENMETEO_FORECAST_URL,
    REQUESTED_MODELS,
    SOURCE_NAME,
    TEMPERATURE_UNIT,
    TIMEZONE_NAME,
    WIND_SPEED_UNIT,
)
from backend.common.weather import extract_night_forecast

HttpGetFn = Callable[[str, float], tuple[int, str]]
SleepFn = Callable[[float], None]
NowFn = Callable[[], datetime]

_TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504})


class ForecastFetchError(RuntimeError):
    """Raised or recorded when an Open-Meteo HTTP request fails."""


@dataclass(frozen=True)
class OpenMeteoRequest:
    """Exact Open-Meteo Forecast API request specification."""

    url: str
    params: dict[str, str]


def default_http_get(url: str, timeout: float) -> tuple[int, str]:
    """Perform a credential-free HTTP GET request using urllib.request."""
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "Pala-Frost-DecisionSupport/0.1 (WinterHacks2026)",
        },
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status = getattr(response, "status", 200)
        body = response.read().decode("utf-8")
        return int(status), body


def build_forecast_request(
    location: Location,
    night_date: date,
    models: tuple[str, ...] = REQUESTED_MODELS,
    base_url: str = OPENMETEO_FORECAST_URL,
) -> OpenMeteoRequest:
    """Build deterministic Open-Meteo Forecast API URL and parameters for night_date."""
    if not models:
        raise ValueError("At least one model ID is required.")
    if len(set(models)) != len(models):
        raise ValueError(f"Duplicate model IDs are not allowed: {list(models)}")
    evening_date = night_date - timedelta(days=1)
    params = {
        "latitude": f"{location.lat:.5f}",
        "longitude": f"{location.lon:.5f}",
        "hourly": ",".join(HOURLY_VARIABLES),
        "models": ",".join(models),
        "temperature_unit": TEMPERATURE_UNIT,
        "wind_speed_unit": WIND_SPEED_UNIT,
        "timezone": TIMEZONE_NAME,
        "start_date": evening_date.isoformat(),
        "end_date": night_date.isoformat(),
    }
    query = urllib.parse.urlencode(params)
    return OpenMeteoRequest(url=f"{base_url}?{query}", params=params)


def _is_transient_error(exc: Exception) -> bool:
    """Return True only for timeouts, network transport errors, and 429/5xx HTTP errors."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _TRANSIENT_HTTP_CODES
    return isinstance(exc, (TimeoutError, socket.timeout, urllib.error.URLError))


def fetch_raw_forecast(
    request: OpenMeteoRequest,
    *,
    http_get: HttpGetFn = default_http_get,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    sleep_fn: SleepFn = time.sleep,
) -> tuple[Any, str, int]:
    """Fetch JSON from Open-Meteo with bounded retries on transient failures only."""
    last_error: Exception | None = None
    attempts = 0
    max_attempts = 1 + max(0, max_retries)

    for attempt in range(max_attempts):
        attempts = attempt + 1
        try:
            status, body = http_get(request.url, timeout)
            if status in _TRANSIENT_HTTP_CODES:
                raise urllib.error.HTTPError(
                    request.url, status, f"Transient HTTP {status}", hdrs=None, fp=None
                )
            if status >= 400:
                raise ForecastFetchError(f"HTTP {status} from Open-Meteo")
            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                raise ForecastFetchError(f"Malformed JSON from Open-Meteo: {exc}") from exc
            return payload, body, attempts
        except Exception as exc:
            last_error = exc
            if attempt + 1 < max_attempts and _is_transient_error(exc):
                sleep_fn(backoff_seconds * (2**attempt))
                continue
            break

    raise ForecastFetchError(
        f"Open-Meteo fetch failed after {attempts} attempt(s): {last_error}"
    ) from last_error


def write_forecast_snapshot(
    *,
    snapshot_dir: Path,
    location: Location,
    night_date: date,
    request: OpenMeteoRequest,
    fetched_at: datetime,
    issuance_time: datetime | None,
    raw_payload: Any,
    raw_error: str | None = None,
    data_mode: str = "LIVE",
) -> Path:
    """Persist raw Open-Meteo response snapshot and provenance metadata locally."""
    if data_mode not in ("LIVE", "TEST", "REPLAY"):
        raise ValueError(f"Invalid data_mode '{data_mode}'. Expected LIVE, TEST, or REPLAY.")
    target_dir = snapshot_dir / night_date.isoformat()
    target_dir.mkdir(parents=True, exist_ok=True)
    ts_slug = fetched_at.astimezone(IST_TZ).strftime("%Y%m%dT%H%M%S_%f%z")
    mode_prefix = "TEST_" if data_mode == "TEST" else ("REPLAY_" if data_mode == "REPLAY" else "")
    base_name = f"{mode_prefix}{location.id}_{ts_slug}"
    snapshot_path = target_dir / f"{base_name}.json"
    suffix = 1
    while snapshot_path.exists():
        snapshot_path = target_dir / f"{base_name}_{suffix}.json"
        suffix += 1
    record = {
        "data_mode": data_mode,
        "source": SOURCE_NAME,
        "location_id": location.id,
        "location_label": location.label,
        "night_date": night_date.isoformat(),
        "fetched_at": fetched_at.astimezone(IST_TZ).isoformat(),
        "issuance_time": (
            issuance_time.astimezone(IST_TZ).isoformat() if issuance_time is not None else None
        ),
        "request_url": request.url,
        "request_params": request.params,
        "error": raw_error,
        "raw_response": raw_payload,
    }
    snapshot_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return snapshot_path


def fetch_and_extract_location(
    *,
    location: Location,
    night_date: date,
    models: tuple[str, ...] = REQUESTED_MODELS,
    http_get: HttpGetFn = default_http_get,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    sleep_fn: SleepFn = time.sleep,
    now_fn: NowFn = lambda: datetime.now(IST_TZ),
    snapshot_dir: Path | None = DEFAULT_SNAPSHOT_DIR,
    data_mode: str = "LIVE",
) -> dict[str, Any]:
    """Fetch Open-Meteo forecast for one location, save raw snapshot, and extract night features."""
    request = build_forecast_request(location=location, night_date=night_date, models=models)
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

    fetched_at = now_fn()
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        fetched_at = fetched_at.replace(tzinfo=IST_TZ)

    # Open-Meteo /v1/forecast does not supply verified model issuance time; keep None (never fetched_at).
    issuance_time: datetime | None = None

    snapshot_path: Path | None = None
    if snapshot_dir is not None:
        snapshot_path = write_forecast_snapshot(
            snapshot_dir=snapshot_dir,
            location=location,
            night_date=night_date,
            request=request,
            fetched_at=fetched_at,
            issuance_time=issuance_time,
            raw_payload=raw_payload,
            raw_error=fetch_error,
            data_mode=data_mode,
        )

    if fetch_error is not None:
        summary = extract_night_forecast(
            payload=None,
            location_id=location.id,
            location_label=location.label,
            night_date=night_date,
            fetched_at=fetched_at,
            requested_models=models,
            source=SOURCE_NAME,
            issuance_time=issuance_time,
        )
        summary["data_status"] = "unavailable"
        summary["error"] = fetch_error
        summary["unavailable_models"] = {m: fetch_error for m in models}
        for model_entry in summary["models"].values():
            model_entry["missing_flags"] = [fetch_error]
            model_entry["unavailable_reason"] = fetch_error
    else:
        summary = extract_night_forecast(
            payload=raw_payload,
            location_id=location.id,
            location_label=location.label,
            night_date=night_date,
            fetched_at=fetched_at,
            requested_models=models,
            source=SOURCE_NAME,
            issuance_time=issuance_time,
        )

    summary["data_mode"] = data_mode
    summary["attempts"] = attempts
    summary["request_url"] = request.url
    summary["request_params"] = request.params
    summary["snapshot_path"] = str(snapshot_path) if snapshot_path is not None else None
    has_fixture_label = isinstance(raw_payload, dict) and bool(raw_payload.get("_fixture_label"))
    if has_fixture_label:
        summary["source"] = "synthetic-test-fixture"
        summary["source_provenance"] = "synthetic_fixture"
    elif fetch_error is not None:
        summary["source_provenance"] = "unknown"
    elif http_get is default_http_get:
        summary["source_provenance"] = "actual_open_meteo"
    else:
        summary["source_provenance"] = "synthetic_fixture"
    return summary
