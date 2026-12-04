"""WebRTC tracks that fan a media channel out to subscribers.

Both the workbench publisher and the (phase 4) headless publisher feed the same
``MediaChannel``; these tracks are the single code path that turns channel
packets into RTP, so ``/tv`` behaves identically for both pipelines.
"""

from __future__ import annotations

import asyncio
import fractions
from typing import Any

import av
import numpy as np
from aiortc import AudioStreamTrack, VideoStreamTrack
from aiortc.mediastreams import MediaStreamError

from src.core.clock import now_s
from src.core.media import AudioPacket, VideoPacket
from src.rtc.channel import _Subscription

VIDEO_CLOCK_RATE = 90000


class ChannelVideoTrack(VideoStreamTrack):
    """Re-times channel video packets onto a real-time RTP clock."""

    kind = "video"

    def __init__(self, subscription: _Subscription[VideoPacket], max_lag_s: float = 0.2) -> None:
        super().__init__()
        self._subscription = subscription
        self._max_lag_s = max_lag_s
        self._started_at: float | None = None
        self._first_pts_ms: float = 0.0
        self.frames_sent = 0
        self.frames_dropped = 0
        self.bytes_sent = 0
        self.last_pts_ms = 0.0

    async def recv(self) -> av.VideoFrame:
        if self.readyState != "live":
            raise MediaStreamError
        while True:
            packet = await self._subscription.recv()
            if packet is None:
                self.stop()
                raise MediaStreamError
            now = now_s()
            if self._started_at is None:
                self._started_at = now
                self._first_pts_ms = packet.pts_ms
            target = self._started_at + (packet.pts_ms - self._first_pts_ms) / 1000.0
            if target < now - self._max_lag_s:
                # Consumer is behind: jump to the freshest queued frame.
                while True:
                    newer = self._subscription.recv_nowait_epoch()
                    if newer is None:
                        break
                    packet = newer[1]
                    self.frames_dropped += 1
                    target = self._started_at + (packet.pts_ms - self._first_pts_ms) / 1000.0
                    if target >= now - 0.05:
                        break
            delay = target - now
            if delay > 0:
                await asyncio.sleep(min(delay, 0.5))
            return self._to_av(packet)

    def _to_av(self, packet: VideoPacket) -> av.VideoFrame:
        array = np.frombuffer(packet.rgb, dtype=np.uint8).reshape(
            packet.height, packet.width, 3
        )
        frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(array), format="rgb24")
        frame.pts = int(round(packet.pts_ms * VIDEO_CLOCK_RATE / 1000.0))
        frame.time_base = fractions.Fraction(1, VIDEO_CLOCK_RATE)
        self.frames_sent += 1
        self.bytes_sent += packet.size_bytes
        self.last_pts_ms = packet.pts_ms
        return frame

    def stats(self) -> dict[str, Any]:
        return {
            "frames_sent": self.frames_sent,
            "frames_dropped": self.frames_dropped,
            "bytes_sent": self.bytes_sent,
            "last_pts_ms": round(self.last_pts_ms, 3),
        }


class ChannelAudioTrack(AudioStreamTrack):
    """Re-times channel audio packets into fixed 20 ms mono frames."""

    kind = "audio"

    def __init__(
        self,
        subscription: _Subscription[AudioPacket],
        sample_rate: int = 48000,
        frame_ms: int = 20,
    ) -> None:
        super().__init__()
        self._subscription = subscription
        self.sample_rate = sample_rate
        self.frame_samples = int(sample_rate * frame_ms / 1000)
        self._buffer = np.zeros(0, dtype=np.int16)
        self._started_at: float | None = None
        self._pts = 0
        self._closed = False
        self.frames_sent = 0
        self.samples_sent = 0
        self.silence_frames = 0
        self._pending_packets = 0

    async def recv(self) -> av.AudioFrame:
        if self.readyState != "live":
            raise MediaStreamError
        if self._started_at is None:
            self._started_at = now_s()
        await self._fill_buffer()
        if self._closed and self._buffer.size < self.frame_samples:
            self.stop()
            raise MediaStreamError

        chunk = np.zeros(self.frame_samples, dtype=np.int16)
        available = min(self._buffer.size, self.frame_samples)
        if available:
            chunk[:available] = self._buffer[:available]
            self._buffer = self._buffer[available:]
        if available < self.frame_samples:
            self.silence_frames += 1

        deadline = self._started_at + self._pts / self.sample_rate
        delay = deadline - now_s()
        if delay > 0:
            await asyncio.sleep(min(delay, 0.5))

        frame = av.AudioFrame(format="s16", layout="mono", samples=self.frame_samples)
        frame.planes[0].update(chunk.astype("<i2").tobytes())
        frame.sample_rate = self.sample_rate
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, self.sample_rate)
        self._pts += self.frame_samples
        self.frames_sent += 1
        self.samples_sent += self.frame_samples
        return frame

    async def _fill_buffer(self) -> None:
        """Top the buffer up with whatever the channel already queued."""
        while not self._closed and self._buffer.size < self.frame_samples:
            popped = self._subscription.recv_nowait_epoch()
            if popped is None:
                break
            packet = popped[1]
            if packet.sample_rate != self.sample_rate:
                # Publishers normalise to 48 kHz; refuse mismatches instead of
                # silently playing at the wrong speed.
                self._closed = True
                break
            self._buffer = np.concatenate(
                [self._buffer, np.frombuffer(packet.pcm, dtype="<i2")]
            )
            self._pending_packets += 1
        if self._buffer.size >= self.frame_samples:
            return
        if self._subscription.closed:
            self._closed = True
            return
        # Wait for the next packet (or a short timeout to emit silence).
        try:
            async with asyncio.timeout(0.02):
                next_packet = await self._subscription.recv()
        except TimeoutError:
            return
        if next_packet is None:
            self._closed = True
            return
        if next_packet.sample_rate == self.sample_rate:
            self._buffer = np.concatenate(
                [self._buffer, np.frombuffer(next_packet.pcm, dtype="<i2")]
            )
            self._pending_packets += 1

    def stats(self) -> dict[str, Any]:
        return {
            "frames_sent": self.frames_sent,
            "samples_sent": self.samples_sent,
            "silence_frames": self.silence_frames,
            "buffered_samples": int(self._buffer.size),
            "packets_consumed": self._pending_packets,
        }
