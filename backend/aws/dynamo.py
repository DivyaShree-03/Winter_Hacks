"""DynamoDB serialization, conditional persistence adapters, and deterministic run IDs."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import math
import re
from typing import Any, Protocol

from backend.common.settings import IST_TZ, Location, load_locations

_RUN_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9._:-]+")
ALLOWED_MODES = frozenset({"LIVE", "TEST", "REPLAY"})


def to_dynamodb_value(value: Any) -> Any:
    """Recursively convert Python structures to DynamoDB-compatible types (float -> Decimal)."""
    if value is None or isinstance(value, (str, bool, int, Decimal)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float cannot be serialized to DynamoDB: {value!r}")
        return Decimal(str(value))
    if isinstance(value, dict):
        return {str(k): to_dynamodb_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_dynamodb_value(item) for item in value]
    raise TypeError(f"Unsupported type for DynamoDB serialization: {type(value).__name__}")


def from_dynamodb_value(value: Any) -> Any:
    """Recursively convert DynamoDB Decimal values back to int/float for JSON responses."""
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, dict):
        return {k: from_dynamodb_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_dynamodb_value(item) for item in value]
    return value


def build_deterministic_run_id(
    *,
    mode: str,
    night_date: date,
    reference_dt: datetime,
    explicit_run_id: str | None = None,
    logical_run_at: datetime | None = None,
) -> str:
    """Return a deterministic run_id for idempotent pipeline execution."""
    if mode not in ALLOWED_MODES:
        raise ValueError(f"Unsupported mode {mode!r}.")
    if explicit_run_id is not None and explicit_run_id.strip():
        cleaned = _RUN_ID_SAFE_RE.sub("-", explicit_run_id.strip())
        if not cleaned:
            raise ValueError("explicit_run_id produced empty identifier.")
        return cleaned
    if logical_run_at is not None:
        if logical_run_at.tzinfo is None or logical_run_at.utcoffset() is None:
            raise ValueError("logical_run_at must be timezone-aware.")
        utc_dt = logical_run_at.astimezone(timezone.utc)
        return f"{mode}-{night_date.isoformat()}-{utc_dt.strftime('%Y%m%dT%H%M%SZ')}"
    if reference_dt.tzinfo is None or reference_dt.utcoffset() is None:
        raise ValueError("reference_dt must be timezone-aware.")
    ist_dt = reference_dt.astimezone(IST_TZ)
    return f"{mode}-{night_date.isoformat()}-{ist_dt.strftime('%Y%m%dT%H00IST')}"


def forecast_sort_key(night_date: str, mode: str, run_id: str) -> str:
    """Build mode-isolated ForecastsTable range key: night_date#mode#run_id."""
    if mode not in ALLOWED_MODES:
        raise ValueError(f"Unsupported data_mode for forecast key: {mode!r}")
    return f"{night_date}#{mode}#{run_id}"


def decision_partition_key(night_date: str, data_mode: str) -> str:
    """Build DecisionsTable partition key, keeping LIVE isolated from TEST and REPLAY."""
    if data_mode == "LIVE":
        return night_date
    if data_mode in ("TEST", "REPLAY"):
        return f"{data_mode}#{night_date}"
    raise ValueError(f"Unsupported data_mode for decision key: {data_mode!r}")


class PersistenceStore(Protocol):
    """Protocol for DynamoDB persistence adapters (injectable for offline tests)."""

    def list_locations(self) -> list[Location]: ...
    def put_forecast(self, *, mode: str, run_id: str, summary: dict[str, Any]) -> bool: ...
    def get_forecast(
        self,
        *,
        location_id: str,
        night_date: str,
        mode: str,
        run_id: str,
    ) -> dict[str, Any] | None: ...
    def put_decision(
        self,
        *,
        run_id: str,
        decision_version: str,
        decision: dict[str, Any],
        allow_overwrite: bool = True,
    ) -> bool: ...
    def get_decision_record(
        self,
        *,
        night_date: str,
        location_id: str,
        data_mode: str = "LIVE",
    ) -> dict[str, Any] | None: ...
    def get_decision(
        self,
        *,
        night_date: str,
        location_id: str,
        data_mode: str = "LIVE",
    ) -> dict[str, Any] | None: ...
    def query_decisions_for_night(
        self,
        *,
        night_date: str,
        data_mode: str = "LIVE",
    ) -> list[dict[str, Any]]: ...


