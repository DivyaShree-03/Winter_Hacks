"""Offline unit tests for Gate 4A Lambda handlers, DynamoDB adapters, and reliability hardening."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import re
import unittest

from backend.aws.dynamo import (
    DynamoPersistenceStore,
    build_deterministic_run_id,
    decision_partition_key,
    forecast_sort_key,
    from_dynamodb_value,
    to_dynamodb_value,
)
from backend.common.settings import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    IST_TZ,
    REPO_ROOT,
    REQUESTED_MODELS,
)
from backend.handlers.api_handler import handle_api
from backend.handlers.fetch_handler import handle_fetch
from backend.handlers.score_handler import handle_score

SYNTHETIC_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_openmeteo_multi.json"
TEMPLATE_PATH = REPO_ROOT / "template.yaml"


def _full_four_model_fixture() -> dict:
    data = json.loads(SYNTHETIC_FIXTURE.read_text(encoding="utf-8"))
    for model_id in ("icon_seamless", "gfs_seamless"):
        for var in (
            "temperature_2m",
            "dew_point_2m",
            "relative_humidity_2m",
            "cloud_cover",
            "wind_speed_10m",
        ):
            data["hourly"][f"{var}_{model_id}"] = list(data["hourly"][f"{var}_jma_seamless"])
            data["hourly_units"][f"{var}_{model_id}"] = data["hourly_units"][f"{var}_jma_seamless"]
    return data


class _InMemoryTable:
    """Minimal in-memory DynamoDB table mock enforcing conditional writes and recording read consistency."""

    def __init__(self, key_fields: tuple[str, ...]) -> None:
        self.key_fields = key_fields
        self.rows: dict[tuple[str, ...], dict] = {}
        self.consistent_read_calls: list[bool | None] = []

    def scan(self, *, ConsistentRead: bool | None = None) -> dict:
        self.consistent_read_calls.append(ConsistentRead)
        return {"Items": list(self.rows.values())}

    def get_item(self, *, Key: dict, ConsistentRead: bool | None = None) -> dict:
        self.consistent_read_calls.append(ConsistentRead)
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

        if ConditionExpression == "attribute_not_exists(night_date)":
            if existing is not None:
                raise _FakeConditionalCheckFailed()
        elif (
            ConditionExpression
            and "attribute_not_exists(location_id) AND attribute_not_exists(night_date_run_id)"
            in ConditionExpression
        ):
            if existing is not None:
                raise _FakeConditionalCheckFailed()
        elif ConditionExpression == "run_id = :run_id":
            vals = ExpressionAttributeValues or {}
            if existing is None or existing.get("run_id") != vals.get(":run_id"):
                raise _FakeConditionalCheckFailed()
        elif ConditionExpression and "run_id <> :run_id" in ConditionExpression:
            if existing is not None:
                vals = ExpressionAttributeValues or {}
                if existing.get("run_id") == vals.get(":run_id"):
                    raise _FakeConditionalCheckFailed()
                existing_dv = existing.get("decision_version")
                new_dv = vals.get(":dv")
                if existing_dv is not None and not (existing_dv < new_dv):
                    raise _FakeConditionalCheckFailed()

        self.rows[k] = Item


class _FakeConditionalCheckFailed(Exception):
    """Simulates botocore ConditionalCheckFailedException."""


_FakeConditionalCheckFailed.__name__ = "ConditionalCheckFailedException"


class _FakeDynamoResource:
    def __init__(self) -> None:
        self.tables = {
            "loc": _InMemoryTable(("location_id",)),
            "fc": _InMemoryTable(("location_id", "night_date_run_id")),
            "dec": _InMemoryTable(("night_date", "location_id")),
        }

    def Table(self, name: str) -> _InMemoryTable:
        return self.tables[name]


def _make_store() -> tuple[DynamoPersistenceStore, _FakeDynamoResource]:
    res = _FakeDynamoResource()
    store = DynamoPersistenceStore(
        locations_table_name="loc",
        forecasts_table_name="fc",
        decisions_table_name="dec",
        dynamodb_resource=res,
    )

    def _query(*, night_date: str, data_mode: str = "LIVE") -> list[dict]:
        res.tables["dec"].consistent_read_calls.append(True)
        pk = decision_partition_key(night_date, data_mode)
        return [
            from_dynamodb_value(row)["decision"]
            for (row_pk, _loc), row in res.tables["dec"].rows.items()
            if row_pk == pk
        ]

    store.query_decisions_for_night = _query  # type: ignore[method-assign]
    return store, res


class TestGate4AAwsHandlers(unittest.TestCase):
    """Gate 4A persistence, conditional write, handler chain, and reliability tests."""

    def test_dynamodb_decimal_round_trip_and_non_finite_rejection(self) -> None:
        raw = {
            "flag": True,
            "count": 15,
            "temp": -1.25,
            "nested": [0.0, {"wind": 4.2, "missing": None}],
        }
        encoded = to_dynamodb_value(raw)
        self.assertIs(encoded["flag"], True)
        self.assertIsInstance(encoded["temp"], Decimal)
        self.assertEqual(encoded["temp"], Decimal("-1.25"))

        decoded = from_dynamodb_value(encoded)
        self.assertEqual(decoded, raw)
        self.assertIs(decoded["flag"], True)

        with self.assertRaises(ValueError):
            to_dynamodb_value({"bad": float("nan")})

    def test_deterministic_run_id_and_mode_partition_isolation(self) -> None:
        dt1 = datetime(2026, 12, 17, 9, 0, 5, tzinfo=IST_TZ)
        dt2 = datetime(2026, 12, 17, 9, 14, 59, tzinfo=IST_TZ)
        r1 = build_deterministic_run_id(mode="LIVE", night_date=datetime(2026, 12, 18).date(), reference_dt=dt1)
        r2 = build_deterministic_run_id(mode="LIVE", night_date=datetime(2026, 12, 18).date(), reference_dt=dt2)
        self.assertEqual(r1, r2)
        self.assertEqual(r1, "LIVE-2026-12-18-20261217T0900IST")

        self.assertEqual(decision_partition_key("2026-12-18", "LIVE"), "2026-12-18")
        self.assertEqual(decision_partition_key("2026-12-18", "TEST"), "TEST#2026-12-18")
        self.assertEqual(decision_partition_key("2026-12-18", "REPLAY"), "REPLAY#2026-12-18")
        self.assertEqual(forecast_sort_key("2026-12-18", "LIVE", "r1"), "2026-12-18#LIVE#r1")
        self.assertEqual(forecast_sort_key("2026-12-18", "TEST", "r1"), "2026-12-18#TEST#r1")

    def test_fetch_to_score_pipeline_duplicate_runs_and_retry_recovery(self) -> None:
        store, res = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())
        http_calls = {"count": 0}
        chained_events: list[dict] = []
        fetch_dt = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)

        def counting_http(_u: str, _t: float) -> tuple[int, str]:
            http_calls["count"] += 1
            return 200, fixture_json

        def fail_once_invoke(ev: dict) -> None:
            if not chained_events:
                chained_events.append({"failed": ev})
                raise RuntimeError("transient score invoke failure")
            chained_events.append(ev)

        # Attempt 1: fetches 6 locations, persists them, then score invoke fails
        with self.assertRaises(RuntimeError):
            handle_fetch(
                {"mode": "LIVE", "night_date": "2026-12-18"},
                store=store,
                http_get=counting_http,
                invoke_score=fail_once_invoke,
                now_fn=lambda: fetch_dt,
            )
        self.assertEqual(http_calls["count"], 6)
        self.assertEqual(len(res.tables["fc"].rows), 6)
        self.assertEqual(len(res.tables["dec"].rows), 0)

        # Attempt 2 (retry): zero duplicate Open-Meteo requests AND recovers scoring invocation
        resp2 = handle_fetch(
            {"mode": "LIVE", "night_date": "2026-12-18"},
            store=store,
            http_get=counting_http,
            invoke_score=fail_once_invoke,
            now_fn=lambda: fetch_dt + timedelta(minutes=3),
        )
        self.assertEqual(http_calls["count"], 6)  # No additional HTTP calls!
        self.assertEqual(resp2["persisted_count"], 0)
        self.assertEqual(resp2["duplicate_count"], 6)
        self.assertTrue(resp2["score_invoked"])

        # Score handler completes for all 6 locations
        score_res = handle_score(
            chained_events[-1],
            store=store,
            now_fn=lambda: fetch_dt + timedelta(minutes=4),
        )
        self.assertEqual(score_res["updated_count"], 6)
        self.assertEqual(len(res.tables["dec"].rows), 6)

        # Attempt 3 after scoring succeeded: zero HTTP calls AND does not re-invoke scoring
        resp3 = handle_fetch(
            {"mode": "LIVE", "night_date": "2026-12-18"},
            store=store,
            http_get=counting_http,
            invoke_score=lambda _ev: self.fail("Score must not be re-invoked once run_id is scored"),
            now_fn=lambda: fetch_dt + timedelta(minutes=5),
        )
        self.assertEqual(http_calls["count"], 6)
        self.assertFalse(resp3["score_invoked"])

        # Duplicate score invocation with same run_id is skipped
        score_dup = handle_score(
            chained_events[-1],
            store=store,
            now_fn=lambda: fetch_dt + timedelta(minutes=6),
        )
        self.assertEqual(score_dup["updated_count"], 0)
        self.assertEqual(score_dup["skipped_count"], 6)

    def test_missing_forecast_record_never_synthesizes_fetched_at_or_overwrites_newer_decision(self) -> None:
        store, _ = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())
        t_new = datetime(2026, 12, 17, 15, 0, tzinfo=IST_TZ)

        # Valid decision written first
        handle_fetch(
            {"mode": "LIVE", "night_date": "2026-12-18", "run_id": "run-1500", "location_ids": ["fatehpur-sikar"]},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_new),
            now_fn=lambda: t_new,
        )

        # Score missing forecast record later at 16:00 -> must NOT overwrite 15:00 decision
        missing_res = handle_score(
            {"mode": "LIVE", "night_date": "2026-12-18", "run_id": "run-missing", "location_ids": ["fatehpur-sikar"]},
            store=store,
            now_fn=lambda: t_new + timedelta(hours=1),
        )
        self.assertEqual(missing_res["updated_count"], 0)
        self.assertEqual(missing_res["skipped_count"], 1)
        saved = store.get_decision(night_date="2026-12-18", location_id="fatehpur-sikar", data_mode="LIVE")
        self.assertEqual(saved["fetched_at"], t_new.isoformat())
        self.assertEqual(saved["decision_status"], "UNCERTAIN")

        # When no decision exists yet for another location, missing forecast writes UNAVAILABLE with fetched_at=None
        handle_score(
            {"mode": "LIVE", "night_date": "2026-12-18", "run_id": "run-missing", "location_ids": ["churu-churu"]},
            store=store,
            now_fn=lambda: t_new + timedelta(hours=1),
        )
        churu_dec = store.get_decision(night_date="2026-12-18", location_id="churu-churu", data_mode="LIVE")
        self.assertEqual(churu_dec["decision_status"], "UNAVAILABLE")
        self.assertIsNone(churu_dec["fetched_at"])

    def test_mode_isolation_in_forecast_keys_and_reject_inconsistent_modes(self) -> None:
        store, res = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())
        t_eval = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)

        # Same explicit run_id in TEST and LIVE remain isolated in ForecastsTable
        for mode in ("TEST", "LIVE"):
            handle_fetch(
                {"mode": mode, "night_date": "2026-12-18", "run_id": "shared-run", "location_ids": ["fatehpur-sikar"]},
                store=store,
                http_get=lambda _u, _t: (200, fixture_json),
                now_fn=lambda: t_eval,
            )
        self.assertEqual(len(res.tables["fc"].rows), 2)
        self.assertIn(("fatehpur-sikar", "2026-12-18#TEST#shared-run"), res.tables["fc"].rows)
        self.assertIn(("fatehpur-sikar", "2026-12-18#LIVE#shared-run"), res.tables["fc"].rows)

        # Corrupt/inconsistent stored mode under LIVE key must be rejected
        corrupt_row = res.tables["fc"].rows[("fatehpur-sikar", "2026-12-18#LIVE#shared-run")]
        corrupt_row["summary"]["data_mode"] = "TEST"
        with self.assertRaises(ValueError):
            store.get_forecast(
                location_id="fatehpur-sikar",
                night_date="2026-12-18",
                mode="LIVE",
                run_id="shared-run",
            )
        with self.assertRaises(ValueError):
            handle_score(
                {"mode": "LIVE", "night_date": "2026-12-18", "run_id": "shared-run", "location_ids": ["fatehpur-sikar"]},
                store=store,
                now_fn=lambda: t_eval,
            )

    def test_strongly_consistent_reads_used_in_dynamo_adapter(self) -> None:
        store, res = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())
        t_eval = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)

        handle_fetch(
            {"mode": "LIVE", "night_date": "2026-12-18", "location_ids": ["fatehpur-sikar"]},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_eval),
            now_fn=lambda: t_eval,
        )
        store.get_decision(night_date="2026-12-18", location_id="fatehpur-sikar", data_mode="LIVE")

        self.assertTrue(all(flag is True for flag in res.tables["loc"].consistent_read_calls))
        self.assertTrue(all(flag is True for flag in res.tables["fc"].consistent_read_calls))
        self.assertTrue(all(flag is True for flag in res.tables["dec"].consistent_read_calls))
        self.assertGreater(len(res.tables["fc"].consistent_read_calls), 0)
        self.assertGreater(len(res.tables["dec"].consistent_read_calls), 0)

    def test_stable_logical_run_across_hour_boundary_and_older_run_cannot_overwrite_newer(self) -> None:
        store, _ = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())

        # EventBridge fires at 09:00 IST (03:30Z); first attempt fails after persisting, retry happens at 10:05 IST
        scheduled_0900_utc = "2026-12-17T03:30:00Z"
        r_a = handle_fetch(
            {"mode": "LIVE", "scheduled_time": scheduled_0900_utc, "location_ids": ["fatehpur-sikar"]},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            now_fn=lambda: datetime(2026, 12, 17, 9, 59, tzinfo=IST_TZ),
        )
        r_a_retry = handle_fetch(
            {"mode": "LIVE", "scheduled_time": scheduled_0900_utc, "location_ids": ["fatehpur-sikar"]},
            store=store,
            http_get=lambda _u, _t: self.fail("Should reuse persisted forecast across hour boundary"),
            now_fn=lambda: datetime(2026, 12, 17, 10, 5, tzinfo=IST_TZ),
        )
        self.assertEqual(r_a["run_id"], r_a_retry["run_id"])
        self.assertEqual(r_a["night_date"], r_a_retry["night_date"])

        # Newer logical run (15:00 IST = 09:30Z) runs and scores FIRST
        t_1500 = datetime(2026, 12, 17, 15, 0, tzinfo=IST_TZ)
        r_1500 = handle_fetch(
            {"mode": "LIVE", "scheduled_time": "2026-12-17T09:30:00Z", "location_ids": ["fatehpur-sikar"]},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_1500),
            now_fn=lambda: t_1500,
        )

        # Older logical run (09:00 IST) arrives late at 15:10 IST (wall-clock later!) -> must NOT overwrite 15:00
        late_score = handle_score(
            {
                "mode": "LIVE",
                "night_date": "2026-12-18",
                "run_id": r_a["run_id"],
                "logical_run_at": r_a["logical_run_at"],
                "location_ids": ["fatehpur-sikar"],
            },
            store=store,
            now_fn=lambda: datetime(2026, 12, 17, 15, 10, tzinfo=IST_TZ),
        )
        self.assertEqual(late_score["updated_count"], 0)
        self.assertEqual(late_score["skipped_count"], 1)
        rec = store.get_decision_record(night_date="2026-12-18", location_id="fatehpur-sikar", data_mode="LIVE")
        self.assertEqual(rec["run_id"], r_1500["run_id"])

    def test_template_timeout_budget_and_scheduler_trust_conditions(self) -> None:
        tpl_text = TEMPLATE_PATH.read_text(encoding="utf-8")

        # Worst-case 6-location retry budget: 6 * ((1 + retries)*timeout + sum_backoffs)
        sum_backoff = sum(DEFAULT_RETRY_BACKOFF_SECONDS * (2**i) for i in range(DEFAULT_MAX_RETRIES))
        budget_seconds = 6 * ((1 + DEFAULT_MAX_RETRIES) * DEFAULT_TIMEOUT_SECONDS + sum_backoff)
        match = re.search(
            r"FetchForecastFunction:\s+Type:\s+AWS::Serverless::Function.*?Timeout:\s+(\d+)",
            tpl_text,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        fetch_timeout = int(match.group(1))
        self.assertGreater(fetch_timeout, budget_seconds)

        # Scheduler IAM trust conditions and disabled default
        self.assertIn("Default: DISABLED", tpl_text)
        self.assertIn("aws:SourceAccount:", tpl_text)
        self.assertIn("aws:SourceArn:", tpl_text)
        self.assertIn(":schedule-group/default", tpl_text)
        self.assertIn("<aws.scheduler.scheduled-time>", tpl_text)

    def test_read_only_api_rejects_malformed_future_and_stale_timestamps(self) -> None:
        store, res = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())
        t_fetch = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)

        handle_fetch(
            {"mode": "LIVE", "night_date": "2026-12-18"},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_fetch),
            now_fn=lambda: t_fetch,
        )

        # Stale (> 6h) on single-location route returns top-level status='stale' and score=None
        stale_single = handle_api(
            {"rawPath": "/location/fatehpur-sikar", "queryStringParameters": {"night_date": "2026-12-18"}},
            store=store,
            now_fn=lambda: t_fetch + timedelta(hours=7),
        )
        stale_single_body = json.loads(stale_single["body"])
        self.assertEqual(stale_single_body["status"], "stale")
        self.assertEqual(stale_single_body["decision"]["decision_status"], "STALE")
        self.assertIsNone(stale_single_body["decision"]["score"])

        # Future fetched_at on single-location route -> UNAVAILABLE + status='error' (never 'ok')
        future_single = handle_api(
            {"rawPath": "/location/fatehpur-sikar", "queryStringParameters": {"night_date": "2026-12-18"}},
            store=store,
            now_fn=lambda: t_fetch - timedelta(minutes=5),
        )
        future_body = json.loads(future_single["body"])
        self.assertEqual(future_body["status"], "error")
        self.assertEqual(future_body["decision"]["decision_status"], "UNAVAILABLE")
        self.assertIsNone(future_body["decision"]["score"])

        # Malformed fetched_at in DecisionsTable -> UNAVAILABLE + status='error'
        dec_row = res.tables["dec"].rows[("2026-12-18", "fatehpur-sikar")]
        dec_row["decision"]["fetched_at"] = "not-an-iso-timestamp"
        malformed_single = handle_api(
            {"rawPath": "/location/fatehpur-sikar", "queryStringParameters": {"night_date": "2026-12-18"}},
            store=store,
            now_fn=lambda: t_fetch,
        )
        malformed_body = json.loads(malformed_single["body"])
        self.assertEqual(malformed_body["status"], "error")
        self.assertEqual(malformed_body["decision"]["decision_status"], "UNAVAILABLE")
        self.assertIsNone(malformed_body["decision"]["score"])

    def test_score_requires_explicit_inputs_and_api_routes_enforce_validation(self) -> None:
        store, _ = _make_store()
        with self.assertRaises(ValueError):
            handle_score({}, store=store)
        with self.assertRaises(ValueError):
            handle_score({"night_date": "2026-12-18"}, store=store)

        post_resp = handle_api(
            {"requestContext": {"http": {"method": "POST"}}, "rawPath": "/decisions"},
            store=store,
        )
        self.assertEqual(post_resp["statusCode"], 405)

        t_eval = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
        health = handle_api({"rawPath": "/health"}, store=store, now_fn=lambda: t_eval)
        self.assertEqual(health["statusCode"], 200)
        locs = handle_api({"rawPath": "/locations"}, store=store, now_fn=lambda: t_eval)
        self.assertEqual(len(json.loads(locs["body"])["locations"]), 6)

        bad_date = handle_api(
            {"rawPath": "/decisions", "queryStringParameters": {"night_date": "2026-02-30"}},
            store=store,
        )
        self.assertEqual(bad_date["statusCode"], 400)

        bad_loc = handle_api({"rawPath": "/location/not-a-place"}, store=store)
        self.assertEqual(bad_loc["statusCode"], 404)

        replay_resp = handle_api(
            {"rawPath": "/decisions", "queryStringParameters": {"night_date": "2026-12-18", "mode": "REPLAY"}},
            store=store,
            now_fn=lambda: t_eval,
        )
        self.assertEqual(json.loads(replay_resp["body"])["status"], "pending")

    def test_fetch_forecast_role_has_scoped_get_item_permissions(self) -> None:
        tpl_text = TEMPLATE_PATH.read_text(encoding="utf-8")
        role_match = re.search(
            r"FetchForecastRole:\s+Type:\s+AWS::IAM::Role.*?(?=^\s{2}FetchForecastFunction:)",
            tpl_text,
            re.DOTALL | re.MULTILINE,
        )
        self.assertIsNotNone(role_match)
        role_block = role_match.group(0)

        self.assertRegex(
            role_block,
            r"dynamodb:PutItem\s+- dynamodb:GetItem\s+Resource:\s+!GetAtt ForecastsTable\.Arn",
        )
        self.assertRegex(
            role_block,
            r"dynamodb:GetItem\s+Resource:\s+!GetAtt DecisionsTable\.Arn",
        )
        self.assertNotIn("dynamodb:PutItem\n                Resource: !GetAtt DecisionsTable.Arn", role_block)

    def test_newer_unavailable_replaces_older_while_older_and_malformed_blocked(self) -> None:
        store, res = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())

        # 1) 09:00 IST run succeeds
        t_0900 = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
        handle_fetch(
            {"mode": "LIVE", "scheduled_time": "2026-12-17T03:30:00Z", "location_ids": ["fatehpur-sikar"]},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_0900),
            now_fn=lambda: t_0900,
        )

        # 2) Older 06:00 IST unavailable forecast retry arrives late -> must NOT overwrite 09:00 decision
        t_0600 = datetime(2026, 12, 17, 6, 0, tzinfo=IST_TZ)
        r_0600 = handle_fetch(
            {"mode": "LIVE", "scheduled_time": "2026-12-17T00:30:00Z", "location_ids": ["fatehpur-sikar"]},
            store=store,
            http_get=lambda _u, _t: (400, "Bad Request"),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_0900 + timedelta(minutes=5)),
            now_fn=lambda: t_0600,
        )
        self.assertEqual(r_0600["unavailable_count"], 1)
        still_0900 = store.get_decision_record(night_date="2026-12-18", location_id="fatehpur-sikar", data_mode="LIVE")
        self.assertEqual(still_0900["decision"]["fetched_at"], t_0900.isoformat())

        # 3) Genuinely newer 14:00 IST forecast fails Open-Meteo and persists valid UNAVAILABLE -> MUST replace 09:00
        t_1400 = datetime(2026, 12, 17, 14, 0, tzinfo=IST_TZ)
        handle_fetch(
            {"mode": "LIVE", "scheduled_time": "2026-12-17T08:30:00Z", "location_ids": ["fatehpur-sikar"]},
            store=store,
            http_get=lambda _u, _t: (400, "Outage"),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_1400),
            now_fn=lambda: t_1400,
        )
        replaced = store.get_decision_record(night_date="2026-12-18", location_id="fatehpur-sikar", data_mode="LIVE")
        self.assertEqual(replaced["decision"]["decision_status"], "UNAVAILABLE")
        self.assertEqual(replaced["decision"]["fetched_at"], t_1400.isoformat())

        # Read-only API reports the newer UNAVAILABLE decision as status='error' and score=None
        api_single = handle_api(
            {"rawPath": "/location/fatehpur-sikar", "queryStringParameters": {"night_date": "2026-12-18"}},
            store=store,
            now_fn=lambda: t_1400 + timedelta(minutes=5),
        )
        api_single_body = json.loads(api_single["body"])
        self.assertEqual(api_single_body["status"], "error")
        self.assertEqual(api_single_body["decision"]["decision_status"], "UNAVAILABLE")
        self.assertIsNone(api_single_body["decision"]["score"])

        api_all = handle_api(
            {"rawPath": "/decisions", "queryStringParameters": {"night_date": "2026-12-18"}},
            store=store,
            now_fn=lambda: t_1400 + timedelta(minutes=5),
        )
        api_all_body = json.loads(api_all["body"])
        self.assertEqual(api_all_body["status"], "error")
        self.assertEqual(api_all_body["decisions"][0]["decision_status"], "UNAVAILABLE")

        # 4) Malformed or future fetched_at stored in ForecastsTable must NOT overwrite existing decision
        # First put a valid 15:00 OK decision
        t_1500 = datetime(2026, 12, 17, 15, 0, tzinfo=IST_TZ)
        handle_fetch(
            {"mode": "LIVE", "scheduled_time": "2026-12-17T09:30:00Z", "location_ids": ["fatehpur-sikar"]},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_1500),
            now_fn=lambda: t_1500,
        )
        # Inject a malformed forecast record directly into ForecastsTable with bad fetched_at
        res.tables["fc"].rows[("fatehpur-sikar", "2026-12-18#LIVE#bad-ts")] = to_dynamodb_value(
            {
                "location_id": "fatehpur-sikar",
                "night_date_run_id": "2026-12-18#LIVE#bad-ts",
                "data_mode": "LIVE",
                "summary": {
                    "location_id": "fatehpur-sikar",
                    "location_label": "Fatehpur",
                    "night_date": "2026-12-18",
                    "data_mode": "LIVE",
                    "data_status": "ok",
                    "fetched_at": "not-a-timestamp",
                    "requested_models": list(REQUESTED_MODELS),
                    "models": {},
                },
            }
        )
        bad_res = handle_score(
            {"mode": "LIVE", "night_date": "2026-12-18", "run_id": "bad-ts", "location_ids": ["fatehpur-sikar"]},
            store=store,
            now_fn=lambda: t_1500 + timedelta(minutes=10),
        )
        self.assertEqual(bad_res["updated_count"], 0)
        self.assertEqual(bad_res["skipped_count"], 1)
        preserved = store.get_decision(night_date="2026-12-18", location_id="fatehpur-sikar", data_mode="LIVE")
        self.assertEqual(preserved["fetched_at"], t_1500.isoformat())
        self.assertEqual(preserved["decision_status"], "UNCERTAIN")


if __name__ == "__main__":
    unittest.main()
