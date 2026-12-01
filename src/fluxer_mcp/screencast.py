"""Wayland ScreenCast portal with user-selected PipeWire stream."""

import asyncio
import os
import secrets

from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus

DEST = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.ScreenCast"


class ScreenCast:
    def __init__(self):
        self.bus = None
        self.session = None
        self.fd = None

    async def connect(self):
        self.bus = await MessageBus(negotiate_unix_fd=True).connect()

    async def request(self, method, signature, args, token):
        sender = self.bus.unique_name[1:].replace(".", "_")
        expected = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        future = asyncio.get_running_loop().create_future()

        def receive(msg):
            if (
                msg.message_type == MessageType.SIGNAL
                and msg.interface == "org.freedesktop.portal.Request"
                and msg.member == "Response"
                and msg.path == expected
                and not future.done()
            ):
                future.set_result(msg.body)

        self.bus.add_message_handler(receive)
        rule = f"type='signal',interface='org.freedesktop.portal.Request',member='Response',path='{expected}'"
        match = await self.bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=[rule],
            )
        )
        if match.message_type == MessageType.ERROR:
            raise RuntimeError("Could not subscribe to portal response")
        try:
            reply = await self.bus.call(
                Message(
                    destination=DEST,
                    path=PATH,
                    interface=IFACE,
                    member=method,
                    signature=signature,
                    body=args,
                )
            )
            if reply.message_type == MessageType.ERROR:
                raise RuntimeError(f"Portal {method}: {reply.error_name}")
            if reply.body[0] != expected:
                raise RuntimeError("Portal returned an unexpected request ID")
            code, results = await asyncio.wait_for(future, 120)
            if code != 0:
                raise RuntimeError("Screen selection was cancelled or denied")
            return {k: v.value for k, v in results.items()}
        finally:
            self.bus.remove_message_handler(receive)
            await self.bus.call(
                Message(
                    destination="org.freedesktop.DBus",
                    path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus",
                    member="RemoveMatch",
                    signature="s",
                    body=[rule],
                )
            )

    async def start(self):
        await self.connect()
        try:
            token = "r" + secrets.token_hex(8)
            stoken = "s" + secrets.token_hex(8)
            result = await self.request(
                "CreateSession",
                "a{sv}",
                [
                    {
                        "handle_token": Variant("s", token),
                        "session_handle_token": Variant("s", stoken),
                    }
                ],
                token,
            )
            self.session = result["session_handle"]
            token = "r" + secrets.token_hex(8)
            await self.request(
                "SelectSources",
                "oa{sv}",
                [
                    self.session,
                    {
                        "handle_token": Variant("s", token),
                        "types": Variant("u", 3),
                        "multiple": Variant("b", False),
                        "cursor_mode": Variant("u", 2),
                    },
                ],
                token,
            )
            token = "r" + secrets.token_hex(8)
            result = await self.request(
                "Start",
                "osa{sv}",
                [self.session, "", {"handle_token": Variant("s", token)}],
                token,
            )
            node = result["streams"][0][0]
            msg = await self.bus.call(
                Message(
                    destination=DEST,
                    path=PATH,
                    interface=IFACE,
                    member="OpenPipeWireRemote",
                    signature="oa{sv}",
                    body=[self.session, {}],
                )
            )
            if msg.message_type == MessageType.ERROR or not msg.unix_fds:
                raise RuntimeError("Portal did not provide a PipeWire connection")
            self.fd = msg.unix_fds[msg.body[0]]
            return node, self.fd
        except BaseException:
            await self.close()
            raise

    async def close(self):
        if self.bus and self.session:
            try:
                await self.bus.call(
                    Message(
                        destination=DEST,
                        path=self.session,
                        interface="org.freedesktop.portal.Session",
                        member="Close",
                    )
                )
            except Exception:
                pass
        self.session = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self.bus:
            self.bus.disconnect()
            self.bus = None
