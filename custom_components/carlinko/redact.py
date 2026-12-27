"""Keep account and vehicle identifiers out of the logs."""
from __future__ import annotations

import re
import traceback
from typing import Any

REDACTED = "**REDACTED**"

# Compared lowercase and without underscores.
_SENSITIVE_KEYS = frozenset(
    {
        "account", "deviceid", "devicesn", "email", "iccid", "id", "imei", "imsi", "licensenumber",
        "mac", "mobile", "password", "phone", "sn", "token", "userid", "vehicleid", "vin",
    }
)
_PATTERNS = (
    re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{2}(?:[:_-][0-9A-Fa-f]{2}){5}(?![0-9A-Fa-f])"),  # Bluetooth address
    re.compile(r"\bCHR[0-9A-Za-z]{8}\b"),  # advertised name, ends in the serial number
    re.compile(r"\b(?=\d*[A-Z])[A-HJ-NPR-Z0-9]{17}\b"),  # VIN
    re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),  # email
)
# Shorter values would also match unrelated text.
_MIN_SECRET_LEN = 6


def redact_text(value: Any, *secrets: str | None) -> str:
    """``value`` as text without the given secrets or anything shaped like an identifier."""
    text = str(value)
    for secret in secrets:
        if secret and len(secret) >= _MIN_SECRET_LEN:
            text = text.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def redact_json(value: Any, *secrets: str | None) -> Any:
    """A copy of decoded JSON with identifiers blanked by key, by value and by shape."""
    if isinstance(value, dict):
        return {
            key: REDACTED
            if str(key).lower().replace("_", "") in _SENSITIVE_KEYS and item is not None
            else redact_json(item, *secrets)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_json(item, *secrets) for item in value]
    if isinstance(value, str):
        # Car replies come as <deviceSn>__<hex>.
        prefix, separator, reply = value.rpartition("__")
        return redact_text(f"{REDACTED if prefix else ''}{separator}{reply}", *secrets)
    return value


def redact_body(body: str) -> str:
    """A car message (hex, starting at its opcode), blanked unless it is known to carry no identifiers.

    Encrypted controls (``66``) carry the VIN and userId, and the T-box debug log (``77 02``) the SIM's.
    """
    opcode = body[:2]
    if (
        len(body) <= 2
        or (opcode == "23" and len(body) <= 6)
        or opcode in ("24", "74", "78")
        or body.startswith("7700")
    ):
        return body
    return f"{opcode}{REDACTED}"


def hide_credentials(value: Any, token: str | None = None) -> Any:
    """A copy of decoded JSON without passwords or session tokens; everything else is kept."""
    if isinstance(value, dict):
        return {
            key: REDACTED
            if item is not None and any(word in str(key).lower() for word in ("password", "token"))
            else hide_credentials(item, token)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [hide_credentials(item, token) for item in value]
    if isinstance(value, str) and token:
        return value.replace(token, REDACTED)
    return value


def redact_traceback(err: BaseException) -> str:
    """The full traceback of ``err`` without identifiers."""
    return redact_text("".join(traceback.format_exception(err)).rstrip())


def describe_response(resp: Any) -> str:
    """The code and message of an API response, leaving its contents out."""
    if not isinstance(resp, dict):
        return f"unexpected {type(resp).__name__}"
    return f"code={resp.get('code')} msg={redact_text(resp.get('msg'))}"
