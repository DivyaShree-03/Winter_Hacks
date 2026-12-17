"""Offline unit tests for Gate 4A Lambda handlers, DynamoDB adapters, and safety guards."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import unittest

from backend.aws.dynamo import (
    DynamoPersistenceStore,
    build_deterministic_run_id,
    decision_partition_key,
    from_dynamodb_value,
    to_dynamodb_value,
    utc_version_stamp,
)
from backend.common.settings import IST_TZ, Location, REQUESTED_MODELS, load_locations
from backend.handlers.api_handler import handle_api
from backend.handlers.fetch_handler import handle_fetch
from backend.handlers.score_handler import handle_score

SYNTHETIC_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_openmeteo_multi.json"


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
    """Minimal in-memory DynamoDB table mock enforcing conditional writes."""

    def __init__(self, key_fields: tuple[str, ...]) -> None:
        self.key_fields = key_fields
        self.rows: dict[tuple[str, ...], dict] = {}

    def scan(self) -> dict:
        return {"Items": list(self.rows.values())}

    def get_item(self, *, Key: dict) -> dict:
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

        if ConditionExpression and "attribute_not_exists(location_id) AND attribute_not_exists(night_date_run_id)" in ConditionExpression:
            if existing is not None:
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


class _FakeKeyCondition:
    def __init__(self, field: str, value: str) -> None:
        self.field = field
        self.value = value


def _make_store() -> tuple[DynamoPersistenceStore, _FakeDynamoResource]:
    res = _FakeDynamoResource()
    store = DynamoPersistenceStore(
        locations_table_name="loc",
        forecasts_table_name="fc",
        decisions_table_name="dec",
        dynamodb_resource=res,
    )
    # Monkeypatch query_decisions_for_night on the mock store instance to avoid boto3 Key import.
    def _query(*, night_date: str, data_mode: str = "LIVE") -> list[dict]:
        pk = decision_partition_key(night_date, data_mode)
        return [
            from_dynamodb_value(row)["decision"]
            for (row_pk, _loc), row in res.tables["dec"].rows.items()
            if row_pk == pk
        ]

    store.query_decisions_for_night = _query  # type: ignore[method-assign]
    return store, res


class TestGate4AAwsHandlers(unittest.TestCase):
    """Gate 4A persistence, conditional write, handler chain, and read-only API tests."""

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

    def test_fetch_to_score_pipeline_duplicate_runs_and_no_local_files(self) -> None:
        store, res = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())
        chained_events: list[dict] = []
        fetch_dt = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)

        # First execution persists 6 locations and chains to score handler
        resp1 = handle_fetch(
            {"mode": "LIVE", "night_date": "2026-12-18"},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=chained_events.append,
            now_fn=lambda: fetch_dt,
        )
        self.assertEqual(resp1["persisted_count"], 6)
        self.assertEqual(resp1["duplicate_count"], 0)
        self.assertTrue(resp1["score_invoked"])
        self.assertEqual(len(chained_events), 1)
        self.assertEqual(len(res.tables["fc"].rows), 6)

        # Duplicate execution in same 09:00 hour hits conditional put and does not re-chain
        resp2 = handle_fetch(
            {"mode": "LIVE", "night_date": "2026-12-18"},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=chained_events.append,
            now_fn=lambda: fetch_dt + timedelta(minutes=3),
        )
        self.assertEqual(resp2["persisted_count"], 0)
        self.assertEqual(resp2["duplicate_count"], 6)
        self.assertFalse(resp2["score_invoked"])
        self.assertEqual(len(chained_events), 1)

        # Score handler processes chained event
        score_res = handle_score(
            chained_events[0],
            store=store,
            now_fn=lambda: fetch_dt + timedelta(seconds=10),
        )
        self.assertEqual(score_res["updated_count"], 6)
        self.assertEqual(len(res.tables["dec"].rows), 6)

        # Duplicate score invocation with same run_id is skipped
        score_dup = handle_score(
            chained_events[0],
            store=store,
            now_fn=lambda: fetch_dt + timedelta(seconds=20),
        )
        self.assertEqual(score_dup["updated_count"], 0)
        self.assertEqual(score_dup["skipped_count"], 6)

    def test_older_retry_cannot_overwrite_newer_decision(self) -> None:
        store, _ = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())

        # Newer run at 15:00 IST succeeds first
        t_new = datetime(2026, 12, 17, 15, 0, tzinfo=IST_TZ)
        handle_fetch(
            {"mode": "LIVE", "night_date": "2026-12-18", "run_id": "run-1500"},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_new),
            now_fn=lambda: t_new,
        )

        # Older retry from 09:00 IST arrives late and fails HTTP -> must NOT overwrite 15:00 decision
        t_old = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
        handle_fetch(
            {
                "mode": "LIVE",
                "night_date": "2026-12-18",
                "run_id": "run-0900",
                "location_ids": ["fatehpur-sikar"],
            },
            store=store,
            http_get=lambda _u, _t: (400, "Bad Request"),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_new + timedelta(minutes=5)),
            now_fn=lambda: t_old,
        )

        saved = store.get_decision(night_date="2026-12-18", location_id="fatehpur-sikar", data_mode="LIVE")
        self.assertIsNotNone(saved)
        self.assertEqual(saved["fetched_at"], t_new.isoformat())
        self.assertEqual(saved["decision_status"], "UNCERTAIN")  # Not overwritten by UNAVAILABLE

    def test_score_handler_requires_explicit_night_date_and_run_id(self) -> None:
        store, _ = _make_store()
        with self.assertRaises(ValueError):
            handle_score({}, store=store)
        with self.assertRaises(ValueError):
            handle_score({"night_date": "2026-12-18"}, store=store)

    def test_read_only_api_routes_freshness_stale_and_mode_isolation(self) -> None:
        store, _ = _make_store()
        fixture_json = json.dumps(_full_four_model_fixture())
        t_fetch = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)

        # Populate LIVE decisions
        handle_fetch(
            {"mode": "LIVE", "night_date": "2026-12-18"},
            store=store,
            http_get=lambda _u, _t: (200, fixture_json),
            invoke_score=lambda ev: handle_score(ev, store=store, now_fn=lambda: t_fetch),
            now_fn=lambda: t_fetch,
        )

        # Method guard: POST rejected
        post_resp = handle_api(
            {"requestContext": {"http": {"method": "POST"}}, "rawPath": "/decisions"},
            store=store,
        )
        self.assertEqual(post_resp["statusCode"], 405)

        # Health & locations
        health = handle_api({"rawPath": "/health"}, store=store, now_fn=lambda: t_fetch)
        self.assertEqual(health["statusCode"], 200)
        locs = handle_api({"rawPath": "/locations"}, store=store, now_fn=lambda: t_fetch)
        self.assertEqual(len(json.loads(locs["body"])["locations"]), 6)

        # Fresh read within 6h -> status ok
        fresh_resp = handle_api(
            {"rawPath": "/decisions", "queryStringParameters": {"night_date": "2026-12-18"}},
            store=store,
            now_fn=lambda: t_fetch + timedelta(hours=2),
        )
        fresh_body = json.loads(fresh_resp["body"])
        self.assertEqual(fresh_body["status"], "ok")
        self.assertEqual(len(fresh_body["decisions"]), 6)

        # Stale read (> 6h) -> status stale, score=None, never low-risk
        stale_resp = handle_api(
            {"rawPath": "/decisions", "queryStringParameters": {"night_date": "2026-12-18"}},
            store=store,
            now_fn=lambda: t_fetch + timedelta(hours=7),
        )
        stale_body = json.loads(stale_resp["body"])
        self.assertEqual(stale_body["status"], "stale")
        for card in stale_body["decisions"]:
            self.assertEqual(card["decision_status"], "STALE")
            self.assertEqual(card["risk_band"], "STALE")
            self.assertIsNone(card["score"])

        # Mode isolation: REPLAY query does not return LIVE decisions
        replay_resp = handle_api(
            {
                "rawPath": "/decisions",
                "queryStringParameters": {"night_date": "2026-12-18", "mode": "REPLAY"},
            },
            store=store,
            now_fn=lambda: t_fetch,
        )
        self.assertEqual(json.loads(replay_resp["body"])["status"], "pending")

        # Invalid date & unknown location
        bad_date = handle_api(
            {"rawPath": "/decisions", "queryStringParameters": {"night_date": "2026-02-30"}},
            store=store,
        )
        self.assertEqual(bad_date["statusCode"], 400)

        bad_loc = handle_api({"rawPath": "/location/not-a-place"}, store=store)
        self.assertEqual(bad_loc["statusCode"], 404)


if __name__ == "__main__":
    unittest.main()
