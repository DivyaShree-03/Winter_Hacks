"""Telegram alert delivery Lambda handler with strict LIVE safety gates and conditional claims."""

from __future__ import annotations

from datetime import datetime, timedelta
import os
from typing import Any, Callable

from backend.aws.dynamo import DynamoPersistenceStore, PersistenceStore
from backend.aws.telegram_client import (
    HttpPostFn,
    SecretLoaderFn,
    SleepFn,
    default_http_post,
    load_ssm_secret,
    resolve_secret_from_env_or_ssm,
    sanitize_telegram_error,
    send_telegram_message,
)
from backend.common.scoring import DEFAULT_SCORING_CONFIG
from backend.common.settings import IST_TZ
from backend.common.weather import (
    build_night_window,
    format_night_label,
    parse_iso_date,
    parse_iso_timestamp_ist,
    resolve_night_date,
)

DEFAULT_LEASE_SECONDS = 60
DEFAULT_MAX_DELIVERY_ATTEMPTS = 3


def _default_store_from_env() -> DynamoPersistenceStore:
    return DynamoPersistenceStore(
        locations_table_name=os.environ["LOCATIONS_TABLE"],
        forecasts_table_name=os.environ["FORECASTS_TABLE"],
        decisions_table_name=os.environ["DECISIONS_TABLE"],
        subscribers_table_name=os.environ["SUBSCRIBERS_TABLE"],
        deliveries_table_name=os.environ["DELIVERIES_TABLE"],
    )


def _format_live_alert_message(decision: dict[str, Any], night_date_obj: Any) -> str:
    """Format conservative high-risk alert matching PROJECT.md wording."""
    location_label = str(decision.get("location_label") or decision.get("location_id") or "")
    night_label = format_night_label(night_date_obj)
    return (
        f"Elevated frost risk tonight in {location_label} ({night_label}). "
        "Check your local agricultural advisory and prepare accordingly."
    )


def _validate_live_decision_for_alert(
    decision: dict[str, Any] | None,
    *,
    expected_night_str: str,
    now_ist: datetime,
) -> tuple[bool, str]:
    """Enforce all safety gates before sending any production Telegram alert."""
    if decision is None:
        return False, "missing_decision"
    if decision.get("data_mode") != "LIVE":
        return False, f"non_live_decision_mode:{decision.get('data_mode')}"
    if decision.get("alert_eligible") is not True:
        return False, "alert_eligible_false"
    if decision.get("decision_status") != "OK" or decision.get("risk_band") != "ELEVATED":
        return False, f"non_elevated_status:{decision.get('decision_status')}/{decision.get('risk_band')}"
    if str(decision.get("night_date") or "") != expected_night_str:
        return False, "night_date_mismatch"

    night_obj = parse_iso_date(expected_night_str)
    if night_obj != resolve_night_date(reference_dt=now_ist):
        return False, "not_upcoming_ist_night"
    window_start, _, _ = build_night_window(night_obj)
    if now_ist >= window_start:
        return False, "expired_night_window_started"

    raw_fetched = decision.get("fetched_at")
    try:
        fetched_ist = parse_iso_timestamp_ist(str(raw_fetched or ""), require_explicit_tz=True)
    except ValueError:
        return False, "invalid_or_missing_fetched_at"

    age_seconds = (now_ist - fetched_ist).total_seconds()
    if age_seconds < 0:
        return False, "future_fetched_at"
    if age_seconds > DEFAULT_SCORING_CONFIG.max_age_seconds:
        return False, "stale_decision"

    return True, "eligible"


