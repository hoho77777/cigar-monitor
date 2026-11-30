# -*- coding: utf-8 -*-
"""桌面端入口：后台监控（Flask + APScheduler）与窗口生命周期解耦。

- 点 × 关闭：窗口隐藏、最小化到系统托盘，后台继续监控；
- 窗口消息循环意外终止（如显示子系统异常导致 WebView2 失效）：自动重建窗口，
  后台监控与托盘始终存活、不中断；
- 只有托盘“退出”才真正结束进程。
"""
import ctypes
import json
import os
import socket
import subprocess
import sys
import time
import threading
import traceback
from datetime import datetime

import requests
import webview
import pystray
from PIL import Image

from config import WEB_HOST, WEB_PORT, DATA_DIR, RESOURCE_DIR, IS_MAC
import app as app_module
import monitor
from app import ensure_database, start_scheduler, stop_scheduler, run_flask

# 崩溃与静默退出日志，放在应用数据根目录
CRASH_LOG = os.path.join(os.path.dirname(DATA_DIR), "crash.log")

# WebView2 固定数据目录（关闭隐私模式，避免每次启动用临时目录、状态不保留）
WEBVIEW_STORAGE = os.path.join(os.path.dirname(DATA_DIR), "webview")
os.makedirs(WEBVIEW_STORAGE, exist_ok=True)

state = {
    "allow_close": False,
    "hide_notified": False,
    "current_window": None,   # 当前有效窗口（自管，不依赖 webview.windows）
    "url": "",                # 当前服务地址，重载界面时复用
    "window_since": 0.0,      # 当前窗口创建时刻，给探活留启动宽限
}


# ---------------- 异常落盘 ----------------
def _write_crash(where, exc):
    try:
        with open(CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] {where}\n")
            if exc is not None:
                f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except Exception:
        pass


def _global_excepthook(etype, value, tb):
    try:
        with open(CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] 主线程未捕获异常\n")
            f.write("".join(traceback.format_exception(etype, value, tb)))
    except Exception:
        pass


def _thread_excepthook(args):
    try:
        with open(CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] 线程未捕获异常：{args.thread.name}\n")
            f.write("".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))
    except Exception:
        pass


sys.excepthook = _global_excepthook
threading.excepthook = _thread_excepthook


# ---------------- 界面探活与自愈 ----------------
# 背景：Windows 的 WebView2 渲染进程被显卡驱动、远程桌面/虚拟显示器异常回收时，
# 宿主窗口还在但页面变成空白，pywebview 不会自己恢复；macOS 的 WKWebView 也可能
# 停在同一状态。这里用「JS 探活 → 重新加载 → 重启进程」三级自救兜住这类白屏。
UI_PROBE_JS = (
    "(() => { const el = document.getElementById('app-version');"
    " return el ? String(el.textContent || '') : ''; })()"
)
UI_PROBE_INTERVAL = 30      # 探活周期（秒）
UI_FAIL_THRESHOLD = 3       # 连续失败多少次触发自救
UI_PROBE_TIMEOUT = 8        # 单次探活等待上限（秒），防止浏览器无响应时卡死
UI_RELOAD_WAIT = 10         # 重新加载后等待页面就绪
UI_RESTART_COOLDOWN = 600   # 两次自动重启的最小间隔（秒），环境有毛病时不反复重启
UI_RESTART_FLAG = os.path.join(DATA_DIR, "ui_restart.json")


def _call_with_timeout(fn, timeout):
    """在工作线程里执行调用并限时等待，返回 (是否完成, 结果或异常)。"""
    box = {}

    def runner():
        try:
            box["value"] = fn()
        except Exception as exc:  # 探活需要吞掉任何异常
            box["error"] = exc

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return False, None
    if "error" in box:
        return False, box["error"]
    return True, box.get("value")


def ui_alive(window):
    """页面是否活着：能读到已渲染的版本号即算正常。"""
    ok, val = _call_with_timeout(
        lambda: window.evaluate_js(UI_PROBE_JS), UI_PROBE_TIMEOUT)
    if not ok or not isinstance(val, str):
        return False
    text = val.strip()
    return text.startswith("v") and len(text) > 2


