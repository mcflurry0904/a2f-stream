"""Pipeline 2: headless render + audio/video muxing on one shared timeline.

The pipeline owns exactly two producer loops:

* a video loop that renders the *latest* weights at ``RENDER_FPS`` (latest-wins,
  never a queue) and publishes :class:`VideoPacket`,
* an audio loop that emits fixed 20 ms :class:`AudioPacket` frames from a bounded
  48 kHz ring.

Both loops derive their timestamps from the same origin ``_t0`` (invariant I3:
``pts_ms`` restarts at 0 after a barge-in), so a subscriber receives video and
audio that share one media clock. ``epoch`` is *never* invented here: it comes
from :class:`src.core.session.SessionContext` through ``reset(epoch)`` and is
stamped onto every packet so the media channel can drop stale output.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

from configs.arkit import empty_weights
from configs.settings import Settings
from src.core.audio import (
    AudioRingBuffer,
    mono_float32_to_pcm16le,
    pcm16le_to_mono_float32,
    resample_linear,
)
from src.core.clock import now_s
from src.core.executor import MediaExecutor
from src.core.media import AudioPacket, VideoPacket
from src.core.metrics import MetricsRegistry
from src.pipeline.base import BaseRenderer, BaseStreamPublisher
from src.pipeline.renderer import RendererError, warmup_renderer

logger = logging.getLogger("a2f.pipeline.headless")

_MAX_RENDER_LAG_S = 0.25  # drop frames instead of falling further behind
_MAX_AUDIO_LAG_S = 0.5  # re-anchor the audio clock instead of bursting
_MAX_WAIT_ITERATIONS = 64  # asyncio.sleep() can return early; bound the retries


async def _wait_until(deadline: float) -> None:
    """Wait until ``deadline`` without busy-waiting on the event loop."""
    for _ in range(_MAX_WAIT_ITERATIONS):
        remaining = deadline - now_s()
        if remaining <= 0.0:
            return
        await asyncio.sleep(remaining)


class HeadlessPipeline:
    """Implements :class:`src.pipeline.base.HeadlessMediaPipeline`."""

    def __init__(
        self,
        settings: Settings,
        executor: MediaExecutor,
        renderer: BaseRenderer,
        publisher: BaseStreamPublisher,
        metrics: MetricsRegistry,
        session_id: str,
        *,
        epoch: int = 0,
    ) -> None:
        self.settings = settings
        self.executor = executor
        self.renderer = renderer
        self.publisher = publisher
        self.metrics = metrics
        self.session_id = session_id
        self.audio_rate = settings.rtc_relay_audio_rate
        self.audio_frame_ms = settings.headless_audio_frame_ms
        self.frame_samples = max(1, int(self.audio_rate * self.audio_frame_ms / 1000))

        self._ring = AudioRingBuffer(
            max_samples=int(self.audio_rate * settings.headless_audio_buffer_s),
            name=f"headless-audio:{session_id}",
        )
        self._epoch = epoch
        self._weights: dict[str, float] = dict(empty_weights())
        self._weights_pts_ms = 0.0
        self._t0 = 0.0
        self._video_index = 0
        self._audio_index = 0
        self._tasks: list[asyncio.Task[None]] = []
        self._closed = False
        self._started = False

        self.rendered_frames = 0
        self.render_errors = 0
        self.render_skipped_lag = 0
        self.idle_skips = 0
        self.stale_frames = 0
        self.audio_frames = 0
        self.audio_skipped_lag = 0
        self.audio_samples_pushed = 0
        self.weight_updates = 0
        self.resets = 0

    # -- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        """Warm the renderer, attach the publisher and start both loops."""
        if self._started or self._closed:
            return
        # Renderers that need a browser/page must be ready before the first
        # frame; this is a no-op for the mock backend.
        await warmup_renderer(self.renderer)
        await self.publisher.start()
        self._started = True
        self._t0 = now_s()
        self._video_index = 0
        self._audio_index = 0
        self._tasks = [
            asyncio.create_task(
                self._video_loop(), name=f"headless-video:{self.session_id}"
            ),
            asyncio.create_task(
                self._audio_loop(), name=f"headless-audio:{self.session_id}"
            ),
        ]
        self.metrics.add_gauge("headless_pipelines_active", 1.0)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._started:
            self.metrics.add_gauge("headless_pipelines_active", -1.0)
        try:
            await self.publisher.aclose()
        finally:
            await self.renderer.aclose()

    # -- inputs -------------------------------------------------------------
    def update_weights(
        self, weights: Mapping[str, float], pts_ms: float, epoch: int
    ) -> None:
        """Store the newest weights (latest-wins); older epochs are ignored."""
        if self._closed or epoch < self._epoch:
            return
        if epoch > self._epoch:
            self._adopt_epoch(epoch)
        self._weights = dict(weights)
        self._weights_pts_ms = pts_ms
        self.weight_updates += 1

    async def push_audio(self, pcm: bytes, sample_rate: int, channels: int) -> None:
        """Resample upstream PCM to 48 kHz and buffer it (bounded, drop-oldest)."""
        if self._closed or not pcm or sample_rate <= 0:
            return
        offload_bytes = self.settings.audio_chunk_offload_samples * 2
        if len(pcm) >= offload_bytes:
            samples = await self.executor.run(pcm16le_to_mono_float32, pcm, channels)
        else:
            samples = pcm16le_to_mono_float32(pcm, channels)
        if sample_rate != self.audio_rate:
            if samples.size >= self.settings.audio_resample_offload_samples:
                samples = await self.executor.run(
                    resample_linear, samples, sample_rate, self.audio_rate
                )
            else:
                samples = resample_linear(samples, sample_rate, self.audio_rate)
        dropped = self._ring.push(samples)
        if dropped:
            self.metrics.inc("headless_audio_dropped_samples_total", float(dropped))
        self.audio_samples_pushed += int(samples.size)

    async def reset(self, epoch: int) -> None:
        """Barge-in: adopt ``epoch``, drop queued audio and return to rest pose.

        Restarting the indices makes the next frame carry ``pts_ms == 0`` again;
        the subscriber tracks keep RTP timestamps monotonic across the switch.
        """
        if self._closed:
            return
        self._ring.clear()
        self._weights = dict(empty_weights())
        self._weights_pts_ms = 0.0
        self._adopt_epoch(epoch)
        self._video_index = 0
        self._audio_index = 0
        self._t0 = now_s()
        self.resets += 1
        self.metrics.inc("headless_resets_total")

    def _adopt_epoch(self, epoch: int) -> None:
        self._epoch = max(self._epoch, epoch)

    # -- producer loops -----------------------------------------------------
    async def _video_loop(self) -> None:
        fps = self.renderer.fps
        interval = 1.0 / fps
        try:
            while not self._closed:
                deadline = self._t0 + self._video_index * interval
                await _wait_until(deadline)
                now = now_s()
                overdue = now - deadline
                if overdue > _MAX_RENDER_LAG_S:
                    skipped = max(1, int(overdue * fps))
                    self._video_index += skipped
                    self.render_skipped_lag += skipped
                    self.metrics.inc("headless_render_skipped_total", float(skipped))
                    continue
                if not (self.publisher.has_subscribers or self.settings.render_when_idle):
                    self.idle_skips += 1
                    self._video_index += 1
                    continue

                pts_ms = self._video_index * 1000.0 / fps
                epoch = self._epoch
                try:
                    frame = await self.renderer.render(self._weights, pts_ms, epoch)
                except RendererError as exc:
                    self.render_errors += 1
                    self.metrics.inc("headless_render_errors_total")
                    logger.warning("headless render failed: %s", exc)
                    self._video_index += 1
                    continue
                self._video_index += 1
                if frame.epoch != self._epoch:
                    # reset() happened while this frame was rendering.
                    self.stale_frames += 1
                    continue
                await self.publisher.push_video(
                    VideoPacket(
                        width=frame.width,
                        height=frame.height,
                        rgb=frame.rgb,
                        pts_ms=pts_ms,
                        epoch=frame.epoch,
                    )
                )
                self.rendered_frames += 1
        except asyncio.CancelledError:
            raise

    async def _audio_loop(self) -> None:
        frame_s = self.audio_frame_ms / 1000.0
        try:
            while not self._closed:
                deadline = self._t0 + self._audio_index * frame_s
                await _wait_until(deadline)
                overdue = now_s() - deadline
                if overdue > _MAX_AUDIO_LAG_S:
                    skipped = max(1, int(overdue / frame_s))
                    self._audio_index += skipped
                    self.audio_skipped_lag += skipped
                    self._ring.clear()
                    self.metrics.inc("headless_audio_skipped_total", float(skipped))
                    continue

                samples = self._ring.pull(self.frame_samples)
                pcm = mono_float32_to_pcm16le(samples)
                epoch = self._epoch
                await self.publisher.push_audio(
                    AudioPacket(
                        pcm=pcm,
                        sample_rate=self.audio_rate,
                        pts_ms=self._audio_index * float(self.audio_frame_ms),
                        channels=1,
                        epoch=epoch,
                    )
                )
                self._audio_index += 1
                self.audio_frames += 1
        except asyncio.CancelledError:
            raise

    # -- introspection ------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "channel": self.publisher.channel_id,
            "epoch": self._epoch,
            "started": self._started,
            "closed": self._closed,
            "rendered_frames": self.rendered_frames,
            "render_errors": self.render_errors,
            "render_skipped_lag": self.render_skipped_lag,
            "idle_skips": self.idle_skips,
            "stale_frames": self.stale_frames,
            "weight_updates": self.weight_updates,
            "resets": self.resets,
            "video_index": self._video_index,
            "audio_frames": self.audio_frames,
            "audio_skipped_lag": self.audio_skipped_lag,
            "audio_samples_pushed": self.audio_samples_pushed,
            "audio_buffered_samples": self._ring.available,
            "audio": self._ring.stats(),
            "renderer": self.renderer.stats(),
            "publisher": self.publisher.stats(),
        }
