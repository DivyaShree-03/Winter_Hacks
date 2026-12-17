"""Local CLI for historical Single Runs replay and limited station evaluation (Gate 3)."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from backend.common.evaluation import (
    STATION_REGISTRY,
    evaluate_strategies,
    extract_synop_night_observation,
    fetch_ogimet_synop_records,
    parse_ogimet_synop_csv,
)
from backend.common.openmeteo import HttpGetFn, default_http_get
from backend.common.replay import (
    DEFAULT_MIN_RELEASE_MARGIN_HOURS,
    REPLAY_SNAPSHOT_DIR,
    SUPPORTED_REPLAY_MODELS,
    fetch_and_replay_location,
)
from backend.common.settings import IST_TZ, get_location_by_id
from backend.common.weather import parse_iso_date, parse_iso_timestamp_ist, resolve_night_date


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for replay_forecast."""
    parser = argparse.ArgumentParser(
        prog="python -m backend.tools.replay_forecast",
        description="Run historical Single Runs replay and optional WMO SYNOP evaluation (REPLAY mode only).",
    )
    parser.add_argument(
        "--location",
        nargs="+",
        default=["fatehpur-sikar"],
        help="One or more location slugs (default: fatehpur-sikar).",
    )
    parser.add_argument(
        "--decision-at",
        action="append",
        dest="decision_times",
        required=True,
        help="Simulated IST decision timestamp(s), e.g. 2026-12-14T09:00:00+05:30.",
    )
    parser.add_argument(
        "--night-date",
        default=None,
        help="Explicit target morning night_date (YYYY-MM-DD) when single --decision-at is given.",
    )
    parser.add_argument(
        "--run-utc",
        default=None,
        help="Explicit archived run initialization UTC ISO timestamp (optional).",
    )
    parser.add_argument(
        "--release-margin-hours",
        type=float,
        default=DEFAULT_MIN_RELEASE_MARGIN_HOURS,
        help="Conservative assumed release margin hours after run initialization (default: 6.0).",
    )
    parser.add_argument(
        "--models",
        default=",".join(SUPPORTED_REPLAY_MODELS),
        help="Comma-separated model IDs.",
    )
    parser.add_argument(
        "--snapshot-dir",
        type=Path,
        default=REPLAY_SNAPSHOT_DIR,
        help="Directory to write local REPLAY snapshots.",
    )
    parser.add_argument(
        "--evaluate-synop",
        action="store_true",
        help="Fetch primary WMO SYNOP observations from OGIMET and compute limited evaluation metrics.",
    )
    parser.add_argument(
        "--synop-file",
        type=Path,
        default=None,
        help="Optional local OGIMET SYNOP CSV file for offline evaluation.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON report.",
    )
    return parser


