"""Local CLI to fetch and validate Open-Meteo night forecasts for Pala locations."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from backend.common.openmeteo import HttpGetFn, default_http_get, fetch_and_extract_location
from backend.common.settings import (
    DEFAULT_SNAPSHOT_DIR,
    REQUESTED_MODELS,
    get_location_by_id,
    load_locations,
)
from backend.common.weather import resolve_night_date


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m backend.tools.fetch_forecast",
        description="Fetch and extract verified night-time Open-Meteo features (Gate 1).",
    )
    target_group = parser.add_mutually_exclusive_group(required=True)
    target_group.add_argument(
        "--location",
        help="Location slug from backend/seed/locations.json (e.g. fatehpur-sikar).",
    )
    target_group.add_argument(
        "--all",
        action="store_true",
        help="Fetch all six demonstration locations.",
    )
    parser.add_argument(
        "--date",
        dest="night_date",
        default=None,
        help="Target morning night_date in YYYY-MM-DD (defaults to tomorrow in IST).",
    )
    parser.add_argument(
        "--models",
        default=",".join(REQUESTED_MODELS),
        help="Comma-separated Open-Meteo model IDs.",
    )
    parser.add_argument(
        "--snapshot-dir",
        type=Path,
        default=DEFAULT_SNAPSHOT_DIR,
        help="Directory to write raw forecast snapshots (default: data/forecast).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON instead of text summary.",
    )
    parser.add_argument(
        "--data-mode",
        choices=("LIVE", "TEST", "REPLAY"),
        default="LIVE",
        help="Provenance label for snapshot metadata (default: LIVE).",
    )
    return parser


def _format_summary_text(results: list[dict]) -> str:
    """Format human-readable CLI report for one or more locations."""
    lines: list[str] = []
    for item in results:
        issuance_display = item["issuance_time"] or "unknown (not supplied by API)"
        lines.append(
            f"=== {item['location_label']} ({item['location_id']}) ==="
        )
        lines.append(f"source         : {item['source']} ({item.get('data_mode', 'LIVE')})")
        lines.append(f"night_date     : {item['night_date']} ({item['night_label']})")
        lines.append(f"window_ist     : {item['window_start']} .. {item['window_end']}")
        lines.append(f"data_status    : {item['data_status']}")
        lines.append(f"fetched_at     : {item['fetched_at']}")
        lines.append(f"issuance_time  : {issuance_display}")
        lines.append(f"snapshot_path  : {item.get('snapshot_path')}")
        lines.append(
            "models         : requested="
            + ",".join(item["requested_models"])
            + " | available="
            + (",".join(item["available_models"]) or "none")
        )
        if item.get("error"):
            lines.append(f"error          : {item['error']}")

        for model_id in item["requested_models"]:
            m = item["models"][model_id]
            if m["status"] == "available":
                lines.append(
                    f"  - model={model_id} | status=available | "
                    f"min_temp={m['min_temp_c']:.1f}°C @ {m['min_temp_at']} | "
                    f"same_hour_dew_point={m['dew_point_at_min_temp_c']:.1f}°C | "
                    f"same_hour_rh={m['relative_humidity_at_min_temp_pct']:.0f}% | "
                    f"same_hour_wind={m['wind_speed_at_min_temp_kmh']:.1f}km/h | "
                    f"min_night_dew_point={m['min_dew_point_c']:.1f}°C | "
                    f"mean_cloud={m['mean_cloud_cover_pct']:.1f}%"
                )
            else:
                lines.append(
                    f"  - model={model_id} | status=unavailable | "
                    f"reason={m.get('unavailable_reason')}"
                )
        lines.append("")
    return "\n".join(lines).rstrip()


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    http_get: HttpGetFn = default_http_get,
) -> int:
    """Parse arguments, validate inputs before any network call, and run forecast fetch."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        night_date = resolve_night_date(night_date=args.night_date)
        locations = (
            list(load_locations())
            if args.all
            else [get_location_by_id(args.location)]
        )
        models = tuple(m.strip() for m in args.models.split(",") if m.strip())
        if not models:
            raise ValueError("At least one model ID must be provided.")
        if len(set(models)) != len(models):
            raise ValueError(f"Duplicate model IDs are not allowed: {list(models)}")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    results = [
        fetch_and_extract_location(
            location=loc,
            night_date=night_date,
            models=models,
            http_get=http_get,
            snapshot_dir=args.snapshot_dir,
            data_mode=args.data_mode,
        )
        for loc in locations
    ]

    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        print(_format_summary_text(results))

    return 0 if any(r["available_models"] for r in results) else 1


def main() -> int:
    """CLI entrypoint."""
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
