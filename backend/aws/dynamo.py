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


def delivery_partition_key(night_date: str, location_id: str) -> str:
    """Build DeliveriesTable partition key: night_date#location_id."""
    return f"{night_date}#{location_id}"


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
    def mark_alert_dispatched(
        self,
        *,
        night_date: str,
        location_id: str,
        data_mode: str,
        run_id: str,
        dispatched_at: str,
    ) -> bool: ...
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
    def get_subscriber(self, chat_id: str) -> dict[str, Any] | None: ...
    def put_subscriber(
        self,
        subscriber: dict[str, Any],
        *,
        enforce_monotonic: bool = False,
    ) -> bool: ...
    def disable_subscriber(
        self,
        chat_id: str,
        *,
        disabled_at: str,
        reason: str,
        event_at: str | None = None,
        update_id: int | None = None,
        enforce_monotonic: bool = False,
    ) -> bool: ...
    def list_enabled_subscribers_for_location(self, location_id: str) -> list[dict[str, Any]]: ...
    def claim_webhook_update(
        self,
        update_id: int,
        *,
        received_at: str,
        lease_expires_at: str | None = None,
    ) -> bool: ...
    def complete_webhook_update(self, update_id: int, *, completed_at: str) -> None: ...
    def release_webhook_update(self, update_id: int, *, released_at: str) -> None: ...
    def claim_delivery_attempt(
        self,
        *,
        night_date: str,
        location_id: str,
        chat_id: str,
        run_id: str,
        now_iso: str,
        lease_expires_at: str,
        max_attempts: int = 3,
    ) -> tuple[bool, str]: ...
    def finalize_delivery_attempt(
        self,
        *,
        night_date: str,
        location_id: str,
        chat_id: str,
        status: str,
        now_iso: str,
        run_id: str,
        message_id: int | None = None,
        error: str | None = None,
    ) -> None: ...
    def get_delivery_record(
        self,
        *,
        night_date: str,
        location_id: str,
        chat_id: str,
    ) -> dict[str, Any] | None: ...


