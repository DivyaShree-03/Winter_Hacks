"""Localhost-only demonstration server and pipeline runner backed by SQLitePersistenceStore."""

from __future__ import annotations

from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any, Callable
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from backend.common.openmeteo import HttpGetFn, default_http_get
from backend.common.settings import IST_TZ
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
