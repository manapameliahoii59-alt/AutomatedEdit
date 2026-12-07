"""V1.1 无头浏览器常读官方播放器 + 页内 WebRTC P2P 实时推流器。

原理：
1. 在独立线程中维护一个无头 Chromium（带 --autoplay-policy=no-user-gesture-required 与 --mute-audio），
   自动完成常读三级菜单切换（抖音端原生付费短剧 -> 默认应用 -> 具体渠道）。
2. 打开目标剧目详情页，用常读自带官方播放器播放目标集数（不破解、不绕过加密）。
3. 在页面内通过 video.captureStream() 抓取已解码的音视频 MediaStream，创建原生 RTCPeerConnection，
   经 FastAPI WebSocket 交换 SDP/ICE，直接 P2P 推流至手机 H5 <video> 播放。
"""

from __future__ import annotations

import json
import queue
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from typing import Any, Callable

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

from app.common.my_logger import my_logger as logger
from app.data.services.changdu_browser import (
    LAUNCH_ARGS,
    STEALTH_INIT_SCRIPT,
    apply_device_cookies,
    browser_context_kwargs,
    default_headless,
    save_device_cookies,
)
from app.data.services.changdu_login_service import is_auth_file_present
from app.data.services.changdu_paths import AUTH_FILE
from app.data.services.changdu_rate_guard import rate_guard

HOME_URL = "https://www.changdupingtai.com/page/home?show=true"
SALE_LIST_URL = "https://www.changdupingtai.com/sale/short-play/list"
DETAIL_URL_TEMPLATE = "https://www.changdupingtai.com/sale/short-play/list/detail?id={book_id}&contentGenre=2"

PREVIEW_IDLE_TIMEOUT_SEC = 300.0  # 5 分钟无播控自动关闭预览释放资源

