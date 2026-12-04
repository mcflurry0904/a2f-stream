/**
 * Pipeline 1 workbench:
 *   browser glTF/Three.js render  <- 60 FPS ARKit weights <- /ws/audio
 *   canvas + mixed audio          ->  WebRTC publisher      -> /ws/rtc -> /tv
 */
import { createAvatar } from '/shared/avatar.js';
import { startPublisher } from '/shared/signaling.js';

const SAMPLE_RATE = 16000;
const CHUNK_SAMPLES = 320; // 20 ms
const CAPTURE_FPS = 30;
const CANVAS_SIZE = { width: 640, height: 480 };

const el = {
  modelSelect: document.getElementById('modelSelect'),
  modelFile: document.getElementById('modelFile'),
  modelInfo: document.getElementById('modelInfo'),
  modelWarning: document.getElementById('modelWarning'),
  audioFile: document.getElementById('audioFile'),
  demoAudioBtn: document.getElementById('demoAudioBtn'),
  audioInfo: document.getElementById('audioInfo'),
  channelInput: document.getElementById('channelInput'),
  monitorCheck: document.getElementById('monitorCheck'),
  startBtn: document.getElementById('startBtn'),
  stopBtn: document.getElementById('stopBtn'),
  resetBtn: document.getElementById('resetBtn'),
  stateText: document.getElementById('stateText'),
  blendFps: document.getElementById('blendFps'),
  seqText: document.getElementById('seqText'),
  channelText: document.getElementById('channelText'),
  tvLink: document.getElementById('tvLink'),
  tvLinkRow: document.getElementById('tvLinkRow'),
  enginePill: document.getElementById('enginePill'),
  stageBadge: document.getElementById('stageBadge'),
  log: document.getElementById('log'),
  canvas: document.getElementById('avatarCanvas'),
};

const avatar = createAvatar({
  canvas: el.canvas,
  width: CANVAS_SIZE.width,
  height: CANVAS_SIZE.height,
  interactive: true,
});

const state = {
  modelId: null,
  modelLoaded: false,
  pcm: null,
  audioBuffer: null,
  audioDuration: 0,
  running: false,
  sessionId: null,
  channel: null,
  audioSocket: null,
  publisher: null,
  playback: null,
  sourceNode: null,
  audioStartAt: 0,
  pcmSent: 0,
  frames: 0,
  fpsWindowStartedAt: performance.now(),
  fpsWindowFrames: 0,
  lastSeq: null,
};

function log(message, level = 'info') {
  const stamp = new Date().toLocaleTimeString();
  const prefix = level === 'error' ? '✖' : level === 'warn' ? '!' : '·';
  el.log.textContent += `${stamp} ${prefix} ${message}\n`;
  el.log.scrollTop = el.log.scrollHeight;
  if (level === 'error') console.error(message);
}

function setState(text, tone = 'idle') {
  el.stateText.textContent = text;
  el.stateText.style.color =
    tone === 'live' ? 'var(--accent-2)' : tone === 'error' ? 'var(--danger)' : 'var(--text)';
}

function setModelInfo(info) {
  el.modelInfo.textContent =
    `mesh=${info.meshCount} · morph targets=${info.targetCount} · ARKit=${info.found.length}/52`;
  if (info.missing.length === 0 && info.found.length === 52) {
    el.modelWarning.classList.add('hidden');
    el.modelWarning.textContent = '';
  } else {
    el.modelWarning.classList.remove('hidden');
    el.modelWarning.textContent =
      `注意：该模型缺少 ${info.missing.length} 个标准 ARKit 权重，缺失部分将保持静止。\n` +
      info.missing.join(', ');
  }
}

async function loadDemoModelList() {
  try {
    const response = await fetch('/api/models');
    const payload = await response.json();
    for (const model of payload.models || []) {
      const option = document.createElement('option');
      option.value = model.model_id;
      option.textContent = `${model.model_id} (${Math.round(model.size_bytes / 1024)} KB)`;
      el.modelSelect.appendChild(option);
    }
    const demo = (payload.models || []).find((m) => m.model_id.endsWith('arkit_demo.glb'));
    if (demo) {
      el.modelSelect.value = demo.model_id;
      await loadServerModel(demo.model_id);
    }
  } catch (error) {
    log(`模型列表加载失败：${error.message}`, 'warn');
  }
}

