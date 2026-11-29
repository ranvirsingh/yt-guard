import secrets
import unittest

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from webhooks import AuthenticatedCallbackReceiver, SignedWebhookClient


class CallbackReceiverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = secrets.token_hex(32)
        self.headers = {"X-Callback-Key": self.key, "Content-Type": "application/json"}
        receiver = AuthenticatedCallbackReceiver(self.key, max_body_size=32)

        async def callback(request):
            return web.json_response(await receiver.read_json(request))

        app = web.Application()
        app.router.add_post("/callback", callback)
        self.server = await self.enterAsyncContext(TestServer(app))
        self.session = await self.enterAsyncContext(aiohttp.ClientSession())

    def post(self, body, headers):
        return self.session.post(self.server.make_url("/callback"), data=body, headers=headers)

    async def test_accepts_valid_key_and_json(self):
        async with self.post(b'{"value":1}', self.headers) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), {"value": 1})

    async def test_rejects_missing_wrong_or_duplicate_key(self):
        for credentials in ([], [("X-Callback-Key", secrets.token_hex(32))],
                            [("X-Callback-Key", self.key)] * 2):
            headers = [("Content-Type", "application/json"), *credentials]
            async with self.post(b"{}", headers) as response:
                self.assertEqual(response.status, 401)

    async def test_rejects_oversize_content_length(self):
        async with self.post(b" " * 33, self.headers) as response:
            self.assertEqual(response.status, 413)

    async def test_rejects_oversize_chunked_body(self):
        async def chunks():
            yield b" " * 16
            yield b" " * 17

        async with self.post(chunks(), self.headers) as response:
            self.assertEqual(response.status, 413)


class SignedWebhookClientTests(unittest.IsolatedAsyncioTestCase):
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