def handle_alert(
    event: dict[str, Any] | None,
    _context: Any = None,
    *,
    store: PersistenceStore | None = None,
    http_post: HttpPostFn = default_http_post,
    secret_loader: SecretLoaderFn = load_ssm_secret,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
    sleep_fn: SleepFn = lambda _sec: None,
    delivery_enabled: bool | None = None,
    max_delivery_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
) -> dict[str, Any]:
    """Deliver LIVE elevated frost-risk alerts to consenting subscribers with per-recipient claims."""
    if not isinstance(event, dict):
        raise ValueError("Alert event must be a JSON object with night_date, mode, and run_id.")

    enabled_flag = (
        delivery_enabled
        if delivery_enabled is not None
        else os.environ.get("TELEGRAM_DELIVERY_ENABLED", "false").strip().lower() == "true"
    )
    if not enabled_flag:
        return {"status": "delivery_disabled", "sent_count": 0, "reason": "TELEGRAM_DELIVERY_ENABLED is false"}

    raw_night = event.get("night_date")
    raw_run_id = event.get("run_id")
    mode = str(event.get("mode") or "").strip().upper()
    if not isinstance(raw_night, str) or not raw_night.strip():
        raise ValueError("Explicit 'night_date' is required for alert handler.")
    if not isinstance(raw_run_id, str) or not raw_run_id.strip():
        raise ValueError("Explicit 'run_id' is required for alert handler.")
    if mode != "LIVE":
        return {
            "status": "blocked_non_live_mode",
            "mode": mode,
            "sent_count": 0,
            "reason": "Only LIVE mode may deliver production alerts.",
        }

    dry_run = bool(event.get("dry_run", False))
    night_obj = parse_iso_date(raw_night)
    night_str = night_obj.isoformat()
    run_id = raw_run_id.strip()

    now_ist = now_fn()
    if now_ist.tzinfo is None or now_ist.utcoffset() is None:
        now_ist = now_ist.replace(tzinfo=IST_TZ)

    active_store = store or _default_store_from_env()
    all_locations = active_store.list_locations()
    filter_ids = event.get("location_ids")
    if filter_ids is not None:
        allowed = {str(x) for x in filter_ids}
        locations = [loc for loc in all_locations if loc.id in allowed]
    else:
        locations = all_locations

    bot_token: str | None = None
    if not dry_run:
        try:
            bot_token = resolve_secret_from_env_or_ssm(
                env_var_name="TELEGRAM_BOT_TOKEN",
                ssm_param_env_name="TELEGRAM_BOT_TOKEN_SSM_PARAM",
                secret_loader=secret_loader,
            )
        except Exception as exc:
            raise RuntimeError(f"Telegram bot token unavailable: {type(exc).__name__}") from None

    expected_decision_run_id = event.get("expected_decision_run_id")
    if isinstance(expected_decision_run_id, str):
        expected_decision_run_id = expected_decision_run_id.strip() or None
    else:
        expected_decision_run_id = None

    sent_count = 0
    failed_count = 0
    unknown_count = 0
    skipped_count = 0
    dry_run_would_send_count = 0
    error_count = 0
    skipped_locations: dict[str, str] = {}
    outcome_counts: dict[str, int] = {}
    location_outcomes: dict[str, dict[str, Any]] = {}

    def _record_outcome(loc_id: str, outcome_key: str) -> None:
        outcome_counts[outcome_key] = outcome_counts.get(outcome_key, 0) + 1
        loc_bucket = location_outcomes.setdefault(
            loc_id,
            {
                "sent": 0,
                "failed": 0,
                "unknown": 0,
                "skipped": 0,
                "dry_run_would_send": 0,
                "error": 0,
                "outcome_counts": {},
            },
        )
        per_loc_counts = loc_bucket["outcome_counts"]
        per_loc_counts[outcome_key] = per_loc_counts.get(outcome_key, 0) + 1
        if outcome_key == "SENT":
            loc_bucket["sent"] += 1
        elif outcome_key == "FAILED":
            loc_bucket["failed"] += 1
        elif outcome_key == "UNKNOWN":
            loc_bucket["unknown"] += 1
        elif outcome_key == "dry_run_would_send":
            loc_bucket["dry_run_would_send"] += 1
        elif outcome_key.startswith("ERROR"):
            loc_bucket["error"] += 1
        else:
            loc_bucket["skipped"] += 1

    for loc in locations:
        dec_record = active_store.get_decision_record(
            night_date=night_str,
            location_id=loc.id,
            data_mode="LIVE",
        )
        if dec_record is None:
            skipped_locations[loc.id] = "missing_decision"
            continue
        if expected_decision_run_id is not None and dec_record.get("run_id") != expected_decision_run_id:
            skipped_locations[loc.id] = "superseded_run_id"
            continue
        decision = dec_record.get("decision")
        ok, gate_reason = _validate_live_decision_for_alert(
            decision,
            expected_night_str=night_str,
            now_ist=now_ist,
        )
        if not ok:
            skipped_locations[loc.id] = gate_reason
            continue

        assert decision is not None
        subscribers = active_store.list_enabled_subscribers_for_location(loc.id)

        for sub in subscribers:
            chat_id = str(sub["chat_id"])
            try:
                current_now = now_fn()
                if current_now.tzinfo is None or current_now.utcoffset() is None:
                    current_now = current_now.replace(tzinfo=IST_TZ)
                current_iso = current_now.isoformat()
                current_lease_iso = (current_now + timedelta(seconds=DEFAULT_LEASE_SECONDS)).isoformat()

                # Strongly consistent re-check of subscriber location, consent, and active status.
                latest_sub = active_store.get_subscriber(chat_id)
                if (
                    latest_sub is None
                    or latest_sub.get("enabled") is not True
                    or latest_sub.get("consent_given") is not True
                    or str(latest_sub.get("chat_type") or "private") != "private"
                ):
                    skipped_count += 1
                    _record_outcome(loc.id, "skipped_unsubscribed")
                    continue
                if str(latest_sub.get("location_id") or "") != loc.id:
                    skipped_count += 1
                    _record_outcome(loc.id, "skipped_location_changed")
                    continue

                # Strongly consistent revalidation of current decision eligibility & freshness before claim.
                latest_dec = active_store.get_decision_record(
                    night_date=night_str,
                    location_id=loc.id,
                    data_mode="LIVE",
                )
                if latest_dec is None or (
                    expected_decision_run_id is not None and latest_dec.get("run_id") != expected_decision_run_id
                ):
                    skipped_count += 1
                    _record_outcome(loc.id, "skipped_decision_superseded")
                    continue
                pre_ok, pre_reason = _validate_live_decision_for_alert(
                    latest_dec.get("decision"),
                    expected_night_str=night_str,
                    now_ist=current_now,
                )
                if not pre_ok:
                    skipped_count += 1
                    _record_outcome(loc.id, f"skipped_{pre_reason}")
                    continue

                if dry_run:
                    dry_run_would_send_count += 1
                    _record_outcome(loc.id, "dry_run_would_send")
                    continue

                claimed, claim_reason = active_store.claim_delivery_attempt(
                    night_date=night_str,
                    location_id=loc.id,
                    chat_id=chat_id,
                    run_id=run_id,
                    now_iso=current_iso,
                    lease_expires_at=current_lease_iso,
                    max_attempts=max_delivery_attempts,
                )
                if not claimed:
                    skipped_count += 1
                    _record_outcome(loc.id, f"skipped_{claim_reason}")
                    continue

                # Final pre-send revalidation immediately after acquiring claim and before HTTP POST.
                send_now = now_fn()
                if send_now.tzinfo is None or send_now.utcoffset() is None:
                    send_now = send_now.replace(tzinfo=IST_TZ)
                send_now_iso = send_now.isoformat()
                send_sub = active_store.get_subscriber(chat_id)
                send_dec = active_store.get_decision_record(
                    night_date=night_str,
                    location_id=loc.id,
                    data_mode="LIVE",
                )
                send_gate_ok, send_gate_reason = _validate_live_decision_for_alert(
                    send_dec.get("decision") if send_dec is not None else None,
                    expected_night_str=night_str,
                    now_ist=send_now,
                )
                sub_still_valid = (
                    send_sub is not None
                    and send_sub.get("enabled") is True
                    and send_sub.get("consent_given") is True
                    and str(send_sub.get("location_id") or "") == loc.id
                )
                dec_run_still_valid = (
                    send_dec is not None
                    and (expected_decision_run_id is None or send_dec.get("run_id") == expected_decision_run_id)
                )
                if not (sub_still_valid and dec_run_still_valid and send_gate_ok):
                    abort_reason = (
                        "subscriber_changed"
                        if not sub_still_valid
                        else ("decision_superseded" if not dec_run_still_valid else send_gate_reason)
                    )
                    active_store.finalize_delivery_attempt(
                        night_date=night_str,
                        location_id=loc.id,
                        chat_id=chat_id,
                        status="FAILED",
                        now_iso=send_now_iso,
                        run_id=run_id,
                        error=f"aborted_pre_send_revalidation:{abort_reason}",
                    )
                    skipped_count += 1
                    _record_outcome(loc.id, f"skipped_{abort_reason}")
                    continue

                assert send_dec is not None and send_dec.get("decision") is not None
                live_alert_text = _format_live_alert_message(send_dec["decision"], night_obj)
                assert bot_token is not None
                send_res = send_telegram_message(
                    bot_token=bot_token,
                    chat_id=chat_id,
                    text=live_alert_text,
                    http_post=http_post,
                    sleep_fn=sleep_fn,
                )
                safe_error = sanitize_telegram_error(
                    send_res.error,
                    secrets=(bot_token,),
                    chat_ids=(chat_id,),
                )
                active_store.finalize_delivery_attempt(
                    night_date=night_str,
                    location_id=loc.id,
                    chat_id=chat_id,
                    status=send_res.outcome,
                    now_iso=send_now_iso,
                    run_id=run_id,
                    message_id=send_res.message_id,
                    error=safe_error,
                )
                if send_res.disable_subscriber:
                    active_store.disable_subscriber(
                        chat_id,
                        disabled_at=send_now_iso,
                        reason="telegram_403",
                    )

                if send_res.outcome == "SENT":
                    sent_count += 1
                elif send_res.outcome == "UNKNOWN":
                    unknown_count += 1
                else:
                    failed_count += 1

                _record_outcome(loc.id, send_res.outcome)
            except Exception as exc:
                # Isolate failures per recipient; report only exception class name without chat_id or secrets.
                failed_count += 1
                error_count += 1
                _record_outcome(loc.id, f"ERROR:{type(exc).__name__}")

    return {
        "status": "dry_run" if dry_run else "ok",
        "night_date": night_str,
        "mode": mode,
        "run_id": run_id,
        "sent_count": sent_count,
        "failed_count": failed_count,
        "unknown_count": unknown_count,
        "skipped_count": skipped_count,
        "dry_run_would_send_count": dry_run_would_send_count,
        "error_count": error_count,
        "outcome_counts": outcome_counts,
        "skipped_locations": skipped_locations,
        "location_outcomes": location_outcomes,
    }


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint."""
    return handle_alert(event, context)
