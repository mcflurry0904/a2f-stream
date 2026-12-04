"""Relay browser-published WebRTC tracks into a media channel.

The publisher sends whatever its canvas/audio graph produces (often 1280x720 at
30 fps). Relaying that at full quality would saturate a CPU-only box, so frames
are decimated to ``RELAY_MAX_FPS`` and downscaled to fit
``RELAY_MAX_WIDTH``/``RELAY_MAX_HEIGHT`` before publishing.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import av
import numpy as np
from aiortc import MediaStreamTrack
from aiortc.mediastreams import MediaStreamError

from configs.settings import Settings
from src.core.clock import now_s
from src.core.executor import MediaExecutor
from src.core.media import AudioPacket, VideoPacket
from src.core.metrics import MetricsRegistry
from src.rtc.channel import InMemoryMediaChannel

logger = logging.getLogger("a2f.rtc.relay")


class IncomingMediaRelay:
    """Pumps decoded media from a publisher peer into a channel."""

    def __init__(
        self,
        channel: InMemoryMediaChannel,
        settings: Settings,
        metrics: MetricsRegistry,
        executor: MediaExecutor,
    ) -> None:
        self.channel = channel
        self.settings = settings
        self.metrics = metrics
        self.executor = executor
        self.audio_rate = settings.rtc_relay_audio_rate
        self.max_width = settings.relay_max_width
        self.max_height = settings.relay_max_height
        self.max_fps = float(settings.relay_max_fps)
        self._video_budget = 1.0
        self._last_video_at = now_s()
        self._tasks: list[asyncio.Task[None]] = []
        self._closed = False
        self.video_frames = 0
        self.video_skipped = 0
        self.audio_frames = 0
        self.errors = 0

    def attach(self, track: MediaStreamTrack) -> None:
        if self._closed:
            return
        if track.kind == "video":
            self._tasks.append(asyncio.create_task(self._pump_video(track)))
        elif track.kind == "audio":
            self._tasks.append(asyncio.create_task(self._pump_audio(track)))
        else:
            self.metrics.inc("relay_unsupported_tracks_total")

    # -- video --------------------------------------------------------------
    def _decode(self, frame: av.VideoFrame) -> tuple[int, int, bytes]:
        """Downscale + convert to packed RGB24 (runs in the executor)."""
        scaled = self._fit(frame)
        array = scaled.to_ndarray(format="rgb24")
        array = np.ascontiguousarray(array)
        return int(array.shape[1]), int(array.shape[0]), array.tobytes()

    def _fit(self, frame: av.VideoFrame) -> av.VideoFrame:
        """Downscale to the configured relay budget while keeping aspect ratio."""
        scale = min(self.max_width / frame.width, self.max_height / frame.height, 1.0)
        if scale >= 1.0:
            return frame
        width = max(2, int(round(frame.width * scale)) // 2 * 2)
        height = max(2, int(round(frame.height * scale)) // 2 * 2)
        return frame.reformat(width=width, height=height, format="rgb24")

    async def _pump_video(self, track: MediaStreamTrack) -> None:
        try:
            while not self._closed:
                frame = await track.recv()
                if not isinstance(frame, av.VideoFrame):
                    continue
                now = now_s()
                # Leaky-bucket frame budget: averages RELAY_MAX_FPS while
                # tolerating jitter (a strict "min interval" check would drop
                # ~1/3 of frames from a 30 fps source).
                self._video_budget = min(
                    2.0, self._video_budget + (now - self._last_video_at) * self.max_fps
                )
                self._last_video_at = now
                if self._video_budget < 1.0:
                    self.video_skipped += 1
                    self.metrics.inc("relay_video_skipped_total")
                    continue
                self._video_budget -= 1.0
                try:
                    # Scaling/format conversion is CPU work: keep it off the loop.
                    width, height, rgb = await self.executor.run(self._decode, frame)
                except Exception as exc:  # pragma: no cover - exotic pixel formats
                    self.errors += 1
                    logger.warning("video conversion failed: %s", exc)
                    continue
                packet = VideoPacket(
                    width=width,
                    height=height,
                    rgb=rgb,
                    pts_ms=self.channel.elapsed_ms(),
                    epoch=self.channel.epoch,
                )
                self.channel.publish_video(packet)
                self.video_frames += 1
                self.metrics.inc("relay_video_frames_total")
                self.metrics.set_gauge("relay_video_width", float(packet.width))
                self.metrics.set_gauge("relay_video_height", float(packet.height))
        except (MediaStreamError, asyncio.CancelledError):
            pass
        except Exception as exc:  # pragma: no cover - defensive
            self.errors += 1
            logger.exception("video relay pump failed: %s", exc)

    # -- audio --------------------------------------------------------------
    async def _pump_audio(self, track: MediaStreamTrack) -> None:
        resampler = av.AudioResampler(format="s16", layout="mono", rate=self.audio_rate)
        cursor_ms: float | None = None
        try:
            while not self._closed:
                frame = await track.recv()
                if not isinstance(frame, av.AudioFrame):
                    continue
                try:
                    converted = resampler.resample(frame) or []
                except Exception as exc:  # pragma: no cover - exotic formats
                    self.errors += 1
                    logger.warning("audio resample failed: %s", exc)
                    continue
                for out in converted:
                    samples = out.to_ndarray()
                    if samples.ndim == 1:
                        samples = samples.reshape(1, -1)
                    if cursor_ms is None:
                        cursor_ms = self.channel.elapsed_ms()
                    packet = AudioPacket(
                        pcm=np.ascontiguousarray(samples, dtype=np.int16).tobytes(),
                        sample_rate=self.audio_rate,
                        pts_ms=cursor_ms,
                        channels=1,
                        epoch=self.channel.epoch,
                    )
                    self.channel.publish_audio(packet)
                    cursor_ms += samples.shape[-1] * 1000.0 / self.audio_rate
                    self.audio_frames += 1
                    self.metrics.inc("relay_audio_frames_total")
        except (MediaStreamError, asyncio.CancelledError):
            pass
        except Exception as exc:  # pragma: no cover - defensive
            self.errors += 1
            logger.exception("audio relay pump failed: %s", exc)

    async def close(self) -> None:
        self._closed = True
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def stats(self) -> dict[str, Any]:
        return {
            "video_frames": self.video_frames,
            "video_skipped": self.video_skipped,
            "audio_frames": self.audio_frames,
            "errors": self.errors,
            "pumps": len(self._tasks),
        }
