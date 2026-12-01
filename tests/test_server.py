import os
import unittest
from unittest.mock import patch

import httpx

from fluxer_mcp import server as s


class FluxerTests(unittest.IsolatedAsyncioTestCase):
    async def test_mutation_routes_and_payloads(self):
        calls = []

        async def fake(method, path, *, params=None, payload=None):
            calls.append((method, path, payload))
            return {"id": "123"}

        cases = [
            (
                lambda: s.send_message("10", "hello", "20"),
                "POST",
                "/channels/10/messages",
            ),
            (
                lambda: s.edit_message("10", "20", "new"),
                "PATCH",
                "/channels/10/messages/20",
            ),
            (
                lambda: s.delete_message("10", "20"),
                "DELETE",
                "/channels/10/messages/20",
            ),
            (
                lambda: s.add_reaction("10", "20", "👍"),
                "PUT",
                "/channels/10/messages/20/reactions/%F0%9F%91%8D/@me",
            ),
            (
                lambda: s.remove_reaction("10", "20", "👍"),
                "DELETE",
                "/channels/10/messages/20/reactions/%F0%9F%91%8D/@me",
            ),
            (lambda: s.pin_message("10", "20"), "PUT", "/channels/10/pins/20"),
            (lambda: s.unpin_message("10", "20"), "DELETE", "/channels/10/pins/20"),
            (
                lambda: s.mark_message_read("10", "20"),
                "POST",
                "/channels/10/messages/20/ack",
            ),
            (lambda: s.create_channel("10", "chat"), "POST", "/guilds/10/channels"),
            (lambda: s.delete_channel("10"), "DELETE", "/channels/10"),
            (lambda: s.create_role("10", "test"), "POST", "/guilds/10/roles"),
            (
                lambda: s.edit_role("10", "20", {"name": "name"}),
                "PATCH",
                "/guilds/10/roles/20",
            ),
            (lambda: s.delete_role("10", "20"), "DELETE", "/guilds/10/roles/20"),
            (
                lambda: s.add_role("10", "20", "30"),
                "PUT",
                "/guilds/10/members/20/roles/30",
            ),
            (
                lambda: s.remove_role("10", "20", "30"),
                "DELETE",
                "/guilds/10/members/20/roles/30",
            ),
            (lambda: s.kick_member("10", "20"), "DELETE", "/guilds/10/members/20"),
            (lambda: s.ban_member("10", "20"), "PUT", "/guilds/10/bans/20"),
            (lambda: s.unban_member("10", "20"), "DELETE", "/guilds/10/bans/20"),
            (lambda: s.create_invite("10"), "POST", "/channels/10/invites"),
            (lambda: s.delete_invite("abc"), "DELETE", "/invites/abc"),
            (
                lambda: s.send_friend_request("10"),
                "POST",
                "/users/@me/relationships/10",
            ),
            (lambda: s.remove_friend("10"), "DELETE", "/users/@me/relationships/10"),
            (lambda: s.open_dm("10"), "POST", "/users/@me/channels"),
            (lambda: s.create_thread("10", "hello"), "POST", "/channels/10/threads"),
            (
                lambda: s.create_thread("10", "hello", "20"),
                "POST",
                "/channels/10/messages/20/threads",
            ),
            (
                lambda: s.send_thread_message("10", "hello"),
                "POST",
                "/channels/10/messages",
            ),
            (lambda: s.set_status("idle"), "PATCH", "/users/@me/settings"),
            (lambda: s.edit_profile(bio="hello"), "PATCH", "/users/@me"),
            (
                lambda: s.set_channel_permissions("10", "20", 0),
                "PUT",
                "/channels/10/permissions/20",
            ),
            (
                lambda: s.remove_channel_permissions("10", "20"),
                "DELETE",
                "/channels/10/permissions/20",
            ),
            (
                lambda: s.set_role_permissions("10", "20", "1"),
                "PATCH",
                "/guilds/10/roles/20",
            ),
        ]
        with patch.object(s, "request", fake):
            for call, method, path in cases:
                with self.subTest(path=path, method=method):
                    await call()
                    self.assertEqual(calls[-1][:2], (method, path))
            sent = calls[0][2]
            self.assertEqual(sent["message_reference"], {"message_id": "20"})
            self.assertEqual(sent["allowed_mentions"], {"parse": []})
            thread = next(x for x in calls if x[1] == "/channels/10/threads")
            self.assertEqual(thread[2]["type"], 11)
            ban = next(
                x for x in calls if x[1] == "/guilds/10/bans/20" and x[0] == "PUT"
            )
            self.assertEqual(ban[2]["delete_message_seconds"], 0)

    async def test_search_context_and_validation(self):
        calls = []

        async def fake(method, path, **kwargs):
            calls.append((method, path, kwargs))
            return {}

        with patch.object(s, "request", fake):
            await s.search_messages("10", "test", 5)
            self.assertEqual(calls[-1][2]["payload"]["context_channel_id"], "10")
            for call in (
                lambda: s.list_messages("../x"),
                lambda: s.list_messages("1", 101),
                lambda: s.add_reaction("1", "2", "../x"),
                lambda: s.edit_role("1", "2", {"unexpected": 1}),
                lambda: s.set_status("invalid"),
            ):
                with self.assertRaises(ValueError):
                    await call()

    async def test_discovery_does_not_send_token_to_untrusted_host(self):
        requests = []

        def handler(req):
            requests.append(req)
            return httpx.Response(
                200, json={"endpoints": {"api_public": "https://evil.example/api"}}
            )

        client = httpx.AsyncClient
        with (
            patch.dict(os.environ, {"FLUXER_TOKEN": "test-token"}),
            patch.object(
                s.httpx,
                "AsyncClient",
                side_effect=lambda **kw: client(
                    transport=httpx.MockTransport(handler), **kw
                ),
            ),
        ):
            with self.assertRaises(ValueError):
                await s.request("GET", "/users/@me")
        self.assertEqual(len(requests), 1)
        self.assertNotIn("Authorization", requests[0].headers)

    async def test_headers_and_no_content_response(self):
        requests = []

        def handler(req):
            requests.append(req)
            if req.url.path == "/.well-known/fluxer":
                return httpx.Response(
                    200, json={"endpoints": {"api_public": "https://fluxer.com/api"}}
                )
            return httpx.Response(204)

        client = httpx.AsyncClient
        with (
            patch.dict(os.environ, {"FLUXER_TOKEN": "test-token"}),
            patch.object(
                s.httpx,
                "AsyncClient",
                side_effect=lambda **kw: client(
                    transport=httpx.MockTransport(handler), **kw
                ),
            ),
        ):
            self.assertEqual(await s.delete_message("10", "20"), {"ok": True})
        self.assertEqual(requests[1].headers["Authorization"], "test-token")
        self.assertEqual(requests[1].headers["X-Fluxer-Features"], "channel_threads")
        self.assertEqual(
            str(requests[1].url), "https://fluxer.com/api/v1/channels/10/messages/20"
        )


if __name__ == "__main__":
    unittest.main()
