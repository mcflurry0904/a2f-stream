"""Transport-neutral media packets exchanged inside the process.

Contracts only: this module depends on the standard library alone so that
``src.core`` stays importable without numpy, aiortc or Pillow. Concrete
implementations (phase 2+) may convert to ndarray internally, but everything
that crosses a component boundary in phase 1 uses plain immutable payloads.

* video: packed RGB24 bytes, row-major, 3 bytes per pixel;
* audio: interleaved signed 16-bit little-endian PCM.

Every packet carries the ``epoch`` of the session that produced it. ``epoch`` is
owned by :class:`src.core.session.SessionContext`; consumers drop packets whose
epoch is older than the last observed reset (invariant I1 in
``docs/ARCHITECTURE.md`` §11).
"""

from __future__ import annotations

from dataclasses import dataclass

_BYTES_PER_SAMPLE = 2


@dataclass(frozen=True, slots=True)
class VideoPacket:
    width: int
    height: int
    rgb: bytes
    pts_ms: float
    epoch: int = 0

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("video dimensions must be positive")
        if len(self.rgb) != self.width * self.height * 3:
            raise ValueError(
                f"expected {self.width * self.height * 3} RGB bytes, got {len(self.rgb)}"
            )
        if self.pts_ms < 0:
            raise ValueError("pts_ms must be non-negative")
        if self.epoch < 0:
            raise ValueError("epoch must be non-negative")

    @property
    def size_bytes(self) -> int:
        return len(self.rgb)


@dataclass(frozen=True, slots=True)
class AudioPacket:
    """One chunk of s16le PCM with its media timestamp."""

    pcm: bytes
    sample_rate: int
    pts_ms: float
    channels: int = 1
    epoch: int = 0

    def __post_init__(self) -> None:
        if self.sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        if self.channels not in (1, 2):
            raise ValueError("channels must be 1 or 2")
        if self.pts_ms < 0:
            raise ValueError("pts_ms must be non-negative")
        if self.epoch < 0:
            raise ValueError("epoch must be non-negative")
        if len(self.pcm) % (_BYTES_PER_SAMPLE * self.channels) != 0:
            raise ValueError("pcm length is not sample aligned")

    @property
    def frame_count(self) -> int:
        """Number of interleaved sample frames in this packet."""
        return len(self.pcm) // (_BYTES_PER_SAMPLE * self.channels)

    @property
    def duration_ms(self) -> float:
        return self.frame_count * 1000.0 / self.sample_rate


@dataclass(frozen=True, slots=True)
class MediaResetReport:
    """Outcome of clearing a channel's subscriber queues during a barge-in.

    Produced by the media layer (``MediaChannel.reset_media``) and surfaced by
    :class:`src.core.session.SessionContext` in ``SessionResetResult``. It lives
    in ``src.core`` because the session contract must reference it without
    importing ``src.rtc`` at runtime.
    """

    epoch: int
    cleared_video_packets: int = 0
    cleared_audio_packets: int = 0
    subscribers_cleared: int = 0

    def __post_init__(self) -> None:
        if self.epoch < 0:
            raise ValueError("epoch must be non-negative")
        if min(
            self.cleared_video_packets,
            self.cleared_audio_packets,
            self.subscribers_cleared,
        ) < 0:
            raise ValueError("reset counters must be non-negative")
