"""Offline tests for Phase 2 SQLite persistence adapter and localhost demo server."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from backend.common.settings import IST_TZ, REPO_ROOT, REQUESTED_MODELS
from backend.handlers.api_handler import handle_api
from backend.handlers.telegram_webhook import handle_webhook
from backend.local.demo_server import (
    create_local_api_server,
    import_replay_snapshot_file,
    load_local_replay,
    run_local_pipeline,
)
from backend.local.sqlite_store import SQLitePersistenceStore

SYNTHETIC_FIXTURE = REPO_ROOT / "backend" / "tests" / "fixtures" / "synthetic_openmeteo_multi.json"


def _four_model_cold_fixture() -> dict:
    data = json.loads(SYNTHETIC_FIXTURE.read_text(encoding="utf-8"))
    for model_id in REQUESTED_MODELS:
        for var, val in (
            ("temperature_2m", [-1.5] * len(data["hourly"]["time"])),
            ("dew_point_2m", [-4.5] * len(data["hourly"]["time"])),
            ("relative_humidity_2m", [85.0] * len(data["hourly"]["time"])),
            ("cloud_cover", [0.0] * len(data["hourly"]["time"])),
            ("wind_speed_10m", [4.0] * len(data["hourly"]["time"])),
        ):
            data["hourly"][f"{var}_{model_id}"] = val
            data["hourly_units"][f"{var}_{model_id}"] = (
                "°C" if "temp" in var or "dew" in var else ("%" if "humidity" in var or "cloud" in var else "km/h")
            )
    return data


def _http_get_json(url: str, method: str = "GET") -> tuple[int, dict]:
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


class TestPhase2LocalDemo(unittest.TestCase):
    """Phase 2 SQLite persistence, six-location pipeline, mode isolation, and localhost HTTP tests."""

    def test_sqlite_store_six_locations_mode_isolation_and_localhost_server(self) -> None:
        store = SQLitePersistenceStore(":memory:")
        try:
            locs = store.list_locations()
            self.assertEqual(len(locs), 6)

            now_dt = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
            cold_json = json.dumps(_four_model_cold_fixture())
            disagreement_json = SYNTHETIC_FIXTURE.read_text(encoding="utf-8")

            # Seed one consented subscriber for Fatehpur to verify mocked Telegram delivery (zero real sends).
            store.put_subscriber(
                {
                    "chat_id": "local-mock-9001",
                    "chat_type": "private",
                    "location_id": "fatehpur-sikar",
                    "enabled": True,
                    "consent_given": True,
                }
            )

            # Run TEST pipeline (6 locations, cold fixture) with mocked Telegram alert dispatch.
            test_res = run_local_pipeline(
                store=store,
                mode="TEST",
                night_date="2026-12-18",
                run_id="local-test-1",
                http_get=lambda _u, _t: (200, cold_json),
                run_mock_alert=True,
                now_fn=lambda: now_dt,
            )
            self.assertEqual(test_res["fetch"]["persisted_count"], 6)
            self.assertEqual(test_res["score"]["updated_count"], 6)
            self.assertEqual(len(test_res["decisions"]), 6)
            # In TEST mode, alerts are never eligible/sent even if run_mock_alert=True.
            self.assertEqual(test_res["mock_telegram_sent_count"], 0)

            # Run LIVE pipeline (6 locations, disagreement fixture -> UNCERTAIN).
            live_res = run_local_pipeline(
                store=store,
                mode="LIVE",
                night_date="2026-12-18",
                run_id="local-live-1",
                http_get=lambda _u, _t: (200, disagreement_json),
                run_mock_alert=False,
                now_fn=lambda: now_dt,
            )
            self.assertEqual(len(live_res["decisions"]), 6)
            self.assertEqual(live_res["decisions"][0]["decision_status"], "UNCERTAIN")

            # Persist an isolated REPLAY decision for 2026-12-15.
            replay_summary = {
                "location_id": "fatehpur-sikar",
                "location_label": "Fatehpur",
                "night_date": "2026-12-15",
                "data_mode": "REPLAY",
                "data_status": "ok",
                "retrieved_at": now_dt.isoformat(),
                "simulated_decision_at": "2026-12-14T09:00:00+05:30",
                "model_run_initialized_at": "2026-12-13T18:00:00+00:00",
                "forecast_availability_basis": "Assumed 6.0h release margin (synthetic test)",
                "requested_models": list(REQUESTED_MODELS),
                "available_models": list(REQUESTED_MODELS),
                "models": {
                    mid: {
                        "model_id": mid,
                        "status": "available",
                        "min_temp_c": -1.0,
                        "min_temp_at": "2026-12-15T05:00:00+05:30",
                        "dew_point_at_min_temp_c": -4.0,
                        "mean_cloud_cover_pct": 0.0,
                        "wind_speed_at_min_temp_kmh": 4.0,
                    }
                    for mid in REQUESTED_MODELS
                },
            }
            replay_out = load_local_replay(
                store=store,
                replay_summary=replay_summary,
                run_id="local-replay-1",
                now_fn=lambda: now_dt,
            )
            self.assertTrue(replay_out["forecast_persisted"])
            self.assertEqual(replay_out["score"]["updated_count"], 1)

            # Non-loopback host binding must be rejected.
            with self.assertRaises(ValueError):
                create_local_api_server(store, host="0.0.0.0", port=0)

            # Start ephemeral localhost server and verify every read-only API route over HTTP.
            server = create_local_api_server(
                store,
                host="127.0.0.1",
                port=0,
                now_fn=lambda: now_dt + timedelta(minutes=10),
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                s_health, b_health = _http_get_json(f"{base}/health")
                self.assertEqual(s_health, 200)
                self.assertEqual(b_health["environment"], "local-demo-sqlite")
                self.assertTrue(b_health["local_demo"])

                s_locs, b_locs = _http_get_json(f"{base}/locations")
                self.assertEqual(s_locs, 200)
                self.assertEqual(len(b_locs["locations"]), 6)

                s_test, b_test = _http_get_json(f"{base}/decisions?night_date=2026-12-18&mode=TEST")
                self.assertEqual(s_test, 200)
                self.assertEqual(b_test["mode"], "TEST")
                self.assertEqual(len(b_test["decisions"]), 6)
                self.assertEqual(b_test["decisions"][0]["risk_band"], "ELEVATED")
                self.assertIn("LOCAL DEMONSTRATION", b_test["demo_label"])

                s_live, b_live = _http_get_json(f"{base}/decisions?night_date=2026-12-18&mode=LIVE")
                self.assertEqual(s_live, 200)
                self.assertEqual(b_live["mode"], "LIVE")
                self.assertEqual(len(b_live["decisions"]), 6)
                self.assertEqual(b_live["decisions"][0]["decision_status"], "UNCERTAIN")

                s_rep, b_rep = _http_get_json(f"{base}/decisions?night_date=2026-12-15&mode=REPLAY")
                self.assertEqual(s_rep, 200)
                self.assertEqual(b_rep["mode"], "REPLAY")
                self.assertEqual(len(b_rep["decisions"]), 1)

                s_one, b_one = _http_get_json(f"{base}/location/fatehpur-sikar?night_date=2026-12-18&mode=TEST")
                self.assertEqual(s_one, 200)
                self.assertEqual(b_one["decision"]["location_id"], "fatehpur-sikar")

                s_404, _ = _http_get_json(f"{base}/location/not-a-location")
                self.assertEqual(s_404, 404)

                s_400, _ = _http_get_json(f"{base}/decisions?night_date=bad-date")
                self.assertEqual(s_400, 400)

                s_405, _ = _http_get_json(f"{base}/decisions", method="POST")
                self.assertEqual(s_405, 405)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)
        finally:
            store.close()

    def test_sqlite_store_webhook_recovery_and_mocked_alert_claims(self) -> None:
        store = SQLitePersistenceStore(":memory:")
        try:
            now_dt = datetime(2026, 12, 17, 9, 5, tzinfo=IST_TZ)
            # Run LIVE pipeline with elevated cold fixture -> mock Telegram send works offline via handle_alert!
            cold_json = json.dumps(_four_model_cold_fixture())
            store.put_subscriber(
                {
                    "chat_id": "sqlite-sub-1",
                    "chat_type": "private",
                    "location_id": "fatehpur-sikar",
                    "enabled": True,
                    "consent_given": True,
                }
            )
            res = run_local_pipeline(
                store=store,
                mode="LIVE",
                night_date="2026-12-18",
                run_id="sqlite-live-alert-1",
                location_ids=["fatehpur-sikar"],
                http_get=lambda _u, _t: (200, cold_json),
                run_mock_alert=True,
                now_fn=lambda: now_dt,
            )
            self.assertEqual(res["mock_telegram_sent_count"], 1)
            deliv = store.get_delivery_record(
                night_date="2026-12-18",
                location_id="fatehpur-sikar",
                chat_id="sqlite-sub-1",
            )
            self.assertEqual(deliv["attempt_status"], "SENT")

            # Verify webhook /location, /tonight, and /stop persistence + recovery on SQLite.
            env_vars = {
                "TELEGRAM_WEBHOOK_SECRET_SSM_PARAM": "local-hook-secret",
                "TELEGRAM_BOT_TOKEN_SSM_PARAM": "local-bot-token",
            }
            mock_replies: list[str] = []

            def fake_wh_post(_u: str, payload: dict, _t: float) -> tuple[int, str]:
                mock_replies.append(str(payload["text"]))
                return 200, json.dumps({"ok": True, "result": {"message_id": len(mock_replies)}})

            with patch.dict(os.environ, env_vars, clear=False):
                handle_webhook(
                    {
                        "headers": {"X-Telegram-Bot-Api-Secret-Token": "local-hook"},
                        "body": json.dumps(
                            {
                                "update_id": 951,
                                "message": {
                                    "chat": {"id": "sqlite-sub-2", "type": "private"},
                                    "date": int(now_dt.timestamp()),
                                    "text": "/location fatehpur-sikar",
                                },
                            }
                        ),
                    },
                    store=store,
                    http_post=fake_wh_post,
                    secret_loader=lambda p: "local-hook" if "hook" in p else "local-tok",
                    now_fn=lambda: now_dt,
                )
                handle_webhook(
                    {
                        "headers": {"X-Telegram-Bot-Api-Secret-Token": "local-hook"},
                        "body": json.dumps(
                            {
                                "update_id": 952,
                                "message": {
                                    "chat": {"id": "sqlite-sub-2", "type": "private"},
                                    "date": int((now_dt + timedelta(minutes=1)).timestamp()),
                                    "text": "/tonight",
                                },
                            }
                        ),
                    },
                    store=store,
                    http_post=fake_wh_post,
                    secret_loader=lambda p: "local-hook" if "hook" in p else "local-tok",
                    now_fn=lambda: now_dt + timedelta(minutes=1),
                )
                self.assertIn("ELEVATED frost risk", mock_replies[-1])
                handle_webhook(
                    {
                        "headers": {"X-Telegram-Bot-Api-Secret-Token": "local-hook"},
                        "body": json.dumps(
                            {
                                "update_id": 953,
                                "message": {
                                    "chat": {"id": "sqlite-sub-2", "type": "private"},
                                    "date": int((now_dt + timedelta(minutes=2)).timestamp()),
                                    "text": "/stop",
                                },
                            }
                        ),
                    },
                    store=store,
                    http_post=fake_wh_post,
                    secret_loader=lambda p: "local-hook" if "hook" in p else "local-tok",
                    now_fn=lambda: now_dt + timedelta(minutes=2),
                )
                self.assertFalse(store.get_subscriber("sqlite-sub-2")["enabled"])
        finally:
            store.close()

    def test_public_api_allowlists_individual_models_freshness_and_replay_provenance(self) -> None:
        store = SQLitePersistenceStore(":memory:")
        try:
            now_dt = datetime(2026, 12, 17, 10, 30, tzinfo=IST_TZ)
            # Run TEST pipeline so full individual_models are persisted in SQLite.
            cold_json = json.dumps(_four_model_cold_fixture())
            run_local_pipeline(
                store=store,
                mode="TEST",
                night_date="2026-12-18",
                run_id="api-detail-1",
                location_ids=["fatehpur-sikar"],
                http_get=lambda _u, _t: (200, cold_json),
                now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ),
            )
            # Inject an unexpected sensitive-looking key inside stored model & decision to verify strict allowlist!
            rec = store.get_decision_record(
                night_date="2026-12-18",
                location_id="fatehpur-sikar",
                data_mode="TEST",
            )
            assert rec is not None
            dec = rec["decision"]
            dec["internal_secret"] = "SHOULD_NOT_LEAK"
            dec["individual_models"]["jma_seamless"]["chat_id"] = "999999999"
            dec["individual_models"]["jma_seamless"]["bot_token"] = "BOT_SECRET"
            if isinstance(dec.get("coldest_model"), dict):
                dec["coldest_model"]["private_note"] = "SECRET_COLD_NOTE"
            store.put_decision(
                run_id="api-detail-2",
                decision_version="9999-12-31T00:00:00.000000Z",
                decision=dec,
                allow_overwrite=True,
            )

            for route_path in ("/location/fatehpur-sikar", "/decisions"):
                resp = handle_api(
                    {"rawPath": route_path, "queryStringParameters": {"night_date": "2026-12-18", "mode": "TEST"}},
                    store=store,
                    now_fn=lambda: now_dt,
                )
                self.assertEqual(resp["statusCode"], 200)
                body = json.loads(resp["body"])
                card = body["decision"] if route_path.startswith("/location/") else body["decisions"][0]
                self.assertIn("individual_models", card)
                self.assertIn("jma_seamless", card["individual_models"])
                self.assertEqual(card["individual_models"]["jma_seamless"]["risk_band"], "ELEVATED")
                self.assertEqual(card["forecast_age_seconds"], 5400.0)
                self.assertEqual(card["source"], "synthetic-test-fixture")
                self.assertEqual(card["source_provenance"], "synthetic_fixture")
                self.assertNotIn("internal_secret", resp["body"])
                self.assertNotIn("SHOULD_NOT_LEAK", resp["body"])
                self.assertNotIn("999999999", resp["body"])
                self.assertNotIn("BOT_SECRET", resp["body"])
                self.assertNotIn("SECRET_COLD_NOTE", resp["body"])
                self.assertNotIn("chat_id", card["individual_models"]["jma_seamless"])
                self.assertNotIn("bot_token", card["individual_models"]["jma_seamless"])
                if card.get("coldest_model"):
                    self.assertNotIn("private_note", card["coldest_model"])

            # Verify TEST mode decision older than 6 hours becomes STALE with score=None on API read
            stale_test_resp = handle_api(
                {"rawPath": "/location/fatehpur-sikar", "queryStringParameters": {"night_date": "2026-12-18", "mode": "TEST"}},
                store=store,
                now_fn=lambda: datetime(2026, 12, 17, 16, 0, tzinfo=IST_TZ),  # 7h after 09:00 fetch
            )
            stale_test_body = json.loads(stale_test_resp["body"])
            self.assertEqual(stale_test_body["status"], "stale")
            self.assertEqual(stale_test_body["decision"]["decision_status"], "STALE")
            self.assertEqual(stale_test_body["decision"]["risk_band"], "STALE")
            self.assertIsNone(stale_test_body["decision"]["score"])
            self.assertGreater(stale_test_body["decision"]["forecast_age_seconds"], 6 * 3600)

            # Verify REPLAY snapshot import from disk/fixture validates inputs strictly and preserves provenance
            replay_snap = {
                "data_mode": "REPLAY",
                "source": "open-meteo-single-runs",
                "source_url": "https://single-runs-api.open-meteo.com/v1/forecast?run=2026-12-13T18:00",
                "request_params": {"models": "jma_seamless,ecmwf_ifs025,icon_seamless,gfs_seamless"},
                "location_id": "churu-churu",
                "location_label": "Churu",
                "night_date": "2026-12-15",
                "model_run_initialized_at": "2026-12-13T18:00:00+00:00",
                "forecast_availability_basis": "assumed_from_init_plus_margin_hours:6.0h",
                "simulated_decision_at": "2026-12-14T09:00:00+05:30",
                "retrieved_at": now_dt.isoformat(),
                "error": None,
                "raw_response": None,
            }
            import tempfile
            from pathlib import Path

            with tempfile.TemporaryDirectory() as tmpdir:
                # Reject malformed JSON
                bad_json = Path(tmpdir) / "bad.json"
                bad_json.write_text("{not json", encoding="utf-8")
                with self.assertRaises(ValueError):
                    import_replay_snapshot_file(store=store, snapshot_path=bad_json, now_fn=lambda: now_dt)

                # Reject non-REPLAY data_mode
                non_replay = Path(tmpdir) / "live.json"
                non_replay.write_text(json.dumps({**replay_snap, "data_mode": "LIVE"}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    import_replay_snapshot_file(store=store, snapshot_path=non_replay, now_fn=lambda: now_dt)

                # Reject unknown location_id
                bad_loc = Path(tmpdir) / "bad_loc.json"
                bad_loc.write_text(json.dumps({**replay_snap, "location_id": "unknown-place"}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    import_replay_snapshot_file(store=store, snapshot_path=bad_loc, now_fn=lambda: now_dt)

                # Reject future model_run_initialized_at >= simulated_decision_at
                future_run = Path(tmpdir) / "future_run.json"
                future_run.write_text(
                    json.dumps({**replay_snap, "model_run_initialized_at": "2026-12-14T12:00:00+05:30"}),
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    import_replay_snapshot_file(store=store, snapshot_path=future_run, now_fn=lambda: now_dt)

                # Reject run violating conservative 6.0h release margin (00:00Z = 05:30 IST -> 3.5h before 09:00 IST)
                short_margin = Path(tmpdir) / "short_margin.json"
                short_margin.write_text(
                    json.dumps({**replay_snap, "model_run_initialized_at": "2026-12-14T00:00:00+00:00"}),
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    import_replay_snapshot_file(store=store, snapshot_path=short_margin, now_fn=lambda: now_dt)

                # Verify unknown provenance is never fabricated as actual Open-Meteo
                unknown_store = SQLitePersistenceStore(":memory:")
                try:
                    raw_dec = dict(dec)
                    raw_dec.pop("source", None)
                    raw_dec.pop("source_provenance", None)
                    raw_dec["reasons"] = ["Stored decision without explicit source."]
                    unknown_store.put_decision(
                        run_id="unk-1",
                        decision_version="2026-12-17T03:30:00.000000Z",
                        decision=raw_dec,
                        allow_overwrite=True,
                    )
                    unk_resp = handle_api(
                        {"rawPath": "/location/fatehpur-sikar", "queryStringParameters": {"night_date": "2026-12-18", "mode": "TEST"}},
                        store=unknown_store,
                        now_fn=lambda: now_dt,
                    )
                    unk_card = json.loads(unk_resp["body"])["decision"]
                    self.assertEqual(unk_card["source"], "unknown")
                    self.assertEqual(unk_card["source_provenance"], "unknown")
                finally:
                    unknown_store.close()

                # Reject missing provenance fields
                missing_prov = Path(tmpdir) / "missing_prov.json"
                no_basis = {k: v for k, v in replay_snap.items() if k != "forecast_availability_basis"}
                missing_prov.write_text(json.dumps(no_basis), encoding="utf-8")
                with self.assertRaises(ValueError):
                    import_replay_snapshot_file(store=store, snapshot_path=missing_prov, now_fn=lambda: now_dt)

                # Valid replay snapshot imports cleanly and preserves provenance
                snap_file = Path(tmpdir) / "REPLAY_churu.json"
                replay_snap["error"] = "offline_synthetic_replay_check"
                snap_file.write_text(json.dumps(replay_snap), encoding="utf-8")
                imported = import_replay_snapshot_file(store=store, snapshot_path=snap_file, now_fn=lambda: now_dt)
                self.assertTrue(imported["forecast_persisted"])

            rep_resp = handle_api(
                {"rawPath": "/location/churu-churu", "queryStringParameters": {"night_date": "2026-12-15", "mode": "REPLAY"}},
                store=store,
                now_fn=lambda: now_dt,
            )
            rep_card = json.loads(rep_resp["body"])["decision"]
            self.assertEqual(rep_card["data_mode"], "REPLAY")
            self.assertEqual(rep_card["model_run_initialized_at"], "2026-12-13T18:00:00+00:00")
            self.assertIn("assumed_from_init_plus_margin_hours", rep_card["forecast_availability_basis"])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
