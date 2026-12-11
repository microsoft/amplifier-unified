"""Dependency-light checks of the maintained finite peer, not SDK qualification."""
import asyncio
import unittest

from fixtures.mcp_followup_server import APP_PLACEHOLDER, BURST_COMPLETE, BURST_LAST, CAPS, EVENTS, TASKS, Peer


def rpc(peer, method, **params):
    messages, held = peer.handle({"jsonrpc": "2.0", "id": "fixture", "method": method, "params": params})
    return messages[0]["result"]


def new_task(peer, name):
    result = rpc(peer, "tools/call", name=name, arguments={}, _meta={CAPS: {"extensions": {TASKS: {}}}})
    return result["taskId"]


class PeerCases(unittest.TestCase):
    def test_default_catalog_and_placeholder_are_unchanged(self):
        peer = Peer()
        self.assertEqual([row["name"] for row in rpc(peer, "events/list")["events"]], ["changed", "webhook-only"])
        names = {row["name"] for row in rpc(peer, "tools/list")["tools"]}
        self.assertNotIn("task-failed", names)
        self.assertEqual(rpc(peer, "resources/read", uri="ui://fixture/view")["contents"][0]["text"], APP_PLACEHOLDER)

    def test_app_resource_preserves_exact_local_sdk_html_and_visibility(self):
        html = "<!doctype html>\r\n<script>/* supplied canonical bundle: grüße */</script>"
        peer = Peer(extended=True, app_html=html)
        self.assertEqual(rpc(peer, "resources/read", uri="ui://fixture/view")["contents"][0]["text"], html)
        tools = {row["name"]: row for row in rpc(peer, "tools/list")["tools"]}
        for name, visibility in (("nobody", []), ("model_only", ["model"]), ("app_only", ["app"])):
            self.assertEqual(tools[name]["_meta"]["ui"]["visibility"], visibility)
        with self.assertRaises(ValueError):
            Peer(app_html="x" * 1_000_001)

    def test_extended_listen_capabilities_match_frames_without_changing_default(self):
        default = rpc(Peer(), "server/discover")["capabilities"]
        peer = Peer(extended=True)
        extended = rpc(peer, "server/discover")["capabilities"]
        for kind in ("tools", "resources", "prompts"):
            self.assertNotIn("listChanged", default.get(kind, {}))
            self.assertTrue(extended[kind]["listChanged"])
        self.assertTrue(extended["extensions"][EVENTS]["listChanged"])
        self.assertEqual(rpc(peer, "prompts/list")["prompts"], [])

    def test_cancel_ack_precedes_cancelled_or_default_completion(self):
        for name, expected in (("task-cancelled", "cancelled"), ("task", "completed")):
            peer = Peer(extended=True)
            identity = new_task(peer, name)
            self.assertEqual(rpc(peer, "tasks/get", taskId=identity)["status"], "working")
            self.assertNotIn("status", rpc(peer, "tasks/cancel", taskId=identity))
            self.assertEqual(peer.tasks[identity]["status"], "working")
            self.assertEqual(rpc(peer, "tasks/get", taskId=identity)["status"], expected)

    def test_failed_and_completed_tool_error_have_different_shapes(self):
        peer = Peer(extended=True)
        for name, status in (("task-failed", "failed"), ("task-tool-error", "completed")):
            identity = new_task(peer, name)
            rpc(peer, "tasks/get", taskId=identity)
            detail = rpc(peer, "tasks/get", taskId=identity)
            self.assertEqual(detail["status"], status)
            if status == "failed":
                self.assertIn("error", detail)
                self.assertNotIn("result", detail)
            else:
                self.assertTrue(detail["result"]["isError"])
                self.assertNotIn("error", detail)

    def test_poll_bootstrap_gap_has_more_duplicate_and_settled(self):
        peer = Peer(extended=True)
        first = rpc(peer, "events/poll", name="poll-gap", arguments={})
        self.assertEqual(first["events"], [])
        gap = rpc(peer, "events/poll", name="poll-gap", arguments={}, cursor=first["cursor"])
        self.assertTrue(gap["truncated"] and gap["hasMore"])
        later = rpc(peer, "events/poll", name="poll-gap", arguments={}, cursor=gap["cursor"])
        self.assertEqual(later["events"][0]["eventId"], gap["events"][0]["eventId"])
        self.assertEqual(len(later["events"]), 2)
        self.assertFalse(later["hasMore"])
        self.assertEqual(rpc(peer, "events/poll", name="poll-gap", arguments={}, cursor=later["cursor"])["events"], [])


