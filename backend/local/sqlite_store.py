"""Python standard-library SQLite persistence adapter implementing PersistenceStore."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from backend.aws.dynamo import (
    ALLOWED_MODES,
    decision_partition_key,
    delivery_partition_key,
    forecast_sort_key,
)
from backend.common.settings import REPO_ROOT, Location, load_locations

DEFAULT_LOCAL_DB_PATH = REPO_ROOT / "data" / "local" / "pala_demo.sqlite3"


class SQLitePersistenceStore:
    """Thread-safe local SQLite store preserving DynamoDB keys, mode isolation, and conditional writes."""

    def __init__(self, db_path: str | Path = DEFAULT_LOCAL_DB_PATH) -> None:
        self._db_target = str(db_path)
        if self._db_target != ":memory:":
            Path(self._db_target).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_target, check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self.seed_locations()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS locations (
                    location_id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    district TEXT NOT NULL,
                    state TEXT NOT NULL,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    coordinate_source TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS forecasts (
                    location_id TEXT NOT NULL,
                    night_date_run_id TEXT NOT NULL,
                    night_date TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    data_mode TEXT NOT NULL,
                    source TEXT NOT NULL,
                    fetched_at TEXT,
                    issuance_time TEXT,
                    data_status TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    PRIMARY KEY (location_id, night_date_run_id)
                );
                CREATE TABLE IF NOT EXISTS decisions (
                    night_date_pk TEXT NOT NULL,
                    location_id TEXT NOT NULL,
                    canonical_night_date TEXT NOT NULL,
                    data_mode TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    decision_version TEXT NOT NULL,
                    decision_status TEXT NOT NULL,
                    risk_band TEXT NOT NULL,
                    score REAL,
                    candidate_score REAL,
                    fetched_at TEXT,
                    evaluated_at TEXT,
                    alert_eligible INTEGER NOT NULL,
                    alert_dispatched_run_id TEXT,
                    alert_dispatched_at TEXT,
                    decision_json TEXT NOT NULL,
                    PRIMARY KEY (night_date_pk, location_id)
                );
                CREATE TABLE IF NOT EXISTS subscribers (
                    chat_id TEXT PRIMARY KEY,
                    chat_type TEXT NOT NULL,
                    location_id TEXT,
                    enabled INTEGER NOT NULL,
                    consent_given INTEGER NOT NULL,
                    last_event_at TEXT,
                    last_update_id INTEGER,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS webhook_updates (
                    update_id INTEGER PRIMARY KEY,
                    webhook_status TEXT NOT NULL,
                    lease_expires_at TEXT,
                    received_at TEXT,
                    completed_at TEXT,
                    released_at TEXT
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    night_date_location_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    night_date TEXT NOT NULL,
                    location_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    attempt_status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    lease_expires_at TEXT,
                    claimed_at TEXT,
                    accepted_at TEXT,
                    telegram_message_id INTEGER,
                    last_error TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (night_date_location_id, chat_id)
                );
                """
            )

    def seed_locations(self, locations: list[Location] | None = None) -> int:
        rows = locations if locations is not None else list(load_locations())
        with self._lock, self._conn:
            for loc in rows:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO locations (
                        location_id, label, district, state, lat, lon, coordinate_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        loc.id,
                        loc.label,
                        loc.district,
                        loc.state,
                        loc.lat,
                        loc.lon,
                        loc.coordinate_source,
                    ),
                )
        return len(rows)

    def list_locations(self) -> list[Location]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT location_id, label, district, state, lat, lon, coordinate_source
                FROM locations ORDER BY location_id ASC
                """
            ).fetchall()
        if not rows:
            return list(load_locations())
        return [
            Location(
                id=str(r["location_id"]),
                label=str(r["label"]),
                district=str(r["district"]),
                state=str(r["state"]),
                lat=float(r["lat"]),
                lon=float(r["lon"]),
                coordinate_source=str(r["coordinate_source"]),
            )
            for r in rows
        ]

    def put_forecast(self, *, mode: str, run_id: str, summary: dict[str, Any]) -> bool:
        if mode not in ALLOWED_MODES:
            raise ValueError(f"Unsupported mode {mode!r} for put_forecast.")
        summary_mode = summary.get("data_mode")
        if summary_mode != mode:
            raise ValueError(
                f"Mode mismatch in put_forecast: event mode={mode!r}, summary data_mode={summary_mode!r}."
            )
        sk = forecast_sort_key(str(summary["night_date"]), mode, run_id)
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO forecasts (
                    location_id, night_date_run_id, night_date, run_id, data_mode,
                    source, fetched_at, issuance_time, data_status, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(summary["location_id"]),
                    sk,
                    str(summary["night_date"]),
                    run_id,
                    mode,
                    str(summary.get("source") or "open-meteo"),
                    summary.get("fetched_at"),
                    summary.get("issuance_time"),
                    str(summary.get("data_status") or "unavailable"),
                    json.dumps(summary, ensure_ascii=False),
                ),
            )
            return cur.rowcount == 1

    def get_forecast(
        self,
        *,
        location_id: str,
        night_date: str,
        mode: str,
        run_id: str,
    ) -> dict[str, Any] | None:
        sk = forecast_sort_key(night_date, mode, run_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT data_mode, summary_json FROM forecasts WHERE location_id = ? AND night_date_run_id = ?",
                (location_id, sk),
            ).fetchone()
        if row is None:
            return None
        summary = json.loads(str(row["summary_json"]))
        if row["data_mode"] != mode or (isinstance(summary, dict) and summary.get("data_mode") != mode):
            raise ValueError(
                f"Forecast mode mismatch for {location_id} {sk}: expected={mode!r}."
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
        data_mode = str(decision.get("data_mode") or "")
        if data_mode not in ALLOWED_MODES:
            raise ValueError(f"Invalid data_mode {data_mode!r} on decision.")
        pk = decision_partition_key(str(decision["night_date"]), data_mode)
        loc_id = str(decision["location_id"])
        values = (
            pk,
            loc_id,
            str(decision["night_date"]),
            data_mode,
            run_id,
            decision_version,
            decision["decision_status"],
            decision["risk_band"],
            decision["score"],
            decision["candidate_score"],
            decision.get("fetched_at"),
            decision.get("evaluated_at"),
            1 if decision.get("alert_eligible") is True else 0,
            None,
            None,
            json.dumps(decision, ensure_ascii=False),
        )
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT run_id, decision_version FROM decisions WHERE night_date_pk = ? AND location_id = ?",
                (pk, loc_id),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO decisions (
                        night_date_pk, location_id, canonical_night_date, data_mode, run_id,
                        decision_version, decision_status, risk_band, score, candidate_score,
                        fetched_at, evaluated_at, alert_eligible, alert_dispatched_run_id,
                        alert_dispatched_at, decision_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values,
                )
                return True
            if not allow_overwrite:
                return False
            if str(existing["run_id"]) == run_id:
                return False
            if str(existing["decision_version"]) >= decision_version:
                return False
            self._conn.execute(
                """
                UPDATE decisions SET
                    canonical_night_date = ?, data_mode = ?, run_id = ?, decision_version = ?,
                    decision_status = ?, risk_band = ?, score = ?, candidate_score = ?,
                    fetched_at = ?, evaluated_at = ?, alert_eligible = ?,
                    alert_dispatched_run_id = NULL, alert_dispatched_at = NULL, decision_json = ?
                WHERE night_date_pk = ? AND location_id = ?
                """,
                (
                    str(decision["night_date"]),
                    data_mode,
                    run_id,
                    decision_version,
                    decision["decision_status"],
                    decision["risk_band"],
                    decision["score"],
                    decision["candidate_score"],
                    decision.get("fetched_at"),
                    decision.get("evaluated_at"),
                    1 if decision.get("alert_eligible") is True else 0,
                    json.dumps(decision, ensure_ascii=False),
                    pk,
                    loc_id,
                ),
            )
            return True

    def get_decision_record(
        self,
        *,
        night_date: str,
        location_id: str,
        data_mode: str = "LIVE",
    ) -> dict[str, Any] | None:
        pk = decision_partition_key(night_date, data_mode)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM decisions WHERE night_date_pk = ? AND location_id = ?",
                (pk, location_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "night_date": row["night_date_pk"],
            "location_id": row["location_id"],
            "canonical_night_date": row["canonical_night_date"],
            "data_mode": row["data_mode"],
            "run_id": row["run_id"],
            "decision_version": row["decision_version"],
            "decision_status": row["decision_status"],
            "risk_band": row["risk_band"],
            "score": row["score"],
            "candidate_score": row["candidate_score"],
            "fetched_at": row["fetched_at"],
            "evaluated_at": row["evaluated_at"],
            "alert_eligible": bool(row["alert_eligible"]),
            "alert_dispatched_run_id": row["alert_dispatched_run_id"],
            "alert_dispatched_at": row["alert_dispatched_at"],
            "decision": json.loads(str(row["decision_json"])),
        }

    def get_decision(
        self,
        *,
        night_date: str,
        location_id: str,
        data_mode: str = "LIVE",
    ) -> dict[str, Any] | None:
        rec = self.get_decision_record(
            night_date=night_date,
            location_id=location_id,
            data_mode=data_mode,
        )
        return rec["decision"] if rec is not None else None

    def query_decisions_for_night(
        self,
        *,
        night_date: str,
        data_mode: str = "LIVE",
    ) -> list[dict[str, Any]]:
        pk = decision_partition_key(night_date, data_mode)
        with self._lock:
            rows = self._conn.execute(
                "SELECT decision_json FROM decisions WHERE night_date_pk = ? ORDER BY location_id ASC",
                (pk,),
            ).fetchall()
        return [json.loads(str(r["decision_json"])) for r in rows]

    def mark_alert_dispatched(
        self,
        *,
        night_date: str,
        location_id: str,
        data_mode: str,
        run_id: str,
        dispatched_at: str,
    ) -> bool:
        pk = decision_partition_key(night_date, data_mode)
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE decisions
                SET alert_dispatched_run_id = ?, alert_dispatched_at = ?
                WHERE night_date_pk = ? AND location_id = ? AND run_id = ?
                """,
                (run_id, dispatched_at, pk, location_id, run_id),
            )
            return cur.rowcount == 1

    def get_subscriber(self, chat_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM subscribers WHERE chat_id = ?",
                (str(chat_id),),
            ).fetchone()
        return json.loads(str(row["payload_json"])) if row is not None else None

    def put_subscriber(
        self,
        subscriber: dict[str, Any],
        *,
        enforce_monotonic: bool = False,
    ) -> bool:
        clean = {k: v for k, v in subscriber.items() if not (k == "location_id" and not v)}
        cid = str(clean["chat_id"])
        clean["chat_id"] = cid
        event_at = str(clean.get("last_event_at") or "") if enforce_monotonic else clean.get("last_event_at")
        update_id = clean.get("last_update_id")
        if enforce_monotonic and (not event_at or not isinstance(update_id, int)):
            raise ValueError("Monotonic subscriber write requires 'last_event_at' and integer 'last_update_id'.")

        with self._lock, self._conn:
            if enforce_monotonic:
                existing = self._conn.execute(
                    "SELECT last_event_at, last_update_id FROM subscribers WHERE chat_id = ?",
                    (cid,),
                ).fetchone()
                if existing is not None and existing["last_event_at"] is not None:
                    ex_ev = str(existing["last_event_at"])
                    ex_uid = existing["last_update_id"]
                    newer = ex_ev < str(event_at) or (
                        ex_ev == str(event_at) and (ex_uid is None or int(ex_uid) < int(update_id))
                    )
                    if not newer:
                        return False
            self._conn.execute(
                """
                INSERT OR REPLACE INTO subscribers (
                    chat_id, chat_type, location_id, enabled, consent_given,
                    last_event_at, last_update_id, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    str(clean.get("chat_type") or "private"),
                    clean.get("location_id"),
                    1 if clean.get("enabled") is True else 0,
                    1 if clean.get("consent_given") is True else 0,
                    event_at,
                    int(update_id) if isinstance(update_id, int) else None,
                    json.dumps(clean, ensure_ascii=False),
                ),
            )
            return True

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
        cid = str(chat_id)
        existing = self.get_subscriber(cid) or {"chat_id": cid, "chat_type": "private"}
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
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT payload_json FROM subscribers
                WHERE location_id = ? AND enabled = 1 AND consent_given = 1
                ORDER BY chat_id ASC
                """,
                (location_id,),
            ).fetchall()
        return [json.loads(str(r["payload_json"])) for r in rows]

    def claim_webhook_update(
        self,
        update_id: int,
        *,
        received_at: str,
        lease_expires_at: str | None = None,
    ) -> bool:
        lease_until = lease_expires_at or received_at
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT webhook_status, lease_expires_at FROM webhook_updates WHERE update_id = ?",
                (int(update_id),),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO webhook_updates (update_id, webhook_status, lease_expires_at, received_at)
                    VALUES (?, 'PROCESSING', ?, ?)
                    """,
                    (int(update_id), lease_until, received_at),
                )
                return True
            if (
                existing["webhook_status"] == "PROCESSING"
                and str(existing["lease_expires_at"] or "") <= received_at
            ):
                self._conn.execute(
                    """
                    UPDATE webhook_updates SET lease_expires_at = ?, received_at = ?
                    WHERE update_id = ? AND webhook_status = 'PROCESSING'
                    """,
                    (lease_until, received_at, int(update_id)),
                )
                return True
            return False

    def complete_webhook_update(self, update_id: int, *, completed_at: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO webhook_updates (
                    update_id, webhook_status, lease_expires_at, completed_at
                ) VALUES (?, 'COMPLETED', NULL, ?)
                """,
                (int(update_id), completed_at),
            )

    def release_webhook_update(self, update_id: int, *, released_at: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE webhook_updates
                SET lease_expires_at = ?, released_at = ?
                WHERE update_id = ? AND webhook_status = 'PROCESSING'
                """,
                (released_at, released_at, int(update_id)),
            )

    def get_delivery_record(
        self,
        *,
        night_date: str,
        location_id: str,
        chat_id: str,
    ) -> dict[str, Any] | None:
        pk = delivery_partition_key(night_date, location_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM deliveries WHERE night_date_location_id = ? AND chat_id = ?",
                (pk, str(chat_id)),
            ).fetchone()
        return dict(row) if row is not None else None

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
        pk = delivery_partition_key(night_date, location_id)
        cid = str(chat_id)
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT * FROM deliveries WHERE night_date_location_id = ? AND chat_id = ?",
                (pk, cid),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO deliveries (
                        night_date_location_id, chat_id, night_date, location_id, run_id,
                        attempt_status, attempt_count, lease_expires_at, claimed_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'SENDING', 1, ?, ?, ?)
                    """,
                    (pk, cid, night_date, location_id, run_id, lease_expires_at, now_iso, now_iso),
                )
                return True, "claimed_new"

            status = str(existing["attempt_status"] or "")
            if status in ("SENT", "UNKNOWN", "PENDING"):
                return False, f"already_{status.lower()}"
            if status == "SENDING":
                if str(existing["lease_expires_at"] or "") > now_iso:
                    return False, "active_lease"
                self._conn.execute(
                    """
                    UPDATE deliveries
                    SET attempt_status = 'UNKNOWN', lease_expires_at = NULL,
                        last_error = 'expired_sending_lease_held_for_review', updated_at = ?
                    WHERE night_date_location_id = ? AND chat_id = ? AND attempt_status = 'SENDING'
                    """,
                    (now_iso, pk, cid),
                )
                return False, "expired_lease_held_unknown"
            if status == "FAILED":
                prev_attempts = int(existing["attempt_count"] or 0)
                if prev_attempts >= max_attempts:
                    return False, "max_attempts_exhausted"
                self._conn.execute(
                    """
                    UPDATE deliveries
                    SET attempt_status = 'SENDING', attempt_count = ?, run_id = ?,
                        lease_expires_at = ?, updated_at = ?
                    WHERE night_date_location_id = ? AND chat_id = ? AND attempt_status = 'FAILED'
                    """,
                    (prev_attempts + 1, run_id, lease_expires_at, now_iso, pk, cid),
                )
                return True, "claimed_retry"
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
        if status not in ("SENT", "FAILED", "UNKNOWN"):
            raise ValueError(f"Unsupported finalize delivery status: {status!r}")
        pk = delivery_partition_key(night_date, location_id)
        cid = str(chat_id)
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT attempt_status FROM deliveries WHERE night_date_location_id = ? AND chat_id = ?",
                (pk, cid),
            ).fetchone()
            if row is None:
                raise RuntimeError("Cannot finalize non-existent delivery record.")
            if row["attempt_status"] != "SENDING":
                raise RuntimeError(f"Cannot finalize delivery in status {row['attempt_status']!r}.")
            accepted_at = now_iso if status == "SENT" else None
            self._conn.execute(
                """
                UPDATE deliveries
                SET attempt_status = ?, run_id = ?, lease_expires_at = NULL, updated_at = ?,
                    last_error = ?, accepted_at = COALESCE(?, accepted_at),
                    telegram_message_id = COALESCE(?, telegram_message_id)
                WHERE night_date_location_id = ? AND chat_id = ? AND attempt_status = 'SENDING'
                """,
                (status, run_id, now_iso, error, accepted_at, message_id, pk, cid),
            )
