"""Offline tests for Gate 3 WMO SYNOP parsing and evaluation metrics."""

from __future__ import annotations

from datetime import date, datetime
import unittest

from backend.common.evaluation import (
    STATION_REGISTRY,
    decode_synop_signed_temp,
    evaluate_strategies,
    extract_synop_night_observation,
    parse_ogimet_synop_csv,
)
from backend.common.settings import IST_TZ, REQUESTED_MODELS


def _make_eval_replay_case(
    *,
    location_id: str,
    night_date: str,
    decision_status: str,
    risk_band: str,
    candidate_score: float | None,
    model_temps: dict[str, float],
    model_bands: dict[str, str],
) -> dict:
    indiv = {}
    for mid in REQUESTED_MODELS:
        if mid in model_temps:
            indiv[mid] = {
                "model_id": mid,
                "status": "available",
                "min_temp_c": model_temps[mid],
                "risk_band": model_bands[mid],
                "score": 80.0 if model_bands[mid] == "ELEVATED" else 10.0,
            }
        else:
            indiv[mid] = {"model_id": mid, "status": "unavailable", "unavailable_reason": "missing"}

    coldest_mid = min(model_temps, key=lambda k: model_temps[k]) if model_temps else None
    coldest = (
        {
            "model_id": coldest_mid,
            "min_temp_c": model_temps[coldest_mid],
            "risk_band": model_bands[coldest_mid],
            "score": indiv[coldest_mid]["score"],
        }
        if coldest_mid
        else None
    )
    return {
        "decision": {
            "location_id": location_id,
            "night_date": night_date,
            "data_mode": "REPLAY",
            "decision_status": decision_status,
            "risk_band": risk_band,
            "score": candidate_score if decision_status == "OK" else None,
            "candidate_score": candidate_score,
            "individual_models": indiv,
            "coldest_model": coldest,
        },
        "summary": {"data_mode": "REPLAY"},
    }


