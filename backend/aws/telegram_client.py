"""Telegram Bot API HTTP client, SSM secret loader, and bounded rate-limit retry logic."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import re
import socket
import time
from typing import Any, Callable
import urllib.error
import urllib.request

TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_TELEGRAM_TIMEOUT_SECONDS = 10.0
DEFAULT_TELEGRAM_MAX_RETRIES = 2
MAX_RETRY_AFTER_SECONDS = 10.0
MAX_TOTAL_RETRY_DELAY_SECONDS = 15.0

HttpPostFn = Callable[[str, dict[str, Any], float], tuple[int, str]]
SleepFn = Callable[[float], None]
SecretLoaderFn = Callable[[str], str]


@dataclass(frozen=True)
class TelegramSendResult:
    """Outcome of a single Telegram sendMessage attempt."""

    outcome: str  # "SENT", "FAILED", "UNKNOWN"
    message_id: int | None = None
    http_status: int | None = None
    error: str | None = None
    disable_subscriber: bool = False
    attempts: int = 1


def default_http_post(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, str]:
    """Send JSON HTTP POST using urllib.request without leaking credentials."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Pala-Telegram-Notifier/0.1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            return status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return int(exc.code), err_body


_BOT_TOKEN_URL_RE = re.compile(r"/bot[^/\s]+/")


def sanitize_telegram_error(
    message: str | None,
    *,
    secrets: tuple[str, ...] = (),
    chat_ids: tuple[str, ...] = (),
) -> str | None:
    """Redact bot tokens, secrets, and raw chat IDs from error strings."""
    if message is None:
        return None
    cleaned = _BOT_TOKEN_URL_RE.sub("/bot[REDACTED]/", str(message))
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    for cid in chat_ids:
        if cid:
            cleaned = cleaned.replace(str(cid), "[REDACTED_CHAT]")
    return cleaned


def load_ssm_secret(param_name: str) -> str:
    """Fetch a SecureString secret from AWS SSM Parameter Store at runtime without exposing values."""
    import boto3  # Imported lazily so offline tests require no boto3.

    client = boto3.client("ssm")
    try:
        resp = client.get_parameter(Name=param_name, WithDecryption=True)
    except Exception as exc:
        raise RuntimeError(f"Failed to load SSM parameter '{param_name}': {type(exc).__name__}") from None
    value = (resp.get("Parameter") or {}).get("Value")
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"Empty or missing SSM parameter '{param_name}'.")
    return value


def resolve_secret_from_env_or_ssm(
    *,
    env_var_name: str,
    ssm_param_env_name: str,
    secret_loader: SecretLoaderFn = load_ssm_secret,
) -> str:
    """Resolve secret from injected SSM parameter path (preferred) or explicit test env var."""
    ssm_path = os.environ.get(ssm_param_env_name, "").strip()
    if ssm_path:
        return secret_loader(ssm_path)
    direct = os.environ.get(env_var_name, "").strip()
    if direct:
        return direct
    raise RuntimeError(
        f"Secret not configured: set SSM parameter name in {ssm_param_env_name}."
    )


def _extract_retry_after(body: str) -> float | None:
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None
    params = parsed.get("parameters") if isinstance(parsed, dict) else None
    if isinstance(params, dict):
        raw_ra = params.get("retry_after")
        if isinstance(raw_ra, (int, float)) and not isinstance(raw_ra, bool):
            val = float(raw_ra)
            if math.isfinite(val):
                return max(0.0, val)
    return None


def _is_pre_send_network_error(exc: Exception) -> bool:
    """Return True only when failure provably occurred before Telegram accepted the connection/request."""
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(
            reason,
            (
                TimeoutError,
                socket.timeout,
                ConnectionResetError,
                BrokenPipeError,
                ConnectionAbortedError,
            ),
        ):
            return False
        return isinstance(reason, (socket.gaierror, ConnectionRefusedError))
    return isinstance(exc, (socket.gaierror, ConnectionRefusedError))