class DynamoPersistenceStore:
    """Boto3 DynamoDB persistence adapter using strongly consistent reads and conditional writes."""

    def __init__(
        self,
        *,
        locations_table_name: str,
        forecasts_table_name: str,
        decisions_table_name: str,
        dynamodb_resource: Any | None = None,
    ) -> None:
        if dynamodb_resource is None:
            import boto3  # Imported lazily so stdlib offline tests do not require boto3 locally.

            dynamodb_resource = boto3.resource("dynamodb")
        self._locations = dynamodb_resource.Table(locations_table_name)
        self._forecasts = dynamodb_resource.Table(forecasts_table_name)
        self._decisions = dynamodb_resource.Table(decisions_table_name)

    def list_locations(self) -> list[Location]:
        """Load locations from LocationsTable, falling back to seeded locations.json if empty."""
        response = self._locations.scan(ConsistentRead=True)
        items = [from_dynamodb_value(item) for item in response.get("Items", [])]
        if not items:
            return list(load_locations())
        return [
            Location(
                id=str(item["location_id"]),
                label=str(item["label"]),
                district=str(item.get("district") or ""),
                state=str(item.get("state") or "Rajasthan"),
                lat=float(item["lat"]),
                lon=float(item["lon"]),
                coordinate_source=str(item.get("coordinate_source") or ""),
            )
            for item in sorted(items, key=lambda row: str(row["location_id"]))
        ]

    def put_forecast(self, *, mode: str, run_id: str, summary: dict[str, Any]) -> bool:
        """Append forecast snapshot conditionally with mode-isolated sort key."""
        if mode not in ALLOWED_MODES:
            raise ValueError(f"Unsupported mode {mode!r} for put_forecast.")
        summary_mode = summary.get("data_mode")
        if summary_mode != mode:
            raise ValueError(
                f"Mode mismatch in put_forecast: event mode={mode!r}, summary data_mode={summary_mode!r}."
            )
        sk = forecast_sort_key(str(summary["night_date"]), mode, run_id)
        item = to_dynamodb_value(
            {
                "location_id": str(summary["location_id"]),
                "night_date_run_id": sk,
                "night_date": str(summary["night_date"]),
                "run_id": run_id,
                "data_mode": mode,
                "source": str(summary.get("source") or "open-meteo"),
                "fetched_at": summary.get("fetched_at"),
                "issuance_time": summary.get("issuance_time"),
                "data_status": str(summary.get("data_status") or "unavailable"),
                "summary": summary,
            }
        )
        try:
            self._forecasts.put_item(
                Item=item,
                ConditionExpression=(
                    "attribute_not_exists(location_id) AND attribute_not_exists(night_date_run_id)"
                ),
            )
            return True
        except Exception as exc:
            if _is_conditional_check_failed(exc):
                return False
            raise

    def get_forecast(
        self,
        *,
        location_id: str,
        night_date: str,
        mode: str,
        run_id: str,
    ) -> dict[str, Any] | None:
        """Fetch persisted forecast summary using strongly consistent read and verify mode."""
        sk = forecast_sort_key(night_date, mode, run_id)
        resp = self._forecasts.get_item(
            Key={"location_id": location_id, "night_date_run_id": sk},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        if item is None:
            return None
        decoded = from_dynamodb_value(item)
        stored_item_mode = decoded.get("data_mode")
        summary = decoded.get("summary")
        stored_summary_mode = summary.get("data_mode") if isinstance(summary, dict) else None
        if stored_item_mode != mode or stored_summary_mode != mode:
            raise ValueError(
                f"Forecast mode mismatch for {location_id} {sk}: "
                f"expected={mode!r}, item_mode={stored_item_mode!r}, summary_mode={stored_summary_mode!r}."
            )
        return summary

    def put_decision(
        self,
        *,
        run_id: str,
        decision_version: str,
        decision: dict[str, Any],
        allow_overwrite: bool = True,
    ) -> bool:
        """Persist decision conditionally: reject duplicate run_id, older retries, or disallowed overwrites."""
        data_mode = str(decision.get("data_mode") or "")
        if data_mode not in ALLOWED_MODES:
            raise ValueError(f"Invalid data_mode {data_mode!r} on decision.")
        pk = decision_partition_key(str(decision["night_date"]), data_mode)
        item = to_dynamodb_value(
            {
                "night_date": pk,
                "location_id": str(decision["location_id"]),
                "canonical_night_date": str(decision["night_date"]),
                "data_mode": data_mode,
                "run_id": run_id,
                "decision_version": decision_version,
                "decision_status": decision["decision_status"],
                "risk_band": decision["risk_band"],
                "score": decision["score"],
                "candidate_score": decision["candidate_score"],
                "fetched_at": decision.get("fetched_at"),
                "evaluated_at": decision.get("evaluated_at"),
                "alert_eligible": bool(decision.get("alert_eligible", False)),
                "decision": decision,
            }
        )
        try:
            if allow_overwrite:
                self._decisions.put_item(
                    Item=item,
                    ConditionExpression=(
                        "attribute_not_exists(night_date) OR "
                        "(run_id <> :run_id AND "
                        "(attribute_not_exists(decision_version) OR decision_version < :dv))"
                    ),
                    ExpressionAttributeValues={
                        ":run_id": run_id,
                        ":dv": decision_version,
                    },
                )
            else:
                self._decisions.put_item(
                    Item=item,
                    ConditionExpression="attribute_not_exists(night_date)",
                )
            return True
        except Exception as exc:
            if _is_conditional_check_failed(exc):
                return False
            raise

    def get_decision_record(
        self,
        *,
        night_date: str,
        location_id: str,
        data_mode: str = "LIVE",
    ) -> dict[str, Any] | None:
        """Read full persisted decision item (including run_id) with strong consistency."""
        pk = decision_partition_key(night_date, data_mode)
        resp = self._decisions.get_item(
            Key={"night_date": pk, "location_id": location_id},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        return from_dynamodb_value(item) if item is not None else None

    def get_decision(
        self,
        *,
        night_date: str,
        location_id: str,
        data_mode: str = "LIVE",
    ) -> dict[str, Any] | None:
        """Read latest persisted decision payload for a location and night_date."""
        record = self.get_decision_record(
            night_date=night_date,
            location_id=location_id,
            data_mode=data_mode,
        )
        if record is None:
            return None
        return record.get("decision")

    def query_decisions_for_night(
        self,
        *,
        night_date: str,
        data_mode: str = "LIVE",
    ) -> list[dict[str, Any]]:
        """Read all persisted decisions for a canonical night_date and mode."""
        from boto3.dynamodb.conditions import Key  # Imported lazily when querying DynamoDB.

        pk = decision_partition_key(night_date, data_mode)
        resp = self._decisions.query(
            KeyConditionExpression=Key("night_date").eq(pk),
            ConsistentRead=True,
        )
        return [
            from_dynamodb_value(item).get("decision")
            for item in resp.get("Items", [])
            if item.get("decision") is not None
        ]


def _is_conditional_check_failed(exc: Exception) -> bool:
    """Detect botocore ConditionalCheckFailedException without hard-importing botocore."""
    if exc.__class__.__name__ == "ConditionalCheckFailedException":
        return True
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
        return code == "ConditionalCheckFailedException"
    return False


def utc_version_stamp(dt: datetime | None = None) -> str:
    """Return lexicographically sortable UTC ISO timestamp for conditional version checks."""
    now_dt = dt if dt is not None else datetime.now(timezone.utc)
    if now_dt.tzinfo is None or now_dt.utcoffset() is None:
        raise ValueError("dt must be timezone-aware.")
    return now_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
