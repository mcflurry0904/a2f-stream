"""Pipeline 2 media sink: publishes rendered A/V packets into a ``MediaChannel``.

The channel is the *only* transport-specific dependency: ``/tv`` subscribes to
the very same channel whether pipeline 1 (browser relay) or pipeline 2 (headless
renderer) produced the media, so this publisher is deliberately thin.

An RTMP/WHIP publisher can be added later by implementing the same
:class:`src.pipeline.base.BaseStreamPublisher` contract.
"""

from __future__ import annotations

from typing import Any

from src.core.media import AudioPacket, VideoPacket
from src.core.metrics import MetricsRegistry
from src.pipeline.base import BaseStreamPublisher
from src.rtc.base import MediaChannel
from src.schemas.protocol import ChannelKind


class WebRTCStreamPublisher(BaseStreamPublisher):
    """Publishes into ``MediaChannel``; subscribers consume it over WebRTC."""

    def __init__(
        self,
        channel: MediaChannel,
        publisher_id: str,
        *,
        metrics: MetricsRegistry | None = None,
        kind: ChannelKind = "headless",
    ) -> None:
        super().__init__(channel.channel_id)
        self.channel = channel
        self.publisher_id = publisher_id
        self.metrics = metrics
        self.kind = kind
        self.video_packets = 0
        self.audio_packets = 0
        self.video_bytes = 0
        self.audio_bytes = 0
        self.video_dropped = 0
        self.audio_dropped = 0
        self._started = False

    @property
    def has_subscribers(self) -> bool:
        return self.channel.subscriber_count > 0

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.channel.set_publisher(self.publisher_id, self.kind)

    async def push_video(self, packet: VideoPacket) -> None:
        dropped = self.channel.video.publish(packet)
        self.channel.touch()
        self.video_packets += 1
        self.video_bytes += packet.size_bytes
        self.video_dropped += dropped
        if self.metrics is not None:
            self.metrics.inc("headless_video_frames_total")
            if dropped:
                self.metrics.inc("headless_video_dropped_total", float(dropped))

    async def push_audio(self, packet: AudioPacket) -> None:
        dropped = self.channel.audio.publish(packet)
        self.channel.touch()
        self.audio_packets += 1
        self.audio_bytes += len(packet.pcm)
        self.audio_dropped += dropped
        if self.metrics is not None:
            self.metrics.inc("headless_audio_frames_total")
            if dropped:
                self.metrics.inc("headless_audio_dropped_total", float(dropped))

    async def aclose(self) -> None:
        if not self._started:
            return
        self._started = False
        self.channel.clear_publisher(self.publisher_id)

    def stats(self) -> dict[str, Any]:
        return {
            "channel": self.channel.channel_id,
            "publisher_id": self.publisher_id,
            "has_subscribers": self.has_subscribers,
            "video_packets": self.video_packets,
            "audio_packets": self.audio_packets,
            "video_bytes": self.video_bytes,
            "audio_bytes": self.audio_bytes,
            "video_dropped": self.video_dropped,
            "audio_dropped": self.audio_dropped,
        }
