"""Localhost-only demonstration server and pipeline runner backed by SQLitePersistenceStore."""

from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from backend.common.openmeteo import HttpGetFn, default_http_get
from backend.common.replay import (
    DEFAULT_MIN_RELEASE_MARGIN_HOURS,
    extract_replay_night_forecast,
    select_archived_run,
)
from backend.common.settings import IST_TZ
from backend.common.weather import build_night_window, parse_iso_date, parse_iso_timestamp_ist
from backend.handlers.alert_handler import handle_alert
from backend.handlers.api_handler import handle_api
from backend.handlers.fetch_handler import handle_fetch
from backend.handlers.score_handler import handle_score
from backend.local.sqlite_store import SQLitePersistenceStore

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEMO_LABEL = "LOCAL DEMONSTRATION (SQLite) - LIVE/TEST/REPLAY isolated, Telegram delivery mocked"


def run_local_pipeline(
    *,
    store: SQLitePersistenceStore,
    mode: str = "TEST",
    night_date: str | None = None,
    logical_run_at: str | None = None,
    run_id: str | None = None,
    location_ids: list[str] | None = None,
    http_get: HttpGetFn = default_http_get,
    run_mock_alert: bool = False,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
) -> dict[str, Any]:
    """Run local fetch -> score (and optional offline mocked Telegram alert) into SQLite."""
    norm_mode = str(mode).strip().upper()
    if norm_mode not in ("LIVE", "TEST"):
        raise ValueError(f"Local fetch pipeline supports LIVE or TEST mode only, got {mode!r}.")

    fetch_event: dict[str, Any] = {"mode": norm_mode}
    if night_date:
        fetch_event["night_date"] = night_date
    if logical_run_at:
        fetch_event["logical_run_at"] = logical_run_at
    if run_id:
        fetch_event["run_id"] = run_id
    if location_ids is not None:
        fetch_event["location_ids"] = location_ids

    captured_scores: list[dict[str, Any]] = []
    captured_mock_alerts: list[dict[str, Any]] = []

    def _invoke_score_local(score_ev: dict[str, Any]) -> None:
        def _mock_post(_url: str, payload: dict[str, Any], _timeout: float) -> tuple[int, str]:
            # Never send real Telegram messages; record masked local mock delivery event only.
            captured_mock_alerts.append(
                {
                    "location_preview": str(payload.get("text", "")).splitlines()[0],
                    "mock_only": True,
                }
            )
            return 200, json.dumps({"ok": True, "result": {"message_id": len(captured_mock_alerts)}})

        def _invoke_alert_local(alert_ev: dict[str, Any]) -> None:
            with patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN_SSM_PARAM": "local-mock-telegram"},
                clear=False,
            ):
                handle_alert(
                    alert_ev,
                    store=store,
                    http_post=_mock_post,
                    secret_loader=lambda _path: "local-mock-bot-token",
                    now_fn=now_fn,
                    delivery_enabled=True,
                )

        score_res = handle_score(
            score_ev,
            store=store,
            invoke_alert=_invoke_alert_local if run_mock_alert else None,
            delivery_enabled=run_mock_alert,
            now_fn=now_fn,
        )
        captured_scores.append(score_res)

    fetch_res = handle_fetch(
        fetch_event,
        store=store,
        http_get=http_get,
        invoke_score=_invoke_score_local,
        delivery_enabled=run_mock_alert,
        now_fn=now_fn,
    )
    decisions = store.query_decisions_for_night(
        night_date=fetch_res["night_date"],
        data_mode=norm_mode,
    )
    return {
        "local_demo": True,
        "environment": "local-demo-sqlite",
        "demo_label": DEMO_LABEL,
        "fetch": fetch_res,
        "score": captured_scores[-1] if captured_scores else None,
        "decisions": decisions,
        "mock_telegram_sent_count": len(captured_mock_alerts),
    }


def load_local_replay(
    *,
    store: SQLitePersistenceStore,
    replay_summary: dict[str, Any],
    run_id: str,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
) -> dict[str, Any]:
    """Persist and score an isolated REPLAY summary into SQLite without alert eligibility."""
    summary_copy = dict(replay_summary)
    summary_copy["data_mode"] = "REPLAY"
    night_date = str(summary_copy["night_date"])
    loc_id = str(summary_copy["location_id"])
    wrote_fc = store.put_forecast(mode="REPLAY", run_id=run_id, summary=summary_copy)
    score_res = handle_score(
        {
            "night_date": night_date,
            "mode": "REPLAY",
            "run_id": run_id,
            "location_ids": [loc_id],
        },
        store=store,
        delivery_enabled=False,
        now_fn=now_fn,
    )
    return {
        "local_demo": True,
        "environment": "local-demo-sqlite",
        "demo_label": DEMO_LABEL,
        "forecast_persisted": wrote_fc,
        "score": score_res,
    }