class TestGate3Evaluation(unittest.TestCase):
    """Gate 3 primary SYNOP parsing and confusion/MAE evaluation tests."""

    def test_decode_synop_temps_and_extract_churu_observation(self) -> None:
        self.assertEqual(decode_synop_signed_temp("10050", "1"), 5.0)
        self.assertEqual(decode_synop_signed_temp("11015", "1"), -1.5)
        self.assertEqual(decode_synop_signed_temp("20048", "2"), 4.8)
        self.assertEqual(decode_synop_signed_temp("21007", "2"), -0.7)
        self.assertIsNone(decode_synop_signed_temp("2////", "2"))

        sample_csv = "\n".join(
            [
                "42170,2026,12,14,15,00,AAXX 14154 42170 32996 00000 10122 20048 40179 333 58009=",
                "42170,2026,12,14,18,00,AAXX 14184 42170 31995 00000 10084 20038 40190 70500 333 58015=",
                "42170,2026,12,15,00,00,AAXX 15004 42170 31995 00000 10050 20020 40186 71000 333 58011=",
                "42170,2026,12,15,03,00,AAXX 15034 42170 32996 09901 10088 20010 40200 333 10226 20048 58012 555 10005=",
                "42249,2026,12,15,00,00,AAXX 15004 42249 NIL=",
            ]
        )
        records = parse_ogimet_synop_csv(sample_csv)
        self.assertEqual(len(records), 5)

        obs = extract_synop_night_observation(
            records=records,
            station=STATION_REGISTRY["churu-churu"],
            night_date=date(2026, 12, 15),
            source_url="SYNTHETIC_TEST_SYNOP",
        )
        self.assertEqual(obs["obs_min_temp_c"], 4.8)
        self.assertIn("2026-12-15T08:30:00+05:30", obs["obs_min_temp_source"])
        self.assertEqual(obs["obs_hourly_temps_ist"]["2026-12-15T05:30:00+05:30"], 5.0)
        self.assertIsNone(obs["obs_frost"])

    def test_evaluation_without_frost_labels_computes_mae_and_reports_frost_unavailable(self) -> None:
        replay = _make_eval_replay_case(
            location_id="churu-churu",
            night_date="2026-12-15",
            decision_status="UNCERTAIN",
            risk_band="UNCERTAIN",
            candidate_score=10.0,
            model_temps={
                "jma_seamless": 2.8,
                "ecmwf_ifs025": 8.8,
                "icon_seamless": 7.8,
                "gfs_seamless": 9.8,
            },
            model_bands={
                "jma_seamless": "ELEVATED",
                "ecmwf_ifs025": "MINIMAL",
                "icon_seamless": "MINIMAL",
                "gfs_seamless": "MINIMAL",
            },
        )
        result = evaluate_strategies(
            [{"replay": replay, "observation": {"obs_min_temp_c": 4.8, "obs_frost": None}}]
        )
        self.assertFalse(result["frost_accuracy_evaluable"])
        self.assertEqual(result["strategies"]["jma_seamless"]["temp_mae_c"], 2.0)
        self.assertEqual(result["strategies"]["jma_seamless"]["temp_mean_bias_c"], -2.0)
        self.assertEqual(result["strategies"]["pala_decision"]["temp_abstained_count"], 1)
        self.assertEqual(result["strategies"]["pala_decision"]["temp_sample_count"], 0)
        self.assertEqual(result["strategies"]["pala_decision"]["missing_observation_count"], 1)

    def test_synthetic_labeled_confusion_matrix_never_counts_uncertain_as_tn(self) -> None:
        # SYNTHETIC_TEST cases to verify TP, FP, FN, TN, abstentions, missing obs, and coverage.
        # Case 1: ELEVATED consensus vs True frost -> TP
        c1 = {
            "replay": _make_eval_replay_case(
                location_id="fatehpur-sikar",
                night_date="2026-12-11",
                decision_status="OK",
                risk_band="ELEVATED",
                candidate_score=85.0,
                model_temps={m: -1.0 for m in REQUESTED_MODELS},
                model_bands={m: "ELEVATED" for m in REQUESTED_MODELS},
            ),
            "observation": {"obs_min_temp_c": -0.5, "obs_frost": True},
        }
        # Case 2: ELEVATED consensus vs False frost -> FP
        c2 = {
            "replay": _make_eval_replay_case(
                location_id="fatehpur-sikar",
                night_date="2026-12-12",
                decision_status="OK",
                risk_band="ELEVATED",
                candidate_score=75.0,
                model_temps={m: 0.5 for m in REQUESTED_MODELS},
                model_bands={m: "ELEVATED" for m in REQUESTED_MODELS},
            ),
            "observation": {"obs_min_temp_c": 3.0, "obs_frost": False},
        }
        # Case 3: MINIMAL consensus vs True frost -> FN
        c3 = {
            "replay": _make_eval_replay_case(
                location_id="fatehpur-sikar",
                night_date="2026-12-13",
                decision_status="OK",
                risk_band="MINIMAL",
                candidate_score=5.0,
                model_temps={m: 7.0 for m in REQUESTED_MODELS},
                model_bands={m: "MINIMAL" for m in REQUESTED_MODELS},
            ),
            "observation": {"obs_min_temp_c": 1.0, "obs_frost": True},
        }
        # Case 4: MINIMAL consensus vs False frost -> TN
        c4 = {
            "replay": _make_eval_replay_case(
                location_id="fatehpur-sikar",
                night_date="2026-12-14",
                decision_status="OK",
                risk_band="MINIMAL",
                candidate_score=0.0,
                model_temps={m: 9.0 for m in REQUESTED_MODELS},
                model_bands={m: "MINIMAL" for m in REQUESTED_MODELS},
            ),
            "observation": {"obs_min_temp_c": 8.5, "obs_frost": False},
        }
        # Case 5: UNCERTAIN vs False frost -> MUST be abstention, NOT TN!
        c5 = {
            "replay": _make_eval_replay_case(
                location_id="fatehpur-sikar",
                night_date="2026-12-15",
                decision_status="UNCERTAIN",
                risk_band="UNCERTAIN",
                candidate_score=10.0,
                model_temps={
                    "jma_seamless": 1.0,
                    "ecmwf_ifs025": 8.0,
                    "icon_seamless": 8.0,
                    "gfs_seamless": 8.0,
                },
                model_bands={
                    "jma_seamless": "ELEVATED",
                    "ecmwf_ifs025": "MINIMAL",
                    "icon_seamless": "MINIMAL",
                    "gfs_seamless": "MINIMAL",
                },
            ),
            "observation": {"obs_min_temp_c": 6.0, "obs_frost": False},
        }
        # Case 6: Unmatched / missing observation -> counted in missing_observation_count
        c6 = {
            "replay": _make_eval_replay_case(
                location_id="fatehpur-sikar",
                night_date="2026-12-16",
                decision_status="OK",
                risk_band="MINIMAL",
                candidate_score=0.0,
                model_temps={m: 9.0 for m in REQUESTED_MODELS},
                model_bands={m: "MINIMAL" for m in REQUESTED_MODELS},
            ),
            "observation": {"obs_min_temp_c": None, "obs_frost": None},
        }

        res = evaluate_strategies([c1, c2, c3, c4, c5, c6])
        self.assertTrue(res["frost_accuracy_evaluable"])
        pala = res["strategies"]["pala_decision"]
        self.assertEqual(pala["tp"], 1)
        self.assertEqual(pala["fp"], 1)
        self.assertEqual(pala["fn"], 1)
        self.assertEqual(pala["tn"], 1)  # Case 5 UNCERTAIN must NOT increment TN!
        self.assertEqual(pala["abstentions_due_to_uncertainty"], 1)
        self.assertEqual(pala["missing_observation_count"], 1)
        self.assertEqual(pala["matched_frost_label_count"], 5)
        self.assertAlmostEqual(pala["precision"], 0.5)
        self.assertAlmostEqual(pala["recall"], 0.5)
        self.assertAlmostEqual(pala["prediction_coverage"], 0.8)  # 4 / 5 matched labels
        self.assertEqual(pala["temp_missing_obs_count"], 1)

        # Coldest model predicts positive on Case 5 (because jma_seamless=ELEVATED), so gets extra FP
        coldest = res["strategies"]["coldest_model"]
        self.assertEqual(coldest["fp"], 2)
        self.assertEqual(coldest["abstentions_due_to_uncertainty"], 0)
        self.assertAlmostEqual(coldest["prediction_coverage"], 1.0)


if __name__ == "__main__":
    unittest.main()
