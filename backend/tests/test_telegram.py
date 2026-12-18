"""Offline Gate 5A tests for Telegram webhook, opt-in/out, and alert delivery safety."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
import unittest
from unittest.mock import patch

from backend.aws.dynamo import DynamoPersistenceStore, from_dynamodb_value, to_dynamodb_value
from backend.aws.telegram_client import sanitize_telegram_error, send_telegram_message
from backend.common.settings import IST_TZ, REPO_ROOT, REQUESTED_MODELS
from backend.handlers.alert_handler import handle_alert
from backend.handlers.fetch_handler import handle_fetch
from backend.handlers.score_handler import handle_score
from backend.handlers.telegram_webhook import handle_webhook
from backend.tools.deploy_guard import validate_deploy_plan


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

        if ConditionExpression and "webhook_status = :processing AND lease_expires_at <= :now_iso" in ConditionExpression:
            if existing is not None:
                if not (
                    existing.get("webhook_status") == vals.get(":processing")
                    and str(existing.get("lease_expires_at") or "") <= str(vals.get(":now_iso") or "")
                ):
                    raise _CondFail()
        elif ConditionExpression and "last_event_at < :ev" in ConditionExpression:
            if existing is not None and existing.get("last_event_at") is not None:
                ex_ev = str(existing.get("last_event_at"))
                new_ev = str(vals.get(":ev"))
                ex_uid = existing.get("last_update_id")
                new_uid = vals.get(":uid")
                newer = ex_ev < new_ev or (ex_ev == new_ev and (ex_uid is None or ex_uid < new_uid))
                if not newer:
                    raise _CondFail()
        elif ConditionExpression and "attribute_not_exists(night_date_location_id) OR webhook_status = :processing" in ConditionExpression:
            if existing is not None and existing.get("webhook_status") != vals.get(":processing"):
                raise _CondFail()
        elif ConditionExpression == "webhook_status = :processing":
            if existing is None or existing.get("webhook_status") != vals.get(":processing"):
                raise _CondFail()
        elif ConditionExpression and "attribute_not_exists" in ConditionExpression and "OR" not in ConditionExpression:
            if existing is not None:
                raise _CondFail()
        elif ConditionExpression == "run_id = :run_id":
            if existing is None or existing.get("run_id") != vals.get(":run_id"):
                raise _CondFail()
        elif ConditionExpression and "run_id <> :run_id" in ConditionExpression:
            if existing is not None:
                if existing.get("run_id") == vals.get(":run_id"):
                    raise _CondFail()
                existing_dv = existing.get("decision_version")
                new_dv = vals.get(":dv")
                if existing_dv is not None and not (existing_dv < new_dv):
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

    def test_score_to_alert_same_run_recovery_fetch_recovery_and_duplicate_claim_protection(self) -> None:
        store, res = _make_gate5_store()
        now_dt = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
        store.put_subscriber(
            {"chat_id": "6101", "chat_type": "private", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True}
        )
        store.put_subscriber(
            {"chat_id": "6102", "chat_type": "private", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True}
        )

        # Build cold 4-model Open-Meteo fixture so fetch -> score -> alert runs end-to-end.
        cold_fixture = json.loads((REPO_ROOT / "backend" / "tests" / "fixtures" / "synthetic_openmeteo_multi.json").read_text(encoding="utf-8"))
        for model_id in REQUESTED_MODELS:
            for var, val in (
                ("temperature_2m", [-1.5] * len(cold_fixture["hourly"]["time"])),
                ("dew_point_2m", [-4.5] * len(cold_fixture["hourly"]["time"])),
                ("relative_humidity_2m", [85.0] * len(cold_fixture["hourly"]["time"])),
                ("cloud_cover", [0.0] * len(cold_fixture["hourly"]["time"])),
                ("wind_speed_10m", [4.0] * len(cold_fixture["hourly"]["time"])),
            ):
                cold_fixture["hourly"][f"{var}_{model_id}"] = val
                cold_fixture["hourly_units"][f"{var}_{model_id}"] = (
                    "°C" if "temp" in var or "dew" in var else ("%" if "humidity" in var or "cloud" in var else "km/h")
                )
        cold_json = json.dumps(cold_fixture)

        http_calls = {"count": 0}

        def cold_http(_u: str, _t: float) -> tuple[int, str]:
            http_calls["count"] += 1
            return 200, cold_json

        # Simulate partial failure where ScoreForecast persisted decisions for fatehpur-sikar
        # and crashed while invoking TelegramAlert on attempt 1.
        alert_attempts = {"count": 0}
        sent_to_chats: list[str] = []

        def telegram_post(_url: str, payload: dict, _timeout: float) -> tuple[int, str]:
            cid = str(payload["chat_id"])
            sent_to_chats.append(cid)
            if cid == "6102":
                raise TimeoutError("ambiguous timeout after POST")
            return 200, json.dumps({"ok": True, "result": {"message_id": len(sent_to_chats)}})

        def fail_first_score_invoke(score_ev: dict) -> None:
            def fail_alert(alert_ev: dict) -> None:
                alert_attempts["count"] += 1
                if alert_attempts["count"] == 1:
                    raise RuntimeError("transient alert invoke failure")
                handle_alert(
                    alert_ev,
                    store=store,
                    http_post=telegram_post,
                    secret_loader=_secret_loader,
                    now_fn=lambda: now_dt + timedelta(minutes=2),
                    delivery_enabled=True,
                )

            with self.assertRaises(RuntimeError):
                handle_score(
                    score_ev,
                    store=store,
                    invoke_alert=fail_alert,
                    delivery_enabled=True,
                    now_fn=lambda: now_dt + timedelta(minutes=1),
                )

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token"}):
            # 1) Fetch succeeds for fatehpur-sikar; async score persists decision then fails invoking alert.
            f1 = handle_fetch(
                {"mode": "LIVE", "night_date": "2026-12-18", "location_ids": ["fatehpur-sikar"]},
                store=store,
                http_get=cold_http,
                invoke_score=fail_first_score_invoke,
                delivery_enabled=True,
                now_fn=lambda: now_dt,
            )
            self.assertTrue(f1["score_invoked"])
            self.assertEqual(alert_attempts["count"], 1)
            self.assertEqual(http_calls["count"], 1)
            dec_rec = store.get_decision_record(night_date="2026-12-18", location_id="fatehpur-sikar", data_mode="LIVE")
            self.assertIsNotNone(dec_rec)
            self.assertIsNone(dec_rec.get("alert_dispatched_run_id"))

            # 2) Fetch retry recovers incomplete score-to-alert dispatch with ZERO duplicate HTTP forecast calls,
            #    and score retry succeeds even though duplicate decision write is rejected (wrote == False)!
            recovered_scores: list[dict] = []

            def recover_score(score_ev: dict) -> None:
                s_res = handle_score(
                    score_ev,
                    store=store,
                    invoke_alert=lambda a_ev: handle_alert(
                        a_ev,
                        store=store,
                        http_post=telegram_post,
                        secret_loader=_secret_loader,
                        now_fn=lambda: now_dt + timedelta(minutes=3),
                        delivery_enabled=True,
                    ),
                    delivery_enabled=True,
                    now_fn=lambda: now_dt + timedelta(minutes=3),
                )
                recovered_scores.append(s_res)

            r_retry = handle_fetch(
                {"mode": "LIVE", "night_date": "2026-12-18", "location_ids": ["fatehpur-sikar"]},
                store=store,
                http_get=cold_http,
                invoke_score=recover_score,
                delivery_enabled=True,
                now_fn=lambda: now_dt + timedelta(minutes=2),
            )
            self.assertEqual(http_calls["count"], 1)
            self.assertTrue(r_retry["score_invoked"])
            self.assertEqual(recovered_scores[0]["skipped_count"], 1)  # Duplicate put_decision rejected
            self.assertTrue(recovered_scores[0]["alert_invoked"])     # Alert STILL recovered for same run_id!
            self.assertEqual(sent_to_chats, ["6101", "6102"])         # 6101 SENT, 6102 UNKNOWN
            self.assertEqual(
                store.get_delivery_record(night_date="2026-12-18", location_id="fatehpur-sikar", chat_id="6102")["attempt_status"],
                "UNKNOWN",
            )

            # 3) Subsequent fetch retry sees alert_dispatched_run_id set -> no re-score;
            #    even if alert is forcibly re-invoked for same run_id, SENT (6101) & UNKNOWN (6102) are NOT resent!
            r_done = handle_fetch(
                {"mode": "LIVE", "night_date": "2026-12-18", "location_ids": ["fatehpur-sikar"]},
                store=store,
                http_get=cold_http,
                invoke_score=lambda _ev: self.fail("Should not re-score once alert_dispatched_run_id is recorded"),
                delivery_enabled=True,
                now_fn=lambda: now_dt + timedelta(minutes=4),
            )
            self.assertFalse(r_done["score_invoked"])

            force_res = handle_score(
                {
                    "night_date": "2026-12-18",
                    "mode": "LIVE",
                    "run_id": r_done["run_id"],
                    "location_ids": ["fatehpur-sikar"],
                    "force_alert": True,
                },
                store=store,
                invoke_alert=lambda a_ev: handle_alert(
                    a_ev,
                    store=store,
                    http_post=telegram_post,
                    secret_loader=_secret_loader,
                    now_fn=lambda: now_dt + timedelta(minutes=5),
                    delivery_enabled=True,
                ),
                delivery_enabled=True,
                now_fn=lambda: now_dt + timedelta(minutes=5),
            )
            self.assertTrue(force_res["alert_invoked"])
            self.assertEqual(sent_to_chats, ["6101", "6102"])  # Zero duplicate sends or UNKNOWN retries!

    def test_superseded_obsolete_run_never_dispatches_alerts(self) -> None:
        store, _ = _make_gate5_store()
        t_old = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
        t_new = datetime(2026, 12, 17, 14, 0, tzinfo=IST_TZ)

        def _elevated_fc(fetched_at_dt: datetime) -> dict:
            return {
                "location_id": "fatehpur-sikar",
                "location_label": "Fatehpur",
                "night_date": "2026-12-18",
                "data_mode": "LIVE",
                "data_status": "ok",
                "fetched_at": fetched_at_dt.isoformat(),
                "requested_models": list(REQUESTED_MODELS),
                "available_models": list(REQUESTED_MODELS),
                "models": {
                    mid: {
                        "model_id": mid,
                        "status": "available",
                        "min_temp_c": -1.5,
                        "min_temp_at": "2026-12-18T05:00:00+05:30",
                        "dew_point_at_min_temp_c": -4.5,
                        "mean_cloud_cover_pct": 0.0,
                        "wind_speed_at_min_temp_kmh": 4.0,
                    }
                    for mid in REQUESTED_MODELS
                },
            }

        store.put_forecast(mode="LIVE", run_id="run-old", summary=_elevated_fc(t_old))
        store.put_forecast(mode="LIVE", run_id="run-new", summary=_elevated_fc(t_new))

        # Newer run persists authoritative decision first.
        handle_score(
            {
                "night_date": "2026-12-18",
                "mode": "LIVE",
                "run_id": "run-new",
                "logical_run_at": t_new.isoformat(),
                "location_ids": ["fatehpur-sikar"],
            },
            store=store,
            invoke_alert=lambda _ev: None,
            delivery_enabled=False,
            now_fn=lambda: t_new,
        )

        # Delayed retry of superseded older run must reject write AND must NOT dispatch alert!
        stale_alerts: list[dict] = []
        old_res = handle_score(
            {
                "night_date": "2026-12-18",
                "mode": "LIVE",
                "run_id": "run-old",
                "logical_run_at": t_old.isoformat(),
                "location_ids": ["fatehpur-sikar"],
            },
            store=store,
            invoke_alert=stale_alerts.append,
            delivery_enabled=True,
            now_fn=lambda: t_new + timedelta(minutes=1),
        )
        self.assertEqual(old_res["updated_count"], 0)
        self.assertEqual(old_res["alert_eligible_locations"], [])
        self.assertFalse(old_res["alert_invoked"])
        self.assertEqual(len(stale_alerts), 0)

        # Even if alert handler was already queued with expected_decision_run_id='run-old', it refuses send.
        store.put_subscriber(
            {"chat_id": "7001", "chat_type": "private", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True}
        )
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token"}):
            blocked_alert = handle_alert(
                {
                    "night_date": "2026-12-18",
                    "mode": "LIVE",
                    "run_id": "run-old",
                    "expected_decision_run_id": "run-old",
                    "location_ids": ["fatehpur-sikar"],
                },
                store=store,
                http_post=lambda _u, _p, _t: self.fail("Superseded run alert must not send Telegram messages"),
                secret_loader=_secret_loader,
                now_fn=lambda: t_new + timedelta(minutes=2),
                delivery_enabled=True,
            )
            self.assertEqual(blocked_alert["sent_count"], 0)
            self.assertEqual(blocked_alert["skipped_locations"]["fatehpur-sikar"], "superseded_run_id")

    def test_privacy_no_chat_ids_tokens_or_secrets_in_payloads_errors_or_records(self) -> None:
        store, res = _make_gate5_store()
        _seed_live_decision(res, location_id="fatehpur-sikar", risk_band="ELEVATED", score=85.0, alert_eligible=True)
        secret_chat_1 = "918273645"
        secret_chat_2 = "546372819"
        secret_bot_token = "123456:ABC-SECRET-BOT-TOKEN"
        secret_hook_token = "super-secret-webhook-value"

        store.put_subscriber(
            {"chat_id": secret_chat_1, "chat_type": "private", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True}
        )
        store.put_subscriber(
            {"chat_id": secret_chat_2, "chat_type": "private", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True}
        )

        # Simulate one recipient succeeding and one raising an exception containing sensitive strings.
        def leaky_post(_url: str, payload: dict, _timeout: float) -> tuple[int, str]:
            cid = str(payload["chat_id"])
            if cid == secret_chat_2:
                raise ValueError(f"boom for chat {secret_chat_2} token {secret_bot_token}")
            return 200, json.dumps({"ok": True, "result": {"message_id": 55}})

        def custom_secrets(name: str) -> str:
            if name.endswith("bot_token"):
                return secret_bot_token
            if name.endswith("webhook_secret"):
                return secret_hook_token
            raise RuntimeError(f"fail with secret {secret_hook_token}")

        now_dt = datetime(2026, 12, 17, 9, 10, tzinfo=IST_TZ)
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token"}):
            # Force finalize_delivery_attempt failure for chat_2 to exercise per-recipient exception handler
            orig_finalize = store.finalize_delivery_attempt

            def flaky_finalize(**kwargs: object) -> None:
                if str(kwargs.get("chat_id")) == secret_chat_2:
                    raise RuntimeError(f"ddb error chat_id={secret_chat_2} token={secret_bot_token}")
                return orig_finalize(**kwargs)  # type: ignore[arg-type]

            store.finalize_delivery_attempt = flaky_finalize  # type: ignore[method-assign]
            alert_res = handle_alert(
                {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "priv-1", "location_ids": ["fatehpur-sikar"]},
                store=store,
                http_post=leaky_post,
                secret_loader=custom_secrets,
                now_fn=lambda: now_dt,
                delivery_enabled=True,
            )

        serialized = json.dumps(alert_res)
        self.assertNotIn(secret_chat_1, serialized)
        self.assertNotIn(secret_chat_2, serialized)
        self.assertNotIn(secret_bot_token, serialized)
        self.assertNotIn("recipient_outcomes", alert_res)
        self.assertEqual(alert_res["sent_count"], 1)
        self.assertEqual(alert_res["unknown_count"], 0)
        self.assertEqual(alert_res["failed_count"], 1)
        self.assertEqual(alert_res["error_count"], 1)
        self.assertEqual(alert_res["location_outcomes"]["fatehpur-sikar"]["sent"], 1)
        self.assertEqual(alert_res["location_outcomes"]["fatehpur-sikar"]["error"], 1)

        # sanitize_telegram_error must strip bot URL tokens, raw tokens, and chat IDs
        sanitized = sanitize_telegram_error(
            f"POST https://api.telegram.org/bot{secret_bot_token}/sendMessage failed for {secret_chat_2}",
            secrets=(secret_bot_token,),
            chat_ids=(secret_chat_2,),
        )
        self.assertNotIn(secret_bot_token, sanitized or "")
        self.assertNotIn(secret_chat_2, sanitized or "")
        self.assertIn("/bot[REDACTED]/", sanitized or "")

        # Secret loader failure in webhook / alert must never leak secret values
        with patch.dict(os.environ, {"TELEGRAM_WEBHOOK_SECRET_SSM_PARAM": "/pala/dev/telegram/missing"}):
            wh_err = handle_webhook(
                _webhook_event({"update_id": 999}),
                store=store,
                secret_loader=custom_secrets,
            )
            self.assertEqual(wh_err["statusCode"], 500)
            self.assertNotIn(secret_hook_token, wh_err["body"])

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/missing"}):
            with self.assertRaises(RuntimeError) as ctx:
                handle_alert(
                    {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "priv-2"},
                    store=store,
                    secret_loader=custom_secrets,
                    delivery_enabled=True,
                )
            self.assertNotIn(secret_hook_token, str(ctx.exception))
            self.assertNotIn(secret_bot_token, str(ctx.exception))

    def test_deploy_guard_preserves_enabled_scheduler_and_safe_defaults(self) -> None:
        tpl = (REPO_ROOT / "template.yaml").read_text(encoding="utf-8")
        self.assertIn("Default: DISABLED", tpl)
        self.assertIn('Default: "false"', tpl)
        self.assertIn("TELEGRAM_DELIVERY_ENABLED: !Ref TelegramDeliveryEnabled", tpl)

        staged = REPO_ROOT / ".aws-sam" / "build" / "template.yaml"
        # Existing pala-dev stack has SchedulerState=ENABLED -> guard preserves ENABLED & enforces false delivery
        plan = validate_deploy_plan(
            stack_name="pala-dev",
            template_path=staged,
            require_built_template=False,
            describe_stack_params=lambda _s, _r, _p: {"SchedulerState": "ENABLED", "TelegramDeliveryEnabled": "false"},
        )
        self.assertEqual(plan.existing_scheduler_state, "ENABLED")
        self.assertEqual(plan.resolved_scheduler_state, "ENABLED")
        self.assertEqual(plan.resolved_delivery_enabled, "false")
        self.assertIn("SchedulerState=ENABLED", plan.parameter_overrides)
        self.assertIn("TelegramDeliveryEnabled=false", plan.parameter_overrides)

        # Disabling live scheduler accidentally raises ValueError
        with self.assertRaises(ValueError):
            validate_deploy_plan(
                stack_name="pala-dev",
                template_path=staged,
                requested_scheduler_state="DISABLED",
                require_built_template=False,
                describe_stack_params=lambda _s, _r, _p: {"SchedulerState": "ENABLED"},
            )

        # Enabling delivery in initial Gate 5B deploy raises ValueError unless explicitly allowed
        with self.assertRaises(ValueError):
            validate_deploy_plan(
                stack_name="pala-dev",
                template_path=staged,
                requested_delivery_enabled="true",
                require_built_template=False,
                describe_stack_params=lambda _s, _r, _p: {"SchedulerState": "ENABLED"},
            )

        # Deploying raw unbuilt template.yaml is blocked
        with self.assertRaises(ValueError):
            validate_deploy_plan(
                stack_name="pala-dev",
                template_path=REPO_ROOT / "template.yaml",
                require_built_template=False,
                describe_stack_params=lambda _s, _r, _p: {"SchedulerState": "ENABLED"},
            )

        # Brand new stack keeps safe DISABLED default
        new_plan = validate_deploy_plan(
            stack_name="pala-fresh",
            template_path=staged,
            require_built_template=False,
            describe_stack_params=lambda _s, _r, _p: {},
        )
        self.assertEqual(new_plan.resolved_scheduler_state, "DISABLED")
        self.assertEqual(new_plan.resolved_delivery_enabled, "false")

    def test_recoverable_stop_processing_and_delayed_subscription_ordering(self) -> None:
        store, _ = _make_gate5_store()
        env_vars = {
            "TELEGRAM_WEBHOOK_SECRET_SSM_PARAM": "/pala/dev/telegram/webhook_secret",
            "TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token",
        }
        sent: list[dict] = []

        def fake_post(_url: str, payload: dict, _timeout: float) -> tuple[int, str]:
            sent.append(payload)
            return 200, json.dumps({"ok": True, "result": {"message_id": len(sent)}})

        t_1000 = int(datetime(2026, 12, 17, 10, 0, tzinfo=IST_TZ).timestamp())
        t_1005 = int(datetime(2026, 12, 17, 10, 5, tzinfo=IST_TZ).timestamp())
        t_1010 = int(datetime(2026, 12, 17, 10, 10, tzinfo=IST_TZ).timestamp())

        with patch.dict(os.environ, env_vars, clear=False):
            # 1) User subscribes at 10:00 IST.
            r_sub = handle_webhook(
                _webhook_event(
                    {"update_id": 801, "message": {"chat": {"id": 8100, "type": "private"}, "date": t_1000, "text": "/location fatehpur-sikar"}}
                ),
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 10, 0, tzinfo=IST_TZ),
            )
            self.assertEqual(r_sub["statusCode"], 200)
            self.assertTrue(store.get_subscriber("8100")["enabled"])

            # 2) User sends /stop at 10:05 IST, but disable_subscriber transiently fails once!
            orig_disable = store.disable_subscriber
            fail_once = {"done": False}

            def flaky_disable(*args: object, **kwargs: object) -> bool:
                if not fail_once["done"]:
                    fail_once["done"] = True
                    raise RuntimeError("transient DynamoDB write timeout")
                return orig_disable(*args, **kwargs)  # type: ignore[arg-type]

            store.disable_subscriber = flaky_disable  # type: ignore[method-assign]
            stop_ev = _webhook_event(
                {"update_id": 802, "message": {"chat": {"id": 8100, "type": "private"}, "date": t_1005, "text": "/stop"}}
            )
            r_stop_err = handle_webhook(
                stop_ev,
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 10, 5, tzinfo=IST_TZ),
            )
            self.assertEqual(r_stop_err["statusCode"], 500)
            self.assertTrue(store.get_subscriber("8100")["enabled"])

            # Retry of the SAME update_id=802 MUST recover (not be dropped as duplicate_ignored)!
            r_stop_ok = handle_webhook(
                stop_ev,
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 10, 6, tzinfo=IST_TZ),
            )
            self.assertEqual(r_stop_ok["statusCode"], 200)
            self.assertEqual(json.loads(r_stop_ok["body"])["action"], "unsubscribed")
            self.assertFalse(store.get_subscriber("8100")["enabled"])

            # Duplicate retry after completion is ignored cleanly.
            r_stop_dup = handle_webhook(
                stop_ev,
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 10, 6, 10, tzinfo=IST_TZ),
            )
            self.assertEqual(json.loads(r_stop_dup["body"])["status"], "duplicate_ignored")

            # 3) Delayed earlier /location (sent 10:00, delivered 10:07) must NOT resurrect stopped user!
            r_delayed_loc = handle_webhook(
                _webhook_event(
                    {"update_id": 800, "message": {"chat": {"id": 8100, "type": "private"}, "date": t_1000, "text": "/location churu-churu"}}
                ),
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 10, 7, tzinfo=IST_TZ),
            )
            self.assertEqual(json.loads(r_delayed_loc["body"])["action"], "stale_subscription_ignored")
            self.assertFalse(store.get_subscriber("8100")["enabled"])

            # 4) Newer /location at 10:10 re-subscribes; delayed earlier /stop (date=10:05) must NOT disable it!
            r_resub = handle_webhook(
                _webhook_event(
                    {"update_id": 805, "message": {"chat": {"id": 8100, "type": "private"}, "date": t_1010, "text": "/location nagaur-nagaur"}}
                ),
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 10, 10, tzinfo=IST_TZ),
            )
            self.assertEqual(json.loads(r_resub["body"])["action"], "location_subscribed")
            r_delayed_stop = handle_webhook(
                _webhook_event(
                    {"update_id": 803, "message": {"chat": {"id": 8100, "type": "private"}, "date": t_1005, "text": "/stop"}}
                ),
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 10, 11, tzinfo=IST_TZ),
            )
            self.assertEqual(json.loads(r_delayed_stop["body"])["action"], "stale_subscription_ignored")
            self.assertTrue(store.get_subscriber("8100")["enabled"])
            self.assertEqual(store.get_subscriber("8100")["location_id"], "nagaur-nagaur")

    def test_alert_revalidates_location_consent_eligibility_and_freshness_before_send(self) -> None:
        store, res = _make_gate5_store()
        _seed_live_decision(res, location_id="fatehpur-sikar", risk_band="ELEVATED", score=85.0, alert_eligible=True)
        # Seed GSI discrepancy: subscriber switched location to nagaur-nagaur, but stale GSI still returns them for fatehpur!
        store.put_subscriber(
            {"chat_id": "8201", "chat_type": "private", "location_id": "nagaur-nagaur", "enabled": True, "consent_given": True}
        )
        store.put_subscriber(
            {"chat_id": "8202", "chat_type": "private", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True}
        )
        store.list_enabled_subscribers_for_location = lambda loc_id: (  # type: ignore[method-assign]
            [{"chat_id": "8201", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True},
             {"chat_id": "8202", "location_id": "fatehpur-sikar", "enabled": True, "consent_given": True}]
            if loc_id == "fatehpur-sikar" else []
        )

        sent_chats: list[str] = []

        def fake_post(_url: str, payload: dict, _timeout: float) -> tuple[int, str]:
            sent_chats.append(str(payload["chat_id"]))
            return 200, json.dumps({"ok": True, "result": {"message_id": len(sent_chats)}})

        # Advance time right after 8202 acquires its SENDING claim, crossing the >6h stale threshold before HTTP POST!
        clock = {"now": datetime(2026, 12, 17, 10, 0, tzinfo=IST_TZ)}
        orig_claim = store.claim_delivery_attempt

        def claim_and_advance_clock(**kwargs: object) -> tuple[bool, str]:
            res_claim = orig_claim(**kwargs)  # type: ignore[arg-type]
            if str(kwargs.get("chat_id")) == "8202":
                clock["now"] = datetime(2026, 12, 17, 15, 5, tzinfo=IST_TZ)  # >6h after 09:00 fetched_at!
            return res_claim

        store.claim_delivery_attempt = claim_and_advance_clock  # type: ignore[method-assign]

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token"}):
            res_alert = handle_alert(
                {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "reval-1", "location_ids": ["fatehpur-sikar"]},
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: clock["now"],
                delivery_enabled=True,
            )
        # 8201 skipped because current subscriber location is nagaur-nagaur;
        # 8202 aborted post-claim because decision became stale mid-run; NO dangling SENDING lease!
        self.assertEqual(sent_chats, [])
        self.assertEqual(res_alert["sent_count"], 0)
        self.assertEqual(res_alert["skipped_count"], 2)
        self.assertEqual(res_alert["outcome_counts"].get("skipped_location_changed"), 1)
        self.assertEqual(res_alert["outcome_counts"].get("skipped_stale_decision"), 1)
        deliv_8202 = store.get_delivery_record(night_date="2026-12-18", location_id="fatehpur-sikar", chat_id="8202")
        self.assertEqual(deliv_8202["attempt_status"], "FAILED")

        # Also test mid-batch decision eligibility change (ELEVATED -> UNCERTAIN) blocking send!
        _seed_live_decision(res, location_id="churu-churu", risk_band="ELEVATED", score=85.0, alert_eligible=True)
        store.put_subscriber(
            {"chat_id": "8203", "chat_type": "private", "location_id": "churu-churu", "enabled": True, "consent_given": True}
        )
        store.list_enabled_subscribers_for_location = lambda loc_id: (  # type: ignore[method-assign]
            [{"chat_id": "8203", "location_id": "churu-churu", "enabled": True, "consent_given": True}]
            if loc_id == "churu-churu" else []
        )

        def claim_and_flip_uncertain(**kwargs: object) -> tuple[bool, str]:
            res_claim = orig_claim(**kwargs)  # type: ignore[arg-type]
            _seed_live_decision(
                res,
                location_id="churu-churu",
                decision_status="UNCERTAIN",
                risk_band="UNCERTAIN",
                score=None,
                alert_eligible=False,
            )
            return res_claim

        store.claim_delivery_attempt = claim_and_flip_uncertain  # type: ignore[method-assign]
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN_SSM_PARAM": "/pala/dev/telegram/bot_token"}):
            res_flip = handle_alert(
                {"night_date": "2026-12-18", "mode": "LIVE", "run_id": "reval-2", "location_ids": ["churu-churu"]},
                store=store,
                http_post=fake_post,
                secret_loader=_secret_loader,
                now_fn=lambda: datetime(2026, 12, 17, 10, 0, tzinfo=IST_TZ),
                delivery_enabled=True,
            )
        self.assertEqual(sent_chats, [])
        self.assertEqual(res_flip["outcome_counts"].get("skipped_alert_eligible_false"), 1)

    def test_ambiguous_connection_failures_and_bounded_telegram_retry_delays(self) -> None:
        import urllib.error
        import socket

        # 1) Ambiguous connection errors (ConnectionResetError, BrokenPipeError, OSError via URLError)
        #    MUST resolve to UNKNOWN on attempt 1 with ZERO internal retries!
        for exc in (
            ConnectionResetError("connection reset by peer"),
            BrokenPipeError("broken pipe after request bytes"),
            urllib.error.URLError(ConnectionResetError("reset in urlopen")),
            urllib.error.URLError(OSError("unexpected EOF during TLS read")),
        ):
            calls = {"n": 0}
            sleeps: list[float] = []

            def fail_post(_u: str, _p: dict, _t: float, _exc: Exception = exc) -> tuple[int, str]:
                calls["n"] += 1
                raise _exc

            res = send_telegram_message(
                bot_token="tok",
                chat_id="8301",
                text="hello",
                http_post=fail_post,
                sleep_fn=sleeps.append,
            )
            self.assertEqual(res.outcome, "UNKNOWN", msg=f"Expected UNKNOWN for {type(exc).__name__}")
            self.assertEqual(res.attempts, 1)
            self.assertEqual(calls["n"], 1)
            self.assertEqual(sleeps, [])

        # 2) Provable pre-send error (ConnectionRefusedError / socket.gaierror) MAY retry boundedly and resolve FAILED
        pre_calls = {"n": 0}
        pre_sleeps: list[float] = []

        def refused_post(_u: str, _p: dict, _t: float) -> tuple[int, str]:
            pre_calls["n"] += 1
            raise urllib.error.URLError(socket.gaierror("DNS failed"))

        res_pre = send_telegram_message(
            bot_token="tok",
            chat_id="8302",
            text="hello",
            http_post=refused_post,
            max_retries=2,
            sleep_fn=pre_sleeps.append,
        )
        self.assertEqual(res_pre.outcome, "FAILED")
        self.assertEqual(pre_calls["n"], 3)
        self.assertEqual(pre_sleeps, [1.0, 2.0])

        # 3) 429 with retry_after=60 > max_retry_delay MUST NOT sleep short or retry early!
        ra_calls = {"n": 0}
        ra_sleeps: list[float] = []

        def big_429(_u: str, _p: dict, _t: float) -> tuple[int, str]:
            ra_calls["n"] += 1
            return 429, json.dumps({"ok": False, "parameters": {"retry_after": 60}})

        res_big_429 = send_telegram_message(
            bot_token="tok",
            chat_id="8303",
            text="hello",
            http_post=big_429,
            max_retries=2,
            max_retry_delay=10.0,
            sleep_fn=ra_sleeps.append,
        )
        self.assertEqual(res_big_429.outcome, "FAILED")
        self.assertEqual(res_big_429.http_status, 429)
        self.assertEqual(ra_calls["n"], 1)
        self.assertEqual(ra_sleeps, [])
        self.assertIn("exceeds_bound:60s", res_big_429.error or "")

        # 4) Multiple 429 within per-attempt bound still respect cumulative max_total_retry_delay
        cum_calls = {"n": 0}
        cum_sleeps: list[float] = []

        def repeat_429(_u: str, _p: dict, _t: float) -> tuple[int, str]:
            cum_calls["n"] += 1
            return 429, json.dumps({"ok": False, "parameters": {"retry_after": 8}})

        res_cum = send_telegram_message(
            bot_token="tok",
            chat_id="8304",
            text="hello",
            http_post=repeat_429,
            max_retries=2,
            max_retry_delay=10.0,
            max_total_retry_delay=12.0,
            sleep_fn=cum_sleeps.append,
        )
        self.assertEqual(res_cum.outcome, "FAILED")
        self.assertEqual(cum_calls["n"], 2)  # Sleeps 8s once; second 8s would hit 16s > 12s so stops!
        self.assertEqual(cum_sleeps, [8.0])


if __name__ == "__main__":
    unittest.main()
