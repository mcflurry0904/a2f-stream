/**
 * Canonical ARKit 52 blendshape names.
 *
 * MUST stay byte-identical to configs/arkit.py; the backend rejects any frame
 * whose weight set differs from this list.
 */
export const ARKIT_52 = [
  'eyeBlinkLeft', 'eyeBlinkRight',
  'eyeSquintLeft', 'eyeSquintRight',
  'eyeWideLeft', 'eyeWideRight',
  'eyeLookDownLeft', 'eyeLookDownRight',
  'eyeLookInLeft', 'eyeLookInRight',
  'eyeLookOutLeft', 'eyeLookOutRight',
  'eyeLookUpLeft', 'eyeLookUpRight',
  'jawForward', 'jawLeft', 'jawRight', 'jawOpen',
  'mouthClose', 'mouthFunnel', 'mouthPucker',
  'mouthLeft', 'mouthRight',
  'mouthSmileLeft', 'mouthSmileRight',
  'mouthFrownLeft', 'mouthFrownRight',
  'mouthDimpleLeft', 'mouthDimpleRight',
  'mouthStretchLeft', 'mouthStretchRight',
  'mouthRollLower', 'mouthRollUpper',
  'mouthShrugLower', 'mouthShrugUpper',
  'mouthPressLeft', 'mouthPressRight',
  'mouthLowerDownLeft', 'mouthLowerDownRight',
  'mouthUpperUpLeft', 'mouthUpperUpRight',
  'browDownLeft', 'browDownRight',
  'browInnerUp',
  'browOuterUpLeft', 'browOuterUpRight',
  'cheekPuff',
  'cheekSquintLeft', 'cheekSquintRight',
  'noseSneerLeft', 'noseSneerRight',
  'tongueOut',
];

const ARKIT_SET = new Set(ARKIT_52);

/** Lowercase alphanumeric form used for tolerant morph-target matching. */
export function normalizeTargetName(name) {
  return String(name || '').toLowerCase().replace(/[^a-z0-9]/g, '');
}

const NORMALIZED_LOOKUP = new Map(ARKIT_52.map((name) => [normalizeTargetName(name), name]));
const EXPORT_PREFIX = /^(?:arkit|blendshape|morph|target|bs)\d*$/;

/**
 * Map a glTF morph-target name onto a canonical ARKit name.
 * Mirrors configs.arkit.match_arkit_target so the browser and the server agree.
 */
export function matchArkitTarget(name) {
  const normalized = normalizeTargetName(name);
  if (!normalized) return null;
  const direct = NORMALIZED_LOOKUP.get(normalized);
  if (direct) return direct;
  for (const [canonicalNorm, canonical] of NORMALIZED_LOOKUP) {
    if (normalized.length <= canonicalNorm.length) continue;
    if (!normalized.endsWith(canonicalNorm)) continue;
    const prefix = normalized.slice(0, normalized.length - canonicalNorm.length);
    if (EXPORT_PREFIX.test(prefix)) return canonical;
  }
  return null;
}

export function isArkitTarget(name) {
  return ARKIT_SET.has(name);
}

/** Zero-filled weight object covering all 52 targets. */
export function emptyWeights() {
  const weights = {};
  for (const name of ARKIT_52) weights[name] = 0;
  return weights;
}