async function loadServerModel(modelId) {
  if (!modelId) return;
  try {
    setState('加载模型…');
    const info = await avatar.loadFromUrl(`/assets/models/${encodeURI(modelId)}`);
    state.modelId = modelId;
    state.modelLoaded = true;
    setModelInfo(info);
    setState('空闲');
    log(`已加载服务器模型 ${modelId}`);
  } catch (error) {
    state.modelLoaded = false;
    setState('模型加载失败', 'error');
    log(`模型加载失败：${error.message}`, 'error');
  }
}

el.modelSelect.addEventListener('change', async () => {
  if (state.running) {
    log('推流中不能切换模型，请先停止', 'warn');
    el.modelSelect.value = state.modelId || '';
    return;
  }
  await loadServerModel(el.modelSelect.value);
});

el.modelFile.addEventListener('change', async () => {
  const file = el.modelFile.files?.[0];
  if (!file) return;
  if (state.running) {
    log('推流中不能切换模型，请先停止', 'warn');
    return;
  }
  try {
    setState('解析本地模型…');
    const buffer = await file.arrayBuffer();
    const info = await avatar.loadFromArrayBuffer(buffer);
    state.modelId = null;
    state.modelLoaded = true;
    el.modelSelect.value = '';
    setModelInfo(info);
    setState('空闲');
    log(`已加载本地模型 ${file.name}（服务端不落盘，仅浏览器渲染）`);
  } catch (error) {
    state.modelLoaded = false;
    setState('模型解析失败', 'error');
    log(`模型解析失败：${error.message}`, 'error');
  }
});

// ---------------------------------------------------------------------------
// audio
// ---------------------------------------------------------------------------
async function decodeToPcm16(arrayBuffer) {
  const context = new (window.AudioContext || window.webkitAudioContext)();
  try {
    const audioBuffer = await context.decodeAudioData(arrayBuffer.slice(0));
    const offline = new OfflineAudioContext(
      1,
      Math.max(1, Math.ceil(audioBuffer.duration * SAMPLE_RATE)),
      SAMPLE_RATE,
    );
    const source = offline.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(offline.destination);
    source.start();
    const rendered = await offline.startRendering();
    const floats = rendered.getChannelData(0);
    const pcm = new Int16Array(floats.length);
    for (let i = 0; i < floats.length; i += 1) {
      const value = Math.max(-1, Math.min(1, floats[i]));
      pcm[i] = value < 0 ? value * 0x8000 : value * 0x7fff;
    }
    return { pcm, audioBuffer };
  } finally {
    await context.close().catch(() => {});
  }
}

function setAudio(pcm, audioBuffer, label) {
  state.pcm = pcm;
  state.audioBuffer = audioBuffer;
  state.audioDuration = pcm.length / SAMPLE_RATE;
  el.audioInfo.textContent = `${label} · ${state.audioDuration.toFixed(2)} s · 16 kHz mono s16`;
  log(`音频就绪：${label}（${state.audioDuration.toFixed(2)} s）`);
}

el.audioFile.addEventListener('change', async () => {
  const file = el.audioFile.files?.[0];
  if (!file) return;
  try {
    setState('解码音频…');
    const { pcm, audioBuffer } = await decodeToPcm16(await file.arrayBuffer());
    setAudio(pcm, audioBuffer, file.name);
    setState('空闲');
  } catch (error) {
    setState('音频解码失败', 'error');
    log(`音频解码失败：${error.message}`, 'error');
  }
});

