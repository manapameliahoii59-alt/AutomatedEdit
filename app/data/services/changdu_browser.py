"""常读平台 Playwright / 下载请求共用的浏览器指纹，降低自动化特征。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

from app.common.runtime import is_dev_runtime
from app.data.services.changdu_paths import DEVICE_COOKIES_FILE


def default_headless() -> bool:
    """源码开发阶段默认显示浏览器窗口（False）方便联调观察；
    Nuitka/PyInstaller 打包给客户后自动隐藏（True）。

    可通过环境变量 AE_BROWSER_HEADLESS=1/0 强制覆盖。
    """
    override = os.environ.get("AE_BROWSER_HEADLESS", "").strip().lower()
    if override in {"1", "true", "yes", "on"}:
        return True
    if override in {"0", "false", "no", "off"}:
        return False
    return not is_dev_runtime()

# 与当前主流 Chromium 对齐的桌面 Chrome UA 及 Client Hints（登录与下载共用）
CHROME_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SEC_CH_UA = '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"'
SEC_CH_UA_MOBILE = "?0"
SEC_CH_UA_PLATFORM = '"Windows"'

BROWSER_LOCALE = "zh-CN"
BROWSER_TIMEZONE = "Asia/Shanghai"
BROWSER_VIEWPORT = {"width": 1440, "height": 900}
ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7"

HOME_ORIGIN = "https://www.changdupingtai.com"
DOWNLOAD_CENTER_REFERER = f"{HOME_ORIGIN}/sale/download-center"

# 拟真 Stealth 补丁（参考 playwright-stealth 与 puppeteer-extra-plugin-stealth）：
# 1. 在原型链层清除 navigator.webdriver，确保 hasOwnProperty 为 false；
# 2. 补全真实的 window.chrome 原生对象结构（含 [native code] 函数签名）；
# 3. 模拟真实的 navigator.plugins 数组（PDF 查看器等内置插件）；
# 4. 遮蔽 WebGL SwiftShader 软件渲染指纹，模拟正常 Intel 显卡特征。
STEALTH_INIT_SCRIPT = """
(function() {
  // 1. webdriver 伪装成 false
  // 注意：不能 delete。真实 Chrome 里 navigator.webdriver === false，
  // delete 之后会变成 undefined，站点的验证码组件会用
  // String(navigator.webdriver) 上报，得到 "undefined" 反而成为异常特征。
  try {
    Object.defineProperty(Navigator.prototype, 'webdriver', {
      get: function() { return false; },
      configurable: true,
      enumerable: true,
    });
  } catch (e) {}
  try {
    Object.defineProperty(navigator, 'webdriver', {
      get: function() { return false; },
      configurable: true,
      enumerable: true,
    });
  } catch (e) {}

  // 2. 补齐真实的 window.chrome 对象与 [native code] 原生函数特征
  if (!window.chrome) {
    window.chrome = {};
  }
  const makeNativeString = function(fnName) {
    return 'function ' + fnName + '() { [native code] }';
  };
  const dummyFn = function(name) {
    const fn = function() {};
    fn.toString = function() { return makeNativeString(name); };
    return fn;
  };
  if (!window.chrome.app) {
    window.chrome.app = {
      isInstalled: false,
      InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' },
      RunningState: { CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running' },
      getDetails: dummyFn('getDetails'),
      getIsInstalled: dummyFn('getIsInstalled'),
      installState: dummyFn('installState'),
      runningState: dummyFn('runningState'),
    };
  }
  if (!window.chrome.csi) {
    window.chrome.csi = dummyFn('csi');
  }
  if (!window.chrome.loadTimes) {
    window.chrome.loadTimes = dummyFn('loadTimes');
  }
  if (!window.chrome.runtime) {
    window.chrome.runtime = {
      OnInstalledReason: { CHROME_UPDATE: 'chrome_update', INSTALL: 'install', SHARED_MODULE_UPDATE: 'shared_module_update', UPDATE: 'update' },
      OnRestartRequiredReason: { APP_UPDATE: 'app_update', OS_UPDATE: 'os_update', PERIODIC: 'periodic' },
      PlatformArch: { ARM: 'arm', ARM64: 'arm64', MIPS: 'mips', MIPS64: 'mips64', X86_32: 'x86-32', X86_64: 'x86-64' },
      PlatformNaclArch: { ARM: 'arm', MIPS: 'mips', MIPS64: 'mips64', X86_32: 'x86-32', X86_64: 'x86-64' },
      PlatformOs: { ANDROID: 'android', CROS: 'cros', LINUX: 'linux', MAC: 'mac', OPENBSD: 'openbsd', WIN: 'win' },
      RequestUpdateCheckStatus: { NO_UPDATE: 'no_update', THROTTLED: 'throttled', UPDATE_AVAILABLE: 'update_available' },
      connect: dummyFn('connect'),
      sendMessage: dummyFn('sendMessage'),
    };
  }

  // 3. 补全常见插件与 MIME 类型数组，严格匹配原生 PluginArray / MimeTypeArray 原型链（防范 shelldriver 检测）
  if (!navigator.plugins || navigator.plugins.length === 0) {
    const pluginList = [
      { name: 'PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
      { name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
      { name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
      { name: 'Microsoft Edge PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
      { name: 'WebKit built-in PDF', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
    ];
    pluginList.forEach(function(p) {
      if (typeof Plugin !== 'undefined') {
        try { Object.setPrototypeOf(p, Plugin.prototype); } catch (e) {}
      }
    });
    const pArr = [...pluginList];
    if (typeof PluginArray !== 'undefined') {
      try { Object.setPrototypeOf(pArr, PluginArray.prototype); } catch (e) {}
    }
    pArr.item = function(i) { return this[i] || null; };
    pArr.namedItem = function(name) {
      for (let i = 0; i < this.length; i++) {
        if (this[i] && this[i].name === name) return this[i];
      }
      return null;
    };
    pArr.refresh = function() {};

    Object.defineProperty(navigator, 'plugins', {
      get: function() { return pArr; },
      enumerable: true,
      configurable: true,
    });
  }

  if (!navigator.mimeTypes || navigator.mimeTypes.length === 0) {
    const mimeList = [
      { type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format' },
      { type: 'text/pdf', suffixes: 'pdf', description: 'Portable Document Format' },
    ];
    mimeList.forEach(function(m) {
      if (typeof MimeType !== 'undefined') {
        try { Object.setPrototypeOf(m, MimeType.prototype); } catch (e) {}
      }
    });
    const mArr = [...mimeList];
    if (typeof MimeTypeArray !== 'undefined') {
      try { Object.setPrototypeOf(mArr, MimeTypeArray.prototype); } catch (e) {}
    }
    mArr.item = function(i) { return this[i] || null; };
    mArr.namedItem = function(name) {
      for (let i = 0; i < this.length; i++) {
        if (this[i] && this[i].type === name) return this[i];
      }
      return null;
    };

    Object.defineProperty(navigator, 'mimeTypes', {
      get: function() { return mArr; },
      enumerable: true,
      configurable: true,
    });
  }

  // 4. 遮蔽 WebGL SwiftShader，模拟主流显卡特征
  try {
    const getParameter = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function(param) {
      if (param === 37445) return 'Google Inc. (Intel)';
      if (param === 37446) return 'ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)';
      return getParameter.apply(this, arguments);
    };
    if (typeof WebGL2RenderingContext !== 'undefined') {
      const getParameter2 = WebGL2RenderingContext.prototype.getParameter;
      WebGL2RenderingContext.prototype.getParameter = function(param) {
        if (param === 37445) return 'Google Inc. (Intel)';
        if (param === 37446) return 'ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)';
        return getParameter2.apply(this, arguments);
      };
    }
  } catch (e) {}

  Object.defineProperty(navigator, 'languages', {
    get: function() { return Object.freeze(['zh-CN', 'zh', 'en-US', 'en']); },
  });
})();
"""

LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
]


def _extract_chrome_major(version_str: str | None) -> str | None:
    if not version_str:
        return None
    head = str(version_str).strip().split(".", 1)[0]
    return head if head.isdigit() else None


def browser_context_kwargs(
    *,
    storage_state: str | None = None,
    chrome_version: str | None = None,
    use_native_ua: bool = False,
) -> dict:
    """Playwright new_context 公共参数。

    当传入系统真实 Chrome 的 chrome_version（例如 browser.version）时，动态对齐
    User-Agent 与 sec-ch-ua 主版本号，且绝不暴露 HeadlessChrome 标识。
    """
    major = _extract_chrome_major(chrome_version)
    if major:
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        )
        sec_ch_ua = f'"Google Chrome";v="{major}", "Chromium";v="{major}", "Not_A Brand";v="24"'
    else:
        ua = CHROME_USER_AGENT
        sec_ch_ua = SEC_CH_UA

    extra_headers: dict[str, str] = {
        "Accept-Language": ACCEPT_LANGUAGE,
    }
    if not use_native_ua or major:
        extra_headers.update(
            {
                "sec-ch-ua": sec_ch_ua,
                "sec-ch-ua-mobile": SEC_CH_UA_MOBILE,
                "sec-ch-ua-platform": SEC_CH_UA_PLATFORM,
            }
        )

    kwargs: dict = {
        # 视频下载走 requests 直连 CDN，不依赖浏览器下载。
        # Playwright 默认 accept_downloads=True，一旦页面触发下载，文件会被静默存进
        # %TEMP%\playwright-artifacts-*\ 且永不清理（曾累积到 32GB）。此处显式关闭。
        "accept_downloads": False,
        "locale": BROWSER_LOCALE,
        "timezone_id": BROWSER_TIMEZONE,
        "viewport": dict(BROWSER_VIEWPORT),
        "color_scheme": "light",
        "extra_http_headers": extra_headers,
    }
    if not use_native_ua or major:
        kwargs["user_agent"] = ua
    if storage_state:
        kwargs["storage_state"] = storage_state
    return kwargs


def _safe_header_str(val: Any) -> str:
    """确保输入字符串符合 HTTP 标头规范，非 latin-1 字符（如中文）转为安全 URL 百分号编码。"""
    s = str(val) if val is not None else ""
    try:
        s.encode("latin-1")
        return s
    except UnicodeEncodeError:
        return urllib.parse.quote(s, safe="/:@=+%$~*-_. ")


def zip_download_headers(*, cookie: str | None = None) -> dict[str, str]:
    """给 requests 拉 zip 使用的浏览器风格请求头。"""
    headers = {
        "User-Agent": CHROME_USER_AGENT,
        "Accept": "application/zip,application/octet-stream,*/*;q=0.8",
        "Accept-Language": ACCEPT_LANGUAGE,
        "Accept-Encoding": "identity",
        "Referer": DOWNLOAD_CENTER_REFERER,
        "Origin": HOME_ORIGIN,
        "Connection": "keep-alive",
        "sec-ch-ua": SEC_CH_UA,
        "sec-ch-ua-mobile": SEC_CH_UA_MOBILE,
        "sec-ch-ua-platform": SEC_CH_UA_PLATFORM,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
    }
    if cookie:
        try:
            cookie.encode("latin-1")
            headers["Cookie"] = cookie
        except UnicodeEncodeError:
            # 兜底清洗：若外部传入未经清洗的 Cookie 字符串，逐字转义非 latin-1 字符
            headers["Cookie"] = "".join(
                ch if ord(ch) <= 255 else urllib.parse.quote(ch) for ch in cookie
            )
    return headers


def format_cookie_header(cookies: list[dict]) -> str:
    parts: list[str] = []
    for item in cookies or []:
        name = item.get("name")
        value = item.get("value")
        if name and value is not None:
            safe_name = _safe_header_str(name)
            safe_value = _safe_header_str(value)
            parts.append(f"{safe_name}={safe_value}")
    return "; ".join(parts)


# 站点用于识别"同一台设备"的 Cookie。每次都用全新上下文会重新生成这些值，
# 同一 IP 下频繁出现新设备反而更容易被风控。保存并在新上下文中复用。
DEVICE_COOKIE_NAMES = ("s_v_web_id", "fg_uid", "n_mh", "gfkadpd")
_DEVICE_COOKIE_LOCK = threading.Lock()


def load_device_cookies() -> list[dict]:
    """读取本地保存的设备标识 Cookie。"""
    path = DEVICE_COOKIES_FILE
    with _DEVICE_COOKIE_LOCK:
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
    cookies: list[dict] = []
    for item in data.get("cookies", []):
        name = item.get("name")
        value = item.get("value")
        if name in DEVICE_COOKIE_NAMES and value:
            entry = {"name": name, "value": value}
            for key in ("domain", "path"):
                if item.get(key):
                    entry[key] = item[key]
            cookies.append(entry)
    return cookies


def save_device_cookies(cookies: list[dict]) -> None:
    """把上下文里的设备标识 Cookie 合并并原子落盘，避免多端实例互相覆写。"""
    picked = [
        {k: c[k] for k in ("name", "value", "domain", "path") if k in c}
        for c in cookies
        if c.get("name") in DEVICE_COOKIE_NAMES and c.get("value")
    ]
    if not picked:
        return
    with _DEVICE_COOKIE_LOCK:
        try:
            existing_map: dict[str, dict] = {}
            if DEVICE_COOKIES_FILE.is_file():
                try:
                    prev = json.loads(DEVICE_COOKIES_FILE.read_text(encoding="utf-8"))
                    for item in prev.get("cookies", []):
                        name = item.get("name")
                        if name in DEVICE_COOKIE_NAMES and item.get("value"):
                            existing_map[name] = item
                except Exception:
                    pass
            for item in picked:
                existing_map[item["name"]] = item
            merged = list(existing_map.values())
            DEVICE_COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = DEVICE_COOKIES_FILE.with_suffix(".tmp")
            tmp_path.write_text(
                json.dumps({"cookies": merged}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, DEVICE_COOKIES_FILE)
        except Exception:
            pass


def apply_device_cookies(context) -> None:
    """把已保存的设备标识注入新建的浏览器上下文（失败不影响主流程）。"""
    cookies = load_device_cookies()
    if not cookies:
        return
    try:
        context.add_cookies(cookies)
    except Exception:
        pass


def cleanup_stale_artifacts(max_age_days: int = 7) -> int:
    """清理 Playwright 遗留在系统临时目录的下载/录像文件。

    历史版本未关闭 accept_downloads，浏览器下载的文件会静默落到
    %TEMP%\\playwright-artifacts-*\\ 且永不清理（实测累积过 32GB）。
    现已在 browser_context_kwargs 中关闭下载捕获，此函数负责回收旧残留。

    只处理修改时间超过 max_age_days 的目录，正在运行的上下文不受影响。
    返回清理的目录数。
    """
    root = Path(tempfile.gettempdir())
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    try:
        candidates = list(root.glob("playwright-artifacts-*"))
    except Exception:
        return 0
    for path in candidates:
        try:
            if path.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        except Exception:
            continue
    return removed
