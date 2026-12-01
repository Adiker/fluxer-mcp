"""Explicit camera and portal-selected screen publication to a LiveKit room."""

import asyncio
import contextlib
import re

from livekit import rtc

from .screencast import ScreenCast


class VideoPublisher:
    def __init__(self, gateway):
        self.g = gateway
        self.items = {}
        self.lock = asyncio.Lock()

    async def start(
        self,
        kind,
        device="/dev/video0",
        width=640,
        height=360,
        fps=15,
        *,
        synthetic=False,
    ):
        if kind not in ("camera", "screen"):
            raise ValueError("Invalid video source")
        if (
            width % 2
            or height % 2
            or not (160 <= width <= 1920 and 120 <= height <= 1080 and 1 <= fps <= 30)
        ):
            raise ValueError(
                "Dimensions must be even and resolution/FPS within supported limits"
            )
        async with self.lock:
            if kind in self.items:
                raise RuntimeError("This source is already being published")
            if not self.g.room or not self.g.room.isconnected():
                raise RuntimeError("Join a LiveKit call first")
            portal = None
            process = None
            publication = None
            try:
                if synthetic:
                    cmd = [
                        "ffmpeg",
                        "-loglevel",
                        "error",
                        "-re",
                        "-f",
                        "lavfi",
                        "-i",
                        f"testsrc=size={width}x{height}:rate={fps}",
                        "-pix_fmt",
                        "rgba",
                        "-f",
                        "rawvideo",
                        "pipe:1",
                    ]
                    pass_fds = ()
                elif kind == "camera":
                    if not re.fullmatch(r"/dev/video[0-9]+", device):
                        raise ValueError("Camera must be a /dev/videoN device")
                    cmd = [
                        "ffmpeg",
                        "-loglevel",
                        "error",
                        "-f",
                        "v4l2",
                        "-i",
                        device,
                        "-vf",
                        f"scale={width}:{height},fps={fps}",
                        "-pix_fmt",
                        "rgba",
                        "-f",
                        "rawvideo",
                        "pipe:1",
                    ]
                    pass_fds = ()
                else:
                    portal = ScreenCast()
                    node, fd = await portal.start()
                    cmd = [
                        "gst-launch-1.0",
                        "-q",
                        "pipewiresrc",
                        f"fd={fd}",
                        f"path={node}",
                        "do-timestamp=true",
                        "!",
                        "videoconvert",
                        "!",
                        "videoscale",
                        "!",
                        "videorate",
                        "!",
                        f"video/x-raw,format=RGBA,width={width},height={height},framerate={fps}/1",
                        "!",
                        "fdsink",
                        "fd=1",
                        "sync=false",
                    ]
                    pass_fds = (fd,)
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    pass_fds=pass_fds,
                    limit=max(65536, width * height * 4 * 2),
                )
                first = await asyncio.wait_for(
                    process.stdout.readexactly(width * height * 4), 20
                )
                source = rtc.VideoSource(width, height, is_screencast=kind == "screen")
                track = rtc.LocalVideoTrack.create_video_track(
                    "screen" if kind == "screen" else "camera", source
                )
                opts = rtc.TrackPublishOptions()
                opts.source = (
                    rtc.TrackSource.SOURCE_SCREENSHARE
                    if kind == "screen"
                    else rtc.TrackSource.SOURCE_CAMERA
                )
                publication = await self.g.room.local_participant.publish_track(
                    track, opts
                )
                await self.g.send(
                    4,
                    {
                        "guild_id": self.g.voice_guild,
                        "channel_id": self.g.voice_channel,
                        "connection_id": self.g.connection_id,
                        "self_mute": not self.g.mic_enabled,
                        "self_deaf": not self.g.speakers_enabled,
                        "self_video": kind == "camera" or "camera" in self.items,
                        "self_stream": kind == "screen" or "screen" in self.items,
                    },
                )
                source.capture_frame(
                    rtc.VideoFrame(width, height, rtc.VideoBufferType.RGBA, first)
                )
                task = asyncio.create_task(
                    self._pump(kind, process, source, width, height)
                )
                self.items[kind] = {
                    "process": process,
                    "task": task,
                    "source": source,
                    "publication": publication,
                    "portal": portal,
                }
                return {
                    "publishing": True,
                    "source": kind,
                    "width": width,
                    "height": height,
                    "fps": fps,
                }
            except BaseException:
                if publication and self.g.room:
                    with contextlib.suppress(Exception):
                        await self.g.room.local_participant.unpublish_track(
                            publication.sid
                        )
                if process and process.returncode is None:
                    process.terminate()
                    await process.wait()
                if portal:
                    await portal.close()
                raise

    async def _pump(self, kind, process, source, width, height):
        try:
            while True:
                data = await process.stdout.readexactly(width * height * 4)
                source.capture_frame(
                    rtc.VideoFrame(width, height, rtc.VideoBufferType.RGBA, data)
                )
        except (asyncio.IncompleteReadError, ConnectionError):
            asyncio.create_task(self.stop(kind))

    async def stop(self, kind):
        async with self.lock:
            item = self.items.pop(kind, None)
            if not item:
                return {"publishing": False, "source": kind}
            task = item["task"]
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            process = item["process"]
            if process.returncode is None:
                process.terminate()

                async def drain():
                    while await process.stdout.read(65536):
                        pass

                drain_task = asyncio.create_task(drain())
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
                finally:
                    await drain_task
            if self.g.room:
                with contextlib.suppress(Exception):
                    await self.g.room.local_participant.unpublish_track(
                        item["publication"].sid
                    )
            if item["portal"]:
                await item["portal"].close()
            if self.g.ready.is_set() and self.g.connection_id:
                with contextlib.suppress(Exception):
                    await self.g.send(
                        4,
                        {
                            "guild_id": self.g.voice_guild,
                            "channel_id": self.g.voice_channel,
                            "connection_id": self.g.connection_id,
                            "self_mute": not self.g.mic_enabled,
                            "self_deaf": not self.g.speakers_enabled,
                            "self_video": "camera" in self.items,
                            "self_stream": "screen" in self.items,
                        },
                    )
            return {"publishing": False, "source": kind}

    async def stop_all(self):
        await self.stop("camera")
        await self.stop("screen")