# 注入到常读详情页的 WebRTC 推流与播控脚本
_WEBRTC_BRIDGE_JS = r"""
(() => {
  if (window.__aePreview) return;

  const state = {
    pc: null,
    dc: null,
    stream: null,
    capturedVideo: null,
    mode: 'webrtc',
    recorder: null,
    recorderMime: '',
    chunkSeq: 0,
    frameTimer: null,
    canvas: null,
    sessionId: null,
    video: null,
    quality: 'sd',
    playbackRate: 1,
    userPaused: false,
    seekingInFlight: false,
    switchingEpisode: false,
    pendingSeek: null,
    stateTimer: null,
    audioCtx: null,
  };

  function emitSignal(type, payload) {
    if (typeof window.__aeSendSignal === 'function') {
      window.__aeSendSignal(JSON.stringify({
        type,
        mobile_session_id: state.sessionId,
        payload,
      }));
    }
  }

  function findVideo() {
    return document.querySelector('video');
  }

  function emitPlaybackState() {
    const v = state.video || findVideo();
    if (!v) return;
    attachEndedListener(v);
    emitSignal('rtc.state', {
      paused: !!v.paused,
      ended: !!v.ended,
      currentTime: Number(v.currentTime || 0),
      duration: Number(isFinite(v.duration) ? v.duration : 0),
      width: v.videoWidth || 0,
      height: v.videoHeight || 0,
      readyState: v.readyState || 0,
      playbackRate: Number(v.playbackRate || state.playbackRate || 1),
    });
  }

  function attachEndedListener(v) {
    if (!v || v.__aeEndedBound) return;
    try {
      v.__aeEndedBound = true;
      v.addEventListener('ended', () => {
        if (state.sessionId && (state.video === v || findVideo() === v)) {
          emitPlaybackState();
        }
      });
    } catch (e) {}
  }

  function stopStreamTracks(stream) {
    if (!stream) return;
    for (const t of stream.getTracks()) {
      try { t.stop(); } catch (e) {}
    }
  }

  function stopRecorder() {
    if (state.recorder) {
      try {
        state.recorder.ondataavailable = null;
        if (state.recorder.state !== 'inactive') {
          state.recorder.stop();
        }
      } catch (e) {}
      state.recorder = null;
    }
    state.chunkSeq = 0;
  }

  function stopFrameTimer() {
    if (state.frameTimer) {
      clearInterval(state.frameTimer);
      state.frameTimer = null;
    }
  }

  function stopPeer() {
    if (state.stateTimer) {
      clearInterval(state.stateTimer);
      state.stateTimer = null;
    }
    stopRecorder();
    stopFrameTimer();
    state.pendingSeek = null;
    state.seekingInFlight = false;
    state.switchingEpisode = false;
    state.userPaused = false;
    state.playbackRate = 1;
    state.mode = 'webrtc';
    if (state.dc) {
      try { state.dc.close(); } catch (e) {}
      state.dc = null;
    }
    if (state.pc) {
      try {
        state.pc.onconnectionstatechange = null;
        state.pc.onicecandidate = null;
        state.pc.ontrack = null;
        state.pc.ondatachannel = null;
      } catch (e) {}
      try { state.pc.close(); } catch (e) {}
      state.pc = null;
    }
    // 重要：若该 <video> 仍在 DOM 中，切勿对其 captureStream() 轨道调用 track.stop()，
    // 否则 Chromium 会永久静音该 <video> 后续所有 captureStream() 的音频采集轨
    if (state.stream && (!state.capturedVideo || !state.capturedVideo.isConnected)) {
      stopStreamTracks(state.stream);
    }
    state.stream = null;
    state.capturedVideo = null;
    if (state.video) {
      try { state.video.pause(); } catch (e) {}
    }
    state.sessionId = null;
  }

  function targetCaptureFps(quality) {
    return quality === 'hd' ? 24 : 18;
  }

  function buildCaptureStream(video, fps) {
    // 同一 <video> 复用已存活的 captureStream，避免重复 captureStream() + stop 导致 Chromium 音频轨无声
    const cached = video && video.__aeCaptureStream;
    if (
      cached &&
      cached.getTracks().length > 0 &&
      cached.getTracks().every(t => t.readyState === 'live') &&
      cached.getAudioTracks().length > 0
    ) {
      return cached;
    }
    // 以 24fps 采集，具体流畅/标清帧率由 WebRTC maxFramerate 动态调节
    const captureFps = Math.max(24, Number(fps || 24));
    let stream = null;
    if (typeof video.captureStream === 'function') {
      try {
        stream = video.captureStream(captureFps);
      } catch (e) {
        stream = video.captureStream();
      }
    } else if (typeof video.mozCaptureStream === 'function') {
      try {
        stream = video.mozCaptureStream(captureFps);
      } catch (e) {
        stream = video.mozCaptureStream();
      }
    }
    if (!stream) {
      throw new Error('当前浏览器不支持 video.captureStream');
    }
    if (stream.getAudioTracks().length > 0) {
      try { video.__aeCaptureStream = stream; } catch (e) {}
    }
    return stream;
  }

  async function applyQuality(pc, quality) {
    const isHd = quality === 'hd';
    const maxBitrate = isHd ? 650000 : 280000;
    const scaleDown = isHd ? 1.8 : 2.5;
    const maxFps = targetCaptureFps(quality);
    for (const sender of pc.getSenders()) {
      if (sender.track && sender.track.kind === 'video') {
        try {
          const params = sender.getParameters();
          if (!params.encodings || params.encodings.length === 0) {
            params.encodings = [{}];
          }
          params.encodings[0].maxBitrate = maxBitrate;
          params.encodings[0].scaleResolutionDownBy = scaleDown;
          params.encodings[0].maxFramerate = maxFps;
          try {
            params.degradationPreference = 'maintain-framerate';
          } catch (e) {}
          await sender.setParameters(params);
        } catch (e) {}
      }
    }
  }

  async function ensureVideoReady(v, timeoutMs = 4000) {
    const deadline = Date.now() + timeoutMs;
    while (v && v.readyState < 2 && Date.now() < deadline) {
      await new Promise(r => setTimeout(r, 150));
    }
  }

  function ensureUnmuted(v) {
    if (!v) return;
    try {
      if (v.muted) v.muted = false;
      if (v.volume === 0) v.volume = 1;
    } catch (e) {}
  }

  function applyPlaybackRate(v) {
    if (!v) return;
    const rate = Number(state.playbackRate || 1);
    const safeRate = (isFinite(rate) && rate >= 0.5 && rate <= 3) ? rate : 1;
    try {
      if (Math.abs((v.playbackRate || 1) - safeRate) > 0.01) {
        v.playbackRate = safeRate;
      }
      v.defaultPlaybackRate = safeRate;
    } catch (e) {}
  }

  async function resumeIfNeeded(v) {
    if (!v || state.userPaused || v.ended) return;
    ensureUnmuted(v);
    applyPlaybackRate(v);
    if (v.paused) {
      try {
        await v.play();
      } catch (e) {
        // 仅在真正被自动播放策略拒绝（NotAllowedError）时静音重试；
        // seek 过程中的 AbortError 绝不能把 video 置为 muted=true，否则后续抓流永远无声
        if (e && e.name === 'NotAllowedError') {
          try {
            v.muted = true;
            await v.play();
          } catch (e2) {}
        }
      }
    }
  }

  async function refreshCapturedTracks(v, force = false) {
    if (!state.pc || !v) return;
    const oldStream = state.stream;
    const prevVideo = state.capturedVideo;
    const tracksLive =
      !!oldStream &&
      oldStream.getTracks().length > 0 &&
      oldStream.getTracks().every(t => t.readyState === 'live');
    const needsRefresh =
      force ||
      v !== state.capturedVideo ||
      !tracksLive;
    if (!needsRefresh) {
      state.video = v;
      ensureUnmuted(v);
      return;
    }

    ensureUnmuted(v);
    await resumeIfNeeded(v);
    await ensureVideoReady(v, 5000);
    if (!state.pc) return;
    let newStream = null;
    try {
      newStream = buildCaptureStream(v, targetCaptureFps(state.quality));
    } catch (e) {
      return;
    }
    // 新挂载的 <video> 刚开始解码时音轨可能晚几百毫秒出现，稍等一次再替换
    if (newStream.getAudioTracks().length === 0) {
      await new Promise(r => setTimeout(r, 350));
      try {
        const retryStream = buildCaptureStream(v, targetCaptureFps(state.quality));
        if (retryStream.getAudioTracks().length > 0) {
          stopStreamTracks(newStream);
          newStream = retryStream;
        } else {
          stopStreamTracks(retryStream);
        }
      } catch (e) {}
    }
    const senders = state.pc.getSenders();
    for (const kind of ['video', 'audio']) {
      const nextTrack = newStream.getTracks().find(t => t.kind === kind);
      const sender = senders.find(s => s.track && s.track.kind === kind);
      if (sender && nextTrack) {
        try {
          await sender.replaceTrack(nextTrack);
        } catch (e) {}
      }
    }
    state.video = v;
    state.capturedVideo = v;
    state.stream = newStream;
    if (oldStream && oldStream !== newStream && (!prevVideo || (prevVideo !== v && !prevVideo.isConnected))) {
      stopStreamTracks(oldStream);
    }
    await applyQuality(state.pc, state.quality);
  }

  function arrayBufferToBase64(buf) {
    const bytes = new Uint8Array(buf);
    let binary = '';
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
    }
    return btoa(binary);
  }

  function pickRecorderMime(preferred, hasAudio) {
    if (typeof MediaRecorder === 'undefined') return '';
    const candidates = hasAudio
      ? ['video/webm;codecs=vp8,opus', 'video/webm;codecs=vp8', 'video/webm']
      : ['video/webm;codecs=vp8', 'video/webm'];
    if (preferred && preferred.includes('webm')) {
      const cleaned = hasAudio
        ? preferred
        : preferred.replace(/,\s*opus/gi, '');
      candidates.unshift(cleaned);
    }
    for (const m of candidates) {
      if (!m) continue;
      try {
        if (MediaRecorder.isTypeSupported(m)) return m;
      } catch (e) {}
    }
    return '';
  }

  async function restartWsMseRecorder(v) {
    if (state.mode !== 'ws_mse' || !v || !state.sessionId) return;
    stopRecorder();
    const prevVideo = state.capturedVideo;
    if (state.stream && prevVideo && prevVideo !== v && !prevVideo.isConnected) {
      stopStreamTracks(state.stream);
    }
    state.stream = null;
    await ensureVideoReady(v, 3000);
    if (state.mode !== 'ws_mse' || !state.sessionId) return;

    const fps = targetCaptureFps(state.quality);
    ensureUnmuted(v);
    let stream = buildCaptureStream(v, fps);
    if (stream.getAudioTracks().length === 0 || stream.getVideoTracks().length === 0) {
      await new Promise(r => setTimeout(r, 350));
      if (state.mode !== 'ws_mse' || !state.sessionId) return;
      try {
        const retryStream = buildCaptureStream(v, fps);
        if (
          retryStream.getVideoTracks().length > 0 &&
          (retryStream.getAudioTracks().length > stream.getAudioTracks().length || stream.getVideoTracks().length === 0)
        ) {
          stopStreamTracks(stream);
          stream = retryStream;
        } else {
          stopStreamTracks(retryStream);
        }
      } catch (e) {}
    }
    state.stream = stream;
    state.capturedVideo = v;
    const isHd = state.quality === 'hd';
    const hasAudio = stream.getAudioTracks().length > 0;
    const mime = pickRecorderMime(state.recorderMime, hasAudio);
    state.recorderMime = mime;
    const opts = {
      videoBitsPerSecond: isHd ? 650000 : 320000,
    };
    if (hasAudio) opts.audioBitsPerSecond = 64000;
    if (mime) opts.mimeType = mime;
    const recorder = new MediaRecorder(stream, opts);
    state.recorder = recorder;
    state.chunkSeq = 0;
    const actualMime = recorder.mimeType || mime || 'video/webm';

    recorder.onerror = (ev) => {
      emitSignal('rtc.diag', {
        mode: 'ws_mse',
        recorderError: String((ev && ev.error && ev.error.message) || 'MediaRecorder error'),
      });
    };
    recorder.ondataavailable = (ev) => {
      if (!ev.data || ev.data.size === 0 || state.recorder !== recorder || !state.sessionId) return;
      const seq = state.chunkSeq++;
      ev.data.arrayBuffer().then((buf) => {
        if (state.recorder !== recorder || !state.sessionId) return;
        if (seq === 0) {
          emitSignal('rtc.diag', {
            mode: 'ws_mse',
            firstChunkBytes: buf.byteLength,
            mime: actualMime,
            tracks: stream.getTracks().map(t => ({ kind: t.kind, state: t.readyState })),
          });
        }
        emitSignal('rtc.media_chunk', {
          seq,
          reset: seq === 0,
          mime: actualMime,
          data: arrayBufferToBase64(buf),
        });
      }).catch(() => {});
    };
    recorder.start(350);
  }

  function startFrameLoop() {
    stopFrameTimer();
    const isHd = state.quality === 'hd';
    const maxW = isHd ? 480 : 340;
    const jpegQ = isHd ? 0.68 : 0.58;
    const intervalMs = isHd ? 90 : 110;
    let frameErrCount = 0;
    state.frameTimer = setInterval(() => {
      if (state.mode !== 'ws_frames' || !state.sessionId) return;
      const v = findVideo() || state.video;
      if (!v || v.readyState < 2 || !v.videoWidth || !v.videoHeight) return;
      state.video = v;
      if (!state.canvas) state.canvas = document.createElement('canvas');
      const scale = Math.min(1, maxW / v.videoWidth);
      const w = Math.max(2, Math.round(v.videoWidth * scale));
      const h = Math.max(2, Math.round(v.videoHeight * scale));
      if (state.canvas.width !== w || state.canvas.height !== h) {
        state.canvas.width = w;
        state.canvas.height = h;
      }
      try {
        const ctx = state.canvas.getContext('2d');
        ctx.drawImage(v, 0, 0, w, h);
        const dataUrl = state.canvas.toDataURL('image/jpeg', jpegQ);
        frameErrCount = 0;
        emitSignal('rtc.frame', { dataUrl });
      } catch (e) {
        frameErrCount += 1;
        if (frameErrCount === 5) {
          emitSignal('rtc.diag', {
            mode: 'ws_frames',
            frameError: String((e && e.message) || e || 'canvas error'),
          });
        }
      }
    }, intervalMs);
  }

  async function startWsMse({ sessionId, quality, mimeType }) {
    stopPeer();
    const v = findVideo();
    if (!v) {
      throw new Error('未在常读详情页找到视频播放器，请稍后重试');
    }
    state.video = v;
    state.sessionId = sessionId;
    state.quality = quality || 'sd';
    state.mode = 'ws_mse';
    state.recorderMime = mimeType || '';
    state.userPaused = false;

    try { v.muted = false; } catch (e) {}
    try { await v.play(); } catch (e) {
      try { v.muted = true; await v.play(); } catch (e2) {}
    }
    await ensureVideoReady(v, 8000);
    await restartWsMseRecorder(v);

    emitSignal('rtc.peer_state', { state: 'connected', mode: 'ws_mse' });
    emitPlaybackState();

    state.stateTimer = setInterval(() => {
      if (state.switchingEpisode) return;
      const nv = findVideo();
      if (nv && nv !== state.capturedVideo) {
        state.video = nv;
        restartWsMseRecorder(nv);
      } else if (nv) {
        if (!state.userPaused && nv.paused && !nv.ended && !state.seekingInFlight) {
          resumeIfNeeded(nv);
        } else {
          applyPlaybackRate(nv);
        }
        if (state.stream && state.stream.getTracks().some(t => t.readyState !== 'live')) {
          restartWsMseRecorder(nv);
        }
      }
      emitPlaybackState();
    }, 1500);

    return {
      ok: true,
      mode: 'ws_mse',
      mime: state.recorderMime,
    };
  }

  async function startWsFrames({ sessionId, quality }) {
    stopPeer();
    const v = findVideo();
    if (!v) {
      throw new Error('未在常读详情页找到视频播放器，请稍后重试');
    }
    state.video = v;
    state.sessionId = sessionId;
    state.quality = quality || 'sd';
    state.mode = 'ws_frames';
    state.userPaused = false;

    try { v.muted = false; } catch (e) {}
    try { await v.play(); } catch (e) {
      try { v.muted = true; await v.play(); } catch (e2) {}
    }
    await ensureVideoReady(v, 8000);
    startFrameLoop();

    emitSignal('rtc.peer_state', { state: 'connected', mode: 'ws_frames' });
    emitPlaybackState();

    state.stateTimer = setInterval(() => {
      const nv = findVideo();
      if (nv && nv !== state.video) {
        state.video = nv;
      }
      if (nv && !state.userPaused && nv.paused && !nv.ended && !state.seekingInFlight) {
        resumeIfNeeded(nv);
      }
      emitPlaybackState();
    }, 1500);

    return {
      ok: true,
      mode: 'ws_frames',
    };
  }

  async function performSeek(targetSec) {
    state.pendingSeek = targetSec;
    if (state.seekingInFlight) return;
    state.seekingInFlight = true;
    try {
      while (state.pendingSeek !== null) {
        const rawSec = state.pendingSeek;
        state.pendingSeek = null;
        let v = findVideo() || state.video;
        if (!v) break;
        state.video = v;
        const dur = isFinite(v.duration) && v.duration > 0 ? v.duration : null;
        const maxSeek = dur && dur > 1 ? Math.max(0, dur - 0.5) : (dur || rawSec);
        const clamped = Math.max(0, Math.min(rawSec, maxSeek));

        await new Promise((resolve) => {
          let settled = false;
          const done = () => {
            if (settled) return;
            settled = true;
            try { v.removeEventListener('seeked', done); } catch (e) {}
            try { v.removeEventListener('canplay', done); } catch (e) {}
            resolve();
          };
          try { v.addEventListener('seeked', done, { once: true }); } catch (e) {}
          try { v.addEventListener('canplay', done, { once: true }); } catch (e) {}
          setTimeout(done, 1500);
          try {
            v.currentTime = clamped;
          } catch (e) {
            done();
          }
        });

        v = findVideo() || v;
        state.video = v;
        // 某些网页播放器在 seeked 后会异步暂停 video，短等一拍再拉起；
        // 注意：同一 <video> 节点拖动时切勿强制重调 captureStream() + stop旧轨，否则 Chromium 音频采集轨会静音
        await new Promise(r => setTimeout(r, 150));
        ensureUnmuted(v);
        await resumeIfNeeded(v);
        if (state.mode === 'ws_mse') {
          const dead = !state.stream || state.stream.getTracks().some(t => t.readyState !== 'live');
          if (v !== state.capturedVideo || dead || !state.recorder || state.recorder.state !== 'recording') {
            await restartWsMseRecorder(v);
          }
        } else if (state.mode === 'webrtc') {
          await refreshCapturedTracks(v, false);
        }
        emitPlaybackState();
      }
    } finally {
      state.seekingInFlight = false;
    }
  }

  async function startOffer({ sessionId, iceServers, quality }) {
    stopPeer();
    const v = findVideo();
    if (!v) {
      throw new Error('未在常读详情页找到视频播放器，请稍后重试');
    }
    state.video = v;
    state.sessionId = sessionId;
    state.quality = quality || 'sd';
    state.userPaused = false;

    // 取消元素级静音（电脑已通过 --mute-audio 进程静音），确保推流携带完整声音
    ensureUnmuted(v);
    await resumeIfNeeded(v);

    // 等待视频帧就绪
    await ensureVideoReady(v, 8000);

    const stream = buildCaptureStream(v, targetCaptureFps(state.quality));
    state.stream = stream;
    state.capturedVideo = v;
    const pc = new RTCPeerConnection({ iceServers: iceServers || [] });
    state.pc = pc;

    for (const track of stream.getTracks()) {
      pc.addTrack(track, stream);
    }

    const dc = pc.createDataChannel('ae-ctrl');
    state.dc = dc;
    dc.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg && msg.action) {
          emitSignal('rtc.activity', { action: msg.action });
        }
        handleControl(msg);
      } catch (e) {}
    };

    pc.onicecandidate = (ev) => {
      if (ev.candidate) {
        const candStr = ev.candidate.candidate || '';
        const parts = candStr.split(' ');
        const candIp = parts[4] || '';
        const candType = parts[7] || '';
        // 仅过滤虚拟网卡 TUN / 链路本地地址的 host 候选，保留所有 srflx / relay 候选
        if (candType === 'host' && /^(198\.18\.|169\.254\.)/.test(candIp)) {
          return;
        }
        emitSignal('rtc.ice', { candidate: ev.candidate.toJSON() });
      }
    };

    pc.onconnectionstatechange = () => {
      if (state.pc !== pc || state.mode !== 'webrtc') return;
      emitSignal('rtc.peer_state', { state: pc.connectionState, mode: 'webrtc' });
      if (pc.connectionState === 'failed' || pc.connectionState === 'disconnected') {
        emitSignal('rtc.diag', {
          peerState: pc.connectionState,
          iceState: pc.iceConnectionState,
          videoReady: state.video ? state.video.readyState : -1,
          tracks: state.stream ? state.stream.getTracks().length : 0,
        });
      }
      if (pc.connectionState === 'connected') {
        applyQuality(pc, state.quality);
        emitPlaybackState();
      }
    };

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    await applyQuality(pc, state.quality);

    emitSignal('rtc.offer', {
      sdp: { type: pc.localDescription.type, sdp: pc.localDescription.sdp },
      width: v.videoWidth || 0,
      height: v.videoHeight || 0,
      duration: Number(isFinite(v.duration) ? v.duration : 0),
    });

    state.stateTimer = setInterval(() => {
      if (state.switchingEpisode) return;
      const nv = findVideo();
      if (nv && nv !== state.capturedVideo) {
        state.video = nv;
        refreshCapturedTracks(nv, false);
      } else if (nv) {
        ensureUnmuted(nv);
        applyPlaybackRate(nv);
        if (!state.userPaused && nv.paused && !nv.ended && !state.seekingInFlight) {
          resumeIfNeeded(nv);
        } else {
          applyPlaybackRate(nv);
        }
        if (state.stream && state.stream.getTracks().some(t => t.readyState !== 'live')) {
          refreshCapturedTracks(nv, false);
        }
      }
      emitPlaybackState();
    }, 1500);
    return {
      ok: true,
      tracks: stream.getTracks().map(t => ({ kind: t.kind, readyState: t.readyState })),
    };
  }

  async function setAnswer(sdp) {
    if (!state.pc || !sdp) return;
    await state.pc.setRemoteDescription(new RTCSessionDescription(sdp));
  }

  async function addIce(candidate) {
    if (!state.pc || !candidate) return;
    try {
      await state.pc.addIceCandidate(new RTCIceCandidate(candidate));
    } catch (e) {}
  }

  function findEpisodeElement(epOrder) {
    const targetNum = String(epOrder);
    // 常读详情页选集文案格式如 "第2集（审核通过）"，需用前缀正则且避免 "第1集" 误命中 "第10集"
    const epRe = new RegExp(`^第\\s*${targetNum}\\s*集(?:[^\\d]|$)`);
    const all = [...document.querySelectorAll('span, div, button, li')];

    const matched = [];
    for (const el of all) {
      const t = (el.textContent || '').trim().replace(/\s+/g, ' ');
      if (!t || t.length > 36) continue;
      if (epRe.test(t) && el.children.length <= 2) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          matched.push(el);
        }
      }
    }
    if (matched.length > 0) {
      // 优先选择最内层匹配节点，避免点到外层容器
      const leaf = matched.find(el => !matched.some(other => other !== el && el.contains(other)));
      return leaf || matched[0];
    }

    for (const el of all) {
      const t = (el.textContent || '').trim();
      if (t === targetNum && el.children.length === 0) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.y > 60) {
          return el;
        }
      }
    }
    return null;
  }

  function clickEpisode(epOrder) {
    const el = findEpisodeElement(epOrder);
    if (!el) return false;
    try {
      el.scrollIntoView({ block: 'center', behavior: 'instant' });
    } catch (e) {}
    el.click();
    return true;
  }

  async function switchToEpisode(epOrder, timeoutMs = 12000) {
    state.switchingEpisode = true;
    try {
      const oldVideo = findVideo();
      const oldSrc = oldVideo ? (oldVideo.currentSrc || oldVideo.src || '') : '';
      const clicked = clickEpisode(epOrder);
      if (!clicked) {
        return { clicked: false, switched: false };
      }
      const deadline = Date.now() + timeoutMs;
      let switched = false;
      while (Date.now() < deadline) {
        await new Promise(r => setTimeout(r, 200));
        const nv = findVideo();
        if (nv) {
          const newSrc = nv.currentSrc || nv.src || '';
          const changed = nv !== oldVideo || (newSrc && newSrc !== oldSrc);
          if (changed && nv.readyState >= 2) {
            switched = true;
            break;
          }
        }
      }
      const finalV = findVideo();
      if (finalV) {
        state.video = finalV;
        ensureUnmuted(finalV);
        await resumeIfNeeded(finalV);
        await ensureVideoReady(finalV, 5000);
        await resumeIfNeeded(finalV);
      }
      return {
        clicked: true,
        switched,
        src: finalV ? (finalV.currentSrc || finalV.src || '') : '',
        duration: finalV && isFinite(finalV.duration) ? finalV.duration : 0,
      };
    } finally {
      state.switchingEpisode = false;
    }
  }

  async function handleControl(cmd) {
    const v = findVideo() || state.video;
    if (v) state.video = v;
    if (!cmd || !cmd.action) return false;
    const action = cmd.action;
    if (action === 'play' && v) {
      state.userPaused = false;
      if (v.ended) {
        try { v.currentTime = 0; } catch (e) {}
      }
      ensureUnmuted(v);
      await resumeIfNeeded(v);
      await refreshCapturedTracks(v, false);
      emitPlaybackState();
      return true;
    }
    if (action === 'pause' && v) {
      state.userPaused = true;
      v.pause();
      emitPlaybackState();
      return true;
    }
    if (action === 'seek' && v) {
      const sec = Number(cmd.value);
      if (isFinite(sec) && sec >= 0) {
        performSeek(sec);
      }
      return true;
    }
    if (action === 'set_rate') {
      const rate = Number(cmd.value);
      if (isFinite(rate) && rate >= 0.5 && rate <= 3) {
        state.playbackRate = rate;
        if (v) applyPlaybackRate(v);
        emitPlaybackState();
        return true;
      }
      return false;
    }
    if (action === 'set_quality') {
      const nextQ = cmd.value === 'hd' ? 'hd' : 'sd';
      state.quality = nextQ;
      if (state.mode === 'webrtc' && state.pc) {
        await applyQuality(state.pc, nextQ);
      } else if (state.mode === 'ws_frames') {
        startFrameLoop();
      } else if (state.mode === 'ws_mse' && v) {
        await restartWsMseRecorder(v);
      }
      emitPlaybackState();
      return true;
    }
    if (action === 'switch_episode') {
      state.userPaused = false;
      const ep = Number(cmd.value || cmd.episode_order || 1);
      const res = await switchToEpisode(ep);
      if (res.clicked) {
        emitSignal('rtc.activity', { action: 'switch_episode', episode_order: ep });
      }
      const nv = findVideo();
      if (nv) {
        state.video = nv;
        ensureUnmuted(nv);
        await resumeIfNeeded(nv);
        if (state.mode === 'ws_mse') {
          await restartWsMseRecorder(nv);
        } else if (state.mode === 'webrtc') {
          await refreshCapturedTracks(nv, false);
        }
      }
      emitPlaybackState();
      emitSignal('rtc.episode_switched', {
        episode_order: ep,
        ok: !!res.clicked,
        switched: !!res.switched,
      });
      return res.clicked;
    }
    return false;
  }

  window.__aePreview = {
    startOffer,
    startWsMse,
    startWsFrames,
    setAnswer,
    addIce,
    handleControl,
    clickEpisode,
    switchToEpisode,
    stopPeer,
  };
})();
"""