def _format_replay_report(
    replays: list[dict[str, Any]],
    evaluation: dict[str, Any] | None,
) -> str:
    lines: list[str] = []
    for item in replays:
        s = item["summary"]
        d = item["decision"]
        score_s = f"{d['score']:.1f}" if d["score"] is not None else "null (unresolved)"
        cand_s = f"{d['candidate_score']:.1f}" if d["candidate_score"] is not None else "null"
        spread_s = f"{d['model_spread_c']:.1f}°C" if d["model_spread_c"] is not None else "n/a"

        lines.append(f"=== REPLAY: {d['location_label']} ({d['location_id']}) | night_date={d['night_date']} ===")
        lines.append(f"data_mode              : {d['data_mode']} | alert_eligible={d['alert_eligible']}")
        lines.append(f"model_run_initialized  : {s['model_run_initialized_at']}")
        lines.append(f"availability_basis     : {s['forecast_availability_basis']}")
        lines.append(f"simulated_decision_at  : {s['simulated_decision_at']}")
        lines.append(f"retrieved_at (present) : {s['retrieved_at']}")
        lines.append(f"source_url             : {s['source_url']}")
        lines.append(f"snapshot_path          : {item.get('snapshot_path')}")
        lines.append(
            f"decision_status        : {d['decision_status']} | risk_band={d['risk_band']} | "
            f"score={score_s} | candidate_score={cand_s} | spread={spread_s}"
        )
        for mid, m in d["individual_models"].items():
            if m["status"] == "available":
                lines.append(
                    f"  - {mid}: score={m['score']:.1f} ({m['risk_band']}) | "
                    f"min_temp={m['min_temp_c']:.1f}°C @ {m['min_temp_at']} | "
                    f"dp={m['dew_point_at_min_temp_c']:.1f}°C | "
                    f"cloud={m['mean_cloud_cover_pct']:.1f}% | wind={m['wind_speed_at_min_temp_kmh']:.1f}km/h"
                )
            else:
                lines.append(f"  - {mid}: UNAVAILABLE ({m.get('unavailable_reason')})")
        lines.append(f"advisory               : {d['advisory']}")
        lines.append("")

    if evaluation is not None:
        lines.append("=== LIMITED EVALUATION ===")
        lines.append(f"cases                    : {evaluation['case_count']}")
        lines.append(f"frost_accuracy_evaluable : {evaluation['frost_accuracy_evaluable']}")
        lines.append(f"note                     : {evaluation['frost_evaluation_note']}")
        for c in evaluation["cases"]:
            lines.append(
                f"  case {c['location_id']} night={c['night_date']}: "
                f"station={c['station_id']} (co_located={c['co_located']}) | "
                f"obs_min_temp={c['obs_min_temp_c']}°C | pala={c['pala_status']}/{c['pala_risk_band']}"
            )
        lines.append("strategy_metrics:")
        for strat, metrics in evaluation["strategies"].items():
            lines.append(
                f"  - {strat}: temp_n={metrics['temp_sample_count']}, "
                f"mae={metrics['temp_mae_c']}°C, bias={metrics['temp_mean_bias_c']}°C, "
                f"temp_abstained={metrics['temp_abstained_count']}, "
                f"missing_frost_labels={metrics['missing_observation_count']}"
            )
    return "\n".join(lines).rstrip()


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    http_get: HttpGetFn = default_http_get,
) -> int:
    """Execute historical replay and optional limited evaluation."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        locations = [get_location_by_id(loc_id) for loc_id in args.location]
        decision_dts = [
            parse_iso_timestamp_ist(ts, require_explicit_tz=True)
            for ts in args.decision_times
        ]
        if args.night_date is not None and len(decision_dts) > 1:
            raise ValueError("--night-date may only be used with a single --decision-at.")
        explicit_night = parse_iso_date(args.night_date) if args.night_date else None
        explicit_run = (
            parse_iso_timestamp_ist(args.run_utc, require_explicit_tz=True)
            if args.run_utc is not None
            else None
        )
        models = tuple(m.strip() for m in args.models.split(",") if m.strip())
        if not models:
            raise ValueError("At least one model ID is required.")
        if len(set(models)) != len(models):
            raise ValueError(f"Duplicate model IDs are not allowed: {list(models)}")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    replays: list[dict[str, Any]] = []
    for loc in locations:
        for dec_dt in decision_dts:
            target_night = (
                explicit_night
                if explicit_night is not None
                else resolve_night_date(reference_dt=dec_dt)
            )
            try:
                replays.append(
                    fetch_and_replay_location(
                        location=loc,
                        simulated_decision_at=dec_dt,
                        night_date=target_night,
                        explicit_run_utc=explicit_run,
                        min_release_margin_hours=args.release_margin_hours,
                        models=models,
                        http_get=http_get,
                        snapshot_dir=args.snapshot_dir,
                    )
                )
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2

    evaluation: dict[str, Any] | None = None
    if args.evaluate_synop or args.synop_file is not None:
        station_cache: dict[str, tuple[list[dict[str, Any]], str]] = {}
        eval_cases: list[dict[str, Any]] = []

        if args.synop_file is not None:
            local_records = parse_ogimet_synop_csv(args.synop_file.read_text(encoding="utf-8"))
            local_source = str(args.synop_file)
        else:
            local_records = []
            local_source = ""

        for item in replays:
            loc_id = item["decision"]["location_id"]
            night_dt = date.fromisoformat(item["decision"]["night_date"])
            station = STATION_REGISTRY.get(loc_id)
            if station is None:
                obs = {
                    "obs_min_temp_c": None,
                    "obs_frost": None,
                    "station_id": None,
                    "co_located": None,
                }
            elif args.synop_file is not None:
                obs = extract_synop_night_observation(
                    records=local_records,
                    station=station,
                    night_date=night_dt,
                    source_url=local_source,
                )
            else:
                if station.block_id not in station_cache:
                    min_night = min(date.fromisoformat(r["decision"]["night_date"]) for r in replays)
                    max_night = max(date.fromisoformat(r["decision"]["night_date"]) for r in replays)
                    begin_utc = datetime(
                        min_night.year, min_night.month, min_night.day, 0, 0, tzinfo=timezone.utc
                    ) - timedelta(days=1)
                    end_utc = datetime(
                        max_night.year, max_night.month, max_night.day, 6, 0, tzinfo=timezone.utc
                    )
                    station_cache[station.block_id] = fetch_ogimet_synop_records(
                        block_id=station.block_id,
                        begin_utc=begin_utc,
                        end_utc=end_utc,
                        http_get=http_get,
                    )
                records, synop_url = station_cache[station.block_id]
                obs = extract_synop_night_observation(
                    records=records,
                    station=station,
                    night_date=night_dt,
                    source_url=synop_url,
                )
            eval_cases.append({"replay": item, "observation": obs})
        evaluation = evaluate_strategies(eval_cases)

    if args.json:
        print(
            json.dumps(
                {"replays": replays, "evaluation": evaluation},
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print(_format_replay_report(replays, evaluation))
    return 0


def main() -> int:
    """CLI entrypoint."""
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
