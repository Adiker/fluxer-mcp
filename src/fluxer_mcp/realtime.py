"""Fluxer Gateway, bounded notifications, and LiveKit voice session."""

import asyncio
import contextlib
import json
from collections import deque
from urllib.parse import urlsplit

import httpx
import websockets
from livekit import rtc


class Gateway:
    def __init__(self, token_fn):
        self.token_fn = token_fn
        self.task = None
        self.ws = None
        self.ready = asyncio.Event()
        self.sequence = None
        self.session_id = None
        self.user_id = None
        self.events = deque(maxlen=200)
        self.next_event = asyncio.Event()
        self.desktop_notifications = False
        self.last_error = None
        self.grant_waiter = None
        self.room = None
        self.platform_audio = None
        self.voice_guild = None
        self.voice_channel = None
        self.connection_id = None
        self.mic_enabled = False
        self.speakers_enabled = False
        self.voice_lock = asyncio.Lock()
        self.video = None
        self.encrypted = False

    async def start(self, desktop_notifications=False):
        self.desktop_notifications = desktop_notifications
        if self.task is None or self.task.done():
            self.ready.clear()
            self.task = asyncio.create_task(self.run(), name="fluxer-gateway")
        try:
            await asyncio.wait_for(self.ready.wait(), 20)
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"Gateway did not reach READY: {self.last_error or 'timed out'}"
            ) from None
        return self.status()

    def status(self):
        return {
            "connected": self.ready.is_set(),
            "last_error": self.last_error,
            "queued_events": len(self.events),
            "desktop_notifications": self.desktop_notifications,
            "voice_connected": self.room is not None,
            "microphone_enabled": self.mic_enabled,
            "speakers_enabled": self.speakers_enabled,
            "encrypted": self.encrypted,
            "camera_enabled": bool(self.video and "camera" in self.video.items),
            "screen_share_enabled": bool(self.video and "screen" in self.video.items),
        }

    async def send(self, op, data):
        if not self.ws or not self.ready.is_set():
            raise RuntimeError("Gateway is not connected")
        await self.ws.send(json.dumps({"op": op, "d": data}))

    async def heartbeat(self, ws, interval):
        while True:
            await asyncio.sleep(interval)
            await ws.send(json.dumps({"op": 1, "d": self.sequence}))

    async def run(self):
        backoff = 1
        while True:
            heartbeat = None
            try:
                async with httpx.AsyncClient(
                    timeout=20, follow_redirects=False
                ) as client:
                    response = await client.get("https://fluxer.com/.well-known/fluxer")
                    response.raise_for_status()
                    url = response.json()["endpoints"]["gateway"]
                parsed = urlsplit(url)
                if (
                    parsed.scheme != "wss"
                    or parsed.hostname != "gateway.fluxer.com"
                    or parsed.username
                    or parsed.password
                    or parsed.fragment
                ):
                    raise RuntimeError("Unexpected gateway address")
                separator = "&" if parsed.query else "?"
                async with websockets.connect(
                    url + separator + "v=1&encoding=json",
                    max_size=16 * 1024 * 1024,
                    open_timeout=20,
                ) as ws:
                    self.ws = ws
                    hello = json.loads(await asyncio.wait_for(ws.recv(), 20))
                    if hello.get("op") != 10:
                        raise RuntimeError("Gateway HELLO missing")
                    heartbeat = asyncio.create_task(
                        self.heartbeat(ws, hello["d"]["heartbeat_interval"] / 1000)
                    )
                    raw_token = self.token_fn().removeprefix("Bot ")
                    if self.session_id and self.sequence is not None:
                        payload = {
                            "op": 6,
                            "d": {
                                "token": raw_token,
                                "session_id": self.session_id,
                                "seq": self.sequence,
                            },
                        }
                    else:
                        payload = {
                            "op": 2,
                            "d": {
                                "token": raw_token,
                                "properties": {
                                    "os": "Linux",
                                    "browser": "Fluxer MCP",
                                    "device": "desktop",
                                    "e2ee_capable": True,
                                },
                                "flags": 4,
                            },
                        }
                    await ws.send(json.dumps(payload))
                    async for raw in ws:
                        data = json.loads(raw)
                        op = data.get("op")
                        if op == 0:
                            await self.dispatch(data)
                            if data.get("t") in ("READY", "RESUMED"):
                                backoff = 1
                        elif op == 1:
                            await ws.send(json.dumps({"op": 1, "d": self.sequence}))
                        elif op == 7:
                            await ws.close(code=4000)
                            break
                        elif op == 9:
                            self.session_id = None
                            self.sequence = None
                            await ws.send(
                                json.dumps(
                                    {
                                        "op": 2,
                                        "d": {
                                            "token": raw_token,
                                            "properties": {
                                                "os": "Linux",
                                                "browser": "Fluxer MCP",
                                                "device": "desktop",
                                                "e2ee_capable": True,
                                            },
                                            "flags": 4,
                                        },
                                    }
                                )
                            )
                        elif op == 12:
                            if self.grant_waiter and not self.grant_waiter.done():
                                self.grant_waiter.set_exception(
                                    RuntimeError(
                                        "Fluxer rejected the join: "
                                        + str(
                                            (data.get("d") or {}).get("code", "unknown")
                                        )
                                    )
                                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}"
                close_code = getattr(getattr(exc, "rcvd", None), "code", None)
                if close_code == 4007:
                    self.session_id = None
                    self.sequence = None
                if close_code in (4004, 4010, 4012):
                    self.last_error += ": authentication or configuration error"
                    break
            finally:
                self.ready.clear()
                self.ws = None
                if heartbeat:
                    heartbeat.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat
                if self.grant_waiter and not self.grant_waiter.done():
                    self.grant_waiter.set_exception(
                        RuntimeError("Gateway disconnected")
                    )
                if self.video:
                    await self.video.stop_all()
                if self.room is not None:
                    with contextlib.suppress(Exception):
                        await self.room.disconnect()
                    self.room = None
                    self.connection_id = None
                    self.mic_enabled = False
                    self.speakers_enabled = False
                    self.encrypted = False
                    if self.platform_audio:
                        self.platform_audio.close()
                        self.platform_audio = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    async def dispatch(self, frame):
        event = frame.get("t")
        data = frame.get("d") or {}
        if event == "READY":
            self.session_id = data.get("session_id")
            self.user_id = (data.get("user") or {}).get("id")
            self.last_error = None
            self.ready.set()
        elif event == "RESUMED":
            self.last_error = None
            self.ready.set()
        elif event == "VOICE_SERVER_UPDATE":
            if (
                self.grant_waiter
                and not self.grant_waiter.done()
                and str(data.get("channel_id")) == self.voice_channel
            ):
                self.grant_waiter.set_result(data)
        elif (
            event == "VOICE_STATE_UPDATE"
            and self.grant_waiter
            and str(data.get("user_id")) == str(self.user_id)
            and str(data.get("channel_id")) == str(self.voice_channel)
        ):
            self.connection_id = data.get("connection_id") or self.connection_id
        elif event in (
            "MESSAGE_CREATE",
            "MESSAGE_UPDATE",
            "MESSAGE_DELETE",
            "MESSAGE_REACTION_ADD",
            "MESSAGE_REACTION_REMOVE",
            "CHANNEL_CREATE",
            "CHANNEL_UPDATE",
            "CHANNEL_DELETE",
            "VOICE_STATE_UPDATE",
        ):
            # Keep only useful, bounded metadata; never retain voice grants or READY payload.
            item = {
                "type": event,
                "channel_id": data.get("channel_id"),
                "guild_id": data.get("guild_id"),
                "id": data.get("id"),
            }
            if event == "MESSAGE_CREATE":
                item["author"] = (data.get("author") or {}).get("username")
                item["content"] = (data.get("content") or "")[:2000]
            self.events.append(item)
            self.next_event.set()
            if (
                self.desktop_notifications
                and event == "MESSAGE_CREATE"
                and str((data.get("author") or {}).get("id")) != str(self.user_id)
            ):
                # No shell and no private message content on the notification.
                try:
                    proc = await asyncio.create_subprocess_exec(
                        "notify-send",
                        "Fluxer MCP",
                        "New Fluxer message",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await proc.wait()
                except FileNotFoundError:
                    pass
        if frame.get("s") is not None:
            self.sequence = frame["s"]

    async def get_events(self, limit=50, wait_seconds=0):
        if not 1 <= limit <= 200 or not 0 <= wait_seconds <= 30:
            raise ValueError("Limit must be 1–200 and wait time 0–30 seconds")
        if not self.events and wait_seconds:
            self.next_event.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.next_event.wait(), wait_seconds)
        values = [self.events.popleft() for _ in range(min(limit, len(self.events)))]
        if not self.events:
            self.next_event.clear()
        return {
            "events": values,
            "connected": self.ready.is_set(),
            "remaining": len(self.events),
        }

    async def join_voice(
        self,
        guild_id,
        channel_id,
        microphone=False,
        speakers=True,
        *,
        _test_encryption_key=None,
    ):
        async with self.voice_lock:
            if self.room or self.connection_id:
                raise RuntimeError("A voice connection already exists")
            await self.start(self.desktop_notifications)
            self.voice_guild, self.voice_channel = guild_id, channel_id
            self.grant_waiter = asyncio.get_running_loop().create_future()
            await self.send(
                4,
                {
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "self_mute": not microphone,
                    "self_deaf": not speakers,
                    "self_video": False,
                    "self_stream": False,
                },
            )
            try:
                grant = await asyncio.wait_for(self.grant_waiter, 20)
                self.connection_id = grant.get("connection_id")
                if grant.get("p2p"):
                    raise RuntimeError("P2P connections are not supported")
                url = grant.get("endpoint")
                u = urlsplit(url or "")
                if u.scheme != "wss" or not u.hostname or u.username or u.password:
                    raise RuntimeError("Invalid LiveKit address")
                self.platform_audio = (
                    rtc.PlatformAudio() if speakers or microphone else None
                )
                self.speakers_enabled = speakers
                self.room = rtc.Room()
                key = grant.get("e2ee_key") or _test_encryption_key
                self.encrypted = bool(key)
                options = rtc.RoomOptions()
                if key:
                    options.encryption = rtc.E2EEOptions(
                        key_provider_options=rtc.KeyProviderOptions(
                            shared_key=key.encode("utf-8"), ratchet_window_size=0
                        )
                    )
                await self.room.connect(url, grant["token"], options=options)
                if microphone:
                    source = self.platform_audio.create_audio_source()
                    track = rtc.LocalAudioTrack.create_audio_track("microphone", source)
                    await self.room.local_participant.publish_track(track)
                    self.mic_enabled = True
                return {
                    "connected": True,
                    "channel_id": channel_id,
                    "microphone_enabled": self.mic_enabled,
                    "speakers_enabled": speakers,
                    "encrypted": self.encrypted,
                }
            except BaseException:
                await self._leave_voice()
                raise
            finally:
                self.grant_waiter = None

    async def _leave_voice(self):
        if self.video:
            await self.video.stop_all()
        self.encrypted = False
        if self.room:
            with contextlib.suppress(Exception):
                await self.room.disconnect()
        self.room = None
        self.mic_enabled = False
        self.speakers_enabled = False
        if self.platform_audio:
            self.platform_audio.close()
            self.platform_audio = None
        if self.connection_id and self.ready.is_set():
            with contextlib.suppress(Exception):
                await self.send(
                    4,
                    {
                        "guild_id": self.voice_guild,
                        "channel_id": None,
                        "connection_id": self.connection_id,
                    },
                )
        self.connection_id = None
        self.voice_guild = None
        self.voice_channel = None

    async def leave_voice(self):
        async with self.voice_lock:
            await self._leave_voice()
        return {"connected": False}

    async def stop(self):
        await self.leave_voice()
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        self.task = None
        self.ready.clear()
        self.session_id = None
        self.sequence = None
        return self.status()
