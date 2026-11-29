import asyncio
import hmac
import json
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from yt_guard import Guard, Rules, SiaClassifier, State, make_app, render_now, render_recent


VIDEO = "abcdefghijk"
NEXT_VIDEO = "zyxwvutsrqp"
TRIGGER_PATH = "/api/triggers/example-trigger"
TRIGGER_URL = "https://sia.example.com" + TRIGGER_PATH
INFO = {"title": "A video", "channel": "A channel", "handle": "a-channel"}


def make_classifier(session=None, **settings):
    config = {
        "SIA_TRIGGER_URL": TRIGGER_URL,
        "SIA_TRIGGER_SIGNING_SECRET": secrets.token_hex(32),
        **settings,
    }
    with patch.dict("os.environ", config, clear=True):
        return SiaClassifier.from_env(session)


class SiaTests(unittest.IsolatedAsyncioTestCase):
    async def test_signed_event_reuses_delivery_id_for_post_retry_and_polls_result(self):
        posts = []
        reads = []
        reason = "The title is ambiguous."
        verdict = {"verdict": "review", "reason": reason}
        signing_secret = secrets.token_hex(32).encode()

        async def trigger(request):
            self.assertIsNone(request.headers.get("Authorization"))
            body = await request.read()
            delivery_id = request.headers["X-YT-Guard-Delivery"]
            signature = request.headers["X-YT-Guard-Signature"]
            self.assertEqual(signature, "sha256=" + hmac.new(signing_secret, body, "sha256").hexdigest())
            self.assertEqual(json.loads(body), {
                "delivery_id": delivery_id,
                "video": {"video_id": VIDEO, "title": INFO["title"], "channel": INFO["channel"]},
            })
            posts.append((delivery_id, body, signature))
            return web.Response(status=503 if len(posts) == 1 else 202)

        async def result(request):
            delivery_id = request.match_info["delivery_id"]
            self.assertEqual(delivery_id, posts[0][0])
            timestamp = request.headers["X-Example-Timestamp"]
            message = f"GET\n{request.path}\n{timestamp}".encode()
            signature = hmac.new(signing_secret, message, "sha256").hexdigest()
            self.assertEqual(request.headers["X-YT-Guard-Signature"], "sha256=" + signature)
            self.assertIsNone(request.headers.get("Authorization"))
            reads.append(asyncio.get_running_loop().time())
            if len(reads) == 1:
                return web.json_response({"deliveryId": delivery_id, "state": "pending"})
            return web.json_response({"deliveryId": delivery_id, "state": "succeeded", "output": verdict})

        service = web.Application()
        service.router.add_post(TRIGGER_PATH, trigger)
        service.router.add_get(TRIGGER_PATH + "/deliveries/{delivery_id}", result)
        with tempfile.TemporaryDirectory() as folder:
            async with TestServer(service) as server, aiohttp.ClientSession() as session:
                classifier = make_classifier(session, SIA_TRIGGER_SIGNING_SECRET=signing_secret.decode(),
                                             SIA_TIMESTAMP_HEADER="X-Example-Timestamp")
                classifier.client.url = str(server.make_url(TRIGGER_PATH))
                guard = Guard(session, Rules(Path(folder) / "rules.json"), classifier=classifier)
                guard.info[VIDEO] = INFO
                guard.connected_since = 1
                guard.video_id = VIDEO
                async with TestServer(make_app(guard)) as dashboard:
                    self.assertIsNone(await guard.check(VIDEO))
                    await guard.classification_tasks[VIDEO]
                    async with session.get(dashboard.make_url("/api/status")) as response:
                        snapshot = await response.json()
                    async with session.post(dashboard.make_url("/api/classification/callback")) as response:
                        self.assertEqual(response.status, 404)

        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0], posts[1])
        self.assertEqual(len(reads), 2)
        self.assertGreaterEqual(reads[1] - reads[0], 2)
        for section in ("now_html", "recent_html"):
            self.assertIn(f"Sia · Needs review · {reason}", snapshot[section])

    async def test_disabled_classifier(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(SiaClassifier.from_env(None))

    async def test_failed_or_rejected_result_leaves_local_rules_in_control(self):
        async def trigger(_request):
            return web.Response(status=202)

        async def result(request):
            reads.append(request.match_info["delivery_id"])
            if status != 200:
                return web.Response(status=status)
            return web.json_response({"deliveryId": reads[-1], "state": "failed"})

        service = web.Application()
        service.router.add_post(TRIGGER_PATH, trigger)
        service.router.add_get(TRIGGER_PATH + "/deliveries/{delivery_id}", result)
        async with TestServer(service) as server, aiohttp.ClientSession() as session:
            for status in (200, 401, 404):
                with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                    reads = []
                    rules = Rules(Path(folder) / "rules.json")
                    classifier = make_classifier(session)
                    classifier.client.url = str(server.make_url(TRIGGER_PATH))
                    guard = Guard(session, rules, classifier=classifier)
                    guard.info[VIDEO] = INFO

                    with patch("yt_guard.monotonic", return_value=100):
                        self.assertIsNone(await guard.check(VIDEO))
                        await guard.classification_tasks[VIDEO]
                        self.assertEqual(guard.classification_retry_at[VIDEO], 160)
                        self.assertIn("Classification unavailable", render_recent(guard))
                        self.assertIsNone(await guard.check(VIDEO))
                        self.assertEqual(guard.classification_tasks, {})
                        rules.add("videos", VIDEO)
                        self.assertEqual(await guard.check(VIDEO), "video")
                    self.assertEqual(len(reads), 1)

    async def test_pending_result_times_out_and_classification_can_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            classifier = make_classifier()
            classifier.client.post = AsyncMock()
            classifier.client.read_result = AsyncMock(return_value=("pending", None))
            guard = Guard(None, Rules(Path(folder) / "rules.json"), classifier=classifier)
            guard.info[VIDEO] = INFO
            with patch("yt_guard.SIA_TIMEOUT", 0.02):
                self.assertIsNone(await guard.check(VIDEO))
                await guard.classification_tasks[VIDEO]

            expired_id = classifier.client.post.await_args.args[0]
            classifier.client.read_result.assert_awaited_once_with(expired_id)
            self.assertIn("Classification unavailable", render_recent(guard))
            self.assertIsNone(await guard.check(VIDEO))
            self.assertEqual(guard.classification_tasks, {})
            classifier.client.post.assert_awaited_once()

            classifier.client.read_result.return_value = ("succeeded", {"verdict": "allow", "reason": "Recovered."})
            with patch("yt_guard.monotonic", return_value=guard.classification_retry_at[VIDEO]):
                self.assertIsNone(await guard.check(VIDEO))
                await guard.classification_tasks[VIDEO]

            delivery_id, event = classifier.client.post.await_args.args
            self.assertNotEqual(delivery_id, expired_id)
            self.assertEqual(delivery_id, event["delivery_id"])
            classifier.client.read_result.assert_awaited_with(delivery_id)
            self.assertIn("Sia · Allow · Recovered.", render_recent(guard))

    async def test_result_network_error_leaves_local_rules_in_control(self):
        with tempfile.TemporaryDirectory() as folder:
            classifier = make_classifier()
            classifier.client.post = AsyncMock()
            classifier.client.read_result = AsyncMock(side_effect=aiohttp.ClientConnectionError)
            guard = Guard(None, Rules(Path(folder) / "rules.json"), classifier=classifier)
            guard.info[VIDEO] = INFO
            with patch("yt_guard.monotonic", return_value=100):
                self.assertIsNone(await guard.check(VIDEO))
                await guard.classification_tasks[VIDEO]
            self.assertEqual(guard.classification_retry_at[VIDEO], 160)
            self.assertIn("Classification unavailable", render_recent(guard))

    async def test_late_verdict_updates_history_and_only_blocks_matching_video(self):
        with tempfile.TemporaryDirectory() as folder:
            rules = Rules(Path(folder) / "rules.json")
            classifier = make_classifier()
            finished = asyncio.Event()

            async def classify(video_id, _info):
                await finished.wait()
                return {"verdict": "block" if video_id == VIDEO else "allow", "reason": "<evidence>"}

            classifier.classify = AsyncMock(side_effect=classify)
            guard = Guard(None, rules, classifier=classifier)
            guard.info = {VIDEO: INFO, NEXT_VIDEO: {**INFO, "title": "Another video"}}
            guard.connected_since = 1
            guard.api = AsyncMock()
            guard.api.send_dpad_command.return_value = True
            guard.state = State.Playing
            guard.video_id = VIDEO
            await guard.enforce(State.Playing)
            self.assertIn("Checking", render_now(guard))
            await guard.enforce(State.Playing)
            self.assertEqual(len(guard.classification_tasks), 1)
            guard.video_id = NEXT_VIDEO
            await guard.enforce(State.Playing)
            finished.set()
            await asyncio.gather(*guard.classification_tasks.values())
            await guard.enforce(State.Playing)
            guard.api.send_dpad_command.assert_not_called()
            self.assertIn("Block · &lt;evidence&gt;", render_recent(guard))
            self.assertIn("No block action recorded", render_recent(guard))
            self.assertIn("Sia · Allow", render_now(guard))

            guard.video_id = VIDEO
            await guard.enforce(State.Playing)
            guard.api.send_dpad_command.assert_awaited_once()
            self.assertIn("Back sent", render_recent(guard))
            self.assertEqual(classifier.classify.await_count, 2)

    async def test_kids_grace_starts_after_verdict_and_respects_pause_and_exclusion(self):
        with tempfile.TemporaryDirectory() as folder:
            rules = Rules(Path(folder) / "rules.json")
            rules.include_kids(True, grace_seconds=30)
            classifier = make_classifier()
            classifier.classify = AsyncMock(return_value={"verdict": "block", "reason": "Policy match."})
            guard = Guard(None, rules, classifier=classifier)
            guard.info[VIDEO] = INFO
            guard.close_app = AsyncMock(return_value=True)

            with patch("yt_guard.youtube_visible", AsyncMock(return_value=True)), patch("yt_guard.monotonic") as clock:
                clock.return_value = 100
                await guard.observe_kids(VIDEO)
                await guard.classification_tasks[VIDEO]
                self.assertIsNone(guard.kids_since)
                rules.pause(15)
                await guard.observe_kids(VIDEO)
                self.assertIsNone(guard.kids_since)
                self.assertIn("Allowed while paused", render_recent(guard))
                rules.pause(0)
                rules.include_kids(False)
                await guard.observe_kids(VIDEO)
                self.assertIsNone(guard.kids_since)
                rules.include_kids(True)
                clock.return_value = 200
                await guard.observe_kids(VIDEO)
                self.assertEqual(guard.kids_grace_remaining(), 30)
                clock.return_value = 229
                await guard.observe_kids(VIDEO)
                guard.close_app.assert_not_awaited()
                clock.return_value = 230
                await guard.observe_kids(VIDEO)
                guard.close_app.assert_awaited_once_with(VIDEO, "Sia classification")
                self.assertIn("App closed", render_recent(guard))

    async def test_skips_close_retry_if_video_changes_during_tv_discovery(self):
        with tempfile.TemporaryDirectory() as folder:
            guard = Guard(None, Rules(Path(folder) / "rules.json"), tv_ip="192.0.2.1")
            guard.connected_since = 1
            guard.video_id = VIDEO
            guard.state = State.Playing

            async def discover(*args, **kwargs):
                guard.video_id = NEXT_VIDEO
                return "192.0.2.2"

            with patch("yt_guard.close_youtube", AsyncMock(return_value=False)) as close:
                with patch("yt_guard.discover_tv_ip", side_effect=discover):
                    self.assertIsNone(await guard.close_app(VIDEO, "Sia classification"))
                close.assert_awaited_once()
