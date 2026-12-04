/**
 * Reusable Three.js avatar kernel (pipeline 1 today, headless renderer later).
 *
 * The module owns the whole glTF/ARKit mapping so there is exactly one
 * implementation: `/workbench` uses it interactively, and the phase 4
 * `HeadlessBrowserRenderer` loads the same file inside Chromium and only calls
 * `applyWeights()` + reads the canvas.
 *
 * Guarantees:
 *  - morph targets are matched by name (tolerating `ARKit_`/`blendShape1.` prefixes),
 *  - missing ARKit targets are reported instead of throwing (degraded model is fine),
 *  - weights are applied with critically-damped-ish smoothing so 60 FPS data
 *    looks natural on a 30 FPS render loop.
 */
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { ARKIT_52, matchArkitTarget } from './arkit.js';

const DEFAULT_SIZE = { width: 640, height: 480 };
const STAGE_BACKGROUND = 0xf3f4f6;

export function createAvatar({
  canvas,
  width = DEFAULT_SIZE.width,
  height = DEFAULT_SIZE.height,
  interactive = true,
  autoStart = true,
} = {}) {
  if (!canvas) throw new Error('createAvatar requires a canvas');

  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: true,
    preserveDrawingBuffer: true,
    powerPreference: 'high-performance',
  });
  renderer.setPixelRatio(1); // keep capture resolution predictable for WebRTC
  renderer.setSize(width, height, false);
  renderer.outputColorSpace = THREE.SRGBColorSpace;

  const scene = new THREE.Scene();
  // Light studio backdrop so the stage blends into the white page chrome and
  // the headless renderer produces the same look as the workbench.
  scene.background = new THREE.Color(STAGE_BACKGROUND);

  const camera = new THREE.PerspectiveCamera(28, width / height, 0.01, 50);
  camera.position.set(0, 0.03, 1.45);

  scene.add(new THREE.HemisphereLight(0xffffff, 0xe5e7eb, 1.6));
  const key = new THREE.DirectionalLight(0xffffff, 1.9);
  key.position.set(0.7, 0.9, 1.4);
  scene.add(key);
  const rim = new THREE.DirectionalLight(0xffffff, 0.6);
  rim.position.set(-0.9, 0.2, -1.1);
  scene.add(rim);
  const fill = new THREE.DirectionalLight(0xffffff, 0.45);
  fill.position.set(0, -0.4, 1.0);
  scene.add(fill);

  const controls = interactive ? new OrbitControls(camera, canvas) : null;
  if (controls) {
    controls.enableDamping = true;
    controls.dampingFactor = 0.08;
    controls.minDistance = 0.45;
    controls.maxDistance = 4.0;
    controls.target.set(0, 0.0, 0);
  }

  const loader = new GLTFLoader();
  const state = {
    root: null,
    meshCount: 0,
    targetNames: [],
    found: [],
    missing: [...ARKIT_52],
    /** canonical name -> [{ mesh, index }] */
    bindings: new Map(),
    current: new Float32Array(ARKIT_52.length),
    target: new Float32Array(ARKIT_52.length),
    lastFrameAt: performance.now(),
    frames: 0,
  };

  function disposeObject(object) {
    object.traverse((node) => {
      if (node.geometry) node.geometry.dispose();
      if (node.material) {
        const materials = Array.isArray(node.material) ? node.material : [node.material];
        for (const material of materials) {
          for (const value of Object.values(material)) {
            if (value && value.isTexture) value.dispose();
          }
          material.dispose();
        }
      }
    });
  }

  function bindMorphTargets(gltfScene) {
    state.bindings.clear();
    state.targetNames = [];
    state.meshCount = 0;
    const seenNames = new Set();
    gltfScene.traverse((node) => {
      if (!node.isMesh || !node.morphTargetDictionary || !node.morphTargetInfluences) return;
      state.meshCount += 1;
      for (const [rawName, index] of Object.entries(node.morphTargetDictionary)) {
        if (!seenNames.has(rawName)) {
          seenNames.add(rawName);
          state.targetNames.push(rawName);
        }
        const canonical = matchArkitTarget(rawName);
        if (!canonical) continue;
        if (!state.bindings.has(canonical)) state.bindings.set(canonical, []);
        state.bindings.get(canonical).push({ mesh: node, index });
      }
    });
    state.found = ARKIT_52.filter((name) => state.bindings.has(name));
    state.missing = ARKIT_52.filter((name) => !state.bindings.has(name));
  }

  function frameObject(object) {
    const box = new THREE.Box3().setFromObject(object);
    if (box.isEmpty()) return;
    const size = new THREE.Vector3();
    const center = new THREE.Vector3();
    box.getSize(size);
    box.getCenter(center);
    object.position.sub(center); // center at origin
    const maxSize = Math.max(size.x, size.y, size.z) || 1;
    const scale = 0.62 / maxSize;
    object.scale.setScalar(scale);
    camera.position.set(0, 0.02, 1.45);
    controls?.target.set(0, 0, 0);
    controls?.update();
  }

  function adopt(gltf) {
    if (state.root) {
      scene.remove(state.root);
      disposeObject(state.root);
    }
    state.root = gltf.scene;
    state.root.traverse((node) => {
      if (node.isMesh) {
        node.frustumCulled = false; // morph targets can push vertices outside bounds
        if (node.material) node.material.side = THREE.FrontSide;
      }
    });
    bindMorphTargets(state.root);
    frameObject(state.root);
    scene.add(state.root);
    state.current.fill(0);
    state.target.fill(0);
    return describe();
  }

  function describe() {
    return {
      meshCount: state.meshCount,
      targetCount: state.targetNames.length,
      found: [...state.found],
      missing: [...state.missing],
      targetNames: [...state.targetNames],
    };
  }

  async function loadFromUrl(url) {
    const gltf = await loader.loadAsync(url);
    return adopt(gltf);
  }

  async function loadFromArrayBuffer(buffer) {
    const gltf = await loader.parseAsync(buffer, '');
    return adopt(gltf);
  }

  /** Feed one 60 FPS blendshape frame (unknown keys are ignored). */
  function applyWeights(weights) {
    for (let i = 0; i < ARKIT_52.length; i += 1) {
      const value = weights[ARKIT_52[i]];
      state.target[i] = Number.isFinite(value) ? Math.min(1, Math.max(0, value)) : 0;
    }
  }

  function smoothWeights(dt) {
    // ~12 %/frame at 60 FPS, frame-rate independent.
    const alpha = Math.min(1, 1 - Math.exp(-9 * dt));
    for (let i = 0; i < ARKIT_52.length; i += 1) {
      const delta = state.target[i] - state.current[i];
      if (Math.abs(delta) < 1e-4) {
        state.current[i] = state.target[i];
      } else {
        state.current[i] += delta * alpha;
      }
    }
    for (let i = 0; i < ARKIT_52.length; i += 1) {
      const bindings = state.bindings.get(ARKIT_52[i]);
      if (!bindings) continue;
      const value = state.current[i];
      for (const binding of bindings) {
        binding.mesh.morphTargetInfluences[binding.index] = value;
      }
    }
  }

  function resetWeights() {
    state.target.fill(0);
    state.current.fill(0);
    smoothWeights(1);
  }

  function renderOnce(dt) {
    if (state.root) smoothWeights(dt);
    controls?.update();
    renderer.render(scene, camera);
    state.frames += 1;
  }

  let running = false;
  let rafId = 0;
  let watchdogId = 0;
  let lastTickAt = performance.now();

  function frame(now) {
    const dt = Math.min(0.1, (now - state.lastFrameAt) / 1000);
    state.lastFrameAt = now;
    lastTickAt = now;
    renderOnce(dt);
    if (running) rafId = requestAnimationFrame(frame);
  }

  function start() {
    if (running) return;
    running = true;
    state.lastFrameAt = performance.now();
    lastTickAt = performance.now();
    rafId = requestAnimationFrame(frame);
    // requestAnimationFrame is paused in hidden tabs and in some headless
    // environments; keep the capture source alive at the target cadence.
    watchdogId = window.setInterval(() => {
      if (!running) return;
      if (performance.now() - lastTickAt > 250) renderOnce(1 / 30);
    }, 1000 / 30);
  }

  function stop() {
    running = false;
    cancelAnimationFrame(rafId);
    window.clearInterval(watchdogId);
    watchdogId = 0;
  }

  function setSize(nextWidth, nextHeight) {
    renderer.setSize(nextWidth, nextHeight, false);
    camera.aspect = nextWidth / nextHeight;
    camera.updateProjectionMatrix();
  }

  function dispose() {
    stop();
    if (state.root) disposeObject(state.root);
    controls?.dispose();
    renderer.dispose();
  }

  // Draw a first frame so captureStream() never sees a blank canvas.
  renderOnce(0);
  if (autoStart) start();

  return {
    canvas,
    renderer,
    scene,
    camera,
    controls,
    loadFromUrl,
    loadFromArrayBuffer,
    applyWeights,
    resetWeights,
    renderOnce,
    start,
    stop,
    setSize,
    dispose,
    describe,
    get frames() {
      return state.frames;
    },
  };
}
