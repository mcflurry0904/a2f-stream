"""Configuration package: settings and ARKit constants."""

from configs.arkit import (
    ARKIT_BLENDSHAPE_COUNT,
    ARKIT_BLENDSHAPE_INDEX,
    ARKIT_BLENDSHAPE_NAMES,
    ARKIT_BLENDSHAPE_SET,
    ARKIT_NORMALIZED_LOOKUP,
    clamp_weights,
    empty_weights,
    normalize_target_name,
)
from configs.settings import PROJECT_ROOT, Settings, get_settings

__all__ = [
    "ARKIT_BLENDSHAPE_COUNT",
    "ARKIT_BLENDSHAPE_INDEX",
    "ARKIT_BLENDSHAPE_NAMES",
    "ARKIT_BLENDSHAPE_SET",
    "ARKIT_NORMALIZED_LOOKUP",
    "PROJECT_ROOT",
    "Settings",
    "clamp_weights",
    "empty_weights",
    "get_settings",
    "normalize_target_name",
]
