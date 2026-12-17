"""Automated unit and CLI tests for Gate 2 frost-risk decision engine."""

from __future__ import annotations

from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.common.scoring import (
    DEFAULT_SCORING_CONFIG,
    ScoringConfig,
    classify_risk_band,
    score_single_model,
    score_weather_summary,
    wind_adjustment,
)
from backend.common.settings import IST_TZ, REQUESTED_MODELS
from backend.tools.score_forecast import run_cli


def _make_model_entry(
    model_id: str,
    *,
    min_temp_c: float,
    dew_point_c: float = 0.0,
    mean_cloud_pct: float = 20.0,
    wind_kmh: float = 4.0,
    status: str = "available",
    unavailable_reason: str | None = None,
) -> dict:
    if status != "available":
        return {
            "model_id": model_id,
            "status": "unavailable",
            "unavailable_reason": unavailable_reason or "unavailable",
        }
    return {
        "model_id": model_id,
        "status": "available",
        "min_temp_c": min_temp_c,
        "min_temp_at": "2026-12-18T05:00:00+05:30",
        "dew_point_at_min_temp_c": dew_point_c,
        "relative_humidity_at_min_temp_pct": 80.0,
        "wind_speed_at_min_temp_kmh": wind_kmh,
        "min_dew_point_c": dew_point_c,
        "min_dew_point_at": "2026-12-18T05:00:00+05:30",
        "mean_cloud_cover_pct": mean_cloud_pct,
    }


def _make_summary(
    models: dict[str, dict],
    *,
    fetched_at: datetime | None = None,
    data_mode: str = "LIVE",
    data_status: str = "ok",
    location_id: str = "fatehpur-sikar",
    location_label: str = "Fatehpur",
) -> dict:
    fetch_dt = fetched_at or datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
    available = [mid for mid, m in models.items() if m.get("status") == "available"]
    return {
        "location_id": location_id,
        "location_label": location_label,
        "night_date": "2026-12-18",
        "data_mode": data_mode,
        "data_status": data_status,
        "fetched_at": fetch_dt.isoformat(),
        "requested_models": list(models.keys()),
        "available_models": available,
        "models": models,
    }


