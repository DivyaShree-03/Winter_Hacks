"""Local CLI to score an explicit saved weather snapshot or validated summary (Gate 2)."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from backend.common.scoring import score_weather_summary
from backend.common.settings import IST_TZ, REQUESTED_MODELS, SOURCE_NAME, get_location_by_id
from backend.common.weather import (
    extract_night_forecast,
    parse_iso_date,
    parse_iso_timestamp_ist,
)


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for score_forecast."""
    parser = argparse.ArgumentParser(
        prog="python -m backend.tools.score_forecast",
        description="Evaluate saved Open-Meteo weather snapshots or validated summaries (no network/AWS/Telegram).",
    )
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument(
        "--snapshot",
        nargs="+",
        type=Path,
        help="Explicit path(s) to saved Gate 1 raw snapshot JSON file(s).",
    )
    source_group.add_argument(
        "--summary",
        nargs="+",
        type=Path,
        help="Explicit path(s) to validated weather summary JSON file(s).",
    )
    parser.add_argument(
        "--evaluated-at",
        default=None,
        help="Explicit timezone-aware ISO evaluation timestamp (default: current IST time).",
    )
    parser.add_argument(
        "--data-mode",
        choices=("LIVE", "TEST", "REPLAY"),
        default=None,
        help="Optional data_mode override (defaults to file's data_mode).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON instead of text report.",
    )
    return parser


def load_summary_from_snapshot(snapshot_path: Path) -> dict[str, Any]:
    """Load a Gate 1 raw snapshot JSON and validate it into a weather summary."""
    if not snapshot_path.exists():
        raise ValueError(f"Snapshot file does not exist: {snapshot_path}")
    try:
        record = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in snapshot '{snapshot_path}': {exc}") from exc

    if not isinstance(record, dict):
        raise ValueError(f"Snapshot '{snapshot_path}' must contain a JSON object.")

    location_id = str(record.get("location_id") or "").strip()
    if not location_id:
        raise ValueError(f"Snapshot '{snapshot_path}' is missing 'location_id'.")

    location_label = str(record.get("location_label") or "").strip()
    if not location_label:
        try:
            location_label = get_location_by_id(location_id).label
        except ValueError:
            location_label = location_id

    night_date = parse_iso_date(str(record.get("night_date") or ""))
    raw_fetched_at = str(record.get("fetched_at") or "").strip()
    fetched_at = parse_iso_timestamp_ist(raw_fetched_at, require_explicit_tz=True)

    raw_issuance = record.get("issuance_time")
    issuance_dt = (
        parse_iso_timestamp_ist(str(raw_issuance), require_explicit_tz=True)
        if raw_issuance is not None
        else None
    )

    params = record.get("request_params")
    if isinstance(params, dict) and isinstance(params.get("models"), str):
        models = tuple(m.strip() for m in params["models"].split(",") if m.strip())
    else:
        models = REQUESTED_MODELS

    summary = extract_night_forecast(
        payload=record.get("raw_response"),
        location_id=location_id,
        location_label=location_label,
        night_date=night_date,
        fetched_at=fetched_at,
        requested_models=models,
        source=str(record.get("source") or SOURCE_NAME),
        issuance_time=issuance_dt,
    )
    if record.get("error"):
        summary["data_status"] = "unavailable"
        summary["error"] = str(record["error"])
    summary["data_mode"] = record.get("data_mode") or "TEST"
    summary["snapshot_path"] = str(snapshot_path)
    return summary


def load_validated_summary(summary_path: Path) -> dict[str, Any]:
    """Load an already-extracted weather summary JSON file."""
    if not summary_path.exists():
        raise ValueError(f"Summary file does not exist: {summary_path}")
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in summary '{summary_path}': {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Summary '{summary_path}' must contain a JSON object.")
    return data


def _format_decision_text(decisions: list[dict[str, Any]]) -> str:
    """Format human-readable decision report for CLI output."""
    lines: list[str] = []
    for dec in decisions:
        score_str = f"{dec['score']:.1f}" if dec["score"] is not None else "null (unresolved)"
        cand_str = f"{dec['candidate_score']:.1f}" if dec["candidate_score"] is not None else "null"
        spread_str = f"{dec['model_spread_c']:.1f}°C" if dec["model_spread_c"] is not None else "n/a"
        age_str = (
            f"{dec['forecast_age_seconds'] / 3600.0:.2f}h"
            if dec["forecast_age_seconds"] is not None
            else "n/a"
        )

        lines.append(f"=== {dec['location_label']} ({dec['location_id']}) ===")
        lines.append(f"night_date      : {dec['night_date']}")
        lines.append(f"data_mode       : {dec['data_mode']} | config={dec['scoring_config_version']}")
        lines.append(f"fetched_at      : {dec['fetched_at']} | age={age_str}")
        lines.append(f"evaluated_at    : {dec['evaluated_at']}")
        lines.append(f"decision_status : {dec['decision_status']} | risk_band={dec['risk_band']}")
        lines.append(f"score           : {score_str} | candidate_score={cand_str} | spread={spread_str}")
        lines.append(f"alert_eligible  : {dec['alert_eligible']}")
        lines.append(f"advisory        : {dec['advisory']}")
        lines.append("models:")
        for model_id, m in dec["individual_models"].items():
            if m["status"] == "available":
                lines.append(
                    f"  - {model_id}: score={m['score']:.1f} ({m['risk_band']}) | "
                    f"min_temp={m['min_temp_c']:.1f}°C (canopy_est={m['canopy_estimate_c']:.1f}°C) | "
                    f"dp={m['dew_point_at_min_temp_c']:.1f}°C | "
                    f"cloud={m['mean_cloud_cover_pct']:.1f}% | "
                    f"wind={m['wind_speed_at_min_temp_kmh']:.1f}km/h"
                )
            else:
                lines.append(
                    f"  - {model_id}: UNAVAILABLE ({m.get('unavailable_reason')})"
                )
        lines.append("reasons:")
        for reason in dec["reasons"]:
            lines.append(f"  * {reason}")
        lines.append("")
    return "\n".join(lines).rstrip()


def run_cli(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, score saved snapshots/summaries, and print report."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        eval_dt = (
            parse_iso_timestamp_ist(args.evaluated_at, require_explicit_tz=True)
            if args.evaluated_at is not None
            else datetime.now(IST_TZ)
        )
        summaries: list[dict[str, Any]] = []
        if args.snapshot:
            for path in args.snapshot:
                summaries.append(load_summary_from_snapshot(path))
        else:
            for path in args.summary:
                summaries.append(load_validated_summary(path))

        decisions = [
            score_weather_summary(
                summary,
                evaluated_at=eval_dt,
                data_mode=args.data_mode,
            )
            for summary in summaries
        ]
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(decisions, indent=2, ensure_ascii=False))
    else:
        print(_format_decision_text(decisions))
    return 0


def main() -> int:
    """CLI entrypoint."""
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