/** Built-in fallback so /workbench works without any local media file. */
el.demoAudioBtn.addEventListener('click', async () => {
  try {
    setState('生成测试语音…');
    const duration = 4.0;
    const total = Math.floor(duration * SAMPLE_RATE);
    const pcm = new Int16Array(total);
    const buffer = new (window.AudioContext || window.webkitAudioContext)();
    const audioBuffer = buffer.createBuffer(1, total, SAMPLE_RATE);
    const channel = audioBuffer.getChannelData(0);
    let phase = 0;
    for (let i = 0; i < total; i += 1) {
      const t = i / SAMPLE_RATE;
      // Syllable gate: 4 bursts per second with a smooth envelope.
      const gate = Math.max(0, Math.sin(2 * Math.PI * 4 * t)) ** 2;
      const f0 = 120 + 18 * Math.sin(2 * Math.PI * 0.7 * t);
      phase += (2 * Math.PI * f0) / SAMPLE_RATE;
      const formant = 0.55 * Math.sin(phase) + 0.25 * Math.sin(2 * phase) + 0.12 * Math.sin(3.1 * phase);
      const sample = Math.max(-1, Math.min(1, formant * gate * 0.55));
      channel[i] = sample;
      pcm[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
    }
    await buffer.close().catch(() => {});
    setAudio(pcm, audioBuffer, '内置测试语音');
    setState('空闲');
  } catch (error) {
    setState('生成失败', 'error');
    log(`生成测试语音失败：${error.message}`, 'error');
  }
});

// ---------------------------------------------------------------------------
// streaming
// ---------------------------------------------------------------------------
function openAudioSocket(sessionId) {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  const socket = new WebSocket(`${scheme}://${location.host}/ws/audio`);
  socket.binaryType = 'arraybuffer';
  const ready = new Promise((resolve, reject) => {
    socket.addEventListener('open', () => resolve(), { once: true });
    socket.addEventListener('error', () => reject(new Error('音频通道连接失败')), { once: true });
  });
  socket.addEventListener('message', (event) => {
    let message;
    try {
      message = JSON.parse(event.data);
    } catch {
      return;
    }
    if (message.type === 'blendshape') {
      avatar.applyWeights(message.weights);
      state.lastSeq = message.seq;
      state.fpsWindowFrames += 1;
      const now = performance.now();
      if (now - state.fpsWindowStartedAt >= 500) {
        const fps = (state.fpsWindowFrames * 1000) / (now - state.fpsWindowStartedAt);
        el.blendFps.textContent = `${fps.toFixed(1)} fps`;
        el.seqText.textContent = `${message.seq} (epoch ${message.epoch})`;
        state.fpsWindowStartedAt = now;
        state.fpsWindowFrames = 0;
      }
    } else if (message.type === 'reset_ack') {
      avatar.resetWeights();
      log(`reset 完成，epoch=${message.epoch}`);
    } else if (message.type === 'started') {
      el.channelText.textContent = message.channel;
      el.tvLink.href = `/tv/?channel=${encodeURIComponent(message.channel)}`;
      el.tvLinkRow.classList.remove('hidden');
      if (message.morph_targets_found?.length) {
        log(
          `服务端模型检测：找到 ${message.morph_targets_found.length}/52，` +
            `缺失 ${message.morph_targets_missing.length}`,
        );
      }
    } else if (message.type === 'end') {
      log(`会话结束，共 ${message.frames} 帧`);
      // Natural end: release the publisher and reset the UI.
      void stop({ silent: true });
    } else if (message.type === 'error') {
      log(`服务端错误 ${message.code}: ${message.message}`, 'error');
    }
  });
  return { socket, ready, sessionId };
}

function pumpPcm() {
  if (!state.running || !state.audioSocket || !state.pcm) return;
  const elapsed = state.playback.currentTime - state.audioStartAt;
  const target = Math.max(0, Math.floor(elapsed * SAMPLE_RATE));
  while (
    state.pcmSent + CHUNK_SAMPLES <= target &&
    state.pcmSent < state.pcm.length
  ) {
    state.audioSocket.send(state.pcm.subarray(state.pcmSent, state.pcmSent + CHUNK_SAMPLES));
    state.pcmSent += CHUNK_SAMPLES;
  }
  if (state.pcmSent >= state.pcm.length) {
    state.audioSocket.send(JSON.stringify({ type: 'end' }));
    log('音频推送完成，等待尾部帧');
    setState('收尾中');
    return;
  }
  window.setTimeout(pumpPcm, 10);
}

async function start() {
  if (state.running) return;
  if (!state.modelLoaded) {
    log('请先加载一个 .glb 模型', 'warn');
    return;
  }
  if (!state.pcm || !state.audioBuffer) {
    log('请先选择音频，或点击“使用内置测试语音”', 'warn');
    return;
  }
  el.startBtn.disabled = true;
  setState('启动中…');
  try {
    const sessionId = `wb-${Date.now().toString(36)}`;
    const channel = el.channelInput.value.trim() || sessionId;
    state.sessionId = sessionId;
    state.channel = channel;
    state.pcmSent = 0;
    state.frames = 0;
    state.fpsWindowFrames = 0;
    state.fpsWindowStartedAt = performance.now();

    const { socket, ready } = openAudioSocket(sessionId);
    await ready;
    state.audioSocket = socket;

    const startMessage = {
      type: 'start',
      session_id: sessionId,
      sample_rate: SAMPLE_RATE,
      channels: 1,
      render_mode: 'none',
      publish_channel: channel,
    };
    if (state.modelId) startMessage.model_id = state.modelId;
    socket.send(JSON.stringify(startMessage));
    log(`start 已发送（session=${sessionId}, channel=${channel}）`);

    // Audio graph: one source feeds both the WebRTC destination and (optionally) speakers.
    const playback = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 48000 });
    await playback.resume();
    state.playback = playback;
    const destination = playback.createMediaStreamDestination();
    const sourceNode = playback.createBufferSource();
    sourceNode.buffer = state.audioBuffer;
    sourceNode.connect(destination);
    if (el.monitorCheck.checked) sourceNode.connect(playback.destination);
    state.sourceNode = sourceNode;
    state.audioStartAt = playback.currentTime + 0.25;
    sourceNode.start(state.audioStartAt);
    sourceNode.onended = () => log('本地音频播放结束');

    const canvasStream = el.canvas.captureStream(CAPTURE_FPS);
    const stream = new MediaStream([
      ...canvasStream.getVideoTracks(),
      ...destination.stream.getAudioTracks(),
    ]);
    el.stageBadge.textContent = `${CANVAS_SIZE.width}×${CANVAS_SIZE.height} · ${CAPTURE_FPS} fps capture`;

    state.publisher = await startPublisher({
      channel,
      stream,
      onState: (pcState) => log(`WebRTC(${pcState})`),
      onError: (error) => log(`信令错误 ${error.code}: ${error.message}`, 'error'),
    });

    state.running = true;
    el.stopBtn.disabled = false;
    el.resetBtn.disabled = false;
    setState('推流中', 'live');
    log(`WebRTC 推流已建立，频道 ${channel}`);
    window.setTimeout(pumpPcm, Math.max(0, (state.audioStartAt - playback.currentTime) * 1000));
  } catch (error) {
    log(`启动失败：${error.message}`, 'error');
    setState('启动失败', 'error');
    await stop({ silent: true });
  }
}

