"""HTTP client for signed events and delivery results."""

import asyncio
import hmac
import json
import re
import time
from urllib.parse import quote, urlsplit

import aiohttp
from yarl import URL


def _validate_header_name(name: str) -> None:
    if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
        raise ValueError("Invalid webhook header name.")


class SignedWebhookClient:
    def __init__(self, session, url: str, secret: str, *,
                 signature_header: str = "X-Webhook-Signature",
                 delivery_id_header: str = "X-Webhook-Delivery",
                 signature_prefix: str = "sha256=",
                 timestamp_header: str = "X-Sia-Timestamp"):
        target = urlsplit(url)
        if target.scheme != "https" or not target.hostname or target.username is not None or target.fragment:
            raise ValueError("The webhook URL must use HTTPS.")
        _validate_header_name(signature_header)
        _validate_header_name(delivery_id_header)
        _validate_header_name(timestamp_header)
        if len({"content-type", signature_header.lower(), delivery_id_header.lower()}) != 3:
            raise ValueError("The signature and delivery ID need distinct headers apart from Content-Type.")
        if signature_header.lower() == timestamp_header.lower():
            raise ValueError("The signature and timestamp need distinct headers.")
        if not secret or not re.fullmatch(r"[ -~]{0,32}", signature_prefix):
            raise ValueError("Invalid webhook signing configuration.")
        self.session = session
        self.url = url
        self.secret = secret.encode("utf-8")
        self.signature_header = signature_header
        self.delivery_id_header = delivery_id_header
        self.signature_prefix = signature_prefix
        self.timestamp_header = timestamp_header

    async def post(self, delivery_id: str, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        signature = hmac.digest(self.secret, body, "sha256").hex()
        headers = {
            "Content-Type": "application/json",
            self.signature_header: self.signature_prefix + signature,
            self.delivery_id_header: delivery_id,
        }
        for attempt in range(2):
            try:
                async with self.session.post(self.url, data=body, headers=headers, allow_redirects=False,
                                             timeout=aiohttp.ClientTimeout(total=5)) as response:
                    if 200 <= response.status < 300:
                        return
                    if attempt == 1 or (response.status not in (408, 429) and response.status < 500):
                        raise ValueError(f"Webhook returned HTTP {response.status}.")
            except (aiohttp.ClientConnectionError, TimeoutError):
                if attempt == 1:
                    raise
            await asyncio.sleep(0.25)

    async def read_result(self, delivery_id: str) -> tuple[str, dict | None]:
        event_url = URL(self.url)
        path = event_url.raw_path.rstrip("/") + "/deliveries/" + quote(delivery_id, safe="")
        url = event_url.with_path(path, encoded=True)
        timestamp = str(int(time.time()))
        message = f"GET\n{url.raw_path}\n{timestamp}".encode("utf-8")
        signature = hmac.digest(self.secret, message, "sha256").hex()
        headers = {
            self.signature_header: self.signature_prefix + signature,
            self.timestamp_header: timestamp,
        }
        try:
            async with self.session.get(url, headers=headers, allow_redirects=False,
                                        timeout=aiohttp.ClientTimeout(total=5)) as response:
                if response.status != 200:
                    raise ValueError(f"Delivery result returned HTTP {response.status}.")
                payload = await response.json()
        except RecursionError:
            raise ValueError("Invalid delivery result.") from None
        if not isinstance(payload, dict) or payload.get("deliveryId") != delivery_id:
            raise ValueError("Invalid delivery result.")
        state = payload.get("state")
        if state in ("pending", "failed"):
            return state, None
        output = payload.get("output")
        if state == "succeeded" and isinstance(output, dict):
            return state, output
        raise ValueError("Invalid delivery result.")
