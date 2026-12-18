"""Telegram webhook Lambda handler supporting private-chat opt-in commands and /tonight."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hmac
import json
import os
from typing import Any, Callable

from backend.aws.dynamo import DynamoPersistenceStore, PersistenceStore, utc_version_stamp
from backend.aws.telegram_client import (
    HttpPostFn,
    SecretLoaderFn,
    default_http_post,
    load_ssm_secret,
    resolve_secret_from_env_or_ssm,
    send_telegram_message,
)
from backend.handlers.api_handler import _apply_live_read_freshness
from backend.common.settings import IST_TZ, Location
from backend.common.weather import format_night_label, resolve_night_date


def _default_store_from_env() -> DynamoPersistenceStore:
    return DynamoPersistenceStore(
        locations_table_name=os.environ["LOCATIONS_TABLE"],
        forecasts_table_name=os.environ["FORECASTS_TABLE"],
        decisions_table_name=os.environ["DECISIONS_TABLE"],
        subscribers_table_name=os.environ["SUBSCRIBERS_TABLE"],
        deliveries_table_name=os.environ["DELIVERIES_TABLE"],
    )


def _json_response(status_code: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False),
    }


def _extract_header(event: dict[str, Any], target_name: str) -> str:
    headers = event.get("headers") or {}
    if not isinstance(headers, dict):
        return ""
    lowered = target_name.lower()
    for key, val in headers.items():
        if str(key).lower() == lowered and val is not None:
            return str(val)
    return ""


def _parse_developer_test_ids(raw: str | None) -> set[str]:
    if not raw:
        return set()
    return {item.strip() for item in raw.split(",") if item.strip()}


def _format_locations_list(locations: list[Location]) -> str:
    return "\n".join(f"- {loc.id} ({loc.label}, {loc.district})" for loc in locations)


def _format_help_message(locations: list[Location]) -> str:
    return (
        "Pala Frost-Risk Bot (Prototype — Rajasthan Mustard Pilot)\n"
        "Commands:\n"
        "/start — View consent notice and setup instructions\n"
        "/location <id> — Opt in to elevated frost-risk alerts for a location\n"
        "/tonight — Check tonight's persisted frost-risk decision\n"
        "/stop — Unsubscribe immediately from all alerts\n"
        "/help — Show this help message\n\n"
        "Available demonstration locations (not farm-specific plots):\n"
        + _format_locations_list(locations)
    )


def _format_tonight_message(
    *,
    location: Location,
    night_date_str: str,
    decision: dict[str, Any] | None,
) -> str:
    night_label = format_night_label(resolve_night_date(night_date=night_date_str))
    header = f"Pala — {location.label} ({night_label})"
    if decision is None:
        return (
            f"{header}\n"
            "Status: PENDING\n"
            "No live forecast decision is stored yet for tonight; do not treat as low risk. "
            "Check official local guidance."
        )

    status = str(decision.get("decision_status") or "UNAVAILABLE")
    band = str(decision.get("risk_band") or "UNAVAILABLE")
    advisory = str(decision.get("advisory") or "Check official local guidance.")
    fetched_at = decision.get("fetched_at") or "unknown"

    if status == "OK" and band == "ELEVATED":
        return (
            f"{header}\n"
            f"Status: ELEVATED frost risk (provisional index {decision['score']:.1f}/100)\n"
            f"{advisory}\n"
            f"Forecast fetched: {fetched_at}"
        )
    if status == "OK":
        return (
            f"{header}\n"
            f"Status: {band} (provisional index {decision['score']:.1f}/100)\n"
            f"{advisory}\n"
            f"Forecast fetched: {fetched_at}"
        )
    if status == "UNCERTAIN":
        spread = decision.get("model_spread_c")
        spread_txt = f" (model spread {spread:.1f}°C)" if isinstance(spread, (int, float)) else ""
        return (
            f"{header}\n"
            f"Status: UNCERTAIN{spread_txt}\n"
            f"{advisory}\n"
            f"Forecast fetched: {fetched_at}"
        )
    return (
        f"{header}\n"
        f"Status: {status}\n"
        f"{advisory}\n"
        f"Forecast fetched: {fetched_at}"
    )


def _resolve_location_arg(arg: str, locations: list[Location]) -> Location | None:
    cleaned = arg.strip().lower()
    for loc in locations:
        if loc.id.lower() == cleaned or loc.label.lower() == cleaned:
            return loc
    return None


def _parse_command(text: str) -> tuple[str, str]:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return "", ""
    parts = stripped.split(maxsplit=1)
    cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    return cmd, arg


def _resolve_message_event_dt(message: dict[str, Any], fallback_ist: datetime) -> datetime:
    """Resolve message origination timestamp from Telegram Unix seconds when supplied."""
    raw_ts = message.get("edit_date") if message.get("edit_date") is not None else message.get("date")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and raw_ts > 0:
        return datetime.fromtimestamp(float(raw_ts), tz=timezone.utc).astimezone(IST_TZ)
    return fallback_ist


def handle_webhook(
    event: dict[str, Any] | None,
    _context: Any = None,
    *,
    store: PersistenceStore | None = None,
    http_post: HttpPostFn = default_http_post,
    secret_loader: SecretLoaderFn = load_ssm_secret,
    now_fn: Callable[[], datetime] = lambda: datetime.now(IST_TZ),
    developer_test_chat_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Authenticate Telegram webhook request, deduplicate update_id, and execute bot command."""
    payload = event if isinstance(event, dict) else {}

    try:
        expected_secret = resolve_secret_from_env_or_ssm(
            env_var_name="TELEGRAM_WEBHOOK_SECRET",
            ssm_param_env_name="TELEGRAM_WEBHOOK_SECRET_SSM_PARAM",
            secret_loader=secret_loader,
        )
    except Exception:
        return _json_response(500, {"status": "error", "error": "Webhook secret unavailable."})

    provided_secret = _extract_header(payload, "x-telegram-bot-api-secret-token")
    if not provided_secret or not hmac.compare_digest(provided_secret, expected_secret):
        return _json_response(401, {"status": "error", "error": "Unauthorized webhook secret."})

    raw_body = payload.get("body")
    if isinstance(raw_body, str):
        try:
            update = json.loads(raw_body)
        except json.JSONDecodeError:
            return _json_response(400, {"status": "error", "error": "Malformed JSON body."})
    elif isinstance(raw_body, dict):
        update = raw_body
    elif "update_id" in payload:
        update = payload
    else:
        return _json_response(400, {"status": "error", "error": "Missing Telegram update payload."})

    if not isinstance(update, dict) or not isinstance(update.get("update_id"), int):
        return _json_response(400, {"status": "error", "error": "Missing or invalid integer update_id."})

    update_id = int(update["update_id"])
    now_ist = now_fn()
    if now_ist.tzinfo is None or now_ist.utcoffset() is None:
        now_ist = now_ist.replace(tzinfo=IST_TZ)
    now_iso = now_ist.isoformat()
    lease_expires_iso = (now_ist + timedelta(seconds=30)).isoformat()

    active_store = store or _default_store_from_env()
    if not active_store.claim_webhook_update(
        update_id,
        received_at=now_iso,
        lease_expires_at=lease_expires_iso,
    ):
        return _json_response(200, {"status": "duplicate_ignored", "update_id": update_id})

    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, dict):
        active_store.complete_webhook_update(update_id, completed_at=now_iso)
        return _json_response(200, {"status": "ignored_non_message_update", "update_id": update_id})

    chat = message.get("chat") or {}
    chat_type = str(chat.get("type") or "")
    if chat_type != "private":
        active_store.complete_webhook_update(update_id, completed_at=now_iso)
        return _json_response(200, {"status": "ignored_non_private_chat", "update_id": update_id})

    chat_id_raw = chat.get("id")
    if chat_id_raw is None:
        active_store.complete_webhook_update(update_id, completed_at=now_iso)
        return _json_response(400, {"status": "error", "error": "Missing chat.id."})
    chat_id = str(chat_id_raw)

    event_dt = _resolve_message_event_dt(message, now_ist)
    event_stamp = utc_version_stamp(event_dt)
    text = str(message.get("text") or "")
    cmd, arg = _parse_command(text)
    locations = active_store.list_locations()

    reply_text: str
    action = "help"

    try:
        if cmd == "/start":
            existing = active_store.get_subscriber(chat_id)
            if existing is None:
                active_store.put_subscriber(
                    {
                        "chat_id": chat_id,
                        "chat_type": "private",
                        "enabled": False,
                        "consent_given": False,
                        "consent_at": None,
                        "opted_out_at": None,
                        "is_developer_test": False,
                        "last_event_at": event_stamp,
                        "last_update_id": update_id,
                        "updated_at": now_iso,
                    },
                    enforce_monotonic=True,
                )
            reply_text = (
                "Welcome to Pala (Rajasthan Mustard Frost-Risk Prototype).\n"
                "This service sends provisional frost-risk notices based on public weather forecasts; "
                "it is not a guaranteed frost prediction.\n"
                "Alerts are opt-in only. To consent and subscribe, choose one location using:\n"
                "/location <location-id>\n\n"
                "Locations:\n"
                + _format_locations_list(locations)
                + "\n\nSend /stop anytime to unsubscribe."
            )
            action = "start_consent_prompt"

        elif cmd == "/location":
            if not arg:
                existing = active_store.get_subscriber(chat_id)
                current = (
                    f"Current location: {existing.get('location_id')} (enabled={existing.get('enabled')})\n\n"
                    if existing and existing.get("location_id")
                    else "No location selected yet.\n\n"
                )
                reply_text = (
                    current
                    + "Select one location to opt in with `/location <location-id>`:\n"
                    + _format_locations_list(locations)
                )
                action = "location_list"
            else:
                chosen = _resolve_location_arg(arg, locations)
                if chosen is None:
                    reply_text = (
                        f"Unknown location '{arg}'. Please choose one valid ID:\n"
                        + _format_locations_list(locations)
                    )
                    action = "location_invalid"
                else:
                    existing = active_store.get_subscriber(chat_id) or {}
                    wrote_sub = active_store.put_subscriber(
                        {
                            "chat_id": chat_id,
                            "chat_type": "private",
                            "location_id": chosen.id,
                            "location_label": chosen.label,
                            "enabled": True,
                            "consent_given": True,
                            "consent_at": existing.get("consent_at") or now_iso,
                            "opted_out_at": None,
                            "disabled_reason": None,
                            "is_developer_test": bool(existing.get("is_developer_test", False)),
                            "last_event_at": event_stamp,
                            "last_update_id": update_id,
                            "updated_at": now_iso,
                        },
                        enforce_monotonic=True,
                    )
                    if wrote_sub:
                        reply_text = (
                            f"Subscribed and opted in for {chosen.label} ({chosen.id}).\n"
                            "Note: coordinates are demonstration points, not farm-specific plots.\n"
                            "Use /tonight for the latest persisted assessment or /stop to unsubscribe immediately."
                        )
                        action = "location_subscribed"
                    else:
                        reply_text = (
                            "A newer subscription update is already active; "
                            "this delayed /location request was ignored."
                        )
                        action = "stale_subscription_ignored"

        elif cmd == "/stop":
            wrote_stop = active_store.disable_subscriber(
                chat_id,
                disabled_at=now_iso,
                reason="user_stop",
                event_at=event_stamp,
                update_id=update_id,
                enforce_monotonic=True,
            )
            if wrote_stop:
                reply_text = (
                    "You have been unsubscribed immediately and will receive no further alerts.\n"
                    "Send /location <location-id> if you ever want to opt in again."
                )
                action = "unsubscribed"
            else:
                reply_text = (
                    "A newer subscription update is already active; "
                    "this delayed /stop request was ignored."
                )
                action = "stale_subscription_ignored"

        elif cmd == "/tonight":
            sub = active_store.get_subscriber(chat_id)
            if not sub or not sub.get("location_id"):
                reply_text = (
                    "No location is selected yet. Choose one with `/location <location-id>`:\n"
                    + _format_locations_list(locations)
                )
                action = "tonight_no_location"
            else:
                loc = _resolve_location_arg(str(sub["location_id"]), locations)
                if loc is None:
                    reply_text = "Your saved location is invalid; please re-select with /location <id>."
                    action = "tonight_invalid_location"
                else:
                    target_night = resolve_night_date(reference_dt=now_ist).isoformat()
                    raw_dec = active_store.get_decision(
                        night_date=target_night,
                        location_id=loc.id,
                        data_mode="LIVE",
                    )
                    checked = (
                        _apply_live_read_freshness(raw_dec, now_ist=now_ist, data_mode="LIVE")
                        if raw_dec is not None
                        else None
                    )
                    reply_text = _format_tonight_message(
                        location=loc,
                        night_date_str=target_night,
                        decision=checked,
                    )
                    action = "tonight"

        elif cmd == "/testalert":
            dev_ids = (
                developer_test_chat_ids
                if developer_test_chat_ids is not None
                else _parse_developer_test_ids(os.environ.get("DEVELOPER_TEST_CHAT_IDS"))
            )
            sub = active_store.get_subscriber(chat_id)
            is_allowed_dev = chat_id in dev_ids or bool(sub and sub.get("is_developer_test") is True)
            is_consenting = bool(sub and sub.get("enabled") is True and sub.get("consent_given") is True)
            if not is_allowed_dev or not is_consenting:
                reply_text = (
                    "Developer-only test command unavailable. "
                    "Requires an explicitly consenting developer test recipient."
                )
                action = "developer_test_denied"
            else:
                loc_label = sub.get("location_label") or sub.get("location_id") or "unselected"
                reply_text = (
                    f"[TEST - NOT A LIVE FROST ALERT]\n"
                    f"Developer pipeline test message for {loc_label} at {now_iso}.\n"
                    "This test message is separate from production LIVE alert eligibility."
                )
                action = "developer_test_sent"

        else:
            reply_text = _format_help_message(locations)
            action = "help"
    except Exception:
        # Release the update_id lease when persistence fails so Telegram retries can recover /stop or /location.
        active_store.release_webhook_update(update_id, released_at=now_iso)
        return _json_response(
            500,
            {"status": "error", "error": "Temporary persistence error; retryable."},
        )

    active_store.complete_webhook_update(update_id, completed_at=now_iso)

    try:
        bot_token = resolve_secret_from_env_or_ssm(
            env_var_name="TELEGRAM_BOT_TOKEN",
            ssm_param_env_name="TELEGRAM_BOT_TOKEN_SSM_PARAM",
            secret_loader=secret_loader,
        )
    except Exception:
        return _json_response(
            500,
            {"status": "error", "error": "Telegram bot token unavailable.", "action": action},
        )

    send_res = send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=reply_text,
        http_post=http_post,
    )
    if send_res.disable_subscriber:
        active_store.disable_subscriber(chat_id, disabled_at=now_iso, reason="telegram_403")

    return _json_response(
        200,
        {
            "status": "ok",
            "update_id": update_id,
            "action": action,
            "reply_outcome": send_res.outcome,
        },
    )


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint."""
    return handle_webhook(event, context)
