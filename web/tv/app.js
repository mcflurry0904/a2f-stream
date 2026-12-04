/**
 * `/tv` — minimal WebRTC player for any a2f-stream channel.
 *
 * It has no idea whether the media comes from the workbench (pipeline 1) or the
 * headless renderer (pipeline 2); both publish into the same MediaChannel.
 */
import { readRoundTripTimeMs, startSubscriber } from '/shared/signaling.js';

const el = {
  video: document.getElementById('screen'),
  badgeDot: document.getElementById('dot'),
  statusText: document.getElementById('statusText'),
  resolutionText: document.getElementById('resolutionText'),
  fpsText: document.getElementById('fpsText'),
  rttText: document.getElementById('rttText'),
  channelInput: document.getElementById('channelInput'),
  connectBtn: document.getElementById('connectBtn'),
  disconnectBtn: document.getElementById('disconnectBtn'),
  playBtn: document.getElementById('playBtn'),
  muteBtn: document.getElementById('muteBtn'),
  fullscreenBtn: document.getElementById('fullscreenBtn'),
  emptyHint: document.getElementById('emptyHint'),
  controls: document.getElementById('controls'),
};

const state = {
  session: null,
  connected: false,
  frames: 0,
  windowStartedAt: performance.now(),
  rttTimer: 0,
  hideTimer: 0,
  frameCallback: 0,
};

function setStatus(text, tone = 'idle') {
  el.statusText.textContent = text;
  el.badgeDot.className = `dot ${tone === 'live' ? 'live' : tone === 'error' ? 'error' : tone === 'warn' ? 'warn' : ''}`;
}

function updateResolution() {
  const { videoWidth, videoHeight } = el.video;
  el.resolutionText.textContent =
    videoWidth && videoHeight ? `${videoWidth}×${videoHeight}` : '—';
}

function tickFps() {
  const now = performance.now();
  if (now - state.windowStartedAt >= 500) {
    const fps = (state.frames * 1000) / (now - state.windowStartedAt);
    el.fpsText.textContent = `${fps.toFixed(1)} fps`;
    state.frames = 0;
    state.windowStartedAt = now;
  }
}

function startFpsSampling() {
  if ('requestVideoFrameCallback' in HTMLVideoElement.prototype) {
    const onFrame = () => {
      state.frames += 1;
      updateResolution();
      tickFps();
      state.frameCallback = el.video.requestVideoFrameCallback(onFrame);
    };
    state.frameCallback = el.video.requestVideoFrameCallback(onFrame);
  } else {
    setInterval(() => {
      if (!el.video.paused && el.video.videoWidth) state.frames += 1;
      updateResolution();
      tickFps();
    }, 1000 / 30);
  }
}

function stopFpsSampling() {
  if (state.frameCallback && 'cancelVideoFrameCallback' in el.video) {
    el.video.cancelVideoFrameCallback(state.frameCallback);
  }
  state.frameCallback = 0;
  state.frames = 0;
  el.fpsText.textContent = '0 fps';
  el.resolutionText.textContent = '—';
  el.rttText.textContent = 'RTT —';
}

function pollRtt() {
  window.clearTimeout(state.rttTimer);
  const loop = async () => {
    if (!state.session) return;
    const rtt = await readRoundTripTimeMs(state.session.pc);
    el.rttText.textContent = rtt == null ? 'RTT —' : `RTT ${rtt.toFixed(0)} ms`;
    state.rttTimer = window.setTimeout(loop, 2000);
  };
  loop();
}

async function connect() {
  const channel = el.channelInput.value.trim();
  if (!channel) {
    setStatus('请输入频道号', 'warn');
    return;
  }
  await disconnect({ silent: true });
  el.connectBtn.disabled = true;
  setStatus('连接中…', 'warn');
  try {
    state.session = await startSubscriber({
      channel,
      video: el.video,
      audio: el.video,
      onState: (pcState) => {
        if (pcState === 'connected') {
          state.connected = true;
          setStatus('已连接', 'live');
          el.emptyHint.classList.add('hidden');
          el.disconnectBtn.disabled = false;
          el.playBtn.disabled = false;
          el.muteBtn.disabled = false;
          el.fullscreenBtn.disabled = false;
          startFpsSampling();
          pollRtt();
          void el.video.play().catch(() => setStatus('已连接（点击播放）', 'warn'));
        } else if (pcState === 'failed') {
          setStatus('连接失败', 'error');
        } else if (pcState === 'closed' || pcState === 'disconnected') {
          if (state.connected) setStatus('已断开', 'warn');
        } else if (pcState === 'connecting') {
          setStatus('连接中…', 'warn');
        }
      },
      onError: (error) => setStatus(`信令错误 ${error.code}`, 'error'),
      onRemoteStream: () => {
        updateResolution();
      },
    });
    history.replaceState(null, '', `?channel=${encodeURIComponent(channel)}`);
    setStatus('等待媒体…', 'warn');
    // Autoplay with sound may be blocked; muted playback always works.
    el.video.muted = true;
    el.muteBtn.textContent = '取消静音';
  } catch (error) {
    setStatus(`连接失败：${error.message}`, 'error');
    el.connectBtn.disabled = false;
    state.session = null;
  }
}

async function disconnect({ silent = false } = {}) {
  window.clearTimeout(state.rttTimer);
  stopFpsSampling();
  try {
    await state.session?.close();
  } catch {
    /* ignore */
  }
  state.session = null;
  state.connected = false;
  el.video.srcObject = null;
  el.connectBtn.disabled = false;
  el.disconnectBtn.disabled = true;
  el.playBtn.disabled = true;
  el.muteBtn.disabled = true;
  el.fullscreenBtn.disabled = true;
  el.emptyHint.classList.remove('hidden');
  if (!silent) setStatus('已断开');
}

el.connectBtn.addEventListener('click', () => connect());
el.disconnectBtn.addEventListener('click', () => disconnect());
el.playBtn.addEventListener('click', () => {
  if (el.video.paused) {
    void el.video.play().catch(() => {});
    el.playBtn.textContent = '暂停';
  } else {
    el.video.pause();
    el.playBtn.textContent = '播放';
  }
});
el.muteBtn.addEventListener('click', () => {
  el.video.muted = !el.video.muted;
  el.muteBtn.textContent = el.video.muted ? '取消静音' : '静音';
  if (!el.video.muted) void el.video.play().catch(() => {});
});
el.fullscreenBtn.addEventListener('click', () => {
  if (document.fullscreenElement) void document.exitFullscreen();
  else void document.documentElement.requestFullscreen().catch(() => {});
});
el.channelInput.addEventListener('keydown', (event) => {
  if (event.key === 'Enter') void connect();
});

// Auto-hide the control bar while watching; any pointer move brings it back.
function wakeControls() {
  el.controls.classList.remove('auto-hidden');
  window.clearTimeout(state.hideTimer);
  state.hideTimer = window.setTimeout(() => {
    if (state.connected) el.controls.classList.add('auto-hidden');
  }, 3500);
}
window.addEventListener('pointermove', wakeControls);
window.addEventListener('keydown', wakeControls);
window.addEventListener('beforeunload', () => {
  try {
    state.session?.close();
  } catch {
    /* ignore */
  }
});

const params = new URLSearchParams(location.search);
const initialChannel = params.get('channel');
if (initialChannel) {
  el.channelInput.value = initialChannel;
  void connect();
} else {
  setStatus('未连接');
  wakeControls();
}

// Expose for debugging in the browser console.
window.a2fTv = { state, connect, disconnect };
