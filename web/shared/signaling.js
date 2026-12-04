/**
 * Minimal WebRTC signaling client shared by `/workbench` (publisher) and `/tv`
 * (subscriber). One endpoint, two roles -- mirroring src/api/rtc_ws.py.
 */

function signalingUrl(role, channel) {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  const params = new URLSearchParams({ role, channel });
  return `${scheme}://${location.host}/ws/rtc?${params.toString()}`;
}

function waitForOpen(socket) {
  return new Promise((resolve, reject) => {
    if (socket.readyState === WebSocket.OPEN) return resolve();
    socket.addEventListener('open', () => resolve(), { once: true });
    socket.addEventListener('error', () => reject(new Error('signaling socket failed')), { once: true });
  });
}

/** Connect and return a tiny JSON message bus with promise helpers. */
export async function connectSignaling({ role, channel, onMessage, onState, onError }) {
  const socket = new WebSocket(signalingUrl(role, channel));
  socket.addEventListener('message', (event) => {
    let payload;
    try {
      payload = JSON.parse(event.data);
    } catch {
      return;
    }
    if (payload.type === 'error') onError?.(payload);
    if (payload.type === 'state') onState?.(payload.state);
    onMessage?.(payload);
  });
  socket.addEventListener('close', () => onState?.('closed'));
  await waitForOpen(socket);
  return {
    socket,
    send(payload) {
      if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(payload));
    },
    close() {
      try {
        socket.send(JSON.stringify({ type: 'bye' }));
      } catch {
        /* ignore */
      }
      socket.close();
    },
  };
}

/** Wait for one specific message type (with timeout). */
function nextMessage(signaling, type, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      cleanup();
      reject(new Error(`timeout waiting for ${type}`));
    }, timeoutMs);
    const onMessage = (event) => {
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }
      if (payload.type !== type) return;
      cleanup();
      resolve(payload);
    };
    const onClose = () => {
      cleanup();
      reject(new Error('signaling closed'));
    };
    function cleanup() {
      clearTimeout(timer);
      signaling.socket.removeEventListener('message', onMessage);
      signaling.socket.removeEventListener('close', onClose);
    }
    signaling.socket.addEventListener('message', onMessage);
    signaling.socket.addEventListener('close', onClose);
  });
}

/**
 * Publish a local MediaStream (canvas video + mixed audio) to a channel.
 * Returns a handle with `close()` and the underlying RTCPeerConnection.
 */
export async function startPublisher({ channel, stream, iceServers = [], onState, onError, onTrack }) {
  const signaling = await connectSignaling({
    role: 'publisher',
    channel,
    onState,
    onError,
  });
  const pc = new RTCPeerConnection({ iceServers });
  pc.addEventListener('connectionstatechange', () => onState?.(pc.connectionState));
  pc.addEventListener('track', (event) => onTrack?.(event.track));

  const pendingIce = [];
  let remoteReady = false;
  pc.addEventListener('icecandidate', (event) => {
    if (!event.candidate) return;
    const payload = {
      type: 'ice',
      candidate: {
        candidate: event.candidate.candidate,
        sdpMid: event.candidate.sdpMid,
        sdpMLineIndex: event.candidate.sdpMLineIndex,
      },
    };
    if (remoteReady) signaling.send(payload);
    else pendingIce.push(payload);
  });

  for (const track of stream.getTracks()) {
    pc.addTrack(track, stream);
  }

  const answerPromise = nextMessage(signaling, 'answer');
  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  signaling.send({ type: 'offer', sdp: offer.sdp, role: 'publisher', channel });

  const answer = await answerPromise;
  await pc.setRemoteDescription({ type: 'answer', sdp: answer.sdp });
  remoteReady = true;
  pendingIce.splice(0).forEach((payload) => signaling.send(payload));

  return {
    pc,
    signaling,
    async close() {
      try {
        pc.getSenders().forEach((sender) => sender.track?.stop());
      } catch {
        /* ignore */
      }
      try {
        pc.close();
      } catch {
        /* ignore */
      }
      signaling.close();
    },
  };
}

/**
 * Subscribe to a channel and attach the incoming tracks to the given media
 * elements. Audio is optional (autoplay policies may require a user gesture).
 */
export async function startSubscriber({ channel, video, audio, iceServers = [], onState, onError, onRemoteStream }) {
  const signaling = await connectSignaling({
    role: 'subscriber',
    channel,
    onState,
    onError,
  });
  const pc = new RTCPeerConnection({ iceServers });
  pc.addEventListener('connectionstatechange', () => onState?.(pc.connectionState));

  const remoteStream = new MediaStream();
  pc.addEventListener('track', (event) => {
    remoteStream.addTrack(event.track);
    if (video && event.track.kind === 'video') video.srcObject = remoteStream;
    if (audio && event.track.kind === 'audio') audio.srcObject = remoteStream;
    onRemoteStream?.(remoteStream);
  });

  pc.addTransceiver('video', { direction: 'recvonly' });
  pc.addTransceiver('audio', { direction: 'recvonly' });

  const pendingIce = [];
  let remoteReady = false;
  pc.addEventListener('icecandidate', (event) => {
    if (!event.candidate) return;
    const payload = {
      type: 'ice',
      candidate: {
        candidate: event.candidate.candidate,
        sdpMid: event.candidate.sdpMid,
        sdpMLineIndex: event.candidate.sdpMLineIndex,
      },
    };
    if (remoteReady) signaling.send(payload);
    else pendingIce.push(payload);
  });

  const answerPromise = nextMessage(signaling, 'answer');
  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  signaling.send({ type: 'offer', sdp: offer.sdp, role: 'subscriber', channel });

  const answer = await answerPromise;
  await pc.setRemoteDescription({ type: 'answer', sdp: answer.sdp });
  remoteReady = true;
  pendingIce.splice(0).forEach((payload) => signaling.send(payload));

  return {
    pc,
    signaling,
    remoteStream,
    async close() {
      try {
        pc.close();
      } catch {
        /* ignore */
      }
      signaling.close();
    },
  };
}

/** Best-effort RTT (ms) from the selected candidate pair. */
export async function readRoundTripTimeMs(pc) {
  if (!pc) return null;
  try {
    const stats = await pc.getStats();
    let rtt = null;
    stats.forEach((report) => {
      if (report.type === 'candidate-pair' && (report.selected || report.nominated)) {
        if (typeof report.currentRoundTripTime === 'number') rtt = report.currentRoundTripTime * 1000;
      }
    });
    return rtt;
  } catch {
    return null;
  }
}
