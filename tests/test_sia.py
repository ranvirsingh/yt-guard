import asyncio
import json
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
RUN_ID = "018f1234-5678-7abc-8def-0123456789ab"
VERSION = "018f1234-5678-7abc-8def-0123456789ac"
INFO = {"title": "A video", "channel": "A channel", "handle": "a-channel"}


class SiaTests(unittest.IsolatedAsyncioTestCase):
    async def test_polls_until_verified_success(self):
        calls = []
        reason = "The title is ambiguous."

        async def start(request):
            calls.append((request.headers.get("Authorization"), await request.json()))
            return web.json_response({"runId": RUN_ID, "versionId": VERSION}, status=201)

        async def poll(request):
            calls.append((request.headers.get("Authorization"), None))
            run = {"id": RUN_ID, "versionId": VERSION, "state": "awaiting_verification"}
            if len(calls) == 3:
                run.update(state="succeeded", output={
                    "completed": True, "text": json.dumps({"verdict": "review", "reason": reason}),
                })
            return web.json_response(run)

        service = web.Application()
        service.router.add_post(f"/api/agents/{RUN_ID}/deployments/{RUN_ID}/runs", start)
        service.router.add_get(f"/api/runs/{RUN_ID}", poll)
        with tempfile.TemporaryDirectory() as folder:
            async with TestServer(service) as server, aiohttp.ClientSession() as session:
                classifier = SiaClassifier(session, "https://sia.example", RUN_ID, RUN_ID, VERSION, "test-token")
                classifier.origin = str(server.make_url("/")).rstrip("/")  # Loopback test server uses HTTP.
                guard = Guard(session, Rules(Path(folder) / "rules.json"), classifier=classifier)
                guard.info[VIDEO] = INFO
                guard.connected_since = 1
                guard.video_id = VIDEO
                self.assertIsNone(await guard.check(VIDEO))
                await guard.classification_tasks[VIDEO]
                async with TestServer(make_app(guard)) as dashboard:
                    async with session.get(dashboard.make_url("/api/status")) as response:
                        snapshot = await response.json()

        self.assertEqual([auth for auth, _ in calls], ["Bearer test-token"] * 3)
        body = calls[0][1]
        self.assertEqual(SiaClassifier.uuid7(body["requestId"]).version, 7)
        self.assertEqual(body["expectedVersionId"], VERSION)
        self.assertEqual(body["inputs"], {"video": {"video_id": VIDEO, "title": INFO["title"], "channel": INFO["channel"]}})
        for section in ("now_html", "recent_html"):
            self.assertIn(f"Sia · Needs review · {reason}", snapshot[section])

    async def test_rejects_unverified_run(self):
        classifier = SiaClassifier(None, "https://sia.example", RUN_ID, RUN_ID, VERSION, "test-token")
        classifier.request = AsyncMock(side_effect=[
            {"runId": RUN_ID, "versionId": VERSION}, {"id": RUN_ID, "versionId": VERSION, "state": "operator_accepted"},
        ])
        with self.assertRaisesRegex(ValueError, "did not succeed"):
            await classifier.classify(VIDEO, INFO)

    async def test_classifier_failure_leaves_local_rules_in_control(self):
        with tempfile.TemporaryDirectory() as folder:
            rules = Rules(Path(folder) / "rules.json")
            classifier = SiaClassifier(None, "https://sia.example", RUN_ID, RUN_ID, VERSION, "test-token")
            classifier.classify = AsyncMock(side_effect=TimeoutError)
            guard = Guard(None, rules, classifier=classifier)
            guard.info[VIDEO] = INFO
            self.assertIsNone(await guard.check(VIDEO))
            await guard.classification_tasks[VIDEO]
            self.assertIn("Classification unavailable", render_recent(guard))
            self.assertIsNone(await guard.check(VIDEO))
            classifier.classify.assert_awaited_once()
            classifier.classify.side_effect = None
            classifier.classify.return_value = {"verdict": "allow", "reason": "Recovered."}
            with patch("yt_guard.monotonic", return_value=guard.classification_retry_at[VIDEO] + 1):
                self.assertIsNone(await guard.check(VIDEO))
                await guard.classification_tasks[VIDEO]
            self.assertIn("Sia · Allow · Recovered.", render_recent(guard))
            rules.add("videos", VIDEO)
            self.assertEqual(await guard.check(VIDEO), "video")

    async def test_late_verdict_updates_history_and_only_blocks_matching_video(self):
        with tempfile.TemporaryDirectory() as folder:
            rules = Rules(Path(folder) / "rules.json")
            classifier = SiaClassifier(None, "https://sia.example", RUN_ID, RUN_ID, VERSION, "test-token")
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
            classifier = SiaClassifier(None, "https://sia.example", RUN_ID, RUN_ID, VERSION, "test-token")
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
