"""Offline tests for Gate 3 historical Single Runs replay engine."""

from __future__ import annotations

from datetime import date, datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.common.replay import (
    build_replay_night_slots,
    build_single_run_request,
    extract_replay_night_forecast,
    fetch_and_replay_location,
    score_replay_summary,
    select_archived_run,
)
from backend.common.scoring import score_weather_summary
from backend.common.settings import IST_TZ, REQUESTED_MODELS, get_location_by_id
from backend.tools.replay_forecast import run_cli


def _make_synthetic_single_run_payload(
    *,
    night_temps_by_model: dict[str, list[float]] | None = None,
    daytime_outlier_c: float = -12.0,
) -> dict:
    """Build a clearly labelled SYNTHETIC_TEST Single Runs API payload."""
    # Covers 2026-12-14 05:30 IST (00:00Z) through 2026-12-15 11:30 IST (06:00Z)
    start_utc = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    times_ist = [
        (start_utc.astimezone(IST_TZ).replace(minute=30) if False else None)
    ]
    from datetime import timedelta

    times_ist = [
        (start_utc + timedelta(hours=h)).astimezone(IST_TZ).strftime("%Y-%m-%dT%H:%M")
        for h in range(31)
    ]

    default_night = [12.0, 10.0, 8.0, 6.0, 4.0, 2.0, 1.0, 0.5, 0.0, -0.5, -1.0, -0.8, 0.2, 2.0]
    hourly: dict = {"time": times_ist}
    hourly_units: dict = {"time": "iso8601"}

    for model_id in REQUESTED_MODELS:
        night_vals = (night_temps_by_model or {}).get(model_id, default_night)
        assert len(night_vals) == 14
        temps: list[float] = []
        dew_points: list[float] = []
        rhs: list[float] = []
        clouds: list[float] = []
        winds: list[float] = []

        night_idx = 0
        for ts in times_ist:
            if "2026-12-14T18:00" <= ts <= "2026-12-15T08:00":
                temps.append(night_vals[night_idx])
                dew_points.append(-3.5)
                rhs.append(75.0)
                clouds.append(5.0)
                winds.append(3.0)
                night_idx += 1
            else:
                # Daytime outlier colder than night; must be excluded
                temps.append(daytime_outlier_c)
                dew_points.append(-15.0)
                rhs.append(40.0)
                clouds.append(10.0)
                winds.append(6.0)

        hourly[f"temperature_2m_{model_id}"] = temps
        hourly[f"dew_point_2m_{model_id}"] = dew_points
        hourly[f"relative_humidity_2m_{model_id}"] = rhs
        hourly[f"cloud_cover_{model_id}"] = clouds
        hourly[f"wind_speed_10m_{model_id}"] = winds
        hourly_units[f"temperature_2m_{model_id}"] = "°C"
        hourly_units[f"dew_point_2m_{model_id}"] = "°C"
        hourly_units[f"relative_humidity_2m_{model_id}"] = "%"
        hourly_units[f"cloud_cover_{model_id}"] = "%"
        hourly_units[f"wind_speed_10m_{model_id}"] = "km/h"

    return {
        "_fixture_label": "SYNTHETIC_TEST",
        "latitude": 27.99486,
        "longitude": 74.95628,
        "utc_offset_seconds": 19800,
        "timezone": "Asia/Kolkata",
        "hourly_units": hourly_units,
        "hourly": hourly,
    }