class PreviewStreamer:
    """独立线程运行无头常读预览浏览器，将官方播放器实时 WebRTC P2P 推给手机 H5。"""

    def __init__(
        self,
        send_signal: Callable[[dict[str, Any]], None],
        *,
        idle_timeout_sec: float = PREVIEW_IDLE_TIMEOUT_SEC,
    ) -> None:
        self._send_signal = send_signal
        self._idle_timeout_sec = idle_timeout_sec
        self._queue: queue.Queue = queue.Queue()
        self._closed = False

        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._channel_switched = False
        self._current_book_id: str | None = None
        self._current_episode_order: int = 1
        self._active_mobile_sid: str | None = None
        self._browser_auth_version: int = -1
        self._last_activity: float = time.monotonic()

        self._thread = threading.Thread(
            target=self._loop, name="PreviewStreamer", daemon=True
        )
        self._thread.start()
        rate_guard.register_preview_stopper(self._stop_and_close_for_download)

    def _on_page_signal(self, raw_json: str) -> None:
        try:
            msg = json.loads(raw_json)
            if isinstance(msg, dict):
                if msg.get("type") == "rtc.activity":
                    self._last_activity = time.monotonic()
                    payload = msg.get("payload")
                    if isinstance(payload, dict) and payload.get("action") == "switch_episode":
                        ep_val = payload.get("episode_order")
                        if ep_val:
                            self._current_episode_order = max(1, int(ep_val))
                    return
                if msg.get("type") == "rtc.diag":
                    logger.warning("WebRTC 预览连接诊断: {}", msg.get("payload"))
                    return
                self._send_signal(msg)
        except Exception as exc:
            logger.debug("转发页面 WebRTC 信令失败: {}", exc)

    def _ensure_browser(self) -> Page:
        if not is_auth_file_present():
            self._close_browser()
            rate_guard.mark_auth_invalid("电脑端尚未登录常读平台")
            raise RuntimeError("电脑端尚未登录常读平台，无法启动视频试看")
        rate_guard.ensure_ready(for_preview=True)
        auth_ver = rate_guard.sync_auth_file()
        if (
            self._page is not None
            and not self._page.is_closed()
            and auth_ver == self._browser_auth_version
        ):
            return self._page
        if self._browser is not None:
            self._close_browser()

        self._playwright = sync_playwright().start()
        args = [
            *LAUNCH_ARGS,
            "--autoplay-policy=no-user-gesture-required",
            "--mute-audio",
            # 本地联调时允许暴露真实局域网 IPv4（而非 .local mDNS），确保手机同局域网直连成功
            "--disable-features=WebRtcHideLocalIpsWithMdns",
        ]
        chrome_version = None
        headless = default_headless()
        try:
            self._browser = self._playwright.chromium.launch(
                channel="chrome", headless=headless, args=args
            )
            chrome_version = getattr(self._browser, "version", None)
        except Exception:
            self._browser = self._playwright.chromium.launch(headless=headless, args=args)

        self._context = self._browser.new_context(
            **browser_context_kwargs(
                storage_state=str(AUTH_FILE),
                chrome_version=chrome_version,
            )
        )
        apply_device_cookies(self._context)
        self._page = self._context.new_page()
        self._page.add_init_script(STEALTH_INIT_SCRIPT)
        self._page.expose_function("__aeSendSignal", self._on_page_signal)
        self._channel_switched = False
        self._current_book_id = None
        self._current_episode_order = 1
        self._browser_auth_version = auth_ver
        self._last_activity = time.monotonic()
        return self._page

    def _dismiss_blocking_modals(
        self,
        page: Page,
        max_attempts: int = 3,
        *,
        force_hide: bool = True,
    ) -> None:
        """关闭常读平台弹出的平台通知 / 引导等 Arco Modal 遮罩，避免拦截点击。"""
        for _ in range(max_attempts):
            try:
                has_modal = page.evaluate(
                    """() => [...document.querySelectorAll('.arco-modal-wrapper, .arco-modal-mask')].some(el => {
                        const st = getComputedStyle(el);
                        const r = el.getBoundingClientRect();
                        return st.display !== 'none' && st.visibility !== 'hidden' && st.pointerEvents !== 'none' && r.width > 0 && r.height > 0;
                    })"""
                )
            except Exception:
                return
            if not has_modal:
                return
            try:
                page.keyboard.press("Escape")
                page.wait_for_timeout(250)
                still_open = page.evaluate(
                    """() => {
                        const wrappers = [...document.querySelectorAll('.arco-modal-wrapper')].filter(el => {
                            const st = getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            return st.display !== 'none' && st.visibility !== 'hidden' && st.pointerEvents !== 'none' && r.width > 0 && r.height > 0;
                        });
                        if (wrappers.length === 0) return false;
                        for (const w of wrappers) {
                            const closeBtn = w.querySelector('.arco-modal-close-icon, .arco-icon-close, .arco-modal-close-btn, button[aria-label="Close"]');
                            if (closeBtn) {
                                closeBtn.dispatchEvent(new MouseEvent('click', { bubbles: true }));
                                return true;
                            }
                            const btns = [...w.querySelectorAll('button')];
                            const ok = btns.find(b => /关闭|知道|知晓|确定|确认|跳过|同意|已读/.test((b.innerText || '').trim()));
                            if (ok) {
                                ok.click();
                                return true;
                            }
                        }
                        return true;
                    }"""
                )
                if not still_open:
                    return
                page.wait_for_timeout(250)
            except Exception:
                return

        if force_hide:
            # 兜底：若仍残留 aria-hidden="true" 或无法按 Esc 关闭的公告遮罩，强制取消其事件拦截
            try:
                page.evaluate(
                    """() => {
                        for (const el of document.querySelectorAll('.arco-modal-wrapper, .arco-modal-mask')) {
                            el.style.pointerEvents = 'none';
                            el.style.display = 'none';
                        }
                    }"""
                )
            except Exception:
                pass

    def _ensure_short_play_channel(self, page: Page) -> None:
        if self._channel_switched:
            return
        # 直接进入 /sale/short-play/list（若默认在网文渠道可能会重定向到 announcement-center，页面左侧同样带渠道级联选择器）
        for attempt in range(2):
            try:
                page.goto(SALE_LIST_URL, timeout=30_000, wait_until="domcontentloaded")
                break
            except Exception as exc:
                if attempt == 1:
                    logger.warning("进入短剧列表页失败（将继续尝试直达详情页）: {}", exc)
                    return
                page.wait_for_timeout(1000)

        try:
            page.wait_for_selector(".layout-menus-cascader-wrapper .arco-cascader", timeout=12_000)
        except Exception:
            pass
        # 等待 SPA 完成初始重定向（如 list -> announcement-center）及弹窗挂载
        page.wait_for_timeout(1000)
        self._dismiss_blocking_modals(page, force_hide=True)

        # 切换三级下拉菜单：抖音端原生付费短剧 -> 默认应用 -> 非「全部渠道」的首个渠道（最多重试 3 次并校验切换结果）
        for try_idx in range(3):
            try:
                cascader = page.locator(".layout-menus-cascader-wrapper .arco-cascader").first
                if cascader.count() == 0:
                    page.wait_for_timeout(800)
                    continue
                curr_text = (cascader.inner_text(timeout=3000) or "").strip()
                if "短剧" in curr_text:
                    self._channel_switched = True
                    return

                self._dismiss_blocking_modals(page, force_hide=True)
                try:
                    cascader.click(timeout=4000)
                except Exception:
                    self._dismiss_blocking_modals(page, force_hide=True)
                    cascader.click(timeout=5000, force=True)

                # 等待一级下拉菜单真正展开并完成 Arco 弹出动画（避免动画未结束时点击穿透到侧边栏关闭菜单）
                try:
                    page.wait_for_selector(".arco-cascader-list .arco-cascader-list-item", timeout=4000)
                except Exception:
                    self._dismiss_blocking_modals(page, force_hide=True)
                    cascader.click(timeout=5000, force=True)
                    page.wait_for_selector(".arco-cascader-list .arco-cascader-list-item", timeout=4000)
                page.wait_for_timeout(350)

                l1 = page.locator(".arco-cascader-list").nth(0).locator(
                    ".arco-cascader-list-item", has_text="抖音端原生付费短剧"
                ).first
                if l1.count() == 0:
                    l1 = page.locator(".arco-cascader-list").nth(0).locator(
                        ".arco-cascader-list-item", has_text="短剧"
                    ).first
                if l1.count() == 0:
                    logger.warning("预览器渠道菜单第 {} 次未找到短剧选项，当前: {}", try_idx + 1, curr_text)
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(800)
                    continue

                # 不使用 force=True，让 Playwright 等待菜单项真正成为命中目标（动画结束且无遮罩）
                self._dismiss_blocking_modals(page, force_hide=True)
                l1.click(timeout=5000)

                l2 = page.locator(".arco-cascader-list").nth(1).locator(
                    ".arco-cascader-list-item"
                ).first
                l2.wait_for(state="visible", timeout=4000)
                page.wait_for_timeout(200)
                l2.click(timeout=5000)

                l3_list = page.locator(".arco-cascader-list").nth(2).locator(
                    ".arco-cascader-list-item"
                )
                l3_list.first.wait_for(state="visible", timeout=4000)
                page.wait_for_timeout(200)
                idx = 1 if l3_list.count() > 1 else 0
                l3_list.nth(idx).click(timeout=5000)

                # 等待渠道切换生效并校验级联选择器文案已包含「短剧」
                for _ in range(10):
                    page.wait_for_timeout(300)
                    after_text = (cascader.inner_text(timeout=3000) or "").strip()
                    if "短剧" in after_text:
                        self._channel_switched = True
                        return
                logger.warning(
                    "预览器第 {} 次切换短剧渠道后未生效，url={}，当前文案={}",
                    try_idx + 1,
                    page.url,
                    (cascader.inner_text(timeout=2000) or "").strip(),
                )
            except Exception as exc:
                logger.warning("预览器第 {} 次切换短剧应用菜单异常: {}", try_idx + 1, exc)
                page.wait_for_timeout(600)

    def _close_browser(self) -> None:
        if self._context is not None:
            try:
                save_device_cookies(self._context.cookies())
            except Exception:
                pass
        page = self._page
        browser = self._browser
        pw = self._playwright
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._channel_switched = False
        self._current_book_id = None
        self._current_episode_order = 1
        self._active_mobile_sid = None
        self._browser_auth_version = -1
        if page is not None:
            try:
                page.evaluate("() => window.__aePreview && window.__aePreview.stopPeer()")
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

    def _loop(self) -> None:
        while not self._closed:
            if self._page is not None:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    if (
                        self._browser is not None
                        and time.monotonic() - self._last_activity >= self._idle_timeout_sec
                    ):
                        logger.info("试看预览浏览器空闲超时，自动关闭释放资源")
                        self._close_browser()
                        continue
                    # 必须定期驱动 Playwright 事件循环，否则 page.expose_function 回调
                    # （rtc.ice / rtc.state / rtc.peer_state / rtc.diag）会被阻塞在队列外无法送达
                    try:
                        if not self._page.is_closed():
                            self._page.wait_for_timeout(50)
                        else:
                            self._close_browser()
                    except Exception:
                        self._close_browser()
                    continue
            else:
                try:
                    item = self._queue.get(timeout=5.0)
                except queue.Empty:
                    if (
                        self._browser is not None
                        and time.monotonic() - self._last_activity >= self._idle_timeout_sec
                    ):
                        logger.info("试看预览浏览器空闲超时，自动关闭释放资源")
                        self._close_browser()
                    continue

            if item is None:
                break
            func, future = item
            try:
                res = func()
            except Exception as exc:
                logger.warning("PreviewStreamer 执行异常: {}", exc)
                if future is not None:
                    future.set_exception(exc)
            else:
                self._last_activity = time.monotonic()
                if future is not None:
                    future.set_result(res)
            finally:
                self._queue.task_done()

        self._close_browser()

    def _submit(self, func: Callable[[], Any], *, wait: bool = True, timeout: float = 90.0) -> Any:
        if self._closed:
            raise RuntimeError("PreviewStreamer 已关闭")
        future: Future[Any] | None = Future() if wait else None
        self._queue.put((func, future))
        if wait and future is not None:
            try:
                return future.result(timeout=timeout)
            except FutureTimeoutError as exc:
                raise RuntimeError("启动电脑试看超时，请稍后重试") from exc
        return None

    def start_preview(
        self,
        *,
        mobile_session_id: str,
        book_id: str,
        episode_order: int = 1,
        ice_servers: list[dict[str, Any]] | None = None,
        quality: str = "sd",
        mode: str = "webrtc",
        mime_type: str = "",
    ) -> dict[str, Any]:
        bid = str(book_id or "").strip()
        ep = max(1, int(episode_order or 1))
        if not bid:
            raise ValueError("book_id 不能为空")
        rate_guard.ensure_ready(for_preview=True)

        def _do():
            rate_guard.acquire_slot("preview", 1.5)
            page = self._ensure_browser()
            self._ensure_short_play_channel(page)

            need_nav = (
                self._current_book_id != bid
                or bid not in (page.url or "")
                or page.locator("video").count() == 0
            )
            if need_nav:
                detail_url = DETAIL_URL_TEMPLATE.format(book_id=bid)
                page.goto(detail_url, timeout=30_000, wait_until="domcontentloaded")
                self._dismiss_blocking_modals(page)
                try:
                    page.wait_for_selector("video", state="attached", timeout=15_000)
                except Exception:
                    self._dismiss_blocking_modals(page)
                    cur_url = (page.url or "").lower()
                    if "login" in cur_url or "passport" in cur_url:
                        rate_guard.mark_auth_invalid("常读登录已失效，请在电脑端重新登录")
                        raise RuntimeError("常读登录已失效，请在电脑端重新登录常读平台")
                    # 若当前已在详情页但第 1 集未挂载 video（例如第 1 集上锁或需点目标集），尝试先切到目标集
                    if bid in (page.url or "") and page.locator("video").count() == 0:
                        page.evaluate(_WEBRTC_BRIDGE_JS)
                        sw_try = page.evaluate("(ep) => window.__aePreview.switchToEpisode(ep, 6000)", ep)
                        if isinstance(sw_try, dict) and sw_try.get("clicked") and page.locator("video").count() > 0:
                            self._current_book_id = bid
                            self._current_episode_order = ep
                    if page.locator("video").count() == 0:
                        # 可能是渠道未成功切到短剧（仍停留在小说页或公告页），重切一次渠道再进详情页
                        logger.warning(
                            "详情页首次未检测到 video（url={}），重新切换短剧渠道后重试",
                            page.url,
                        )
                        self._channel_switched = False
                        self._ensure_short_play_channel(page)
                        page.goto(detail_url, timeout=30_000, wait_until="domcontentloaded")
                        self._dismiss_blocking_modals(page)
                        try:
                            page.wait_for_selector("video", state="attached", timeout=20_000)
                        except Exception as exc:
                            logger.warning(
                                "详情页重试仍未检测到 video（book_id={}, ep={}, url={}）",
                                bid,
                                ep,
                                page.url,
                            )
                            raise RuntimeError(
                                "未能加载该剧官方播放器（可能是该集已上锁、网络较慢或登录状态异常），请稍后重试"
                            ) from exc
                if self._current_book_id != bid:
                    self._current_book_id = bid
                    self._current_episode_order = 1

            # 注入推流桥接脚本
            page.evaluate(_WEBRTC_BRIDGE_JS)

            # 若目标集数与当前页播放集数不一致，点击切换到目标集数并等待新视频加载完成
            if self._current_episode_order != ep:
                sw = page.evaluate("(ep) => window.__aePreview.switchToEpisode(ep)", ep)
                if isinstance(sw, dict) and sw.get("clicked"):
                    self._current_episode_order = ep
                else:
                    logger.warning("常读详情页未找到第 {} 集选集按钮", ep)
                page.wait_for_selector("video", state="attached", timeout=12_000)

            self._active_mobile_sid = mobile_session_id
            logger.info(
                "启动试看推流: mode={} book_id={} ep={} quality={}",
                mode,
                bid,
                ep,
                quality,
            )
            if mode == "ws_mse":
                result = page.evaluate(
                    "(args) => window.__aePreview.startWsMse(args)",
                    {
                        "sessionId": mobile_session_id,
                        "quality": quality,
                        "mimeType": mime_type,
                    },
                )
            elif mode == "ws_frames":
                result = page.evaluate(
                    "(args) => window.__aePreview.startWsFrames(args)",
                    {
                        "sessionId": mobile_session_id,
                        "quality": quality,
                    },
                )
            else:
                result = page.evaluate(
                    "(args) => window.__aePreview.startOffer(args)",
                    {
                        "sessionId": mobile_session_id,
                        "iceServers": ice_servers or [],
                        "quality": quality,
                    },
                )
            return {"ok": True, "book_id": bid, "episode_order": ep, **(result or {})}

        return self._submit(_do, wait=True, timeout=90.0)

    def handle_answer(self, mobile_session_id: str, sdp: dict[str, Any]) -> None:
        def _do():
            if self._page is None or self._active_mobile_sid != mobile_session_id:
                return
            self._page.evaluate("(sdp) => window.__aePreview && window.__aePreview.setAnswer(sdp)", sdp)

        self._submit(_do, wait=False)

    def handle_ice(self, mobile_session_id: str, candidate: dict[str, Any]) -> None:
        def _do():
            if self._page is None or self._active_mobile_sid != mobile_session_id:
                return
            self._page.evaluate("(c) => window.__aePreview && window.__aePreview.addIce(c)", candidate)

        self._submit(_do, wait=False)

    def handle_control(self, mobile_session_id: str, payload: dict[str, Any]) -> None:
        def _do():
            if self._page is None or self._active_mobile_sid != mobile_session_id:
                return
            self._page.evaluate("(cmd) => window.__aePreview && window.__aePreview.handleControl(cmd)", payload)

        self._submit(_do, wait=False)

    def stop_preview(self, mobile_session_id: str | None = None) -> None:
        def _do():
            if mobile_session_id and self._active_mobile_sid and self._active_mobile_sid != mobile_session_id:
                return
            self._active_mobile_sid = None
            if self._page is not None:
                try:
                    self._page.evaluate("() => window.__aePreview && window.__aePreview.stopPeer()")
                except Exception:
                    pass

        if not self._closed:
            self._submit(_do, wait=False)

    def _stop_and_close_for_download(self) -> None:
        """批量下载启动前主动释放试看浏览器，避免同一账号双浏览器并发访问常读。"""
        if self._closed:
            return
        try:
            self._submit(self._close_browser, wait=True, timeout=8.0)
        except Exception:
            pass

    def shutdown(self) -> None:
        rate_guard.unregister_preview_stopper(self._stop_and_close_for_download)
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)
        self._thread.join(timeout=5)
