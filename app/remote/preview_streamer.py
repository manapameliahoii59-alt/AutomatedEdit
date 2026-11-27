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
from concurrent.futures import Future
from typing import Any, Callable

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

from app.common.my_logger import my_logger as logger
from app.data.services.changdu_browser import (
    LAUNCH_ARGS,
    STEALTH_INIT_SCRIPT,
    apply_device_cookies,
    browser_context_kwargs,
    save_device_cookies,
)
from app.data.services.changdu_login_service import is_auth_file_present
from app.data.services.changdu_paths import AUTH_FILE

HOME_URL = "https://www.changdupingtai.com/page/home?show=true"
DETAIL_URL_TEMPLATE = "https://www.changdupingtai.com/sale/short-play/list/detail?id={book_id}&contentGenre=2"

PREVIEW_IDLE_TIMEOUT_SEC = 300.0  # 5 分钟无播控自动关闭预览释放资源

# 注入到常读详情页的 WebRTC 推流与播控脚本
_WEBRTC_BRIDGE_JS = r"""
(() => {
  if (window.__aePreview) return;

  const state = {
    pc: null,
    dc: null,
    sessionId: null,
    video: null,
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
    emitSignal('rtc.state', {
      paused: !!v.paused,
      currentTime: Number(v.currentTime || 0),
      duration: Number(isFinite(v.duration) ? v.duration : 0),
      width: v.videoWidth || 0,
      height: v.videoHeight || 0,
      readyState: v.readyState || 0,
    });
  }

  function stopPeer() {
    if (state.stateTimer) {
      clearInterval(state.stateTimer);
      state.stateTimer = null;
    }
    if (state.dc) {
      try { state.dc.close(); } catch (e) {}
      state.dc = null;
    }
    if (state.pc) {
      try { state.pc.close(); } catch (e) {}
      state.pc = null;
    }
    if (state.video) {
      try { state.video.pause(); } catch (e) {}
    }
    state.sessionId = null;
  }

  function buildCaptureStream(video) {
    // 优先使用原生 video.captureStream()（实测直接返回 audio + video 两条 live 轨）
    let stream = null;
    if (typeof video.captureStream === 'function') {
      stream = video.captureStream();
    } else if (typeof video.mozCaptureStream === 'function') {
      stream = video.mozCaptureStream();
    }
    if (!stream) {
      throw new Error('当前浏览器不支持 video.captureStream');
    }
    return stream;
  }

  async function applyQuality(pc, quality) {
    const isHd = quality === 'hd';
    const maxBitrate = isHd ? 1200000 : 650000;
    const scaleDown = isHd ? 1.5 : 2.0;
    for (const sender of pc.getSenders()) {
      if (sender.track && sender.track.kind === 'video') {
        try {
          const params = sender.getParameters();
          if (!params.encodings || params.encodings.length === 0) {
            params.encodings = [{}];
          }
          params.encodings[0].maxBitrate = maxBitrate;
          params.encodings[0].scaleResolutionDownBy = scaleDown;
          params.encodings[0].maxFramerate = 25;
          await sender.setParameters(params);
        } catch (e) {}
      }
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

    // 取消元素级静音（电脑已通过 --mute-audio 进程静音），确保推流携带完整声音
    try { v.muted = false; } catch (e) {}
    try { await v.play(); } catch (e) {
      try { v.muted = true; await v.play(); } catch (e2) {}
    }

    // 等待视频帧就绪
    const deadline = Date.now() + 8000;
    while (v.readyState < 2 && Date.now() < deadline) {
      await new Promise(r => setTimeout(r, 200));
    }

    const stream = buildCaptureStream(v);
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
        handleControl(msg);
      } catch (e) {}
    };

    pc.onicecandidate = (ev) => {
      if (ev.candidate) {
        emitSignal('rtc.ice', { candidate: ev.candidate.toJSON() });
      }
    };

    pc.onconnectionstatechange = () => {
      emitSignal('rtc.peer_state', { state: pc.connectionState });
      if (pc.connectionState === 'connected') {
        applyQuality(pc, quality);
        emitPlaybackState();
      }
    };

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    await applyQuality(pc, quality);

    emitSignal('rtc.offer', {
      sdp: { type: pc.localDescription.type, sdp: pc.localDescription.sdp },
      width: v.videoWidth || 0,
      height: v.videoHeight || 0,
      duration: Number(isFinite(v.duration) ? v.duration : 0),
    });

    state.stateTimer = setInterval(emitPlaybackState, 1500);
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

  function clickEpisode(epOrder) {
    const targetNum = String(epOrder);
    const exact1 = `第${targetNum}集`;
    const candidates = [...document.querySelectorAll('div, span, button, li')];
    for (const el of candidates) {
      const t = (el.textContent || '').trim();
      if ((t === exact1 || t === targetNum) && el.children.length <= 2) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.y > 60) {
          el.click();
          return true;
        }
      }
    }
    return false;
  }

  async function handleControl(cmd) {
    const v = state.video || findVideo();
    if (!cmd || !cmd.action) return false;
    const action = cmd.action;
    if (action === 'play' && v) {
      await v.play().catch(() => {});
      emitPlaybackState();
      return true;
    }
    if (action === 'pause' && v) {
      v.pause();
      emitPlaybackState();
      return true;
    }
    if (action === 'seek' && v) {
      const sec = Number(cmd.value);
      if (isFinite(sec) && sec >= 0) {
        v.currentTime = Math.min(sec, isFinite(v.duration) ? v.duration : sec);
        emitPlaybackState();
      }
      return true;
    }
    if (action === 'switch_episode') {
      const ep = Number(cmd.value || cmd.episode_order || 1);
      const clicked = clickEpisode(ep);
      setTimeout(() => {
        const nv = findVideo();
        if (nv) {
          state.video = nv;
          nv.play().catch(() => {});
        }
        emitPlaybackState();
      }, 1500);
      return clicked;
    }
    return false;
  }

  window.__aePreview = {
    startOffer,
    setAnswer,
    addIce,
    handleControl,
    clickEpisode,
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
        self._active_mobile_sid: str | None = None
        self._last_activity: float = 0.0

        self._thread = threading.Thread(
            target=self._loop, name="PreviewStreamer", daemon=True
        )
        self._thread.start()

    def _on_page_signal(self, raw_json: str) -> None:
        try:
            msg = json.loads(raw_json)
            if isinstance(msg, dict):
                self._send_signal(msg)
        except Exception as exc:
            logger.debug("转发页面 WebRTC 信令失败: {}", exc)

    def _ensure_browser(self) -> Page:
        if not is_auth_file_present():
            self._close_browser()
            raise RuntimeError("电脑端尚未登录常读平台，无法启动视频试看")
        if self._page is not None and not self._page.is_closed():
            return self._page

        self._playwright = sync_playwright().start()
        args = [
            *LAUNCH_ARGS,
            "--autoplay-policy=no-user-gesture-required",
            "--mute-audio",
        ]
        try:
            self._browser = self._playwright.chromium.launch(
                channel="chrome", headless=True, args=args
            )
        except Exception:
            self._browser = self._playwright.chromium.launch(headless=True, args=args)

        self._context = self._browser.new_context(
            **browser_context_kwargs(storage_state=str(AUTH_FILE))
        )
        apply_device_cookies(self._context)
        self._page = self._context.new_page()
        self._page.add_init_script(STEALTH_INIT_SCRIPT)
        self._page.expose_function("__aeSendSignal", self._on_page_signal)
        self._channel_switched = False
        self._current_book_id = None
        return self._page

    def _ensure_short_play_channel(self, page: Page) -> None:
        if self._channel_switched:
            return
        page.goto(HOME_URL, timeout=60_000, wait_until="load")
        page.wait_for_timeout(3000)

        # 切换三级下拉菜单：抖音端原生付费短剧 -> 默认应用 -> 非「全部渠道」的首个渠道
        try:
            cascader = page.locator(".layout-menus-cascader-wrapper .arco-cascader").first
            if cascader.count() > 0:
                cascader.click()
                page.wait_for_timeout(500)
                l1 = page.locator(".arco-cascader-list").nth(0).locator(
                    ".arco-cascader-list-item", has_text="抖音端原生付费短剧"
                ).first
                if l1.count() == 0:
                    l1 = page.locator(".arco-cascader-list").nth(0).locator(
                        ".arco-cascader-list-item", has_text="短剧"
                    ).first
                if l1.count() > 0:
                    l1.click()
                    page.wait_for_timeout(500)
                    l2 = page.locator(".arco-cascader-list").nth(1).locator(
                        ".arco-cascader-list-item"
                    ).first
                    if l2.count() > 0:
                        l2.click()
                        page.wait_for_timeout(500)
                    l3_list = page.locator(".arco-cascader-list").nth(2).locator(
                        ".arco-cascader-list-item"
                    )
                    if l3_list.count() > 0:
                        idx = 1 if l3_list.count() > 1 else 0
                        l3_list.nth(idx).click()
                        page.wait_for_timeout(1500)
        except Exception as exc:
            logger.warning("预览器切换短剧应用菜单异常（将继续尝试直达详情页）: {}", exc)

        self._channel_switched = True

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
        self._active_mobile_sid = None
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
            try:
                item = self._queue.get(timeout=20.0)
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
            return future.result(timeout=timeout)
        return None

    def start_preview(
        self,
        *,
        mobile_session_id: str,
        book_id: str,
        episode_order: int = 1,
        ice_servers: list[dict[str, Any]] | None = None,
        quality: str = "sd",
    ) -> dict[str, Any]:
        bid = str(book_id or "").strip()
        ep = max(1, int(episode_order or 1))
        if not bid:
            raise ValueError("book_id 不能为空")

        def _do():
            page = self._ensure_browser()
            self._ensure_short_play_channel(page)

            if self._current_book_id != bid or bid not in (page.url or ""):
                detail_url = DETAIL_URL_TEMPLATE.format(book_id=bid)
                page.goto(detail_url, timeout=60_000, wait_until="load")
                page.wait_for_timeout(3500)
                self._current_book_id = bid

            # 注入推流桥接脚本
            page.evaluate(_WEBRTC_BRIDGE_JS)

            # 若指定了第 2 集及以上，先点击切换到目标集数
            if ep > 1:
                page.evaluate("(ep) => window.__aePreview.clickEpisode(ep)", ep)
                page.wait_for_timeout(1800)

            self._active_mobile_sid = mobile_session_id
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

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)
        self._thread.join(timeout=5)