class LaterFrames(unittest.IsolatedAsyncioTestCase):
    async def take(self, stream, count):
        return [await asyncio.wait_for(anext(stream), 3) for _ in range(count)]

    async def test_push_sequence_contains_real_later_and_duplicate_frames(self):
        peer = Peer(extended=True)
        stream = peer.stream_frames({"id": "A", "method": "events/stream", "params": {"name": "push-sequence"}})
        try:
            frames = await self.take(stream, 3)
            self.assertEqual([row["params"]["eventId"] for row in frames[:2]], ["event-one", "event-two"])
            self.assertEqual(frames[2]["method"], "notifications/events/heartbeat")
        finally:
            await stream.aclose()

    async def test_terminated_ends_while_other_subscription_continues(self):
        peer = Peer(extended=True)
        ended = peer.stream_frames({"id": "A", "method": "events/stream", "params": {"name": "push-terminated"}})
        other = peer.stream_frames({"id": "B", "method": "events/stream", "params": {"name": "changed"}})
        try:
            frame = (await self.take(ended, 1))[0]
            self.assertEqual(frame["method"], "notifications/events/terminated")
            self.assertIsInstance(frame["params"]["error"]["code"], int)
            with self.assertRaises(StopAsyncIteration):
                await anext(ended)
            self.assertEqual((await self.take(other, 1))[0]["method"], "notifications/events/heartbeat")
        finally:
            await ended.aclose()
            await other.aclose()

    async def test_burst_exceeds_host_history_not_queue(self):
        peer = Peer(extended=True)
        stream = peer.stream_frames({"id": "burst", "method": "events/stream", "params": {"name": "push-burst"}})
        try:
            frames = await self.take(stream, BURST_LAST)
            self.assertEqual([row["params"]["eventId"] for row in frames[:-1]],
                             [f"event-{number}" for number in range(2, BURST_LAST + 1)])
            self.assertTrue(all(row["params"].get("cursor") != BURST_COMPLETE for row in frames[:-1]))
            self.assertEqual(frames[-1]["method"], "notifications/events/heartbeat")
            self.assertEqual(frames[-1]["params"]["cursor"], BURST_COMPLETE)
            # Later heartbeats retain the completion witness, emit no extra
            # events, and leave this observation usable until explicit close.
            self.assertEqual((await self.take(stream, 1))[0], frames[-1])
        finally:
            await stream.aclose()

    async def test_error_is_nonterminal_and_later_active_reports_gap(self):
        peer = Peer(extended=True)
        for name, method, key in (("push-error", "notifications/events/error", "error"),
                                  ("push-gap", "notifications/events/active", "truncated")):
            stream = peer.stream_frames({"id": name, "method": "events/stream", "params": {"name": name}})
            try:
                frames = await self.take(stream, 3)
                self.assertEqual(frames[0]["method"], method)
                self.assertTrue(frames[0]["params"][key])
                self.assertEqual(frames[1]["method"], "notifications/events/heartbeat")
                self.assertEqual(frames[2]["params"]["eventId"], "event-two")
            finally:
                await stream.aclose()

    async def test_listen_only_emits_requested_catalog_resource_and_task(self):
        peer = Peer(extended=True)
        identity = new_task(peer, "task-notify")
        filters = {"toolsListChanged": True, "resourceSubscriptions": ["skill://fixture/demo/data.bin"],
                   "taskIds": [identity]}
        stream = peer.stream_frames({"id": "listen", "method": "subscriptions/listen",
                                     "params": {"notifications": filters}}, catalog_revision=peer.catalog_revision)
        rpc(peer, "tools/call", name="notify-catalog", arguments={})
        try:
            frames = await self.take(stream, 6)
            self.assertEqual([row["method"] for row in frames if row], [
                "notifications/tools/list_changed", "notifications/resources/updated",
                "notifications/tasks", "notifications/tasks"])
            tasks = [row["params"] for row in frames if row and row["method"] == "notifications/tasks"]
            self.assertEqual([row["status"] for row in tasks], ["working", "completed"])
            self.assertEqual(peer.tasks[identity]["status"], "completed")
        finally:
            await stream.aclose()

    async def test_automatic_listener_does_not_invalidate_events_until_explicit_trigger(self):
        peer = Peer(extended=True)
        stream = peer.stream_frames({"id": "automatic", "method": "subscriptions/listen", "params": {
            "notifications": {"toolsListChanged": True, "resourcesListChanged": True, "promptsListChanged": True}}},
            catalog_revision=peer.catalog_revision)
        try:
            self.assertEqual(await self.take(stream, 2), [None, None])
            rpc(peer, "tools/call", name="notify-catalog", arguments={})
            frames = await self.take(stream, 4)
            self.assertEqual([row["method"] for row in frames if row], [
                "notifications/tools/list_changed", "notifications/resources/list_changed",
                "notifications/prompts/list_changed"])
            self.assertIsNone((await self.take(stream, 1))[0])
        finally:
            await stream.aclose()


if __name__ == "__main__":
    unittest.main()