def import_replay_snapshot_file(
    *,
    store: SQLitePersistenceStore,
    snapshot_path: Path,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
) -> dict[str, Any]:
    """Import a saved Gate 3 REPLAY snapshot JSON (or already-extracted summary) into SQLite."""
    try:
        raw_doc = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in replay file {snapshot_path}: {exc}") from exc

    if not isinstance(raw_doc, dict) or raw_doc.get("data_mode") != "REPLAY":
        raise ValueError(f"Expected REPLAY snapshot/summary JSON at {snapshot_path}.")

    required_fields = (
        "location_id",
        "night_date",
        "model_run_initialized_at",
        "forecast_availability_basis",
        "simulated_decision_at",
        "retrieved_at",
    )
    missing = [f for f in required_fields if not raw_doc.get(f)]
    if missing:
        raise ValueError(f"Replay JSON missing required provenance fields: {', '.join(missing)}")

    loc_id = str(raw_doc["location_id"]).strip()
    valid_locs = {loc.id for loc in store.list_locations()}
    if loc_id not in valid_locs:
        raise ValueError(f"Unknown location_id {loc_id!r} in replay JSON.")

    parsed_night = parse_iso_date(str(raw_doc["night_date"]))
    run_init = parse_iso_timestamp_ist(str(raw_doc["model_run_initialized_at"]), require_explicit_tz=True)
    sim_decision = parse_iso_timestamp_ist(str(raw_doc["simulated_decision_at"]), require_explicit_tz=True)
    retrieved_at = parse_iso_timestamp_ist(str(raw_doc["retrieved_at"]), require_explicit_tz=True)

    window_start, _, _ = build_night_window(parsed_night)
    if sim_decision >= window_start:
        raise ValueError(
            "Invalid replay provenance: simulated_decision_at must precede night window start."
        )
    # Enforce existing Gate 3 6.0-hour conservative release-margin assumption and valid run cycle.
    select_archived_run(
        sim_decision,
        explicit_run_utc=run_init.astimezone(timezone.utc),
        min_release_margin_hours=DEFAULT_MIN_RELEASE_MARGIN_HOURS,
    )

    if "raw_response" in raw_doc:
        raw_payload = raw_doc.get("raw_response")
        is_synthetic = isinstance(raw_payload, dict) and bool(raw_payload.get("_fixture_label"))
        summary = extract_replay_night_forecast(
            payload=None if raw_doc.get("error") else raw_payload,
            location_id=loc_id,
            location_label=str(raw_doc.get("location_label") or loc_id),
            night_date=parsed_night,
            model_run_initialized_at=run_init,
            forecast_availability_basis=str(raw_doc["forecast_availability_basis"]),
            simulated_decision_at=sim_decision,
            retrieved_at=retrieved_at,
            source_url=str(raw_doc.get("source_url") or ""),
            requested_models=tuple((raw_doc.get("request_params") or {}).get("models", "").split(","))
            if (raw_doc.get("request_params") or {}).get("models")
            else ("jma_seamless", "ecmwf_ifs025", "icon_seamless", "gfs_seamless"),
        )
        if is_synthetic:
            summary["source"] = "synthetic-test-fixture"
            summary["source_provenance"] = "synthetic_fixture"
        elif raw_doc.get("source") == "open-meteo-single-runs" and not raw_doc.get("error"):
            summary["source_provenance"] = "actual_open_meteo"
        else:
            summary["source_provenance"] = "unknown"
        if raw_doc.get("error"):
            summary["error"] = str(raw_doc["error"])
            summary["data_status"] = "unavailable"
    else:
        if not isinstance(raw_doc.get("models"), dict):
            raise ValueError("Extracted REPLAY summary must contain a 'models' mapping.")
        summary = dict(raw_doc)
        if "source_provenance" not in summary:
            summary["source_provenance"] = "synthetic_fixture" if summary.get("_fixture_label") else "unknown"

    run_init_slug = str(summary.get("model_run_initialized_at") or "replay").replace(":", "")
    ret_slug = str(summary.get("retrieved_at") or "").replace(":", "")
    run_id = f"REPLAY-{summary['night_date']}-{summary['location_id']}-{run_init_slug}-{ret_slug}"
    return load_local_replay(
        store=store,
        replay_summary=summary,
        run_id=run_id,
        now_fn=now_fn,
    )


def create_local_api_server(
    store: SQLitePersistenceStore,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
) -> ThreadingHTTPServer:
    """Create a localhost-only HTTP server delegating GET routes to handle_api."""
    norm_host = host.strip().lower()
    if norm_host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Local demo server only binds to loopback interfaces {sorted(LOOPBACK_HOSTS)}, got {host!r}."
        )

    class _PalaLocalHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Suppress noisy stdout access logs in CLI/tests.

        def _dispatch(self, method: str) -> None:
            parsed = urlsplit(self.path)
            raw_qs = parse_qs(parsed.query, keep_blank_values=False)
            query_params = {k: v[-1] for k, v in raw_qs.items() if v}
            api_resp = handle_api(
                {
                    "httpMethod": method,
                    "rawPath": parsed.path,
                    "queryStringParameters": query_params,
                },
                store=store,
                now_fn=now_fn,
            )
            status_code = int(api_resp["statusCode"])
            body_obj = json.loads(api_resp["body"])
            if isinstance(body_obj, dict):
                body_obj.setdefault("local_demo", True)
                body_obj.setdefault("environment", "local-demo-sqlite")
                body_obj.setdefault("demo_label", DEMO_LABEL)
            encoded = json.dumps(body_obj, ensure_ascii=False, indent=2).encode("utf-8")

            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("X-Pala-Environment", "local-demo-sqlite")
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

    return ThreadingHTTPServer((norm_host, port), _PalaLocalHandler)
