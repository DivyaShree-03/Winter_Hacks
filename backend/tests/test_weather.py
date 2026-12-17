"""Offline Gate 1 acceptance tests (W01-W12) using synthetic fixtures and injected HTTP."""

from __future__ import annotations

import copy
from datetime import date, datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from backend.common.openmeteo import (
    ForecastFetchError,
    build_forecast_request,
    fetch_and_extract_location,
    fetch_raw_forecast,
)
from backend.common.settings import IST_TZ, get_location_by_id, load_locations
from backend.common.weather import (
    build_night_window,
    extract_night_forecast,
    resolve_night_date,
)
from backend.tools.fetch_forecast import run_cli

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "synthetic_openmeteo_multi.json"


def _load_synthetic_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


class TestGate1WeatherIngestion(unittest.TestCase):
    """Acceptance tests W01 through W12 from TEST.md."""

    def test_w01_0900_ist_resolves_to_next_morning_and_15_hour_window(self) -> None:
        ref = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
        night_date = resolve_night_date(reference_dt=ref)
        self.assertEqual(night_date, date(2026, 12, 18))

        start, end, slots = build_night_window(night_date)
        self.assertEqual(start, datetime(2026, 12, 17, 18, 0, tzinfo=IST_TZ))
        self.assertEqual(end, datetime(2026, 12, 18, 8, 0, tzinfo=IST_TZ))
        self.assertEqual(len(slots), 15)
        self.assertEqual(slots[0].isoformat(), "2026-12-17T18:00:00+05:30")
        self.assertEqual(slots[-1].isoformat(), "2026-12-18T08:00:00+05:30")

    def test_w02_day_boundary_month_and_year_rollover_no_utc_confusion(self) -> None:
        # 2026-12-31 18:00 UTC is 2026-12-31 23:30 IST -> night_date 2027-01-01
        late_ist = datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc)
        self.assertEqual(resolve_night_date(reference_dt=late_ist), date(2027, 1, 1))

        # 2026-12-31 20:00 UTC is 2027-01-01 01:30 IST -> night_date 2027-01-02
        after_midnight_ist = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(resolve_night_date(reference_dt=after_midnight_ist), date(2027, 1, 2))

        # Leap year Feb 29 rollover
        leap_day_ist = datetime(2028, 2, 29, 9, 0, tzinfo=IST_TZ)
        leap_night = resolve_night_date(reference_dt=leap_day_ist)
        self.assertEqual(leap_night, date(2028, 3, 1))
        start, end, _ = build_night_window(leap_night)
        self.assertEqual(start.date(), date(2028, 2, 29))
        self.assertEqual(end.date(), date(2028, 3, 1))

    def test_w03_daytime_colder_outlier_excluded_from_15_night_hours(self) -> None:
        payload = _load_synthetic_fixture()
        fetched_at = datetime(2026, 12, 17, 9, 12, tzinfo=IST_TZ)
        result = extract_night_forecast(
            payload=payload,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 18),
            fetched_at=fetched_at,
            requested_models=("jma_seamless", "ecmwf_ifs025"),
        )
        self.assertEqual(result["data_status"], "ok")
        jma = result["models"]["jma_seamless"]
        self.assertEqual(len(jma["timestamps"]), 15)
        self.assertEqual(jma["timestamps"][0], "2026-12-17T18:00:00+05:30")
        self.assertEqual(jma["timestamps"][-1], "2026-12-18T08:00:00+05:30")
        # Fixture has -5.0C at 12:00 daytime, which must be excluded
        self.assertEqual(jma["min_temp_c"], 1.8)
        self.assertEqual(jma["min_temp_at"], "2026-12-18T06:00:00+05:30")

    def test_w04_same_hour_features_and_separate_min_dew_point(self) -> None:
        payload = _load_synthetic_fixture()
        fetched_at = datetime(2026, 12, 17, 9, 12, tzinfo=IST_TZ)
        result = extract_night_forecast(
            payload=payload,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 18),
            fetched_at=fetched_at,
            requested_models=("jma_seamless",),
        )
        jma = result["models"]["jma_seamless"]
        # Coldest temperature is 1.8C at 06:00 with dew_point=0.5, RH=91, wind=4.2
        self.assertEqual(jma["min_temp_c"], 1.8)
        self.assertEqual(jma["min_temp_at"], "2026-12-18T06:00:00+05:30")
        self.assertEqual(jma["dew_point_at_min_temp_c"], 0.5)
        self.assertEqual(jma["relative_humidity_at_min_temp_pct"], 91.0)
        self.assertEqual(jma["wind_speed_at_min_temp_kmh"], 4.2)
        # Minimum dew point is -1.2C at 22:00 (different hour)
        self.assertEqual(jma["min_dew_point_c"], -1.2)
        self.assertEqual(jma["min_dew_point_at"], "2026-12-17T22:00:00+05:30")

    def test_w05_null_values_and_missing_night_hour_mark_model_unavailable(self) -> None:
        payload_null = _load_synthetic_fixture()
        # Set 06:00 temperature_2m to None; must not become 0.0
        idx_0600 = payload_null["hourly"]["time"].index("2026-12-18T06:00")
        payload_null["hourly"]["temperature_2m_jma_seamless"][idx_0600] = None

        res_null = extract_night_forecast(
            payload=payload_null,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 18),
            fetched_at=datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ),
            requested_models=("jma_seamless", "ecmwf_ifs025"),
        )
        self.assertEqual(res_null["models"]["jma_seamless"]["status"], "unavailable")
        self.assertEqual(res_null["models"]["ecmwf_ifs025"]["status"], "available")
        self.assertEqual(res_null["data_status"], "partial")

        # Missing night timestamp (remove 03:00)
        payload_missing_hr = _load_synthetic_fixture()
        idx_0300 = payload_missing_hr["hourly"]["time"].index("2026-12-18T03:00")
        for key, arr in payload_missing_hr["hourly"].items():
            del arr[idx_0300]

        res_missing_hr = extract_night_forecast(
            payload=payload_missing_hr,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 18),
            fetched_at=datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ),
            requested_models=("jma_seamless",),
        )
        self.assertEqual(res_missing_hr["data_status"], "unavailable")
        self.assertIn(
            "incomplete_night_window",
            res_missing_hr["models"]["jma_seamless"]["unavailable_reason"],
        )

    def test_w06_duplicate_unsorted_timestamps_and_unexpected_units_rejected(self) -> None:
        fetched_at = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)

        # Duplicate timestamp
        dup_payload = _load_synthetic_fixture()
        dup_payload["hourly"]["time"][4] = dup_payload["hourly"]["time"][3]
        res_dup = extract_night_forecast(
            payload=dup_payload,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 18),
            fetched_at=fetched_at,
            requested_models=("jma_seamless",),
        )
        self.assertEqual(res_dup["data_status"], "unavailable")
        self.assertIn("duplicate_timestamp", res_dup["error"])

        # Unsorted timestamp
        unsorted_payload = _load_synthetic_fixture()
        t4, t5 = unsorted_payload["hourly"]["time"][4], unsorted_payload["hourly"]["time"][5]
        unsorted_payload["hourly"]["time"][4] = t5
        unsorted_payload["hourly"]["time"][5] = t4
        res_unsorted = extract_night_forecast(
            payload=unsorted_payload,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 18),
            fetched_at=fetched_at,
            requested_models=("jma_seamless",),
        )
        self.assertEqual(res_unsorted["data_status"], "unavailable")
        self.assertIn("unsorted_timestamps", res_unsorted["error"])

        # Unexpected unit (°F)
        bad_unit_payload = _load_synthetic_fixture()
        bad_unit_payload["hourly_units"]["temperature_2m_jma_seamless"] = "°F"
        res_unit = extract_night_forecast(
            payload=bad_unit_payload,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 18),
            fetched_at=fetched_at,
            requested_models=("jma_seamless", "ecmwf_ifs025"),
        )
        self.assertEqual(res_unit["models"]["jma_seamless"]["status"], "unavailable")
        self.assertIn("unexpected_unit", res_unit["models"]["jma_seamless"]["unavailable_reason"])
        self.assertEqual(res_unit["models"]["ecmwf_ifs025"]["status"], "available")

    def test_w07_partial_models_recorded_without_substitution(self) -> None:
        payload = _load_synthetic_fixture()
        fetched_at = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
        result = extract_night_forecast(
            payload=payload,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 18),
            fetched_at=fetched_at,
            requested_models=("jma_seamless", "ecmwf_ifs025", "icon_seamless", "gfs_seamless"),
        )
        self.assertEqual(result["data_status"], "partial")
        self.assertEqual(result["available_models"], ["jma_seamless", "ecmwf_ifs025"])
        self.assertIn("icon_seamless", result["unavailable_models"])
        self.assertIn("gfs_seamless", result["unavailable_models"])

    def test_w08_all_missing_or_malformed_json_yields_explicit_unavailable(self) -> None:
        loc = get_location_by_id("fatehpur-sikar")

        def malformed_http_get(_url: str, _timeout: float) -> tuple[int, str]:
            return 200, "{not-valid-json"

        with tempfile.TemporaryDirectory() as tmp:
            summary = fetch_and_extract_location(
                location=loc,
                night_date=date(2026, 12, 18),
                http_get=malformed_http_get,
                max_retries=0,
                snapshot_dir=Path(tmp),
                now_fn=lambda: datetime(2026, 12, 17, 9, 5, tzinfo=IST_TZ),
                data_mode="TEST",
            )
            self.assertEqual(summary["data_status"], "unavailable")
            self.assertEqual(summary["available_models"], [])
            self.assertIn("Malformed JSON", summary["error"])
            snap_path = Path(summary["snapshot_path"])
            self.assertTrue(snap_path.exists())
            self.assertTrue(snap_path.name.startswith("TEST_"))

    def test_w09_bounded_timeout_and_transient_retry_without_network(self) -> None:
        loc = get_location_by_id("fatehpur-sikar")
        req = build_forecast_request(loc, date(2026, 12, 18))
        payload_json = json.dumps(_load_synthetic_fixture())
        sleeps: list[float] = []

        # 1) Transient timeout followed by recovery on 3rd attempt
        calls_recover = {"count": 0}

        def flaky_http_get(_url: str, timeout: float) -> tuple[int, str]:
            self.assertEqual(timeout, 5.0)
            calls_recover["count"] += 1
            if calls_recover["count"] < 3:
                raise TimeoutError("simulated timeout")
            return 200, payload_json

        data, _, attempts = fetch_raw_forecast(
            req,
            http_get=flaky_http_get,
            timeout=5.0,
            max_retries=2,
            backoff_seconds=0.5,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, [0.5, 1.0])
        self.assertIn("hourly", data)

        # 2) Persistent HTTP 503 exhausts bounded retries cleanly
        calls_503 = {"count": 0}

        def always_503(_url: str, _timeout: float) -> tuple[int, str]:
            calls_503["count"] += 1
            raise urllib.error.HTTPError(req.url, 503, "Service Unavailable", hdrs=None, fp=None)

        with self.assertRaises(ForecastFetchError):
            fetch_raw_forecast(
                req,
                http_get=always_503,
                max_retries=2,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(calls_503["count"], 3)

        # 3) Non-transient HTTP 400 fails immediately without retry
        calls_400 = {"count": 0}

        def client_400(_url: str, _timeout: float) -> tuple[int, str]:
            calls_400["count"] += 1
            raise urllib.error.HTTPError(req.url, 400, "Bad Request", hdrs=None, fp=None)

        with self.assertRaises(ForecastFetchError):
            fetch_raw_forecast(req, http_get=client_400, max_retries=2, sleep_fn=lambda _: None)
        self.assertEqual(calls_400["count"], 1)

    def test_w10_request_params_snapshot_and_all_six_locations(self) -> None:
        fixture = _load_synthetic_fixture()
        # Expand fixture so all 4 default models exist
        for m in ("icon_seamless", "gfs_seamless"):
            for var in (
                "temperature_2m",
                "dew_point_2m",
                "relative_humidity_2m",
                "cloud_cover",
                "wind_speed_10m",
            ):
                fixture["hourly"][f"{var}_{m}"] = copy.deepcopy(fixture["hourly"][f"{var}_jma_seamless"])
                fixture["hourly_units"][f"{var}_{m}"] = fixture["hourly_units"][f"{var}_jma_seamless"]

        captured_urls: list[str] = []

        def mock_http_get(url: str, _timeout: float) -> tuple[int, str]:
            captured_urls.append(url)
            return 200, json.dumps(fixture)

        with tempfile.TemporaryDirectory() as tmp:
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                rc = run_cli(
                    [
                        "--all",
                        "--date",
                        "2026-12-18",
                        "--snapshot-dir",
                        tmp,
                        "--data-mode",
                        "TEST",
                        "--json",
                    ],
                    http_get=mock_http_get,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(load_locations()), 6)
            self.assertEqual(len(captured_urls), 6)
            parsed = json.loads(stdout.getvalue())
            self.assertEqual(len(parsed), 6)
            for item in parsed:
                self.assertEqual(item["data_mode"], "TEST")
                self.assertEqual(item["request_params"]["temperature_unit"], "celsius")
                self.assertEqual(item["request_params"]["wind_speed_unit"], "kmh")
                self.assertEqual(item["request_params"]["timezone"], "Asia/Kolkata")
                snap = Path(item["snapshot_path"])
                self.assertTrue(snap.exists())
                self.assertTrue(snap.name.startswith("TEST_"))

    def test_w11_provenance_unknown_issuance_not_equal_to_fetched_at(self) -> None:
        payload = _load_synthetic_fixture()
        fetched_at = datetime(2026, 12, 17, 9, 14, tzinfo=IST_TZ)
        result = extract_night_forecast(
            payload=payload,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 18),
            fetched_at=fetched_at,
            requested_models=("jma_seamless",),
            issuance_time=None,
        )
        self.assertEqual(result["fetched_at"], fetched_at.isoformat())
        self.assertIsNone(result["issuance_time"])
        self.assertIsNone(result["models"]["jma_seamless"]["issuance_time"])

    def test_w12_invalid_location_or_date_fails_with_zero_network_calls(self) -> None:
        called = {"flag": False}

        def fail_if_called(_url: str, _timeout: float) -> tuple[int, str]:
            called["flag"] = True
            raise AssertionError("Network call must not happen for invalid CLI inputs")

        err_buf = io.StringIO()
        with patch("sys.stderr", err_buf):
            rc_loc = run_cli(["--location", "unknown-place"], http_get=fail_if_called)
        self.assertEqual(rc_loc, 2)
        self.assertFalse(called["flag"])
        self.assertIn("Unknown location", err_buf.getvalue())

        err_buf2 = io.StringIO()
        with patch("sys.stderr", err_buf2):
            rc_date = run_cli(
                ["--location", "fatehpur-sikar", "--date", "2026-02-30"],
                http_get=fail_if_called,
            )
        self.assertEqual(rc_date, 2)
        self.assertFalse(called["flag"])
        self.assertIn("Invalid", err_buf2.getvalue())

    def test_w13_hardening_duplicate_models_and_unique_snapshot_names(self) -> None:
        payload = _load_synthetic_fixture()
        fetched_at = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
        with self.assertRaises(ValueError):
            extract_night_forecast(
                payload=payload,
                location_id="fatehpur-sikar",
                location_label="Fatehpur",
                night_date=date(2026, 12, 18),
                fetched_at=fetched_at,
                requested_models=("jma_seamless", "jma_seamless"),
            )

        err_buf = io.StringIO()
        with patch("sys.stderr", err_buf):
            rc_dup = run_cli(
                ["--location", "fatehpur-sikar", "--models", "jma_seamless,jma_seamless"],
                http_get=lambda _u, _t: (200, "{}"),
            )
        self.assertEqual(rc_dup, 2)
        self.assertIn("Duplicate", err_buf.getvalue())

        loc = get_location_by_id("fatehpur-sikar")
        payload_json = json.dumps(payload)
        with tempfile.TemporaryDirectory() as tmp:
            s1 = fetch_and_extract_location(
                location=loc,
                night_date=date(2026, 12, 18),
                models=("jma_seamless", "ecmwf_ifs025"),
                http_get=lambda _u, _t: (200, payload_json),
                now_fn=lambda: fetched_at,
                snapshot_dir=Path(tmp),
                data_mode="TEST",
            )
            s2 = fetch_and_extract_location(
                location=loc,
                night_date=date(2026, 12, 18),
                models=("jma_seamless", "ecmwf_ifs025"),
                http_get=lambda _u, _t: (200, payload_json),
                now_fn=lambda: fetched_at,
                snapshot_dir=Path(tmp),
                data_mode="TEST",
            )
            self.assertNotEqual(s1["snapshot_path"], s2["snapshot_path"])
            self.assertTrue(Path(s1["snapshot_path"]).exists())
            self.assertTrue(Path(s2["snapshot_path"]).exists())
            self.assertTrue(Path(s1["snapshot_path"]).name.startswith("TEST_"))


if __name__ == "__main__":
    unittest.main()