def reload_ui(window):
    ok, _ = _call_with_timeout(
        lambda: window.load_url(state["url"]), UI_PROBE_TIMEOUT + 4)
    if not ok:
        return False
    time.sleep(UI_RELOAD_WAIT)
    return ui_alive(window)


def wait_port_free(port, timeout=12):
    """自动重启时沿用原端口：等上一个进程把监听释放出来再起服务。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind((WEB_HOST, port))
            return True
        except OSError:
            time.sleep(0.3)
        finally:
            probe.close()
    return False


def restart_self(reason):
    """整进程重启；数据都在 SQLite，重启不丢。冷却期内只提示用户、不重复重启。"""
    try:
        last = 0.0
        if os.path.exists(UI_RESTART_FLAG):
            with open(UI_RESTART_FLAG, "r", encoding="utf-8") as f:
                last = float((json.load(f) or {}).get("ts", 0) or 0)
        if time.time() - last < UI_RESTART_COOLDOWN:
            _write_crash(reason + "（10 分钟内已自动重启过，改为提示用户）", None)
            try:
                tray_icon.notify("界面渲染失效，请从托盘退出后重新打开。", "雪茄库存监控")
            except Exception:
                pass
            return
        with open(UI_RESTART_FLAG, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time()}, f)
    except Exception:
        pass

    _write_crash(reason, None)
    try:
        stop_scheduler()
    except Exception:
        pass
    try:
        tray_icon.stop()
    except Exception:
        pass
    time.sleep(0.3)
    # 沿用当前端口，避免重启瞬间端口被旧进程占住、端点地址漂移
    env = dict(os.environ)
    env["CIGARMONITOR_WEB_PORT"] = str(WEB_PORT)
    try:
        if IS_MAC:
            # macOS：直接拉起 .app 里的可执行文件开新实例（新实例先等端口释放）。
            # 不能用 open -n，它不继承当前环境变量，端口会漂。
            subprocess.Popen(
                [sys.executable], env=env, close_fds=True, start_new_session=True)
        else:
            # Windows 打包版里 os.execv 不会真正替换进程，改为起独立新实例再退出。
            subprocess.Popen(
                [sys.executable], env=env, close_fds=True,
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    except Exception as e:
        _write_crash("自动重启进程失败", e)
        return
    time.sleep(0.6)
    os._exit(0)


def ui_watchdog():
    """主窗口探活线程：连续失败 → 重载页面 → 仍失败则重启进程。"""
    fails = 0
    while not state["allow_close"]:
        time.sleep(UI_PROBE_INTERVAL)
        w = state.get("current_window")
        if w is None:
            fails = 0
            continue
        # 新窗口刚创建时页面还没渲染完，留 60 秒启动宽限
        if time.time() - state.get("window_since", 0) < 60:
            continue
        if ui_alive(w):
            fails = 0
            continue
        fails += 1
        _write_crash(f"界面探活失败（连续 {fails}/{UI_FAIL_THRESHOLD} 次）", None)
        if fails < UI_FAIL_THRESHOLD:
            continue
        fails = 0
        _write_crash("界面疑似白屏，尝试重新加载页面", None)
        if reload_ui(w):
            _write_crash("重新加载后界面已恢复", None)
            continue
        restart_self("界面白屏且重新加载无效，自动重启进程")


def on_show_heal(window):
    """从托盘恢复窗口后立刻查一次，白屏当场自救，不等看门狗下一轮。"""
    time.sleep(1.5)
    if ui_alive(window):
        return
    _write_crash("托盘恢复窗口时检测到界面空白，尝试重新加载", None)
    if reload_ui(window):
        _write_crash("托盘恢复后重新加载成功", None)
        return
    restart_self("托盘恢复后界面仍空白，自动重启进程")


# ---------------- 托盘 ----------------
def make_tray_image():
    # 直接使用雪茄图标（assets 已随打包资源一起发布）
    path = os.path.join(RESOURCE_DIR, "assets", "icon-64.png")
    return Image.open(path).convert("RGBA")


def _mac_call(fn):
    """把 AppKit 调用切到主线程；从托盘/窗口事件线程直接调 NSApp 会触发 SIGTRAP。"""
    if not IS_MAC:
        return
    try:
        from PyObjCTools import AppHelper
        AppHelper.callAfter(fn)
        return
    except Exception:
        pass
    try:
        fn()
    except Exception:
        pass


def _set_mac_activation_policy(regular: bool):
    """macOS 上切换 Dock 显示：regular=有 Dock 图标，accessory=仅菜单栏后台运行。"""
    if not IS_MAC:
        return
    def apply():
        try:
            from AppKit import NSApp
            NSApp.setActivationPolicy_(0 if regular else 1)
        except Exception:
            pass
    _mac_call(apply)


def show_main_window():
    """把主窗口从后台恢复到前台，并恢复 Dock 图标。"""
    w = state["current_window"]
    if w is None:
        return
    _set_mac_activation_policy(True)
    try:
        w.show()
    except Exception:
        pass
    try:
        w.restore()
    except Exception:
        pass
    if IS_MAC:
        def activate():
            try:
                from AppKit import NSApp
                NSApp.unhide_(None)
                NSApp.activateIgnoringOtherApps_(True)
            except Exception:
                pass
        _mac_call(activate)


def on_show(icon, item):
    show_main_window()
    # 恢复后顺手查一次界面是否还活着（长时间最小化最容易遇到白屏）
    w = state["current_window"]
    if w is not None:
        threading.Thread(target=on_show_heal, args=(w,), daemon=True).start()


def quit_app():
    """彻底停止调度、托盘、窗口并退出；托盘退出与自动更新共用。"""
    state["allow_close"] = True
    try:
        stop_scheduler()
    except Exception:
        pass
    try:
        tray_icon.stop()
    except Exception:
        pass
    try:
        w = state["current_window"]
        if w is not None:
            w.destroy()
    except Exception:
        pass
    time.sleep(0.5)
    os._exit(0)


def on_quit(icon, item):
    quit_app()


tray_icon = pystray.Icon(
    "CigarMonitor",
    make_tray_image(),
    "雪茄库存监控",
    menu=pystray.Menu(
        pystray.MenuItem("显示主窗口", on_show, default=True),
        pystray.MenuItem("退出", on_quit),
    ),
)


def wait_for_server(url, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.get(url, timeout=1).status_code == 200:
                return True
        except Exception:
            time.sleep(0.4)
    return False


# Cloudflare 人机验证兜底：复用主窗口的 WebView2/WKWebView 内核，
# 在后台新建一个隐藏窗口加载页面，等挑战通过并出现商品 DOM 后取回 HTML。
BROWSER_FETCH_LOCK = threading.Lock()

# WKWebView 默认 UA 不带 Safari 版本，Cloudflare 很容易判成机器人。
# 用真实 Safari UA，能显著降低人机验证停留时间。
MAC_SAFARI_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.6 Safari/605.1.15"
)

_MAC_BROWSER_WINDOW = None


def _install_mac_transparent_patch():
    """让无标题的透明验证窗口在首次显示前就接近全透明且无动画，避免闪一下。"""
    if not IS_MAC:
        return
    try:
        from webview.platforms import cocoa
        original = cocoa.BrowserView.first_show
        if getattr(original, "_cigar_patched", False):
            return

        def first_show(self):
            try:
                if not (self.pywebview_window.title or ""):
                    self.window.setAlphaValue_(0.0)
                    self.window.setAnimationBehavior_(0)
                    self.window.setOpaque_(False)
                    self.window.setIgnoresMouseEvents_(True)
            except Exception:
                pass
            return original(self)

        first_show._cigar_patched = True
        cocoa.BrowserView.first_show = first_show
    except Exception:
        pass


def _get_mac_browser_window():
    global _MAC_BROWSER_WINDOW
    w = _MAC_BROWSER_WINDOW
    if w is not None:
        try:
            if w.native is not None and w in webview.windows:
                return w
        except Exception:
            pass
    w = webview.create_window(
        "", "about:blank", hidden=False, frameless=True, transparent=True,
        shadow=False, width=800, height=600, focus=False,
        on_top=True, background_color="#000000", text_select=True,
    )
    _MAC_BROWSER_WINDOW = w
    return w


def fetch_with_webview(url, timeout=40):
    if not monitor.browser_gui_ready.wait(8):
        return None
    with BROWSER_FETCH_LOCK:
        if IS_MAC:
            # 复用同一个透明验证窗口，避免每次检查都新建窗口闪一下。
            # Cloudflare 有时会把首次导航停在“请稍候…”，单次等待 45 秒也过不去；
            # 这里改为多轮短等待 + 重新导航，实测第 2~4 轮能拿到商品页。
            window = _get_mac_browser_window()
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    window.load_url(url)
                except Exception:
                    return None
                attempt_deadline = min(deadline, time.time() + 15)
                while time.time() < attempt_deadline:
                    time.sleep(1.5)
                    try:
                        ready = window.evaluate_js(
                            "(() => {"
                            " const product = document.querySelector("
                            "'p.stock, .summary, form.cart, .product_title');"
                            " if (!product) return false;"
                            " const t = (document.title || '').toLowerCase();"
                            " if (t.includes('just a moment') || t.includes('请稍候')"
                            " || t.includes('cloudflare')) return false;"
                            " return document.readyState === 'complete';"
                            "})()"
                        )
                        if ready:
                            html = window.evaluate_js("document.documentElement.outerHTML")
                            if html and len(html) > 1000:
                                return html
                    except Exception:
                        pass
            return None

        window = None
        try:
            window = webview.create_window(
                "CigarMonitor 浏览器验证", url,
                hidden=True, width=1100, height=850,
                focus=False, text_select=True,
            )
            deadline = time.time() + timeout
            while time.time() < deadline:
                time.sleep(1.5)
                try:
                    ready = window.evaluate_js(
                        "(() => {"
                        " const product = document.querySelector("
                        "'p.stock, .summary, form.cart, .product_title');"
                        " if (!product) return false;"
                        " const t = (document.title || '').toLowerCase();"
                        " if (t.includes('just a moment') || t.includes('请稍候')"
                        " || t.includes('cloudflare')) return false;"
                        " return document.readyState === 'complete';"
                        "})()"
                    )
                    if ready:
                        html = window.evaluate_js("document.documentElement.outerHTML")
                        if html and len(html) > 1000:
                            return html
                except Exception:
                    pass
            return None
        finally:
            if window is not None:
                try:
                    window.destroy()
                except Exception:
                    pass

def _install_mac_reopen_handler():
    """用自定义 AppDelegate 接管“再次打开已运行应用”的事件。"""
    if not IS_MAC:
        return
    try:
        from webview.platforms import cocoa
        from AppKit import NSApp

        delegate = NSApp.delegate()
        if delegate is not None and getattr(delegate, "_cigar_reopen_subclass", False):
            return

        class CigarAppDelegate(cocoa.BrowserView.AppDelegate):
            def applicationShouldHandleReopen_hasVisibleWindows_(self, app, has_visible_windows):
                show_main_window()
                return True

            def applicationShouldTerminate_(self, app):
                # Cmd+Q / Dock 菜单“退出”走这里，必须放行；关窗口只隐藏不退出。
                state["allow_close"] = True
                try:
                    stop_scheduler()
                except Exception:
                    pass
                try:
                    tray_icon.stop()
                except Exception:
                    pass
                return True

        new_delegate = CigarAppDelegate.alloc().init()
        new_delegate._cigar_reopen_subclass = True
        cocoa.BrowserView._shared_app_delegate = new_delegate
        NSApp.setDelegate_(new_delegate)
    except Exception:
        pass



def _mark_gui_ready():
    monitor.browser_gui_ready.set()
    _install_mac_reopen_handler()
    if IS_MAC:
        # 首次启动时确保主窗口在前台；之后由关闭/托盘逻辑控制。
        threading.Timer(1.0, show_main_window).start()


def _native_alert(message):
    """平台原生模态告警框：Windows 用 MessageBox，macOS 用 AppleScript。"""
    try:
        if IS_MAC:
            safe = message.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e",
                 f'display dialog "{safe}" with title "雪茄库存监控" '
                 'buttons {"好"} default button "好" with icon caution'],
                check=False)
        else:
            ctypes.windll.user32.MessageBoxW(
                0, message, "雪茄库存监控", 0x10)
    except Exception:
        pass


def on_closing():
    # 真正退出时放行；否则隐藏窗口、后台托管
    if state["allow_close"]:
        return True
    w = state["current_window"]
    if w is not None:
        w.hide()
        if IS_MAC:
            # 关键：隐藏窗口后切到 accessory 模式，从 Dock 和 Cmd+Tab 中移除，
            # 只保留右上角菜单栏托盘图标，实现真正的后台挂起。
            def enter_background():
                try:
                    from AppKit import NSApp
                    NSApp.setActivationPolicy_(1)
                    # 不能 NSApp.hide_：会把透明验证窗口一起挂起，
                    # 后台定时检查 alpscigar 时 Cloudflare 会一直停在挑战页。
                except Exception:
                    pass
            _mac_call(enter_background)
        if not state["hide_notified"]:
            tray_icon.notify("已转入后台继续监控，点击菜单栏图标可恢复窗口。", "雪茄库存监控")
            state["hide_notified"] = True
    return False


def push_stock_notification(title, message):
    # 有货时右下角 Windows 系统通知（复用托盘通知通道）
    try:
        tray_icon.notify(message, title)
    except Exception:
        pass


def auto_check_update():
    # 启动后后台检测一次，发现新版本通过系统通知提示（不强制更新）
    import updater
    time.sleep(8)
    try:
        info = updater.check_for_update()
        if info:
            tray_icon.notify(
                f"发现新版本 v{info['latest']}（当前 v{info['current']}），"
                "可在监控列表点击「检查更新」升级。",
                "软件更新")
    except Exception:
        pass


# ---------------- 后台服务监督 ----------------
def flask_supervisor():
    # 本地 Web 服务若异常退出则自动重启，窗口重建期间也持续可用
    while not state["allow_close"]:
        try:
            run_flask()
        except Exception as e:
            _write_crash("本地 Web 服务异常，将重启", e)
            time.sleep(2)


def main():
    _install_mac_transparent_patch()
    monitor.browser_fetch_hook = fetch_with_webview
    monitor.browser_first = IS_MAC
    app_module.system_notify = push_stock_notification
    app_module.update_quit = quit_app
    ensure_database()
    start_scheduler()

    # 自动重启拉起的实例：先等旧进程把端口释放，保证端点地址不漂移
    if os.environ.get("CIGARMONITOR_WEB_PORT"):
        wait_port_free(WEB_PORT)

    server_thread = threading.Thread(target=flask_supervisor, daemon=True)
    server_thread.start()
    threading.Thread(target=auto_check_update, daemon=True).start()

    url = f"http://{WEB_HOST}:{WEB_PORT}/"
    state["url"] = url
    if not wait_for_server(url):
        stop_scheduler()
        _native_alert("本地服务启动失败，请检查安全软件是否拦截。")
        sys.exit(1)

    tray_icon.run_detached()
    # 界面探活看门狗：白屏时自动重载/重启进程
    threading.Thread(target=ui_watchdog, daemon=True).start()

    # 窗口监督循环：意外终止即重建，只有托盘“退出”才结束
    while not state["allow_close"]:
        monitor.browser_gui_ready.clear()
        window = webview.create_window(
            "雪茄库存监控", url,
            width=1280, height=860, min_size=(960, 640),
            text_select=True,
        )
        window.events.closing += on_closing
        state["current_window"] = window
        state["window_since"] = time.time()

        try:
            if IS_MAC:
                # macOS 使用系统 WebKit（cocoa 后端），无需指定 GUI
                webview.start(_mark_gui_ready, private_mode=False,
                              storage_path=WEBVIEW_STORAGE,
                              user_agent=MAC_SAFARI_UA)
            else:
                webview.start(_mark_gui_ready, gui="edgechromium",
                              private_mode=False, storage_path=WEBVIEW_STORAGE)
        except Exception as e:
            _write_crash("桌面窗口启动异常", e)
        finally:
            monitor.browser_gui_ready.clear()

        if state["allow_close"]:
            break

        # 走到这里说明窗口消息循环意外结束（非主动退出），记录后重建
        _write_crash("窗口消息循环意外结束，3 秒后自动重建窗口", None)
        state["current_window"] = None
        time.sleep(3)


if __name__ == "__main__":
    main()
