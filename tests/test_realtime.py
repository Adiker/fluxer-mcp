import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from fluxer_mcp import server as s
from fluxer_mcp.realtime import Gateway


class RealtimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_notifications_and_secrets(self):
        g = Gateway(lambda: "secret")
        g.desktop_notifications = True
        g.user_id = "123"
        process = type("P", (), {"wait": AsyncMock(return_value=0)})()
        with patch(
            "asyncio.create_subprocess_exec", AsyncMock(return_value=process)
        ) as notify:
            await g.dispatch(
                {
                    "op": 0,
                    "t": "MESSAGE_CREATE",
                    "s": 2,
                    "d": {
                        "id": "10",
                        "channel_id": "20",
                        "author": {"id": "other", "username": "Someone"},
                        "content": "hello",
                    },
                }
            )
            self.assertEqual(notify.await_count, 1)
            self.assertNotIn("hello", str(notify.call_args))
        out = await g.get_events()
        self.assertEqual(out["events"][0]["content"], "hello")
        self.assertEqual(g.sequence, 2)
        await g.dispatch(
            {
                "op": 0,
                "t": "VOICE_SERVER_UPDATE",
                "s": 3,
                "d": {"token": "secret-grant"},
            }
        )
        self.assertEqual((await g.get_events())["events"], [])

    async def test_bounded_events(self):
        g = Gateway(lambda: "secret")
        for i in range(205):
            await g.dispatch(
                {"op": 0, "t": "MESSAGE_DELETE", "s": i, "d": {"id": str(i)}}
            )
        out = await g.get_events(limit=200)
        self.assertEqual(len(out["events"]), 200)
        self.assertEqual(out["events"][0]["id"], "5")

    async def test_voice_grant_and_cleanup(self):
        g = Gateway(lambda: "secret")
        sent = []

        async def send(op, data):
            sent.append((op, data))

        g.send = send
        g.ready.set()
        g.voice_guild = "1"
        g.voice_channel = "2"
        g.connection_id = "conn"
        await g._leave_voice()
        self.assertEqual(
            sent, [(4, {"guild_id": "1", "channel_id": None, "connection_id": "conn"})]
        )
        self.assertIsNone(g.connection_id)

    async def test_multipart_upload(self):
        requests = []

        def handler(req):
            requests.append(req)
            if req.url.path == "/.well-known/fluxer":
                return httpx.Response(
                    200, json={"endpoints": {"api_public": "https://fluxer.com/api"}}
                )
            return httpx.Response(200, json={"id": "123", "attachments": [{}]})

        client = httpx.AsyncClient
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"hello")
            f.flush()
            with (
                patch.dict(os.environ, {"FLUXER_TOKEN": "test"}),
                patch.object(
                    s.httpx,
                    "AsyncClient",
                    side_effect=lambda **kw: client(
                        transport=httpx.MockTransport(handler), **kw
                    ),
                ),
            ):
                out = await s.send_file("22", f.name, "caption")
        self.assertEqual(out["id"], "123")
        self.assertEqual(requests[1].url.path, "/api/v1/channels/22/messages")
        self.assertIn(b'name="payload_json"', requests[1].content)
        self.assertIn(b'name="files[0]"', requests[1].content)
        self.assertIn(b"hello", requests[1].content)
        self.assertEqual(requests[1].headers["Authorization"], "test")


if __name__ == "__main__":
    unittest.main()
