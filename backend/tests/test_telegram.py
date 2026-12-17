"""Offline Gate 5A tests for Telegram webhook, opt-in/out, and alert delivery safety."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
import unittest
from unittest.mock import patch

from backend.aws.dynamo import DynamoPersistenceStore, from_dynamodb_value, to_dynamodb_value
from backend.common.settings import IST_TZ, REPO_ROOT, REQUESTED_MODELS
from backend.handlers.alert_handler import handle_alert
from backend.handlers.score_handler import handle_score
from backend.handlers.telegram_webhook import handle_webhook


class _Gate5Table:
    """In-memory DynamoDB mock table supporting conditional expressions for Gate 5 tests."""

    def __init__(self, key_fields: tuple[str, ...]) -> None:
        self.key_fields = key_fields
        self.rows: dict[tuple[str, ...], dict] = {}

    def scan(self, *, ConsistentRead: bool | None = None) -> dict:
        return {"Items": list(self.rows.values())}

    def get_item(self, *, Key: dict, ConsistentRead: bool | None = None) -> dict:
        k = tuple(str(Key[f]) for f in self.key_fields)
        item = self.rows.get(k)
        return {"Item": item} if item is not None else {}

    def put_item(
        self,
        *,
        Item: dict,
        ConditionExpression: str | None = None,
        ExpressionAttributeValues: dict | None = None,
    ) -> None:
        k = tuple(str(Item[f]) for f in self.key_fields)
        existing = self.rows.get(k)
        vals = ExpressionAttributeValues or {}

        if ConditionExpression and "attribute_not_exists" in ConditionExpression and "OR" not in ConditionExpression:
            if existing is not None:
                raise _CondFail()
        elif ConditionExpression and "attempt_status = :sending AND lease_expires_at = :old_lease" in ConditionExpression:
            if (
                existing is None
                or existing.get("attempt_status") != vals.get(":sending")
                or existing.get("lease_expires_at") != vals.get(":old_lease")
            ):
                raise _CondFail()
        elif ConditionExpression and "attempt_status = :failed AND attempt_count = :prev" in ConditionExpression:
            if (
                existing is None
                or existing.get("attempt_status") != vals.get(":failed")
                or existing.get("attempt_count") != vals.get(":prev")
            ):
                raise _CondFail()
        elif ConditionExpression == "attempt_status = :sending":
            if existing is None or existing.get("attempt_status") != vals.get(":sending"):
                raise _CondFail()

        self.rows[k] = Item


class _CondFail(Exception):
    pass


_CondFail.__name__ = "ConditionalCheckFailedException"


class _FakeGate5Dynamo:
    def __init__(self) -> None:
        self.tables = {
            "loc": _Gate5Table(("location_id",)),
            "fc": _Gate5Table(("location_id", "night_date_run_id")),
            "dec": _Gate5Table(("night_date", "location_id")),
            "sub": _Gate5Table(("chat_id",)),
            "deliv": _Gate5Table(("night_date_location_id", "chat_id")),
        }

    def Table(self, name: str) -> _Gate5Table:
        return self.tables[name]


def _make_gate5_store() -> tuple[DynamoPersistenceStore, _FakeGate5Dynamo]:
    res = _FakeGate5Dynamo()
    store = DynamoPersistenceStore(
        locations_table_name="loc",
        forecasts_table_name="fc",
        decisions_table_name="dec",
        subscribers_table_name="sub",
        deliveries_table_name="deliv",
        dynamodb_resource=res,
    )

    def _list_by_loc(location_id: str) -> list[dict]:
        out = []
        for row in res.tables["sub"].rows.values():
            item = from_dynamodb_value(row)
            if (
                item.get("location_id") == location_id
                and item.get("enabled") is True
                and item.get("consent_given") is True
            ):
                out.append(item)
        return sorted(out, key=lambda r: str(r["chat_id"]))

    store.list_enabled_subscribers_for_location = _list_by_loc  # type: ignore[method-assign]
    return store, res


def _seed_live_decision(
    res: _FakeGate5Dynamo,
    *,
    location_id: str = "fatehpur-sikar",
    location_label: str = "Fatehpur",
    night_date: str = "2026-12-18",
    data_mode: str = "LIVE",
    decision_status: str = "OK",
    risk_band: str = "ELEVATED",
    score: float | None = 85.0,
    alert_eligible: bool = True,
    fetched_at: str = "2026-12-17T09:00:00+05:30",
) -> None:
    pk = night_date if data_mode == "LIVE" else f"{data_mode}#{night_date}"
    decision = {
        "location_id": location_id,
        "location_label": location_label,
        "night_date": night_date,
        "data_mode": data_mode,
        "decision_status": decision_status,
        "risk_band": risk_band,
        "score": score,
        "candidate_score": score,
        "model_spread_c": 1.2,
        "available_models": list(REQUESTED_MODELS),
        "missing_models": {},
        "reasons": ["Test seeded decision."],
        "advisory": (
            f"Elevated frost risk tonight in {location_label}. "
            "Check your local agricultural advisory and prepare accordingly."
            if risk_band == "ELEVATED"
            else "Lower frost risk in the available forecast; conditions can change."
        ),
        "fetched_at": fetched_at,
        "evaluated_at": fetched_at,
        "alert_eligible": alert_eligible,
    }
    res.tables["dec"].rows[(pk, location_id)] = to_dynamodb_value(
        {
            "night_date": pk,
            "location_id": location_id,
            "run_id": "run-test",
            "decision_version": "2026-12-17T03:30:00.000000Z",
            "decision_status": decision_status,
            "risk_band": risk_band,
            "score": score,
            "candidate_score": score,
            "fetched_at": fetched_at,
            "evaluated_at": fetched_at,
            "alert_eligible": alert_eligible,
            "decision": decision,
        }
    )


def _webhook_event(update: dict, secret: str = "hook-secret-123") -> dict:
    return {
        "headers": {"X-Telegram-Bot-Api-Secret-Token": secret},
        "body": json.dumps(update),
    }


def _secret_loader(name: str) -> str:
    if name.endswith("webhook_secret"):
        return "hook-secret-123"
    if name.endswith("bot_token"):
        return "test-bot-token-not-real"
    raise RuntimeError(f"Unknown secret {name}")


class TestGate5ATelegram(unittest.TestCase):
    """Gate 5A webhook, opt-in/out, and alert delivery tests."""

    def test_webhook_secret_validation_private_chat_and_update_dedup(self) -> None:
        store, _ = _make_gate5_store()
        sent_messages: list[dict] = []

        def fake_post(_url: str, payload: dict, _timeout: float) -> tuple[int, str]:
            sent_messages.append(payload)
            return 200, json.dumps({"ok": True, "result": {"message_id": len(sent_messages)}})

        env_vars = {
            "TELEGRAM_WEBHOOK_SECRET_SSM_PARAM": "/pala/dev/telegram/webhook_secret",
            "TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token",
        }
        with patch.dict(os.environ, env_vars, clear=False):
            # Missing or wrong secret -> 401
            bad_resp = handle_webhook(
                _webhook_event({"update_id": 1}, secret="wrong"),
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
            )
            self.assertEqual(bad_resp["statusCode"], 401)
            self.assertEqual(len(sent_messages), 0)

            # Group chat ignored
            grp_resp = handle_webhook(
                _webhook_event(
                    {"update_id": 2, "message": {"chat": {"id": -100, "type": "group"}, "text": "/start"}}
                ),
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
            )
            self.assertEqual(json.loads(grp_resp["body"])["status"], "ignored_non_private_chat")
            self.assertEqual(len(sent_messages), 0)

            # Valid /start in private chat + duplicate update_id ignored
            ev = _webhook_event(
                {"update_id": 10, "message": {"chat": {"id": 1001, "type": "private"}, "text": "/start"}}
            )
            r1 = handle_webhook(
                ev,
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 10, 0, tzinfo=IST_TZ),
            )
            self.assertEqual(r1["statusCode"], 200)
            self.assertEqual(len(sent_messages), 1)
            sub = store.get_subscriber("1001")
            self.assertFalse(sub["enabled"])
            self.assertFalse(sub["consent_given"])

            r2 = handle_webhook(
                ev,
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
            )
            self.assertEqual(json.loads(r2["body"])["status"], "duplicate_ignored")
            self.assertEqual(len(sent_messages), 1)

    def test_webhook_commands_opt_in_tonight_stop_help_and_developer_test(self) -> None:
        store, res = _make_gate5_store()
        _seed_live_decision(res, location_id="fatehpur-sikar", risk_band="ELEVATED", score=85.0)
        sent: list[dict] = []

        def fake_post(_url: str, payload: dict, _timeout: float) -> tuple[int, str]:
            sent.append(payload)
            return 200, json.dumps({"ok": True, "result": {"message_id": len(sent)}})

        now_dt = datetime(2026, 12, 17, 11, 0, tzinfo=IST_TZ)
        env_vars = {
            "TELEGRAM_WEBHOOK_SECRET_SSM_PARAM": "/pala/dev/telegram/webhook_secret",
            "TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token",
        }
        with patch.dict(os.environ, env_vars, clear=False):
            # /location invalid
            handle_webhook(
                _webhook_event({"update_id": 20, "message": {"chat": {"id": 2001, "type": "private"}, "text": "/location unknown"}}),
                store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
            )
            self.assertIn("Unknown location", sent[-1]["text"])

            # /location fatehpur-sikar -> explicit opt-in consent
            handle_webhook(
                _webhook_event({"update_id": 21, "message": {"chat": {"id": 2001, "type": "private"}, "text": "/location fatehpur-sikar"}}),
                store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
            )
            sub = store.get_subscriber("2001")
            self.assertTrue(sub["enabled"])
            self.assertTrue(sub["consent_given"])
            self.assertEqual(sub["location_id"], "fatehpur-sikar")

            # /tonight returns persisted LIVE decision
            handle_webhook(
                _webhook_event({"update_id": 22, "message": {"chat": {"id": 2001, "type": "private"}, "text": "/tonight"}}),
                store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
            )
            self.assertIn("ELEVATED frost risk", sent[-1]["text"])

            # /tonight when stale (>6h) never shows low risk
            handle_webhook(
                _webhook_event({"update_id": 23, "message": {"chat": {"id": 2001, "type": "private"}, "text": "/tonight"}}),
                store=store, http_post=fake_post, secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 16, 0, tzinfo=IST_TZ),
            )
            self.assertIn("STALE", sent[-1]["text"])

            # /testalert denied for non-developer user
            handle_webhook(
                _webhook_event({"update_id": 24, "message": {"chat": {"id": 2001, "type": "private"}, "text": "/testalert"}}),
                store=store, http_post=fake_post, secret_loader=_secret_loader,
                now_fn=lambda: now_dt, developer_test_chat_ids={"9999"},
            )
            self.assertIn("Developer-only test command unavailable", sent[-1]["text"])

            # /testalert allowed for consenting developer test chat
            handle_webhook(
                _webhook_event({"update_id": 25, "message": {"chat": {"id": 9999, "type": "private"}, "text": "/location churu-churu"}}),
                store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
            )
            handle_webhook(
                _webhook_event({"update_id": 26, "message": {"chat": {"id": 9999, "type": "private"}, "text": "/testalert"}}),
                store=store, http_post=fake_post, secret_loader=_secret_loader,
                now_fn=lambda: now_dt, developer_test_chat_ids={"9999"},
            )
            self.assertIn("[TEST - NOT A LIVE FROST ALERT]", sent[-1]["text"])

            # /help & /stop
            handle_webhook(
                _webhook_event({"update_id": 27, "message": {"chat": {"id": 2001, "type": "private"}, "text": "/help"}}),
                store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
            )
            self.assertIn("/tonight", sent[-1]["text"])

            handle_webhook(
                _webhook_event({"update_id": 28, "message": {"chat": {"id": 2001, "type": "private"}, "text": "/stop"}}),
                store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
            )
            stopped = store.get_subscriber("2001")
            self.assertFalse(stopped["enabled"])
            self.assertFalse(stopped["consent_given"])

    def test_alert_blocks_disabled_non_live_dry_run_uncertain_stale_unavailable_and_expired(self) -> None:
        store, res = _make_gate5_store()
        store.put_subscriber(
            {"chat_id": "3001", "chat_type": "private", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True}
        )
        sent: list[dict] = []

        def fake_post(_url: str, payload: dict, _timeout: float) -> tuple[int, str]:
            sent.append(payload)
            return 200, json.dumps({"ok": True, "result": {"message_id": 1}})

        now_dt = datetime(2026, 12, 17, 10, 0, tzinfo=IST_TZ)

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token"}):
            # Default disabled flag -> blocked
            r_dis = handle_alert(
                {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "r1"},
                store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
                delivery_enabled=False,
            )
            self.assertEqual(r_dis["status"], "delivery_disabled")

            # TEST / REPLAY modes -> blocked
            for m in ("TEST", "REPLAY"):
                r_mode = handle_alert(
                    {"night_date": "2026-12-18", "mode": m, "run_id": "r1"},
                    store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
                    delivery_enabled=True,
                )
                self.assertEqual(r_mode["status"], "blocked_non_live_mode")

            # UNCERTAIN, STALE, UNAVAILABLE, MINIMAL, alert_eligible=False, expired night
            _seed_live_decision(res, location_id="fatehpur-sikar", decision_status="UNCERTAIN", risk_band="UNCERTAIN", score=None, alert_eligible=False)
            _seed_live_decision(res, location_id="churu-churu", decision_status="OK", risk_band="MINIMAL", score=0.0, alert_eligible=False)
            _seed_live_decision(res, location_id="nagaur-nagaur", decision_status="OK", risk_band="ELEVATED", score=80.0, alert_eligible=False)
            _seed_live_decision(res, location_id="bharatpur-bharatpur", decision_status="OK", risk_band="ELEVATED", score=80.0, alert_eligible=True, fetched_at="2026-12-17T03:00:00+05:30")

            r_gates = handle_alert(
                {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "r1"},
                store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
                delivery_enabled=True,
            )
            self.assertEqual(r_gates["sent_count"], 0)
            self.assertEqual(r_gates["skipped_locations"]["fatehpur-sikar"], "alert_eligible_false")
            self.assertEqual(r_gates["skipped_locations"]["bharatpur-bharatpur"], "stale_decision")

            # Valid ELEVATED but after 18:00 IST (expired night) -> blocked
            _seed_live_decision(res, location_id="fatehpur-sikar", decision_status="OK", risk_band="ELEVATED", score=85.0, alert_eligible=True, fetched_at="2026-12-17T15:00:00+05:30")
            r_exp = handle_alert(
                {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "r1", "location_ids": ["fatehpur-sikar"]},
                store=store, http_post=fake_post, secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 18, 0, tzinfo=IST_TZ),
                delivery_enabled=True,
            )
            self.assertEqual(r_exp["sent_count"], 0)
            self.assertEqual(r_exp["skipped_locations"]["fatehpur-sikar"], "expired_night_window_started")

            # dry_run sends nothing
            r_dry = handle_alert(
                {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "r1", "location_ids": ["fatehpur-sikar"], "dry_run": True},
                store=store, http_post=fake_post, secret_loader=_secret_loader, now_fn=lambda: now_dt,
                delivery_enabled=True,
            )
            self.assertEqual(r_dry["status"], "dry_run")
            self.assertEqual(len(sent), 0)

    def test_per_recipient_claims_duplicate_protection_403_429_and_unknown_hold(self) -> None:
        store, res = _make_gate5_store()
        _seed_live_decision(res, location_id="fatehpur-sikar", decision_status="OK", risk_band="ELEVATED", score=85.0, alert_eligible=True)
        # Four independent recipients in Fatehpur:
        # 4001: succeeds (200)
        # 4002: 403 blocked -> disables subscriber, does not block 4001/4003/4004
        # 4003: 429 once then 200 -> succeeds on bounded retry
        # 4004: TimeoutError -> held as UNKNOWN, never auto-resent
        for cid in ("4001", "4002", "4003", "4004"):
            store.put_subscriber(
                {"chat_id": cid, "chat_type": "private", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True}
            )

        calls: dict[str, int] = {}

        def mock_post(_url: str, payload: dict, _timeout: float) -> tuple[int, str]:
            cid = str(payload["chat_id"])
            calls[cid] = calls.get(cid, 0) + 1
            if cid == "4001":
                return 200, json.dumps({"ok": True, "result": {"message_id": 101}})
            if cid == "4002":
                return 403, json.dumps({"ok": False, "error_code": 403})
            if cid == "4003":
                if calls[cid] == 1:
                    return 429, json.dumps({"ok": False, "parameters": {"retry_after": 1}})
                return 200, json.dumps({"ok": True, "result": {"message_id": 103}})
            raise TimeoutError("read timeout after sendMessage POST")

        now_dt = datetime(2026, 12, 17, 9, 5, tzinfo=IST_TZ)
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token"}):
            r1 = handle_alert(
                {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "run-1", "location_ids": ["fatehpur-sikar"]},
                store=store, http_post=mock_post, secret_loader=_secret_loader,
                now_fn=lambda: now_dt, delivery_enabled=True,
            )
            self.assertEqual(r1["sent_count"], 2)     # 4001 and 4003
            self.assertEqual(r1["failed_count"], 1)   # 4002 (403)
            self.assertEqual(r1["unknown_count"], 1)  # 4004 (TimeoutError -> UNKNOWN)
            self.assertFalse(store.get_subscriber("4002")["enabled"])
            self.assertEqual(store.get_delivery_record(night_date="2026-12-18", location_id="fatehpur-sikar", chat_id="4004")["attempt_status"], "UNKNOWN")

            # Re-run must NOT resend SENT (4001, 4003) or UNKNOWN (4004) or disabled 4002!
            r2 = handle_alert(
                {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "run-2", "location_ids": ["fatehpur-sikar"]},
                store=store, http_post=mock_post, secret_loader=_secret_loader,
                now_fn=lambda: now_dt + timedelta(minutes=2), delivery_enabled=True,
            )
            self.assertEqual(r2["sent_count"], 0)
            self.assertEqual(calls["4001"], 1)
            self.assertEqual(calls["4003"], 2)  # 1 initial 429 + 1 retry
            self.assertEqual(calls["4004"], 1)  # Held UNKNOWN, never retried

    def test_expired_sending_lease_transitions_to_unknown_and_score_chaining_respects_flag(self) -> None:
        store, res = _make_gate5_store()
        now_dt = datetime(2026, 12, 17, 9, 5, tzinfo=IST_TZ)

        # Simulate crashed worker holding an expired SENDING lease
        claimed, _ = store.claim_delivery_attempt(
            night_date="2026-12-18",
            location_id="fatehpur-sikar",
            chat_id="5001",
            run_id="crashed-run",
            now_iso=now_dt.isoformat(),
            lease_expires_at=(now_dt + timedelta(seconds=30)).isoformat(),
        )
        self.assertTrue(claimed)

        # Later invocation sees expired lease -> transitions to UNKNOWN and refuses resend
        claimed_later, reason = store.claim_delivery_attempt(
            night_date="2026-12-18",
            location_id="fatehpur-sikar",
            chat_id="5001",
            run_id="next-run",
            now_iso=(now_dt + timedelta(minutes=2)).isoformat(),
            lease_expires_at=(now_dt + timedelta(minutes=3)).isoformat(),
        )
        self.assertFalse(claimed_later)
        self.assertEqual(reason, "expired_lease_held_unknown")
        self.assertEqual(
            store.get_delivery_record(night_date="2026-12-18", location_id="fatehpur-sikar", chat_id="5001")["attempt_status"],
            "UNKNOWN",
        )

        # Verify template keeps TelegramDeliveryEnabled default false and SchedulerState DISABLED
        tpl = (REPO_ROOT / "template.yaml").read_text(encoding="utf-8")
        self.assertIn('Default: "false"', tpl)
        self.assertIn("Default: DISABLED", tpl)

        # Score handler does not invoke alert when delivery_enabled=False
        alert_calls: list[dict] = []
        elevated_summary = {
            "location_id": "fatehpur-sikar",
            "location_label": "Fatehpur",
            "night_date": "2026-12-18",
            "data_mode": "LIVE",
            "data_status": "ok",
            "fetched_at": now_dt.isoformat(),
            "requested_models": list(REQUESTED_MODELS),
            "available_models": list(REQUESTED_MODELS),
            "models": {
                mid: {
                    "model_id": mid,
                    "status": "available",
                    "min_temp_c": -1.0,
                    "min_temp_at": "2026-12-18T05:00:00+05:30",
                    "dew_point_at_min_temp_c": -4.0,
                    "mean_cloud_cover_pct": 0.0,
                    "wind_speed_at_min_temp_kmh": 4.0,
                }
                for mid in REQUESTED_MODELS
            },
        }
        store.put_forecast(mode="LIVE", run_id="r-elev", summary=elevated_summary)
        store.put_forecast(
            mode="LIVE",
            run_id="r-elev-2",
            summary={**elevated_summary, "fetched_at": (now_dt + timedelta(minutes=1)).isoformat()},
        )
        s_off = handle_score(
            {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "r-elev", "location_ids": ["fatehpur-sikar"]},
            store=store,
            invoke_alert=alert_calls.append,
            delivery_enabled=False,
            now_fn=lambda: now_dt,
        )
        self.assertFalse(s_off["alert_invoked"])
        self.assertEqual(len(alert_calls), 0)

        s_on = handle_score(
            {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "r-elev-2", "location_ids": ["fatehpur-sikar"]},
            store=store,
            invoke_alert=alert_calls.append,
            delivery_enabled=True,
            now_fn=lambda: now_dt + timedelta(minutes=1),
        )
        self.assertTrue(s_on["alert_invoked"])
        self.assertEqual(len(alert_calls), 1)


if __name__ == "__main__":
    unittest.main()