class DynamoPersistenceStore:
    """Boto3 DynamoDB persistence adapter using strongly consistent reads and conditional writes."""

    def __init__(
        self,
        *,
        locations_table_name: str,
        forecasts_table_name: str,
        decisions_table_name: str,
        subscribers_table_name: str | None = None,
        deliveries_table_name: str | None = None,
        dynamodb_resource: Any | None = None,
    ) -> None:
        if dynamodb_resource is None:
            import boto3  # Imported lazily so stdlib offline tests do not require boto3 locally.

            dynamodb_resource = boto3.resource("dynamodb")
        self._locations = dynamodb_resource.Table(locations_table_name)
        self._forecasts = dynamodb_resource.Table(forecasts_table_name)
        self._decisions = dynamodb_resource.Table(decisions_table_name)
        self._subscribers = (
            dynamodb_resource.Table(subscribers_table_name)
            if subscribers_table_name
            else None
        )
        self._deliveries = (
            dynamodb_resource.Table(deliveries_table_name)
            if deliveries_table_name
            else None
        )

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

    def mark_alert_dispatched(
        self,
        *,
        night_date: str,
        location_id: str,
        data_mode: str,
        run_id: str,
        dispatched_at: str,
    ) -> bool:
        """Record alert dispatch completion conditionally only if run_id is still authoritative."""
        existing = self.get_decision_record(
            night_date=night_date,
            location_id=location_id,
            data_mode=data_mode,
        )
        if existing is None or existing.get("run_id") != run_id:
            return False
        updated = dict(existing)
        updated["alert_dispatched_run_id"] = run_id
        updated["alert_dispatched_at"] = dispatched_at
        try:
            self._decisions.put_item(
                Item=to_dynamodb_value(updated),
                ConditionExpression="run_id = :run_id",
                ExpressionAttributeValues={":run_id": run_id},
            )
            return True
        except Exception as exc:
            if _is_conditional_check_failed(exc):
                return False
            raise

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

    def _require_subscribers(self) -> Any:
        if self._subscribers is None:
            raise RuntimeError("SUBSCRIBERS_TABLE is not configured on DynamoPersistenceStore.")
        return self._subscribers

    def _require_deliveries(self) -> Any:
        if self._deliveries is None:
            raise RuntimeError("DELIVERIES_TABLE is not configured on DynamoPersistenceStore.")
        return self._deliveries

    def get_subscriber(self, chat_id: str) -> dict[str, Any] | None:
        """Read subscriber record using strongly consistent read."""
        table = self._require_subscribers()
        resp = table.get_item(Key={"chat_id": str(chat_id)}, ConsistentRead=True)
        item = resp.get("Item")
        return from_dynamodb_value(item) if item is not None else None

    def put_subscriber(
        self,
        subscriber: dict[str, Any],
        *,
        enforce_monotonic: bool = False,
    ) -> bool:
        """Persist subscriber state; enforce monotonic ordering when requested and keep sparse GSI clean."""
        table = self._require_subscribers()
        clean = {k: v for k, v in subscriber.items() if not (k == "location_id" and not v)}
        clean["chat_id"] = str(clean["chat_id"])
        item = to_dynamodb_value(clean)
        if not enforce_monotonic:
            table.put_item(Item=item)
            return True

        event_at = str(clean.get("last_event_at") or "")
        update_id = clean.get("last_update_id")
        if not event_at or not isinstance(update_id, int):
            raise ValueError("Monotonic subscriber write requires 'last_event_at' and integer 'last_update_id'.")
        try:
            table.put_item(
                Item=item,
                ConditionExpression=(
                    "attribute_not_exists(chat_id) "
                    "OR attribute_not_exists(last_event_at) "
                    "OR last_event_at < :ev "
                    "OR (last_event_at = :ev AND (attribute_not_exists(last_update_id) OR last_update_id < :uid))"
                ),
                ExpressionAttributeValues=to_dynamodb_value({":ev": event_at, ":uid": int(update_id)}),
            )
            return True
        except Exception as exc:
            if _is_conditional_check_failed(exc):
                return False
            raise

    def disable_subscriber(
        self,
        chat_id: str,
        *,
        disabled_at: str,
        reason: str,
        event_at: str | None = None,
        update_id: int | None = None,
        enforce_monotonic: bool = False,
    ) -> bool:
        """Immediately disable a subscriber (used on /stop or Telegram 403)."""
        existing = self.get_subscriber(str(chat_id)) or {"chat_id": str(chat_id), "chat_type": "private"}
        updated = dict(existing)
        updated["enabled"] = False
        if reason == "user_stop":
            updated["consent_given"] = False
        updated["opted_out_at"] = disabled_at
        updated["disabled_reason"] = reason
        updated["updated_at"] = disabled_at
        if event_at is not None:
            updated["last_event_at"] = event_at
        if update_id is not None:
            updated["last_update_id"] = int(update_id)
        return self.put_subscriber(updated, enforce_monotonic=enforce_monotonic)

    def list_enabled_subscribers_for_location(self, location_id: str) -> list[dict[str, Any]]:
        """Query subscribers GSI by-location and filter to enabled consenting private chats."""
        from boto3.dynamodb.conditions import Key  # Imported lazily.

        table = self._require_subscribers()
        resp = table.query(
            IndexName="by-location",
            KeyConditionExpression=Key("location_id").eq(location_id),
        )
        subscribers: list[dict[str, Any]] = []
        for raw in resp.get("Items", []):
            item = from_dynamodb_value(raw)
            if item.get("enabled") is True and item.get("consent_given") is True:
                subscribers.append(item)
        return sorted(subscribers, key=lambda row: str(row["chat_id"]))

    def claim_webhook_update(
        self,
        update_id: int,
        *,
        received_at: str,
        lease_expires_at: str | None = None,
    ) -> bool:
        """Conditionally claim a Telegram update_id with a recoverable PROCESSING lease."""
        table = self._require_deliveries()
        lease_until = lease_expires_at or received_at
        item = to_dynamodb_value(
            {
                "night_date_location_id": "WEBHOOK_UPDATE",
                "chat_id": str(update_id),
                "update_id": int(update_id),
                "webhook_status": "PROCESSING",
                "lease_expires_at": lease_until,
                "received_at": received_at,
            }
        )
        try:
            table.put_item(
                Item=item,
                ConditionExpression=(
                    "attribute_not_exists(night_date_location_id) "
                    "OR (webhook_status = :processing AND lease_expires_at <= :now_iso)"
                ),
                ExpressionAttributeValues={
                    ":processing": "PROCESSING",
                    ":now_iso": received_at,
                },
            )
            return True
        except Exception as exc:
            if _is_conditional_check_failed(exc):
                return False
            raise

    def complete_webhook_update(self, update_id: int, *, completed_at: str) -> None:
        """Mark claimed webhook update_id COMPLETED so retries ignore duplicate deliveries."""
        table = self._require_deliveries()
        item = to_dynamodb_value(
            {
                "night_date_location_id": "WEBHOOK_UPDATE",
                "chat_id": str(update_id),
                "update_id": int(update_id),
                "webhook_status": "COMPLETED",
                "completed_at": completed_at,
            }
        )
        try:
            table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(night_date_location_id) OR webhook_status = :processing",
                ExpressionAttributeValues={":processing": "PROCESSING"},
            )
        except Exception as exc:
            if not _is_conditional_check_failed(exc):
                raise

    def release_webhook_update(self, update_id: int, *, released_at: str) -> None:
        """Expire a PROCESSING webhook lease on transient failure so Telegram retries recover."""
        table = self._require_deliveries()
        item = to_dynamodb_value(
            {
                "night_date_location_id": "WEBHOOK_UPDATE",
                "chat_id": str(update_id),
                "update_id": int(update_id),
                "webhook_status": "PROCESSING",
                "lease_expires_at": released_at,
                "released_at": released_at,
            }
        )
        try:
            table.put_item(
                Item=item,
                ConditionExpression="webhook_status = :processing",
                ExpressionAttributeValues={":processing": "PROCESSING"},
            )
        except Exception as exc:
            if not _is_conditional_check_failed(exc):
                raise

    def get_delivery_record(
        self,
        *,
        night_date: str,
        location_id: str,
        chat_id: str,
    ) -> dict[str, Any] | None:
        """Read per-recipient delivery record with strong consistency."""
        table = self._require_deliveries()
        pk = delivery_partition_key(night_date, location_id)
        resp = table.get_item(
            Key={"night_date_location_id": pk, "chat_id": str(chat_id)},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        return from_dynamodb_value(item) if item is not None else None

    def claim_delivery_attempt(
        self,
        *,
        night_date: str,
        location_id: str,
        chat_id: str,
        run_id: str,
        now_iso: str,
        lease_expires_at: str,
        max_attempts: int = 3,
    ) -> tuple[bool, str]:
        """Conditionally claim a per-recipient SENDING lease; hold expired SENDING as UNKNOWN."""
        table = self._require_deliveries()
        pk = delivery_partition_key(night_date, location_id)
        cid = str(chat_id)
        existing = self.get_delivery_record(night_date=night_date, location_id=location_id, chat_id=cid)

        if existing is None:
            item = to_dynamodb_value(
                {
                    "night_date_location_id": pk,
                    "chat_id": cid,
                    "night_date": night_date,
                    "location_id": location_id,
                    "run_id": run_id,
                    "attempt_status": "SENDING",
                    "attempt_count": 1,
                    "lease_expires_at": lease_expires_at,
                    "claimed_at": now_iso,
                    "accepted_at": None,
                    "telegram_message_id": None,
                    "last_error": None,
                    "updated_at": now_iso,
                }
            )
            try:
                table.put_item(
                    Item=item,
                    ConditionExpression=(
                        "attribute_not_exists(night_date_location_id) AND attribute_not_exists(chat_id)"
                    ),
                )
                return True, "claimed_new"
            except Exception as exc:
                if _is_conditional_check_failed(exc):
                    return False, "concurrent_claim"
                raise

        status = str(existing.get("attempt_status") or "")
        if status in ("SENT", "UNKNOWN", "PENDING"):
            return False, f"already_{status.lower()}"

        if status == "SENDING":
            old_lease = str(existing.get("lease_expires_at") or "")
            if old_lease > now_iso:
                return False, "active_lease"
            # Lease expired mid-send -> transition ambiguously to UNKNOWN and hold for review.
            held_item = dict(existing)
            held_item["attempt_status"] = "UNKNOWN"
            held_item["lease_expires_at"] = None
            held_item["last_error"] = "expired_sending_lease_held_for_review"
            held_item["updated_at"] = now_iso
            try:
                table.put_item(
                    Item=to_dynamodb_value(held_item),
                    ConditionExpression="attempt_status = :sending AND lease_expires_at = :old_lease",
                    ExpressionAttributeValues={":sending": "SENDING", ":old_lease": old_lease},
                )
            except Exception as exc:
                if not _is_conditional_check_failed(exc):
                    raise
            return False, "expired_lease_held_unknown"

        if status == "FAILED":
            prev_attempts = int(existing.get("attempt_count") or 0)
            if prev_attempts >= max_attempts:
                return False, "max_attempts_exhausted"
            retry_item = dict(existing)
            retry_item["attempt_status"] = "SENDING"
            retry_item["attempt_count"] = prev_attempts + 1
            retry_item["run_id"] = run_id
            retry_item["lease_expires_at"] = lease_expires_at
            retry_item["updated_at"] = now_iso
            try:
                table.put_item(
                    Item=to_dynamodb_value(retry_item),
                    ConditionExpression="attempt_status = :failed AND attempt_count = :prev",
                    ExpressionAttributeValues={":failed": "FAILED", ":prev": prev_attempts},
                )
                return True, "claimed_retry"
            except Exception as exc:
                if _is_conditional_check_failed(exc):
                    return False, "concurrent_retry_claim"
                raise

        return False, f"unexpected_status_{status}"

    def finalize_delivery_attempt(
        self,
        *,
        night_date: str,
        location_id: str,
        chat_id: str,
        status: str,
        now_iso: str,
        run_id: str,
        message_id: int | None = None,
        error: str | None = None,
    ) -> None:
        """Finalize a claimed SENDING delivery attempt as SENT, FAILED, or UNKNOWN."""
        if status not in ("SENT", "FAILED", "UNKNOWN"):
            raise ValueError(f"Unsupported finalize delivery status: {status!r}")
        table = self._require_deliveries()
        existing = self.get_delivery_record(night_date=night_date, location_id=location_id, chat_id=str(chat_id))
        if existing is None:
            raise RuntimeError("Cannot finalize non-existent delivery record.")
        updated = dict(existing)
        updated["attempt_status"] = status
        updated["run_id"] = run_id
        updated["lease_expires_at"] = None
        updated["updated_at"] = now_iso
        updated["last_error"] = error
        if status == "SENT":
            updated["accepted_at"] = now_iso
            updated["telegram_message_id"] = message_id
        table.put_item(
            Item=to_dynamodb_value(updated),
            ConditionExpression="attempt_status = :sending",
            ExpressionAttributeValues={":sending": "SENDING"},
        )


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