def send_telegram_message(
    *,
    bot_token: str,
    chat_id: str,
    text: str,
    http_post: HttpPostFn = default_http_post,
    timeout: float = DEFAULT_TELEGRAM_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_TELEGRAM_MAX_RETRIES,
    max_retry_delay: float = MAX_RETRY_AFTER_SECONDS,
    max_total_retry_delay: float = MAX_TOTAL_RETRY_DELAY_SECONDS,
    sleep_fn: SleepFn = time.sleep,
) -> TelegramSendResult:
    """Send a Telegram message with 403 opt-out, bounded 429 retry, and UNKNOWN ambiguity hold."""
    if not bot_token or not str(chat_id).strip():
        return TelegramSendResult(outcome="FAILED", error="missing_token_or_chat_id", attempts=0)

    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": str(chat_id),
        "text": text,
        "disable_web_page_preview": True,
    }

    max_attempts = 1 + max(0, max_retries)
    total_slept = 0.0
    for attempt in range(1, max_attempts + 1):
        try:
            status, body = http_post(url, payload, timeout)
        except Exception as exc:
            # Ambiguous transport error (timeout, ConnectionResetError, BrokenPipeError, SSL/EOF, OSError) -> UNKNOWN.
            if isinstance(exc, (TimeoutError, socket.timeout)) or not _is_pre_send_network_error(exc):
                return TelegramSendResult(
                    outcome="UNKNOWN",
                    error=f"ambiguous_transport_error:{type(exc).__name__}",
                    attempts=attempt,
                )
            delay = min(2.0 ** (attempt - 1), max_retry_delay)
            if attempt < max_attempts and total_slept + delay <= max_total_retry_delay:
                sleep_fn(delay)
                total_slept += delay
                continue
            return TelegramSendResult(
                outcome="FAILED",
                error=f"pre_send_network_error:{type(exc).__name__}",
                attempts=attempt,
            )

        if status == 200:
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                return TelegramSendResult(
                    outcome="UNKNOWN",
                    http_status=200,
                    error="ambiguous_malformed_200_response",
                    attempts=attempt,
                )
            if isinstance(parsed, dict) and parsed.get("ok") is True:
                msg = parsed.get("result") or {}
                msg_id = msg.get("message_id") if isinstance(msg, dict) else None
                return TelegramSendResult(
                    outcome="SENT",
                    message_id=int(msg_id) if isinstance(msg_id, int) else None,
                    http_status=200,
                    attempts=attempt,
                )
            desc = parsed.get("description") if isinstance(parsed, dict) else "unknown"
            return TelegramSendResult(
                outcome="FAILED",
                http_status=200,
                error=sanitize_telegram_error(
                    f"telegram_api_rejected:{desc}",
                    secrets=(bot_token,),
                    chat_ids=(str(chat_id),),
                ),
                attempts=attempt,
            )

        if status == 403:
            return TelegramSendResult(
                outcome="FAILED",
                http_status=403,
                error="telegram_403_blocked_or_deactivated",
                disable_subscriber=True,
                attempts=attempt,
            )

        if status == 429:
            explicit_retry_after = _extract_retry_after(body)
            if explicit_retry_after is not None and explicit_retry_after > max_retry_delay:
                return TelegramSendResult(
                    outcome="FAILED",
                    http_status=429,
                    error=f"telegram_429_retry_after_exceeds_bound:{int(explicit_retry_after)}s",
                    attempts=attempt,
                )
            delay = (
                explicit_retry_after
                if explicit_retry_after is not None
                else min(float(2 ** (attempt - 1)), max_retry_delay)
            )
            if attempt < max_attempts and total_slept + delay <= max_total_retry_delay:
                sleep_fn(delay)
                total_slept += delay
                continue
            return TelegramSendResult(
                outcome="FAILED",
                http_status=429,
                error="telegram_429_rate_limit_exhausted",
                attempts=attempt,
            )

        if 500 <= status < 600:
            # 5xx after POST may or may not have been processed -> treat as UNKNOWN, do not auto-resend.
            return TelegramSendResult(
                outcome="UNKNOWN",
                http_status=status,
                error=f"ambiguous_telegram_http_{status}",
                attempts=attempt,
            )

        return TelegramSendResult(
            outcome="FAILED",
            http_status=status,
            error=f"telegram_http_{status}",
            attempts=attempt,
        )

    return TelegramSendResult(outcome="FAILED", error="unexpected_retry_exit", attempts=max_attempts)
