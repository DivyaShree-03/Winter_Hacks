"""Primary station observation parsing and limited replay evaluation metrics (Gate 3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import re
from typing import Any

from backend.common.openmeteo import HttpGetFn, default_http_get
from backend.common.scoring import DEFAULT_SCORING_CONFIG, ScoringConfig, classify_risk_band
from backend.common.settings import IST_TZ
from backend.common.weather import build_night_window

OGIMET_SYNOP_URL = "https://www.ogimet.com/cgi-bin/getsynop"

_SYNOP_TEMP_RE = re.compile(r"^[12]([01])(\d{3})$")


@dataclass(frozen=True)
class StationMetadata:
    """Primary WMO SYNOP station metadata and pairing caveat."""

    block_id: str
    station_name: str
    location_id: str
    co_located: bool
    provenance_note: str


STATION_REGISTRY: dict[str, StationMetadata] = {
    "churu-churu": StationMetadata(
        block_id="42170",
        station_name="Churu (IMD/WMO 42170)",
        location_id="churu-churu",
        co_located=True,
        provenance_note="Co-located IMD synoptic station 42170 at Churu.",
    ),
    "fatehpur-sikar": StationMetadata(
        block_id="42249",
        station_name="Sikar (IMD/WMO 42249)",
        location_id="fatehpur-sikar",
        co_located=False,
        provenance_note=(
            "Proximal district WMO station 42249 (Sikar, ~45 km from Fatehpur); "
            "Fatehpur AWS has no WMO SYNOP feed in OGIMET, so temperature comparisons "
            "reflect district-station difference, not co-located measurement."
        ),
    ),
}


def decode_synop_signed_temp(group: str, expected_prefix: str) -> float | None:
    """Decode WMO FM-12 5-digit temperature group (1snTTT or 2snTnTnTn) in Celsius."""
    match = _SYNOP_TEMP_RE.fullmatch(group.strip())
    if not match or not group.startswith(expected_prefix):
        return None
    sign_digit, tenths_str = match.group(1), match.group(2)
    value = int(tenths_str) / 10.0
    return -value if sign_digit == "1" else value


def parse_ogimet_synop_csv(raw_csv: str) -> list[dict[str, Any]]:
    """Parse OGIMET getsynop CSV lines into timestamped WMO SYNOP records."""
    records: list[dict[str, Any]] = []
    for line in raw_csv.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(",", 6)
        if len(parts) != 7:
            continue
        block_id, year_s, month_s, day_s, hour_s, minute_s, message = parts
        try:
            obs_utc = datetime(
                int(year_s),
                int(month_s),
                int(day_s),
                int(hour_s),
                int(minute_s),
                tzinfo=timezone.utc,
            )
        except ValueError:
            continue

        msg_clean = message.rstrip("=").strip()
        tokens = msg_clean.split()
        is_nil = "NIL" in tokens

        air_temp_c: float | None = None
        min_air_temp_c: float | None = None
        has_grass_min_group = False

        if not is_nil and len(tokens) >= 4:
            in_sec333 = False
            in_sec555 = False
            for tok in tokens[3:]:
                if tok == "333":
                    in_sec333 = True
                    in_sec555 = False
                    continue
                if tok == "555":
                    in_sec555 = True
                    continue
                if not in_sec333 and not in_sec555 and air_temp_c is None and tok.startswith("1"):
                    decoded = decode_synop_signed_temp(tok, "1")
                    if decoded is not None:
                        air_temp_c = decoded
                elif in_sec333 and not in_sec555:
                    if tok.startswith("2") and min_air_temp_c is None:
                        decoded_min = decode_synop_signed_temp(tok, "2")
                        if decoded_min is not None:
                            min_air_temp_c = decoded_min
                    elif tok.startswith("3") and len(tok) == 5 and "/" not in tok:
                        has_grass_min_group = True

        records.append(
            {
                "block_id": block_id.strip(),
                "observed_at_utc": obs_utc,
                "observed_at_ist": obs_utc.astimezone(IST_TZ),
                "is_nil": is_nil,
                "air_temp_c": air_temp_c,
                "min_air_temp_c": min_air_temp_c,
                "has_grass_min_group": has_grass_min_group,
                "raw_message": message,
            }
        )
    return records


def extract_synop_night_observation(
    *,
    records: list[dict[str, Any]],
    station: StationMetadata,
    night_date: date,
    source_url: str,
) -> dict[str, Any]:
    """Extract primary station overnight minimum and 3-hourly temperatures for night_date."""
    window_start, window_end, _ = build_night_window(night_date)
    # IMD 03:00 UTC (08:30 IST) morning SYNOP reports overnight 2snTnTnTn minimum temperature.
    morning_03z_utc = datetime(
        night_date.year, night_date.month, night_date.day, 3, 0, tzinfo=timezone.utc
    )

    overnight_min_temp_c: float | None = None
    overnight_min_source: str | None = None
    hourly_obs: dict[str, float] = {}

    for rec in records:
        if rec["block_id"] != station.block_id or rec["is_nil"]:
            continue
        obs_ist: datetime = rec["observed_at_ist"]
        obs_utc: datetime = rec["observed_at_utc"]

        if obs_utc == morning_03z_utc and rec["min_air_temp_c"] is not None:
            overnight_min_temp_c = float(rec["min_air_temp_c"])
            overnight_min_source = f"SYNOP_03Z_2snTnTnTn@{obs_ist.isoformat()}"

        if window_start <= obs_ist <= window_end and rec["air_temp_c"] is not None:
            hourly_obs[obs_ist.isoformat()] = float(rec["air_temp_c"])

    return {
        "location_id": station.location_id,
        "night_date": night_date.isoformat(),
        "station_id": station.block_id,
        "station_name": station.station_name,
        "co_located": station.co_located,
        "observation_type": "WMO_SYNOP_FM12",
        "source_url": source_url,
        "provenance_note": station.provenance_note,
        "obs_min_temp_c": overnight_min_temp_c,
        "obs_min_temp_source": overnight_min_source,
        "obs_hourly_temps_ist": hourly_obs,
        "obs_frost": None,
        "frost_label_status": "unavailable (no ground/grass frost or crop injury label in WMO SYNOP)",
    }


def fetch_ogimet_synop_records(
    *,
    block_id: str,
    begin_utc: datetime,
    end_utc: datetime,
    http_get: HttpGetFn = default_http_get,
    timeout: float = 15.0,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch WMO SYNOP observations from OGIMET for a block ID and UTC window."""
    if begin_utc.tzinfo is None or begin_utc.utcoffset() is None:
        raise ValueError("begin_utc must be timezone-aware.")
    if end_utc.tzinfo is None or end_utc.utcoffset() is None:
        raise ValueError("end_utc must be timezone-aware.")
    begin_s = begin_utc.astimezone(timezone.utc).strftime("%Y%m%d%H%M")
    end_s = end_utc.astimezone(timezone.utc).strftime("%Y%m%d%H%M")
    url = f"{OGIMET_SYNOP_URL}?block={block_id}&begin={begin_s}&end={end_s}"
    status, body = http_get(url, timeout)
    if status >= 400:
        raise RuntimeError(f"OGIMET HTTP {status} for block {block_id}")
    return parse_ogimet_synop_csv(body), url