class TestGate2ScoringEngine(unittest.TestCase):
    """Gate 2 deterministic scoring, safety rules, and CLI tests."""

    def test_warm_forecast_returns_zero_score_and_minimal_band(self) -> None:
        # min_temp=6.0 -> canopy=3.5 -> cold=0 -> must return 0.0 even with wind=5 (+8)
        models = {
            mid: _make_model_entry(mid, min_temp_c=6.0, dew_point_c=-5.0, mean_cloud_pct=0.0, wind_kmh=5.0)
            for mid in REQUESTED_MODELS
        }
        summary = _make_summary(models, data_mode="LIVE")
        eval_dt = datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ)

        decision = score_weather_summary(summary, evaluated_at=eval_dt)
        self.assertEqual(decision["decision_status"], "OK")
        self.assertEqual(decision["risk_band"], "MINIMAL")
        self.assertEqual(decision["score"], 0.0)
        self.assertEqual(decision["candidate_score"], 0.0)
        self.assertFalse(decision["alert_eligible"])
        self.assertIn("Lower frost risk", decision["advisory"])
        for mid in REQUESTED_MODELS:
            self.assertEqual(decision["individual_models"][mid]["score"], 0.0)

    def test_cold_forecast_elevated_consensus_live_alert_eligible(self) -> None:
        # min_temp=-1.0 -> canopy=-3.5 -> cold=1.0; dp=-4.0 -> dry=0.8; cloud=10 -> clear=5/6;
        # modifier=0.70+0.16+0.0833=0.9433; wind=4.0 -> +8 -> clamped to 100.0
        models = {
            mid: _make_model_entry(mid, min_temp_c=-1.0, dew_point_c=-4.0, mean_cloud_pct=10.0, wind_kmh=4.0)
            for mid in REQUESTED_MODELS
        }
        summary = _make_summary(models, data_mode="LIVE")
        eval_dt = datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ)

        decision = score_weather_summary(summary, evaluated_at=eval_dt)
        self.assertEqual(decision["decision_status"], "OK")
        self.assertEqual(decision["risk_band"], "ELEVATED")
        self.assertGreaterEqual(decision["score"], 70.0)
        self.assertTrue(decision["alert_eligible"])
        self.assertIn("Elevated frost risk tonight in Fatehpur", decision["advisory"])

    def test_score_bounds_wind_tiers_and_unrounded_band_boundaries(self) -> None:
        self.assertEqual(wind_adjustment(1.9), 4.0)
        self.assertEqual(wind_adjustment(2.0), 8.0)
        self.assertEqual(wind_adjustment(10.0), 8.0)
        self.assertEqual(wind_adjustment(10.1), 0.0)
        self.assertEqual(wind_adjustment(18.0), 0.0)
        self.assertEqual(wind_adjustment(18.1), -10.0)

        # Unrounded band threshold checks
        self.assertEqual(classify_risk_band(69.99), "WATCH")
        self.assertEqual(classify_risk_band(70.0), "ELEVATED")
        self.assertEqual(classify_risk_band(44.99), "LOW")
        self.assertEqual(classify_risk_band(45.0), "WATCH")
        self.assertEqual(classify_risk_band(19.99), "MINIMAL")
        self.assertEqual(classify_risk_band(20.0), "LOW")

        # Lower clamp to 0 when cold > 0 and wind > 18 (-10 adjustment)
        low_clamped = score_single_model(
            _make_model_entry("jma_seamless", min_temp_c=5.4, dew_point_c=5.0, mean_cloud_pct=100.0, wind_kmh=25.0)
        )
        self.assertEqual(low_clamped["score"], 0.0)

        # Upper clamp to 100
        high_clamped = score_single_model(
            _make_model_entry("jma_seamless", min_temp_c=-8.0, dew_point_c=-10.0, mean_cloud_pct=0.0, wind_kmh=5.0)
        )
        self.assertEqual(high_clamped["score"], 100.0)

        # Unrounded 69.96 (rounds to 70.0 if formatted to 1 decimal) must stay WATCH
        # cold = (3 - (min_temp - 2.5)) / 5; with dp=0, cloud=60 -> modifier=0.70, wind=12 -> adj=0
        # 100 * cold * 0.70 = 69.96 => cold = 0.9994285714285714 => canopy = -1.997142857142857 => min_temp = 0.5028571428571429
        edge = score_single_model(
            _make_model_entry(
                "jma_seamless",
                min_temp_c=0.5028571428571429,
                dew_point_c=0.0,
                mean_cloud_pct=60.0,
                wind_kmh=12.0,
            )
        )
        self.assertLess(edge["score"], 70.0)
        self.assertEqual(edge["risk_band"], "WATCH")

    def test_conflicting_model_risk_bands_expose_disagreement_and_block_alert(self) -> None:
        # Spread is 2.0C (<= 3.0C), but two models are ELEVATED and two are WATCH
        models = {
            "jma_seamless": _make_model_entry("jma_seamless", min_temp_c=1.0, dew_point_c=-3.0, mean_cloud_pct=0.0, wind_kmh=4.0),
            "ecmwf_ifs025": _make_model_entry("ecmwf_ifs025", min_temp_c=1.2, dew_point_c=-3.0, mean_cloud_pct=0.0, wind_kmh=4.0),
            "icon_seamless": _make_model_entry("icon_seamless", min_temp_c=3.0, dew_point_c=2.0, mean_cloud_pct=50.0, wind_kmh=12.0),
            "gfs_seamless": _make_model_entry("gfs_seamless", min_temp_c=3.0, dew_point_c=2.0, mean_cloud_pct=50.0, wind_kmh=12.0),
        }
        summary = _make_summary(models, data_mode="LIVE")
        decision = score_weather_summary(summary, evaluated_at=datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ))

        self.assertEqual(decision["decision_status"], "UNCERTAIN")
        self.assertEqual(decision["risk_band"], "UNCERTAIN")
        self.assertIsNone(decision["score"])
        self.assertIsNotNone(decision["candidate_score"])
        self.assertFalse(decision["alert_eligible"])
        self.assertTrue(decision["disagreement_details"]["band_conflict"])
        self.assertIn("Forecasts disagree", decision["advisory"])

    def test_exactly_3c_spread_vs_greater_than_3c_spread(self) -> None:
        eval_dt = datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ)

        # Exactly 3.0C spread (8.0 to 11.0, all MINIMAL score 0.0) -> OK
        models_exact_3 = {
            "jma_seamless": _make_model_entry("jma_seamless", min_temp_c=8.0),
            "ecmwf_ifs025": _make_model_entry("ecmwf_ifs025", min_temp_c=9.0),
            "icon_seamless": _make_model_entry("icon_seamless", min_temp_c=10.0),
            "gfs_seamless": _make_model_entry("gfs_seamless", min_temp_c=11.0),
        }
        dec_3 = score_weather_summary(_make_summary(models_exact_3), evaluated_at=eval_dt)
        self.assertEqual(dec_3["model_spread_c"], 3.0)
        self.assertEqual(dec_3["decision_status"], "OK")
        self.assertEqual(dec_3["risk_band"], "MINIMAL")

        # 3.1C spread -> UNCERTAIN
        models_over_3 = {
            "jma_seamless": _make_model_entry("jma_seamless", min_temp_c=8.0),
            "ecmwf_ifs025": _make_model_entry("ecmwf_ifs025", min_temp_c=9.0),
            "icon_seamless": _make_model_entry("icon_seamless", min_temp_c=10.0),
            "gfs_seamless": _make_model_entry("gfs_seamless", min_temp_c=11.1),
        }
        dec_over = score_weather_summary(_make_summary(models_over_3), evaluated_at=eval_dt)
        self.assertEqual(dec_over["model_spread_c"], 3.1)
        self.assertEqual(dec_over["decision_status"], "UNCERTAIN")
        self.assertEqual(dec_over["risk_band"], "UNCERTAIN")
        self.assertIsNone(dec_over["score"])
        self.assertEqual(dec_over["candidate_score"], 0.0)
        self.assertFalse(dec_over["alert_eligible"])

    def test_missing_models_and_duplicate_model_ids(self) -> None:
        eval_dt = datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ)

        # Only 1 valid model -> UNCERTAIN
        one_valid = {
            "jma_seamless": _make_model_entry("jma_seamless", min_temp_c=0.0, dew_point_c=-3.0, mean_cloud_pct=0.0, wind_kmh=4.0),
            "ecmwf_ifs025": _make_model_entry("ecmwf_ifs025", min_temp_c=0.0, status="unavailable"),
            "icon_seamless": _make_model_entry("icon_seamless", min_temp_c=0.0, status="unavailable"),
            "gfs_seamless": _make_model_entry("gfs_seamless", min_temp_c=0.0, status="unavailable"),
        }
        dec_one = score_weather_summary(
            _make_summary(one_valid, data_status="partial"),
            evaluated_at=eval_dt,
        )
        self.assertEqual(dec_one["decision_status"], "UNCERTAIN")
        self.assertIsNone(dec_one["score"])
        self.assertIsNotNone(dec_one["candidate_score"])
        self.assertFalse(dec_one["alert_eligible"])

        # 3 of 4 valid and all ELEVATED -> OK/ELEVATED, but alert_eligible MUST be False (requires all 4)
        three_valid_elevated = {
            "jma_seamless": _make_model_entry("jma_seamless", min_temp_c=-1.0, dew_point_c=-4.0, mean_cloud_pct=0.0, wind_kmh=4.0),
            "ecmwf_ifs025": _make_model_entry("ecmwf_ifs025", min_temp_c=-0.5, dew_point_c=-4.0, mean_cloud_pct=0.0, wind_kmh=4.0),
            "icon_seamless": _make_model_entry("icon_seamless", min_temp_c=-0.8, dew_point_c=-4.0, mean_cloud_pct=0.0, wind_kmh=4.0),
            "gfs_seamless": _make_model_entry("gfs_seamless", min_temp_c=0.0, status="unavailable", unavailable_reason="missing"),
        }
        dec_three = score_weather_summary(
            _make_summary(three_valid_elevated, data_status="partial", data_mode="LIVE"),
            evaluated_at=eval_dt,
        )
        self.assertEqual(dec_three["decision_status"], "OK")
        self.assertEqual(dec_three["risk_band"], "ELEVATED")
        self.assertFalse(dec_three["alert_eligible"])

        # Duplicate model IDs in summary rejected
        dup_summary = _make_summary(one_valid)
        dup_summary["requested_models"] = ["jma_seamless", "jma_seamless"]
        with self.assertRaises(ValueError):
            score_weather_summary(dup_summary, evaluated_at=eval_dt)

        dup_list_summary = _make_summary(one_valid)
        dup_list_summary["models"] = [
            _make_model_entry("jma_seamless", min_temp_c=2.0),
            _make_model_entry("jma_seamless", min_temp_c=3.0),
        ]
        with self.assertRaises(ValueError):
            score_weather_summary(dup_list_summary, evaluated_at=eval_dt)

    def test_all_models_unavailable(self) -> None:
        models = {
            mid: _make_model_entry(mid, min_temp_c=0.0, status="unavailable", unavailable_reason="timeout")
            for mid in REQUESTED_MODELS
        }
        dec = score_weather_summary(
            _make_summary(models, data_status="unavailable"),
            evaluated_at=datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ),
        )
        self.assertEqual(dec["decision_status"], "UNAVAILABLE")
        self.assertEqual(dec["risk_band"], "UNAVAILABLE")
        self.assertIsNone(dec["score"])
        self.assertIsNone(dec["candidate_score"])
        self.assertFalse(dec["alert_eligible"])

    def test_stale_boundary_and_future_or_malformed_fetched_at(self) -> None:
        fetch_dt = datetime(2026, 12, 17, 9, 0, tzinfo=IST_TZ)
        models = {
            mid: _make_model_entry(mid, min_temp_c=10.0)
            for mid in REQUESTED_MODELS
        }
        summary = _make_summary(models, fetched_at=fetch_dt, data_mode="LIVE")

        # Exactly 6 hours old -> fresh (OK)
        dec_6h = score_weather_summary(summary, evaluated_at=fetch_dt + timedelta(hours=6))
        self.assertEqual(dec_6h["decision_status"], "OK")

        # 6 hours + 1 second old -> STALE
        dec_stale = score_weather_summary(
            summary,
            evaluated_at=fetch_dt + timedelta(hours=6, seconds=1),
        )
        self.assertEqual(dec_stale["decision_status"], "STALE")
        self.assertEqual(dec_stale["risk_band"], "STALE")
        self.assertIsNone(dec_stale["score"])
        self.assertEqual(dec_stale["candidate_score"], 0.0)
        self.assertFalse(dec_stale["alert_eligible"])

        # Future fetch timestamp -> UNAVAILABLE
        dec_future = score_weather_summary(
            summary,
            evaluated_at=fetch_dt - timedelta(minutes=1),
        )
        self.assertEqual(dec_future["decision_status"], "UNAVAILABLE")
        self.assertEqual(dec_future["risk_band"], "UNAVAILABLE")
        self.assertIsNone(dec_future["score"])
        self.assertIsNone(dec_future["candidate_score"])
        self.assertFalse(dec_future["alert_eligible"])

        # Malformed fetch timestamp -> UNAVAILABLE
        bad_ts_summary = dict(summary)
        bad_ts_summary["fetched_at"] = "not-a-timestamp"
        dec_bad = score_weather_summary(bad_ts_summary, evaluated_at=fetch_dt)
        self.assertEqual(dec_bad["decision_status"], "UNAVAILABLE")
        self.assertIsNone(dec_bad["score"])

    def test_deterministic_repeated_execution(self) -> None:
        models = {
            mid: _make_model_entry(mid, min_temp_c=1.5, dew_point_c=-1.0, mean_cloud_pct=15.0, wind_kmh=3.0)
            for mid in REQUESTED_MODELS
        }
        summary = _make_summary(models, data_mode="LIVE")
        eval_dt = datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ)
        d1 = json.dumps(score_weather_summary(summary, evaluated_at=eval_dt), sort_keys=True)
        d2 = json.dumps(score_weather_summary(summary, evaluated_at=eval_dt), sort_keys=True)
        self.assertEqual(d1, d2)

    def test_test_and_replay_modes_never_alert_eligible(self) -> None:
        models = {
            mid: _make_model_entry(mid, min_temp_c=-2.0, dew_point_c=-5.0, mean_cloud_pct=0.0, wind_kmh=5.0)
            for mid in REQUESTED_MODELS
        }
        eval_dt = datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ)

        for mode in ("TEST", "REPLAY"):
            summary = _make_summary(models, data_mode=mode)
            dec = score_weather_summary(summary, evaluated_at=eval_dt)
            self.assertEqual(dec["decision_status"], "OK")
            self.assertEqual(dec["risk_band"], "ELEVATED")
            self.assertFalse(dec["alert_eligible"])

    def test_realistic_fatehpur_disagreement_scenario(self) -> None:
        # Matches real 2026-12-18 Fatehpur Open-Meteo model pattern (JMA 1.2C vs ECMWF/ICON/GFS 8.2-8.5C)
        models = {
            "jma_seamless": _make_model_entry("jma_seamless", min_temp_c=1.2, dew_point_c=-3.5, mean_cloud_pct=0.1, wind_kmh=2.1),
            "ecmwf_ifs025": _make_model_entry("ecmwf_ifs025", min_temp_c=8.5, dew_point_c=5.3, mean_cloud_pct=5.7, wind_kmh=0.8),
            "icon_seamless": _make_model_entry("icon_seamless", min_temp_c=8.2, dew_point_c=5.0, mean_cloud_pct=2.5, wind_kmh=2.4),
            "gfs_seamless": _make_model_entry("gfs_seamless", min_temp_c=8.4, dew_point_c=-5.5, mean_cloud_pct=1.3, wind_kmh=7.2),
        }
        summary = _make_summary(
            models,
            fetched_at=datetime(2026, 12, 17, 16, 32, tzinfo=IST_TZ),
            data_mode="LIVE",
        )
        dec = score_weather_summary(summary, evaluated_at=datetime(2026, 12, 17, 16, 40, tzinfo=IST_TZ))

        self.assertEqual(dec["decision_status"], "UNCERTAIN")
        self.assertEqual(dec["risk_band"], "UNCERTAIN")
        self.assertIsNone(dec["score"])
        self.assertIsNotNone(dec["candidate_score"])
        self.assertAlmostEqual(dec["model_spread_c"], 7.3, places=2)
        self.assertFalse(dec["alert_eligible"])
        self.assertEqual(dec["coldest_model"]["model_id"], "jma_seamless")
        self.assertGreater(dec["individual_models"]["jma_seamless"]["score"], 0.0)
        self.assertEqual(dec["individual_models"]["ecmwf_ifs025"]["score"], 0.0)
        self.assertIn("Forecasts disagree", dec["advisory"])

    def test_cli_score_forecast_with_summary_and_missing_file(self) -> None:
        models = {
            mid: _make_model_entry(mid, min_temp_c=1.0, dew_point_c=-2.0, mean_cloud_pct=10.0, wind_kmh=5.0)
            for mid in REQUESTED_MODELS
        }
        summary = _make_summary(models, data_mode="TEST")
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = Path(tmp) / "summary.json"
            summary_path.write_text(json.dumps(summary), encoding="utf-8")

            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                rc = run_cli(
                    [
                        "--summary",
                        str(summary_path),
                        "--evaluated-at",
                        "2026-12-17T09:15:00+05:30",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            parsed = json.loads(stdout.getvalue())
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0]["decision_status"], "OK")
            self.assertFalse(parsed[0]["alert_eligible"])
            self.assertEqual(parsed[0]["scoring_config_version"], DEFAULT_SCORING_CONFIG.version)

        err_buf = io.StringIO()
        with patch("sys.stderr", err_buf):
            rc_missing = run_cli(["--snapshot", "nonexistent_snapshot.json"])
        self.assertEqual(rc_missing, 2)

    def test_regression_cannot_promote_test_or_replay_to_live(self) -> None:
        models = {
            mid: _make_model_entry(mid, min_temp_c=-1.0, dew_point_c=-4.0, mean_cloud_pct=0.0, wind_kmh=4.0)
            for mid in REQUESTED_MODELS
        }
        eval_dt = datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ)

        for mode in ("TEST", "REPLAY"):
            summary = _make_summary(models, data_mode=mode)
            with self.assertRaises(ValueError):
                score_weather_summary(summary, evaluated_at=eval_dt, data_mode="LIVE")

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / f"{mode.lower()}_summary.json"
                path.write_text(json.dumps(summary), encoding="utf-8")
                err_buf = io.StringIO()
                with patch("sys.stderr", err_buf):
                    rc = run_cli(
                        [
                            "--summary",
                            str(path),
                            "--evaluated-at",
                            eval_dt.isoformat(),
                            "--data-mode",
                            "LIVE",
                        ]
                    )
                self.assertEqual(rc, 2)
                self.assertIn("Cannot promote", err_buf.getvalue())

    def test_regression_missing_or_unknown_data_mode_never_becomes_live(self) -> None:
        models = {
            mid: _make_model_entry(mid, min_temp_c=-1.0, dew_point_c=-4.0, mean_cloud_pct=0.0, wind_kmh=4.0)
            for mid in REQUESTED_MODELS
        }
        eval_dt = datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ)

        # Missing data_mode defaults safely to TEST and blocks LIVE promotion
        missing_mode_summary = _make_summary(models)
        del missing_mode_summary["data_mode"]
        dec_default = score_weather_summary(missing_mode_summary, evaluated_at=eval_dt)
        self.assertEqual(dec_default["data_mode"], "TEST")
        self.assertFalse(dec_default["alert_eligible"])

        with self.assertRaises(ValueError):
            score_weather_summary(missing_mode_summary, evaluated_at=eval_dt, data_mode="LIVE")

        # Unknown data_mode in snapshot cannot become LIVE via CLI --data-mode LIVE
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "unknown_mode_snap.json"
            snap_path.write_text(
                json.dumps(
                    {
                        "data_mode": "STAGING",
                        "location_id": "fatehpur-sikar",
                        "night_date": "2026-12-18",
                        "fetched_at": "2026-12-17T09:00:00+05:30",
                        "raw_response": None,
                    }
                ),
                encoding="utf-8",
            )
            err_buf = io.StringIO()
            with patch("sys.stderr", err_buf):
                rc = run_cli(["--snapshot", str(snap_path), "--data-mode", "LIVE"])
            self.assertEqual(rc, 2)
            self.assertIn("cannot be promoted to LIVE", err_buf.getvalue())

    def test_regression_explicit_unavailable_or_error_stays_unavailable_with_leftover_models(self) -> None:
        models = {
            mid: _make_model_entry(mid, min_temp_c=-1.0, dew_point_c=-4.0, mean_cloud_pct=0.0, wind_kmh=4.0)
            for mid in REQUESTED_MODELS
        }
        eval_dt = datetime(2026, 12, 17, 9, 15, tzinfo=IST_TZ)

        explicit_unavail = _make_summary(models, data_mode="LIVE", data_status="unavailable")
        dec_unavail = score_weather_summary(explicit_unavail, evaluated_at=eval_dt)
        self.assertEqual(dec_unavail["decision_status"], "UNAVAILABLE")
        self.assertEqual(dec_unavail["risk_band"], "UNAVAILABLE")
        self.assertIsNone(dec_unavail["score"])
        self.assertIsNone(dec_unavail["candidate_score"])
        self.assertFalse(dec_unavail["alert_eligible"])

        errored_summary = _make_summary(models, data_mode="LIVE", data_status="ok")
        errored_summary["error"] = "upstream_partial_corruption"
        dec_err = score_weather_summary(errored_summary, evaluated_at=eval_dt)
        self.assertEqual(dec_err["decision_status"], "UNAVAILABLE")
        self.assertIsNone(dec_err["score"])
        self.assertFalse(dec_err["alert_eligible"])

    def test_regression_live_alert_requires_consistent_upcoming_night_and_before_night_start(self) -> None:
        models = {
            mid: _make_model_entry(mid, min_temp_c=-1.0, dew_point_c=-4.0, mean_cloud_pct=0.0, wind_kmh=4.0)
            for mid in REQUESTED_MODELS
        }
        fetch_dt = datetime(2026, 12, 17, 15, 0, tzinfo=IST_TZ)

        # Valid: night_date=2026-12-18 evaluated at 2026-12-17 17:59 IST (< 18:00)
        summary_ok = _make_summary(models, fetched_at=fetch_dt, data_mode="LIVE")
        dec_ok = score_weather_summary(
            summary_ok,
            evaluated_at=datetime(2026, 12, 17, 17, 59, tzinfo=IST_TZ),
        )
        self.assertTrue(dec_ok["alert_eligible"])

        # At/after night window start (18:00 IST) -> alert_eligible MUST be False
        dec_after_start = score_weather_summary(
            summary_ok,
            evaluated_at=datetime(2026, 12, 17, 18, 0, tzinfo=IST_TZ),
        )
        self.assertEqual(dec_after_start["decision_status"], "OK")
        self.assertFalse(dec_after_start["alert_eligible"])

        # Mismatched night_date (e.g., 2026-12-19 when IST date is 2026-12-17) -> alert_eligible False
        summary_future_night = dict(summary_ok, night_date="2026-12-19")
        dec_future_night = score_weather_summary(
            summary_future_night,
            evaluated_at=datetime(2026, 12, 17, 15, 30, tzinfo=IST_TZ),
        )
        self.assertFalse(dec_future_night["alert_eligible"])

        # Past night_date (2026-12-17 evaluated on 2026-12-17) -> alert_eligible False
        summary_past_night = dict(summary_ok, night_date="2026-12-17")
        dec_past_night = score_weather_summary(
            summary_past_night,
            evaluated_at=datetime(2026, 12, 17, 15, 30, tzinfo=IST_TZ),
        )
        self.assertFalse(dec_past_night["alert_eligible"])


if __name__ == "__main__":
    unittest.main()
