"""HTTP helpers for signed deliveries and key-authenticated callbacks."""

import asyncio
import hmac
import json
import re
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web


def _validate_header_name(name: str) -> None:
    if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
        raise ValueError("Invalid webhook header name.")


class SignedWebhookClient:
    def __init__(self, session, url: str, secret: str, *,
                 signature_header: str = "X-Webhook-Signature",
                 delivery_id_header: str = "X-Webhook-Delivery",
                 signature_prefix: str = "sha256="):
        target = urlsplit(url)
        if target.scheme != "https" or not target.hostname or target.username is not None or target.fragment:
            raise ValueError("The webhook URL must use HTTPS.")
        _validate_header_name(signature_header)
        _validate_header_name(delivery_id_header)
        if len({"content-type", signature_header.lower(), delivery_id_header.lower()}) != 3:
            raise ValueError("The signature and delivery ID need distinct headers apart from Content-Type.")
        if not secret or not re.fullmatch(r"[ -~]{0,32}", signature_prefix):
            raise ValueError("Invalid webhook signing configuration.")
        self.session = session
        self.url = url
        self.secret = secret.encode("utf-8")
        self.signature_header = signature_header
        self.delivery_id_header = delivery_id_header
        self.signature_prefix = signature_prefix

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


class AuthenticatedCallbackReceiver:
    def __init__(self, key: str, *, key_header: str = "X-Callback-Key", max_body_size: int = 8192):
        _validate_header_name(key_header)
        if not re.fullmatch(r"[!-~]+", key):
            raise ValueError("The callback key must contain visible ASCII characters.")
        if max_body_size < 1:
            raise ValueError("The callback body size limit must be positive.")
        self.key = key.encode("ascii")
        self.key_header = key_header
        self.max_body_size = max_body_size

    async def read_json(self, request: web.Request) -> dict:
        keys = request.headers.getall(self.key_header, [])
        if len(keys) != 1 or not hmac.compare_digest(self.key, keys[0].encode("utf-8", "surrogateescape")):
            raise web.HTTPUnauthorized()
        if request.content_type != "application/json" or request.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise web.HTTPUnsupportedMediaType()

        def too_large(size):
            return web.HTTPRequestEntityTooLarge(max_size=self.max_body_size, actual_size=size)

        if request.content_length is not None and request.content_length > self.max_body_size:
            raise too_large(request.content_length)
        body = bytearray()
        async for chunk in request.content.iter_chunked(self.max_body_size):
            size = len(body) + len(chunk)
            if size > self.max_body_size:
                raise too_large(size)
            body.extend(chunk)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest() from None
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest()
        return payload
