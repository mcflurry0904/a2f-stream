/**
 * Headless render page for pipeline 2.
 *
 * `HeadlessBrowserRenderer` (Playwright + Headless Chromium) loads this page and
 * drives it through `window.__a2f`:
 *
 *   await window.__a2f.ready              // true once three.js booted
 *   await window.__a2f.loadModel(url)     // resolves when the .glb is bound
 *   window.__a2f.applyWeights({...})      // ARKit 52 weights, latest wins
 *   window.__a2f.capture()                // PNG data URL of the next frame
 *
 * Rendering itself is delegated to `/shared/avatar.js` — the exact module the
 * workbench uses, so pipeline 2 and pipeline 1 produce the same pixels.
 */
import { createAvatar } from '/shared/avatar.js';

const params = new URLSearchParams(window.location.search);
const width = Number(params.get('width')) || 640;
const height = Number(params.get('height')) || 480;

const canvas = document.getElementById('stage');
canvas.width = width;
canvas.height = height;

const avatar = createAvatar({
  canvas,
  width,
  height,
  interactive: false,
  autoStart: false, // the renderer drives one frame per capture()
});

const state = {
  ready: false,
  loaded: false,
  error: null,
  errorStage: null,
  info: null,
  captures: 0,
  lastCaptureMs: 0,
};

function fail(stage, error) {
  state.error = String((error && error.message) || error);
  state.errorStage = stage;
  console.error(`[a2f-headless] ${stage}: ${state.error}`);
}

async function loadModel(url) {
  if (!url) throw new Error('loadModel requires a url');
  const startedAt = performance.now();
  const info = await avatar.loadFromUrl(url);
  state.info = { ...info, loadMs: Math.round(performance.now() - startedAt) };
  state.loaded = true;
  state.error = null;
  state.errorStage = null;
  // Draw one frame so the very first capture is never blank.
  avatar.renderOnce(1 / 30);
  return state.info;
}

function applyWeights(weights) {
  avatar.applyWeights(weights || {});
}

/**
 * Render exactly one frame and return it as a PNG data URL.
 *
 * `dt` mirrors the workbench render cadence so the weight smoothing behaves
 * identically in both pipelines.
 */
function capture(dt = 1 / 30) {
  const startedAt = performance.now();
  avatar.renderOnce(dt);
  const url = canvas.toDataURL('image/png');
  state.captures += 1;
  state.lastCaptureMs = performance.now() - startedAt;
  return url;
}

window.__a2f = {
  version: 1,
  width,
  height,
  loadModel,
  applyWeights,
  capture,
  describe: () => avatar.describe(),
  stats: () => ({
    captures: state.captures,
    lastCaptureMs: state.lastCaptureMs,
    loaded: state.loaded,
    error: state.error,
    errorStage: state.errorStage,
    info: state.info,
  }),
  get ready() {
    return state.ready;
  },
};

try {
  // First frame at rest pose: the browser is "ready" as soon as WebGL drew once.
  avatar.renderOnce(0);
  state.ready = true;
} catch (error) {
  fail('boot', error);
}

window.addEventListener('error', (event) => fail('window', event.error || event.message));
window.addEventListener('unhandledrejection', (event) => fail('promise', event.reason));
