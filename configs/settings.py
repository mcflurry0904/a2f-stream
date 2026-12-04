"""Application settings loaded from environment variables / .env files.

Nothing in the codebase may hard-code ports, paths, device ids or timeouts --
add a field here instead.
"""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT: Path = Path(__file__).resolve().parents[1]

_SUPPORTED_SAMPLE_RATES: frozenset[int] = frozenset(
    {8000, 16000, 22050, 24000, 32000, 44100, 48000}
)


def _default_data_dir() -> Path:
    """Prefer the AutoDL large data disk, fall back to a local folder."""
    autodl_root = Path("/root/autodl-tmp")
    if autodl_root.is_dir():
        return autodl_root / "a2f-stream"
    return PROJECT_ROOT / ".local_data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env",),
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    # --- service -----------------------------------------------------------
    app_name: str = "a2f-stream"
    app_version: str = "0.1.0"
    host: str = "0.0.0.0"
    port: int = Field(default=6006, ge=1, le=65535)
    log_level: str = "info"
    reload: bool = False

    # --- storage -----------------------------------------------------------
    data_dir: Path = Field(default_factory=_default_data_dir)
    model_search_paths: str = ""

    # --- engine ------------------------------------------------------------
    engine_type: Literal["mock", "real"] = "mock"
    engine_fps: int = Field(default=60, ge=1, le=240)
    engine_max_queue_seconds: float = Field(default=2.0, gt=0.0, le=30.0)
    # Optional final busy-wait (ms) to hit the 60 FPS grid on coarse timers.
    # Keep 0.0 by default: busy-waiting inside a coroutine blocks the event loop
    # for every other session. The 1 ms OS timer (src.core.clock) is enough.
    engine_spin_wait_ms: float = Field(default=0.0, ge=0.0, le=10.0)
    mock_infer_latency_ms: float = Field(default=5.0, ge=0.0, le=2000.0)
    mock_blink_interval_s: float = Field(default=4.0, ge=0.5, le=60.0)
    mock_jaw_gain: float = Field(default=7.0, ge=0.5, le=40.0)
    mock_tail_padding_ms: int = Field(default=300, ge=0, le=5000)
    real_engine_module: str = "TODO_VERIFY_ON_CLOUD.a2f"
    real_engine_factory: str = "create_backend"
    # Path/identifier of the NVIDIA Audio2Face-3D network weights (cloud only).
    # This is the A2F neural network, NOT the 3D avatar `.glb` requested by the
    # client; it also feeds the TensorRT cache file name.
    real_engine_model_path: str = ""
    real_engine_device: int = Field(default=0, ge=0, le=16)
    real_engine_precision: Literal["fp32", "fp16", "bf16"] = "fp16"
    # Empty = DATA_DIR/trt_cache. TensorRT engine files are SM-specific and must
    # never be shared across GPU architectures.
    real_engine_cache_dir: str = ""
    # Optional override (e.g. "sm89") when nvidia-smi cannot report compute_cap.
    real_engine_sm_arch: str = ""
    # Extra audio context (ms) prepended to each 60 FPS frame; 0 = frame only.
    real_engine_context_ms: float = Field(default=0.0, ge=0.0, le=2000.0)
    real_engine_min_tensorrt: str = "10.13"
    real_engine_warmup_frames: int = Field(default=10, ge=0, le=1000)

    # --- AutoDL environment checks ----------------------------------------
    # Minimum CUDA version the installed driver must report (SPEC: CUDA 12.8+).
    autodl_min_cuda: str = "12.8"
    autodl_min_free_gb: float = Field(default=20.0, ge=1.0, le=10000.0)

    # --- audio -------------------------------------------------------------
    default_sample_rate: int = 16000
    default_channels: int = 1
    audio_chunk_ms: int = Field(default=20, ge=5, le=100)
    ws_max_message_bytes: int = Field(default=1 << 20, ge=1024)
    ws_start_timeout_s: float = Field(default=10.0, gt=0.0, le=120.0)
    ws_end_flush_timeout_s: float = Field(default=3.0, gt=0.0, le=30.0)
    audio_chunk_offload_samples: int = Field(default=4096, ge=0)
    audio_resample_offload_samples: int = Field(default=4096, ge=0)

    # --- sessions ----------------------------------------------------------
    max_sessions: int = Field(default=32, ge=1, le=1024)
    session_idle_timeout_s: float = Field(default=120.0, ge=1.0)
    max_subscribers_per_channel: int = Field(default=16, ge=1, le=256)

    # --- headless renderer -------------------------------------------------
    # mock      : lightweight Pillow renderer, local tests / CI only
    # browser   : Playwright + Headless Chromium reusing the web/ Three.js kernel
    # offscreen : EGL/OSMesa offscreen GL (AutoDL GPU hosts)
    render_backend: Literal["mock", "browser", "offscreen"] = "mock"
    render_width: int = Field(default=640, ge=64, le=1920)
    render_height: int = Field(default=480, ge=64, le=1080)
    render_fps: int = Field(default=30, ge=1, le=120)
    render_when_idle: bool = False
    render_nav_timeout_ms: int = Field(default=15000, ge=1000, le=120000)
    # Playwright browser channel: "chromium" uses the full browser (GPU/SwiftShader
    # ANGLE), "" falls back to the bundled headless shell.
    render_browser_channel: str = "chromium"
    render_warmup_timeout_ms: int = Field(default=30000, ge=1000, le=180000)
    render_capture_timeout_ms: int = Field(default=5000, ge=200, le=60000)
    # Optional explicit origin for the headless page; empty = use the Host header
    # of the /ws/audio request (correct behind any port binding).
    render_public_base_url: str = ""
    # Injected into the Chromium command line so operators/tests can prove that no
    # renderer process survives a client disconnect.
    render_process_marker: str = ""
    headless_audio_buffer_s: float = Field(default=3.0, gt=0.0, le=30.0)
    headless_audio_frame_ms: int = Field(default=20, ge=5, le=100)

    # --- webrtc ------------------------------------------------------------
    ice_servers: str = ""
    ice_gather_timeout_s: float = Field(default=5.0, gt=0.0)
    rtc_video_queue_size: int = Field(default=8, ge=1, le=240)
    rtc_audio_queue_size: int = Field(default=32, ge=1, le=480)
    rtc_relay_audio_rate: int = Field(default=48000, ge=8000)
    # CPU guard: browser frames are downscaled/decimated before relaying.
    relay_max_width: int = Field(default=640, ge=64, le=1920)
    relay_max_height: int = Field(default=480, ge=64, le=1080)
    relay_max_fps: int = Field(default=30, ge=1, le=60)
    relay_video_bitrate_kbps: int = Field(default=1200, ge=64, le=20000)

    # --- misc --------------------------------------------------------------
    metrics_enable_prometheus: bool = True

    @field_validator("data_dir", mode="before")
    @classmethod
    def _expand_data_dir(cls, value: object) -> object:
        if isinstance(value, str) and value:
            return Path(os.path.expanduser(value))
        return value

    @model_validator(mode="after")
    def _validate_audio(self) -> "Settings":
        if self.default_sample_rate not in _SUPPORTED_SAMPLE_RATES:
            raise ValueError(f"unsupported default_sample_rate: {self.default_sample_rate}")
        if self.default_channels not in (1, 2):
            raise ValueError("default_channels must be 1 or 2")
        if self.default_sample_rate * self.audio_chunk_ms // 1000 <= 0:
            raise ValueError("audio chunk is shorter than one sample")
        return self

    # --- derived helpers ---------------------------------------------------
    @property
    def model_roots(self) -> tuple[Path, ...]:
        """Directories that ``model_id`` values may resolve inside."""
        roots: list[Path] = [PROJECT_ROOT / "assets" / "models", self.data_dir / "models"]
        raw_paths = self.model_search_paths.replace(";", os.pathsep)
        for raw in raw_paths.split(os.pathsep):
            raw = raw.strip()
            if raw:
                roots.append(Path(os.path.expanduser(raw)))
        seen: set[Path] = set()
        unique: list[Path] = []
        for root in roots:
            resolved = root.resolve()
            if resolved not in seen:
                seen.add(resolved)
                unique.append(resolved)
        return tuple(unique)

    @property
    def ice_server_list(self) -> tuple[str, ...]:
        return tuple(item.strip() for item in self.ice_servers.split(",") if item.strip())

    def ensure_directories(self) -> None:
        for directory in (
            self.data_dir,
            self.data_dir / "logs",
            self.data_dir / "models",
            self.trt_cache_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    @property
    def is_windows(self) -> bool:
        return sys.platform.startswith("win")

    @property
    def trt_cache_dir(self) -> Path:
        """Directory holding SM-architecture-specific TensorRT engine files."""
        if self.real_engine_cache_dir.strip():
            return Path(os.path.expanduser(self.real_engine_cache_dir.strip()))
        return self.data_dir / "trt_cache"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide cached settings; tests construct ``Settings(...)`` directly."""
    return Settings()
