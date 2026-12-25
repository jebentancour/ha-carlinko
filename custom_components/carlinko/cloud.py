"""Cloud transport for CarLinko: request signing, login and signed GET/POST.

This is the "cloud pipe". The protocol payloads it carries (remote-control opcodes, the status blob)
are decoded elsewhere; this module only signs requests, authenticates and moves bytes over HTTPS.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import itertools
import json
import logging
import time
from typing import Any

import aiohttp

from .const import (
    APP_LOGIN_BODY,
    APP_VERSION,
    CODE_NO_REPLY,
    CODE_TOKEN_EXPIRED,
    CODES_DEVICE_OFFLINE,
    CONTROL_ACK_TIMEOUT,
    REPLY_TIMEOUT,
    SIGN_KEY,
    USER_AGENT,
)
from .redact import describe_response, redact_text

_LOGGER = logging.getLogger(__name__)

# Tells the cars apart in the log without naming them.
_LOG_IDS = itertools.count(1)


class CarLinkoAuthError(Exception):
    """Login/credentials rejected."""


class CarLinkoAccountNotFoundError(CarLinkoAuthError):
    """Login rejected with code 10012: no account with this email in this region."""


class CarLinkoConnectionError(Exception):
    """Could not reach CarLinko."""


class CarLinkoTimeoutError(CarLinkoConnectionError):
    """``/remoteControl`` gave no response in time; the car may have received the payload."""


class CarLinkoNoReplyError(CarLinkoTimeoutError):
    """The cloud stopped waiting for the car (code 50006); a control may still have run."""


class CarLinkoDeviceOfflineError(CarLinkoConnectionError):
    """CarLinko accepted the request but the T-box has no cellular link (code 50043/50008)."""


class CarLinkoCommandError(CarLinkoConnectionError):
    """The cloud rejected a remote command for a reason other than the device being offline."""


def _now_ms() -> str:
    return str(int(time.time() * 1000))


def _sign(params: dict[str, Any]) -> str:
    m = {k: ("" if v is None else str(v)) for k, v in params.items()}
    ordered = {k: m[k] for k in sorted(m.keys())}
    msg = json.dumps(ordered, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.b64encode(hmac.new(SIGN_KEY, msg, hashlib.sha256).digest()).decode()


def _headers_for(params: dict[str, Any], token: str | None = None) -> dict[str, str]:
    ts = _now_ms()
    h = {
        "timestamp": ts,
        "signature": _sign({**params, "timestamp": ts}),
        "user-agent": USER_AGENT,
        "language": "en",
    }
    if token:
        h["token"] = token
    return h


class AccountSession:
    """The login of one CarLinko account, shared by every car on it.

    CarLinko keeps one session per account: each login signs the previous one out.
    """

    def __init__(self) -> None:
        self.token: str | None = None
        self.lock = asyncio.Lock()


class CloudTransport:
    """Signed access to a single CarLinko account's REST API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        region: str,
        time_zone: str,
        account: AccountSession | None = None,
    ) -> None:
        self._session = session
        self._email = email
        self._password = password
        self._region = region
        self._time_zone = time_zone
        self._account = account or AccountSession()
        self._log_id = next(_LOG_IDS)

    @property
    def api_base(self) -> str:
        return f"https://cqr-api-{self._region}.hzhjcl.com"

    @property
    def token(self) -> str | None:
        return self._account.token

    @token.setter
    def token(self, value: str | None) -> None:
        self._account.token = value

    async def valid_token(self, expired: str | None = None) -> str:
        """The account's token, logging in only if there is none or it is still the ``expired`` one."""
        async with self._account.lock:
            if self.token and self.token != expired:
                return self.token
            return await self.login()

    async def login(self) -> str:
        """Log in with the stored account, return + cache the new session token."""
        body = {
            "account": self._email,
            "password": self._password,
            "dateTime": self._time_zone,
            "timeZone": self._time_zone,
            **APP_LOGIN_BODY,
        }
        ts = _now_ms()
        headers = {
            "timestamp": ts,
            "signature": _sign({**body, "timestamp": ts}),
            "user-agent": USER_AGENT,
            "content-type": "application/json",
            "language": "en",
            "version": APP_VERSION,
        }
        try:
            async with self._session.post(
                f"{self.api_base}/user/login", json=body, headers=headers, timeout=aiohttp.ClientTimeout(total=20)
            ) as resp:
                text = await resp.text()
        except aiohttp.ClientError as err:
            raise CarLinkoConnectionError(redact_text(err)) from err
        except TimeoutError as err:
            raise CarLinkoConnectionError(f"no response from {self.api_base}/user/login in time") from err
        try:
            data = json.loads(text)
        except json.JSONDecodeError as err:
            raise CarLinkoConnectionError(f"non-JSON response from {self.api_base} ({len(text)} chars)") from err

        code = str(data.get("code"))
        if code == "10012":
            raise CarLinkoAccountNotFoundError(data.get("msg") or f"login failed: {describe_response(data)}")
        if code != "0000":
            raise CarLinkoAuthError(data.get("msg") or f"login failed: {describe_response(data)}")
        payload = data.get("data")
        token = payload if isinstance(payload, str) else (payload or {}).get("token")
        if not token:
            raise CarLinkoAuthError(f"login ok but no token in response: {describe_response(data)}")
        self.token = token
        return token

    async def signed_get(self, path: str, _retried: bool = False) -> dict[str, Any]:
        """GET a token-authed endpoint; renews the token and retries once if it has expired."""
        token = self.token or await self.valid_token()
        headers = _headers_for({}, token=token)
        # The rest of the path can carry the serial number.
        endpoint = "/".join(path.split("/")[:3])
        try:
            async with self._session.get(
                f"{self.api_base}{path}", headers=headers, timeout=aiohttp.ClientTimeout(total=20)
            ) as resp:
                text = await resp.text()
        except aiohttp.ClientError as err:
            raise CarLinkoConnectionError(redact_text(err)) from err
        except TimeoutError as err:
            raise CarLinkoConnectionError(f"no response from {self.api_base}{endpoint} in time") from err
        try:
            data = json.loads(text)
        except json.JSONDecodeError as err:
            raise CarLinkoConnectionError(f"non-JSON response from {self.api_base}{endpoint} ({len(text)} chars)") from err

        code = str(data.get("code"))
        if code == CODE_TOKEN_EXPIRED and not _retried:
            await self.valid_token(expired=token)
            return await self.signed_get(path, _retried=True)
        if code != "0000":
            raise CarLinkoConnectionError(data.get("msg") or f"request to {endpoint} failed: {describe_response(data)}")
        return data

    async def _remote_control(
        self, vehicle_id: str, device_sn: str, data_hex: str, timeout: int = REPLY_TIMEOUT
    ) -> dict[str, Any]:
        """POST a payload to ``/remoteControl`` and return the accepted response JSON.

        The same payload travels identically over BLE and the cloud; the cloud echoes the car's reply
        in the response ``data`` field (``deviceSn__<hex>``). Raises on an offline or rejected result.
        """
        token = self.token or await self.valid_token()
        body = {"vehicleId": vehicle_id, "deviceSn": device_sn, "data": data_hex, "timeOut": timeout}
        # Encrypted payloads carry the VIN and userId, so only the plain read opcodes are logged.
        label = data_hex if len(data_hex) == 2 else "control"

        async def _post(token: str) -> dict[str, Any]:
            headers = _headers_for(body, token=token)
            headers["content-type"] = "application/json"
            start = time.monotonic()
            try:
                async with self._session.post(
                    f"{self.api_base}/user/vehicle/remoteControl",
                    json=body,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout + 8),
                ) as resp:
                    text = await resp.text()
            except aiohttp.ClientError as err:
                self._log_exchange(label, start, type(err).__name__)
                raise CarLinkoConnectionError(redact_text(err)) from err
            except TimeoutError as err:
                self._log_exchange(label, start, "timeout")
                raise CarLinkoTimeoutError("no response from remoteControl in time") from err
            try:
                reply = json.loads(text)
            except json.JSONDecodeError as err:
                self._log_exchange(label, start, "non-JSON response")
                raise CarLinkoConnectionError(f"non-JSON response from remoteControl ({len(text)} chars)") from err
            car_reply = _reply_hex(reply)
            size = f"{len(car_reply) // 2} bytes" if car_reply else "none"
            self._log_exchange(label, start, f"{describe_response(reply)} car reply={size}")
            return reply

        resp = await _post(token)
        # Only resend after an expired token: any other rejection may mean the car already got it.
        if str(resp.get("code")) == CODE_TOKEN_EXPIRED:
            resp = await _post(await self.valid_token(expired=token))
        code = str(resp.get("code"))
        if code in CODES_DEVICE_OFFLINE:
            raise CarLinkoDeviceOfflineError(resp.get("msg") or f"device offline (code {code})")
        if code == CODE_NO_REPLY:
            raise CarLinkoNoReplyError(f"no reply from the car: {describe_response(resp)}")
        if code != "0000":
            raise CarLinkoCommandError(f"remoteControl rejected: {describe_response(resp)}")
        return resp

    def _log_exchange(self, label: str, start: float, outcome: str) -> None:
        _LOGGER.debug(
            "remoteControl [car %s] %s: %s (%.1f s)", self._log_id, label, outcome, time.monotonic() - start
        )

    async def post_remote_control(
        self, vehicle_id: str, device_sn: str, payload_hex: str, timeout: int = CONTROL_ACK_TIMEOUT
    ) -> str | None:
        """Send a control payload and return the car's reply hex (None if it sent none in time)."""
        return _reply_hex(await self._remote_control(vehicle_id, device_sn, payload_hex, timeout))

    async def query(
        self, vehicle_id: str, device_sn: str, opcode: str, timeout: int = REPLY_TIMEOUT
    ) -> str | None:
        """Issue a plain-text read opcode (``23``/``24``/``77``) and return the car's reply hex.

        The reply comes back in the response ``data`` field as ``deviceSn__<hex>``; this strips the
        prefix and returns the ``<hex>`` so it decodes byte-for-byte like a BLE reply.
        """
        return _reply_hex(await self._remote_control(vehicle_id, device_sn, opcode, timeout))


def _reply_hex(resp: dict[str, Any]) -> str | None:
    """The car's reply from a ``/remoteControl`` response ``data`` field (``deviceSn__<hex>``)."""
    reply = resp.get("data")
    if not isinstance(reply, str) or "__" not in reply:
        return None
    # The hex payload never contains "__"; take whatever follows the last one.
    # Lowercased so it reads (and logs) exactly like a BLE reply.
    return reply.rsplit("__", 1)[1].lower() or None