class TestGate3ReplayEngine(unittest.TestCase):
    """Gate 3 replay timing, availability margin, isolation, and extraction tests."""

    def test_reject_future_and_insufficient_margin_runs(self) -> None:
        sim_decision = datetime(2026, 12, 14, 9, 0, tzinfo=IST_TZ)  # 03:30 UTC

        # Future run (2026-12-14 06:00Z > 03:30Z) rejected
        with self.assertRaises(ValueError):
            select_archived_run(
                sim_decision,
                explicit_run_utc=datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc),
            )

        # Initialization vs availability: 2026-12-14 00:00Z is only 3.5h before 03:30Z -> rejected under 6h margin
        with self.assertRaises(ValueError):
            select_archived_run(
                sim_decision,
                explicit_run_utc=datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc),
                min_release_margin_hours=6.0,
            )

        # Automatic selection chooses 2026-12-13 18:00Z (9.5h before 03:30Z) and documents assumption
        run_utc, basis = select_archived_run(sim_decision, min_release_margin_hours=6.0)
        self.assertEqual(run_utc, datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc))
        self.assertIn("assumed", basis.lower())

    def test_single_run_request_omits_start_and_end_date(self) -> None:
        loc = get_location_by_id("fatehpur-sikar")
        req = build_single_run_request(
            location=loc,
            run_init_utc=datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc),
        )
        self.assertIn("single-runs-api.open-meteo.com", req.url)
        self.assertEqual(req.params["run"], "2026-12-13T18:00")
        self.assertNotIn("start_date", req.params)
        self.assertNotIn("end_date", req.params)

    def test_correct_historical_overnight_window_excludes_daytime_outliers(self) -> None:
        slots = build_replay_night_slots(date(2026, 12, 15))
        self.assertEqual(len(slots), 14)
        self.assertEqual(slots[0].isoformat(), "2026-12-14T18:30:00+05:30")
        self.assertEqual(slots[-1].isoformat(), "2026-12-15T07:30:00+05:30")

        payload = _make_synthetic_single_run_payload(daytime_outlier_c=-15.0)
        sim_decision = datetime(2026, 12, 14, 9, 0, tzinfo=IST_TZ)
        retrieved_at = datetime(2026, 12, 17, 17, 45, tzinfo=IST_TZ)
        run_init = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)

        summary = extract_replay_night_forecast(
            payload=payload,
            location_id="fatehpur-sikar",
            location_label="Fatehpur",
            night_date=date(2026, 12, 15),
            model_run_initialized_at=run_init,
            forecast_availability_basis="assumed_from_init_plus_margin_hours:6.0h",
            simulated_decision_at=sim_decision,
            retrieved_at=retrieved_at,
            source_url="https://single-runs-api.open-meteo.com/v1/forecast?test=1",
        )
        self.assertEqual(summary["data_status"], "ok")
        self.assertEqual(summary["data_mode"], "REPLAY")
        self.assertIsNone(summary["fetched_at"])
        self.assertEqual(summary["retrieved_at"], retrieved_at.isoformat())
        self.assertEqual(summary["simulated_decision_at"], sim_decision.isoformat())
        for mid in REQUESTED_MODELS:
            # Daytime -15.0C must be excluded; night min is -1.0C
            self.assertEqual(summary["models"][mid]["min_temp_c"], -1.0)
            self.assertEqual(len(summary["models"][mid]["timestamps"]), 14)

    def test_replay_isolation_from_live_and_elevated_never_alerts(self) -> None:
        loc = get_location_by_id("fatehpur-sikar")
        payload = _make_synthetic_single_run_payload()  # min_temp = -1.0C across all 4 -> ELEVATED
        sim_decision = datetime(2026, 12, 14, 9, 0, tzinfo=IST_TZ)
        present_retrieval = datetime(2026, 12, 17, 17, 50, tzinfo=IST_TZ)

        with tempfile.TemporaryDirectory() as tmp:
            res = fetch_and_replay_location(
                location=loc,
                simulated_decision_at=sim_decision,
                http_get=lambda _u, _t: (200, json.dumps(payload)),
                now_fn=lambda: present_retrieval,
                snapshot_dir=Path(tmp),
            )
            dec = res["decision"]
            self.assertEqual(dec["data_mode"], "REPLAY")
            self.assertEqual(dec["decision_status"], "OK")
            self.assertEqual(dec["risk_band"], "ELEVATED")
            self.assertFalse(dec["alert_eligible"])
            self.assertIsNone(dec["fetched_at"])
            self.assertEqual(dec["retrieved_at"], present_retrieval.isoformat())
            self.assertEqual(dec["simulated_decision_at"], sim_decision.isoformat())
            self.assertTrue(Path(res["snapshot_path"]).name.startswith("REPLAY_"))

            # Cannot promote REPLAY summary into LIVE via Gate 2 scorer
            with self.assertRaises(ValueError):
                score_weather_summary(res["summary"], evaluated_at=sim_decision, data_mode="LIVE")

    def test_replay_model_disagreement_produces_uncertain_with_candidate_score(self) -> None:
        loc = get_location_by_id("fatehpur-sikar")
        payload = _make_synthetic_single_run_payload(
            night_temps_by_model={
                "jma_seamless": [8.0] * 13 + [-0.2],
                "ecmwf_ifs025": [12.0] * 13 + [7.7],
                "icon_seamless": [11.0] * 13 + [7.5],
                "gfs_seamless": [12.0] * 13 + [8.4],
            }
        )
        sim_decision = datetime(2026, 12, 14, 9, 0, tzinfo=IST_TZ)
        with tempfile.TemporaryDirectory() as tmp:
            res = fetch_and_replay_location(
                location=loc,
                simulated_decision_at=sim_decision,
                http_get=lambda _u, _t: (200, json.dumps(payload)),
                now_fn=lambda: datetime(2026, 12, 17, 17, 50, tzinfo=IST_TZ),
                snapshot_dir=Path(tmp),
            )
        dec = res["decision"]
        self.assertEqual(dec["decision_status"], "UNCERTAIN")
        self.assertEqual(dec["risk_band"], "UNCERTAIN")
        self.assertIsNone(dec["score"])
        self.assertIsNotNone(dec["candidate_score"])
        self.assertAlmostEqual(dec["model_spread_c"], 8.6, places=2)
        self.assertFalse(dec["alert_eligible"])

    def test_cli_replay_rejects_future_explicit_run_without_network(self) -> None:
        called = {"flag": False}

        def fail_if_called(_u: str, _t: float) -> tuple[int, str]:
            called["flag"] = True
            raise AssertionError("Network must not be called")

        err = io.StringIO()
        with patch("sys.stderr", err):
            rc = run_cli(
                [
                    "--location",
                    "fatehpur-sikar",
                    "--decision-at",
                    "2026-12-14T09:00:00+05:30",
                    "--run-utc",
                    "2026-12-14T00:00:00+00:00",
                ],
                http_get=fail_if_called,
            )
        self.assertEqual(rc, 2)
        self.assertFalse(called["flag"])
        self.assertIn("rejected", err.getvalue().lower())


if __name__ == "__main__":
    unittest.main()
