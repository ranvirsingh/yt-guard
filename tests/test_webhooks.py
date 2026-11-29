import hmac
import secrets
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from webhooks import SignedWebhookClient


class SignedWebhookClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_signs_result_method_path_and_integer_timestamp(self):
        session = MagicMock()
        response = session.get.return_value.__aenter__.return_value
        response.status = 200
        response.json = AsyncMock(return_value={"deliveryId": "example-delivery", "state": "pending"})
        secret = secrets.token_hex(32)
        client = SignedWebhookClient(session, "https://sia.example.com/api/triggers/example-trigger", secret,
                                     signature_header="X-Example-Signature", signature_prefix="example=")
        with patch("webhooks.time.time", return_value=1700000000.75):
            self.assertEqual(await client.read_result("example-delivery"), ("pending", None))
        message = b"GET\n/api/triggers/example-trigger/deliveries/example-delivery\n1700000000"
        signature = hmac.new(secret.encode(), message, "sha256").hexdigest()
        session.get.assert_called_once()
        url, = session.get.call_args.args
        self.assertEqual(str(url), "https://sia.example.com/api/triggers/example-trigger/deliveries/example-delivery")
        self.assertEqual(session.get.call_args.kwargs["headers"], {
            "X-Example-Signature": "example=" + signature,
            "X-Sia-Timestamp": "1700000000",
        })
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])

    async def test_refuses_redirects(self):
        async def redirect(_):
            raise web.HTTPTemporaryRedirect("/redirect-target")

        app = web.Application()
        app.router.add_post("/webhook", redirect)
        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            client = SignedWebhookClient(session, "https://sia.example.com/webhook", secrets.token_hex(32))
            client.url = str(server.make_url("/webhook"))
            with self.assertRaisesRegex(ValueError, "HTTP 307"):
                await client.post(secrets.token_hex(16), {"value": 1})