def _strategy_predictions_from_case(
    replay_result: dict[str, Any],
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> dict[str, dict[str, Any]]:
    """Derive per-strategy predictions (temp + frost band) from one replay case."""
    decision = replay_result["decision"]
    indiv = decision["individual_models"]
    strategies: dict[str, dict[str, Any]] = {}

    # 1-4: Individual weather models
    for model_id in config.required_agreement_models:
        m = indiv.get(model_id)
        if m and m.get("status") == "available":
            strategies[model_id] = {
                "pred_min_temp_c": float(m["min_temp_c"]),
                "pred_band": str(m["risk_band"]),
                "pred_positive": m["risk_band"] == "ELEVATED",
                "abstained": False,
            }
        else:
            strategies[model_id] = {
                "pred_min_temp_c": None,
                "pred_band": "UNAVAILABLE",
                "pred_positive": None,
                "abstained": True,
            }

    # 5: Median ensemble (always produces band when >=1 valid model, ignoring spread abstention)
    valid_models = [
        m for m in indiv.values() if m.get("status") == "available" and m.get("min_temp_c") is not None
    ]
    if valid_models and decision.get("candidate_score") is not None:
        sorted_temps = sorted(float(m["min_temp_c"]) for m in valid_models)
        mid = len(sorted_temps) // 2
        median_temp = (
            sorted_temps[mid]
            if len(sorted_temps) % 2 == 1
            else (sorted_temps[mid - 1] + sorted_temps[mid]) / 2.0
        )
        median_band = classify_risk_band(float(decision["candidate_score"]), config)
        strategies["median_ensemble"] = {
            "pred_min_temp_c": median_temp,
            "pred_band": median_band,
            "pred_positive": median_band == "ELEVATED",
            "abstained": False,
        }
    else:
        strategies["median_ensemble"] = {
            "pred_min_temp_c": None,
            "pred_band": "UNAVAILABLE",
            "pred_positive": None,
            "abstained": True,
        }

    # 6: Coldest-model strategy
    coldest = decision.get("coldest_model")
    if coldest is not None:
        strategies["coldest_model"] = {
            "pred_min_temp_c": float(coldest["min_temp_c"]),
            "pred_band": str(coldest["risk_band"]),
            "pred_positive": coldest["risk_band"] == "ELEVATED",
            "abstained": False,
        }
    else:
        strategies["coldest_model"] = {
            "pred_min_temp_c": None,
            "pred_band": "UNAVAILABLE",
            "pred_positive": None,
            "abstained": True,
        }

    # 7: Pala uncertainty-aware decision (abstains whenever decision_status != 'OK')
    if decision["decision_status"] == "OK" and valid_models:
        pala_temp = strategies["median_ensemble"]["pred_min_temp_c"]
        pala_band = str(decision["risk_band"])
        strategies["pala_decision"] = {
            "pred_min_temp_c": pala_temp,
            "pred_band": pala_band,
            "pred_positive": pala_band == "ELEVATED",
            "abstained": False,
        }
    else:
        strategies["pala_decision"] = {
            "pred_min_temp_c": None,
            "pred_band": str(decision["risk_band"]),
            "pred_positive": None,
            "abstained": True,
        }

    return strategies


def evaluate_strategies(
    cases: list[dict[str, Any]],
    *,
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> dict[str, Any]:
    """Evaluate temperature error and frost confusion metrics across strategies.

    Each case dict must contain:
      - 'replay': output of fetch_and_replay_location / {'decision': ..., 'summary': ...}
      - 'observation': {'obs_min_temp_c': float|None, 'obs_frost': bool|None, ...}
    Uncertain/unavailable predictions are recorded as abstentions and NEVER counted as TN.
    Missing observations are counted separately and never imputed.
    """
    strategy_names = list(config.required_agreement_models) + [
        "median_ensemble",
        "coldest_model",
        "pala_decision",
    ]
    per_strategy: dict[str, dict[str, Any]] = {}
    for name in strategy_names:
        per_strategy[name] = {
            "temp_abs_errors_c": [],
            "temp_signed_errors_c": [],
            "temp_sample_count": 0,
            "temp_missing_obs_count": 0,
            "temp_abstained_count": 0,
            "tp": 0,
            "fp": 0,
            "fn": 0,
            "tn": 0,
            "frost_matched_label_count": 0,
            "frost_missing_obs_count": 0,
            "frost_abstained_count": 0,
        }

    case_details: list[dict[str, Any]] = []

    for case in cases:
        replay = case["replay"]
        obs = case.get("observation") or {}
        obs_min_temp = obs.get("obs_min_temp_c")
        obs_frost = obs.get("obs_frost")
        if obs_frost is not None and not isinstance(obs_frost, bool):
            raise ValueError(f"obs_frost must be bool or None, got {obs_frost!r}")

        preds = _strategy_predictions_from_case(replay, config)
        dec = replay["decision"]

        case_temp_errors: dict[str, float | None] = {}
        for name in strategy_names:
            pred = preds[name]
            acc = per_strategy[name]

            # Temperature evaluation
            if obs_min_temp is None:
                acc["temp_missing_obs_count"] += 1
                case_temp_errors[name] = None
            elif pred["pred_min_temp_c"] is None:
                acc["temp_abstained_count"] += 1
                case_temp_errors[name] = None
            else:
                err = float(pred["pred_min_temp_c"]) - float(obs_min_temp)
                abs_err = abs(err)
                acc["temp_signed_errors_c"].append(round(err, 4))
                acc["temp_abs_errors_c"].append(round(abs_err, 4))
                acc["temp_sample_count"] += 1
                case_temp_errors[name] = round(abs_err, 4)

            # Frost classification evaluation (only when genuine boolean obs_frost exists)
            if obs_frost is None:
                acc["frost_missing_obs_count"] += 1
            else:
                acc["frost_matched_label_count"] += 1
                if pred["abstained"] or pred["pred_positive"] is None:
                    acc["frost_abstained_count"] += 1
                elif pred["pred_positive"] and obs_frost:
                    acc["tp"] += 1
                elif pred["pred_positive"] and not obs_frost:
                    acc["fp"] += 1
                elif not pred["pred_positive"] and obs_frost:
                    acc["fn"] += 1
                else:
                    acc["tn"] += 1

        case_details.append(
            {
                "location_id": dec["location_id"],
                "night_date": dec["night_date"],
                "data_mode": dec["data_mode"],
                "pala_status": dec["decision_status"],
                "pala_risk_band": dec["risk_band"],
                "obs_min_temp_c": obs_min_temp,
                "obs_frost": obs_frost,
                "station_id": obs.get("station_id"),
                "co_located": obs.get("co_located"),
                "strategy_abs_errors_c": case_temp_errors,
            }
        )

    summary_metrics: dict[str, dict[str, Any]] = {}
    total_frost_labels = 0
    for name, acc in per_strategy.items():
        abs_errs = acc["temp_abs_errors_c"]
        signed_errs = acc["temp_signed_errors_c"]
        mae = round(sum(abs_errs) / len(abs_errs), 4) if abs_errs else None
        bias = round(sum(signed_errs) / len(signed_errs), 4) if signed_errs else None

        tp, fp, fn, tn = acc["tp"], acc["fp"], acc["fn"], acc["tn"]
        matched = acc["frost_matched_label_count"]
        total_frost_labels = max(total_frost_labels, matched)
        covered = tp + fp + fn + tn
        precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else None
        recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else None
        coverage = round(covered / matched, 4) if matched > 0 else None

        summary_metrics[name] = {
            "temp_sample_count": acc["temp_sample_count"],
            "temp_missing_obs_count": acc["temp_missing_obs_count"],
            "temp_abstained_count": acc["temp_abstained_count"],
            "temp_mae_c": mae,
            "temp_mean_bias_c": bias,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "precision": precision,
            "recall": recall,
            "abstentions_due_to_uncertainty": acc["frost_abstained_count"],
            "missing_observation_count": acc["frost_missing_obs_count"],
            "matched_frost_label_count": matched,
            "prediction_coverage": coverage,
        }

    frost_evaluable = total_frost_labels > 0
    return {
        "case_count": len(cases),
        "frost_accuracy_evaluable": frost_evaluable,
        "frost_evaluation_note": (
            "Evaluated against supplied boolean frost labels."
            if frost_evaluable
            else "Genuine field frost labels are unavailable; frost accuracy cannot yet be evaluated."
        ),
        "strategies": summary_metrics,
        "cases": case_details,
    }
