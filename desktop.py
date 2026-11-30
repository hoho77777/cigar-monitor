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
    "url": "",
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


# ---------------- 界面（WebView2）自愈 ----------------
# 背景：显卡驱动异常、远程桌面/虚拟显示器切换显示拓扑时，WebView2 的浏览器/
# 渲染进程会退出，宿主窗口还在但页面变成空白，pywebview 不会自己恢复。
# 这里用「JS 探活 → 重新加载 → 重启进程」三级自救兜住这类白屏。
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
    exe = sys.executable
    # 沿用当前端口，避免重启瞬间端口被旧进程占住、端点地址漂移
    env = dict(os.environ)
    env["CIGARMONITOR_WEB_PORT"] = str(WEB_PORT)
    try:
        # Windows 打包版里 os.execv 不会真正替换进程（老进程不退、父子抢同一端口），
        # 这里改为起一个独立新实例、再立刻退出本进程；新实例会先等端口释放。
        subprocess.Popen(
            [exe], env=env, close_fds=True,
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


def on_show(icon, item):
    w = state["current_window"]
    if w is None:
        return
    try:
        w.restore()
        w.show()
    except Exception as e:
        try:
            w.show()
        except Exception:
            _write_crash("托盘恢复窗口", e)
            return
    # 恢复后顺手查一下界面是否还活着（长时间最小化常见白屏）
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


# Cloudflare 人机验证兜底：复用主窗口的 WebView2/WKWebView 内核，
# 在后台新建一个隐藏窗口加载页面，等挑战通过并出现商品 DOM 后取回 HTML。
BROWSER_FETCH_LOCK = threading.Lock()


def fetch_with_webview(url, timeout=40):
    if not monitor.browser_gui_ready.wait(8):
        return None
    with BROWSER_FETCH_LOCK:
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


def _mark_gui_ready():
    monitor.browser_gui_ready.set()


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
        if not state["hide_notified"]:
            tray_icon.notify("已转入后台继续监控，点击托盘图标可恢复窗口。", "雪茄库存监控")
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
    # macOS 的 WKWebView 线程模型不同，先在 Windows 验证浏览器兜底；
    # Mac 仍走原来的 curl_cffi 路径，等单独验证后再开启。
    if not IS_MAC:
        monitor.browser_fetch_hook = fetch_with_webview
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
    # 界面探活看门狗：白屏（WebView2 进程挂掉）时自动重载/重启进程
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
                              storage_path=WEBVIEW_STORAGE)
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