async function stop({ silent = false } = {}) {
  state.running = false;
  el.startBtn.disabled = false;
  el.stopBtn.disabled = true;
  el.resetBtn.disabled = true;
  try {
    if (state.audioSocket && state.audioSocket.readyState === WebSocket.OPEN) {
      state.audioSocket.send(JSON.stringify({ type: 'end' }));
    }
  } catch {
    /* ignore */
  }
  window.setTimeout(() => {
    try {
      state.audioSocket?.close();
    } catch {
      /* ignore */
    }
    state.audioSocket = null;
  }, 600);
  try {
    await state.publisher?.close();
  } catch {
    /* ignore */
  }
  state.publisher = null;
  try {
    state.sourceNode?.stop();
  } catch {
    /* ignore */
  }
  state.sourceNode = null;
  try {
    await state.playback?.close();
  } catch {
    /* ignore */
  }
  state.playback = null;
  avatar.resetWeights();
  if (!silent) log('已停止');
  setState('空闲');
  el.blendFps.textContent = '0.0 fps';
  el.seqText.textContent = '—';
}

el.startBtn.addEventListener('click', () => start());
el.stopBtn.addEventListener('click', () => stop());
el.resetBtn.addEventListener('click', () => {
  if (state.audioSocket?.readyState === WebSocket.OPEN) {
    state.audioSocket.send(JSON.stringify({ type: 'reset' }));
    log('已发送 reset');
  }
});

window.addEventListener('beforeunload', () => {
  try {
    state.audioSocket?.close();
    state.publisher?.close();
  } catch {
    /* ignore */
  }
});

(async function boot() {
  try {
    const info = await fetch('/api/info').then((r) => r.json());
    el.enginePill.textContent = `engine: ${info.engine_type} · ${info.engine_fps} fps`;
    el.stageBadge.textContent = `${CANVAS_SIZE.width}×${CANVAS_SIZE.height} · ${CAPTURE_FPS} fps capture`;
  } catch (error) {
    log(`/api/info 不可用：${error.message}`, 'warn');
  }
  await loadDemoModelList();
  log('提示：先在左侧选择模型与音频，然后点击“开始”');
})();

// Expose the kernel for the phase 4 headless renderer and for debugging.
window.a2fWorkbench = { avatar, state };
