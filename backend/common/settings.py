"""Configuration constants and location registry for Pala weather ingestion."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta, timezone
import json
from pathlib import Path

IST_OFFSET_SECONDS = 5 * 3600 + 30 * 60
IST_TZ = timezone(timedelta(hours=5, minutes=30), name="IST")
TIMEZONE_NAME = "Asia/Kolkata"

OPENMETEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
SOURCE_NAME = "open-meteo"

# Four documented Open-Meteo Forecast API model IDs corresponding to JMA, ECMWF, ICON, GFS.
REQUESTED_MODELS: tuple[str, ...] = (
    "jma_seamless",
    "ecmwf_ifs025",
    "icon_seamless",
    "gfs_seamless",
)

HOURLY_VARIABLES: tuple[str, ...] = (
    "temperature_2m",
    "dew_point_2m",
    "relative_humidity_2m",
    "cloud_cover",
    "wind_speed_10m",
)

TEMPERATURE_UNIT = "celsius"
WIND_SPEED_UNIT = "kmh"

EXPECTED_UNITS: dict[str, tuple[str, ...]] = {
    "temperature_2m": ("°C", "C"),
    "dew_point_2m": ("°C", "C"),
    "relative_humidity_2m": ("%",),
    "cloud_cover": ("%",),
    "wind_speed_10m": ("km/h", "kmh"),
}

CANONICAL_UNITS: dict[str, str] = {
    "temperature_2m": "°C",
    "dew_point_2m": "°C",
    "relative_humidity_2m": "%",
    "cloud_cover": "%",
    "wind_speed_10m": "km/h",
}

NIGHT_START_HOUR = 18
NIGHT_END_HOUR = 8
EXPECTED_NIGHT_HOURS = 15

DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BACKOFF_SECONDS = 1.0

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCATIONS_SEED_PATH = REPO_ROOT / "backend" / "seed" / "locations.json"
DEFAULT_SNAPSHOT_DIR = REPO_ROOT / "data" / "forecast"


@dataclass(frozen=True)
class Location:
    """Demonstration location entry."""

    id: str
    label: str
    district: str
    state: str
    lat: float
    lon: float
    coordinate_source: str = ""


def load_locations(seed_path: Path | None = None) -> tuple[Location, ...]:
    """Load seeded demonstration locations from JSON."""
    path = seed_path or LOCATIONS_SEED_PATH
    raw_items = json.loads(path.read_text(encoding="utf-8"))
    return tuple(
        Location(
            id=item["id"],
            label=item["label"],
            district=item["district"],
            state=item["state"],
            lat=float(item["lat"]),
            lon=float(item["lon"]),
            coordinate_source=item.get("coordinate_source", ""),
        )
        for item in raw_items
    )


def get_location_by_id(location_id: str, seed_path: Path | None = None) -> Location:
    """Return a validated Location by slug or raise ValueError."""
    if not isinstance(location_id, str) or not location_id.strip():
        raise ValueError("Location ID must be a non-empty string.")
    normalized = location_id.strip()
    locations = load_locations(seed_path)
    for loc in locations:
        if loc.id == normalized:
            return loc
    valid_ids = ", ".join(loc.id for loc in locations)
    raise ValueError(f"Unknown location '{location_id}'. Valid locations: {valid_ids}")
