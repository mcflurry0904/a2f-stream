"""Canonical ARKit 52 blendshape definitions.

Every blendshape weight dictionary that crosses a process / network boundary in
this project MUST use exactly these names, because the web clients map them to
glTF morph targets by name.
"""

from __future__ import annotations

from types import MappingProxyType

# Apple ARFaceAnchor.BlendShapeLocation, 52 entries, stable order.
ARKIT_BLENDSHAPE_NAMES: tuple[str, ...] = (
    "eyeBlinkLeft",
    "eyeBlinkRight",
    "eyeSquintLeft",
    "eyeSquintRight",
    "eyeWideLeft",
    "eyeWideRight",
    "eyeLookDownLeft",
    "eyeLookDownRight",
    "eyeLookInLeft",
    "eyeLookInRight",
    "eyeLookOutLeft",
    "eyeLookOutRight",
    "eyeLookUpLeft",
    "eyeLookUpRight",
    "jawForward",
    "jawLeft",
    "jawRight",
    "jawOpen",
    "mouthClose",
    "mouthFunnel",
    "mouthPucker",
    "mouthLeft",
    "mouthRight",
    "mouthSmileLeft",
    "mouthSmileRight",
    "mouthFrownLeft",
    "mouthFrownRight",
    "mouthDimpleLeft",
    "mouthDimpleRight",
    "mouthStretchLeft",
    "mouthStretchRight",
    "mouthRollLower",
    "mouthRollUpper",
    "mouthShrugLower",
    "mouthShrugUpper",
    "mouthPressLeft",
    "mouthPressRight",
    "mouthLowerDownLeft",
    "mouthLowerDownRight",
    "mouthUpperUpLeft",
    "mouthUpperUpRight",
    "browDownLeft",
    "browDownRight",
    "browInnerUp",
    "browOuterUpLeft",
    "browOuterUpRight",
    "cheekPuff",
    "cheekSquintLeft",
    "cheekSquintRight",
    "noseSneerLeft",
    "noseSneerRight",
    "tongueOut",
)

ARKIT_BLENDSHAPE_COUNT: int = len(ARKIT_BLENDSHAPE_NAMES)

ARKIT_BLENDSHAPE_INDEX: MappingProxyType[str, int] = MappingProxyType(
    {name: index for index, name in enumerate(ARKIT_BLENDSHAPE_NAMES)}
)

ARKIT_BLENDSHAPE_SET: frozenset[str] = frozenset(ARKIT_BLENDSHAPE_NAMES)


def empty_weights() -> dict[str, float]:
    """Return a fresh 52-key weight dict with every target at rest."""
    return dict.fromkeys(ARKIT_BLENDSHAPE_NAMES, 0.0)


def clamp_weights(weights: dict[str, float]) -> dict[str, float]:
    """Clamp arbitrary weights into [0, 1] while keeping the canonical key set."""
    return {
        name: min(1.0, max(0.0, float(weights.get(name, 0.0))))
        for name in ARKIT_BLENDSHAPE_NAMES
    }


def normalize_target_name(name: str) -> str:
    """Normalize a glTF morph target name for fuzzy ARKit matching.

    Real-world assets often prefix targets (``ARKit_``, ``blendShape1.``) or use
    snake_case, so matching is done on an alphanumeric-lowercase form.
    """
    return "".join(ch for ch in name.lower() if ch.isalnum())


ARKIT_NORMALIZED_LOOKUP: MappingProxyType[str, str] = MappingProxyType(
    {normalize_target_name(name): name for name in ARKIT_BLENDSHAPE_NAMES}
)
