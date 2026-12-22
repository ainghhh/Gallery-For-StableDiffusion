# -*- coding: utf-8 -*-
"""
Gallery4ComfyUI 独立桌面版 —— 启动器（单窗口）

双击出**一个原生窗口**，里面就是图库。与 ComfyUI 完全独立。

设计要点（都是踩坑换来的）：
  · pywebview 的 start() 只能调一次  → 全程只 start 一次
  · create_window() 必须在主线程     → 主干里只建 1 个窗口
  · 不要在两个窗口之间切换           → 一开始就决定加载「设置页」还是「图库页」
  · 配置框保存后 → 窗口内 reload 到图库，不新建窗口
"""
import os
import sys

# —— 必须先于一切：中文环境下窗口标题 / 路径会乱码 ——
os.environ.setdefault("PYTHONUTF8", "1")
if os.name == "nt":
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass

import json
import threading
import time
import traceback

APP_DIR = os.path.dirname(os.path.abspath(
    sys.executable if getattr(sys, "frozen", False) else __file__))
sys.path.insert(0, os.path.join(APP_DIR, "src"))
sys.path.insert(0, APP_DIR)

LOG_PATH = os.path.join(APP_DIR, "gallery.log")
TITLE = "\u56fe\u5e93 Gallery"          # 图库 Gallery


def log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def _fatal(title, detail):
    log(f"FATAL {title}: {detail}")
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, f"{title}\n\n{detail}",
                                         "\u56fe\u5e93 Gallery", 0x10)
    except Exception:
        pass


def _msgbox(text, title="Gallery4ComfyUI"):
    """原生消息框（不依赖 webview / tkinter）。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x40)
    except Exception:
        try:
            print(text)
        except Exception:
            pass


def activate_existing_window(title_part="Gallery"):
    """把已有的窗口提到前台。找不到就返回 False。

    为什么不用消息框：模态框要用户点"确定"才消失，双击图标启动时
    会莫名其妙停在对话框上；直接切到旧窗口才是正常软件的行为。
    """
    try:
        import ctypes
        from ctypes import wintypes
        u32 = ctypes.windll.user32
        found = []
        EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            try:
                if not u32.IsWindowVisible(hwnd):
                    return True
                n = u32.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                u32.GetWindowTextW(hwnd, buf, n + 1)
                if title_part.lower() in buf.value.lower():
                    found.append(hwnd)
                    return False
            except Exception:
                pass
            return True

        u32.EnumWindows(EnumProc(_cb), 0)
        if not found:
            return False
        hwnd = found[0]
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, 9)          # SW_RESTORE
        u32.SetForegroundWindow(hwnd)
        u32.BringWindowToTop(hwnd)
        return True
    except Exception:
        return False


def acquire_single_instance():
    """命名互斥体：保证同时只有一个实例在跑。

    为什么必须做：
      pywebview 的 WebView2 用同一个用户数据目录（userdata/webview），
      两个进程同时用它 → 后启动的窗口会渲染但**点不动**（假死），
      而且端口会被顶到下一个数字，origin 一变设置就"消失"。

    返回 (ok, handle)：
      ok=False 表示已有实例在跑，调用方应该提示后退出。
      handle 必须活到进程结束（不要丢引用），否则互斥体会被释放。
    """
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.restype = wintypes.HANDLE
        # 互斥体按安装目录区分：正式版与演示副本可同时运行
        try:
            import hashlib
            _tag = hashlib.md5(os.path.abspath(APP_DIR).lower().encode("utf-8")).hexdigest()[:10]
        except Exception:
            _tag = "default"
        _mname = "Local\\Gallery4ComfyUI_SingleInstance_" + _tag
        h = k32.CreateMutexW(None, wintypes.BOOL(True),
                             ctypes.c_wchar_p(_mname))
        ERR_ALREADY_EXISTS = 183
        if k32.GetLastError() == ERR_ALREADY_EXISTS:
            return False, h
        return True, h
    except Exception:
        # 拿不到互斥体（非 Windows / 权限问题）时不阻断启动
        return True, None



def _set_titlebar_dark(dark):
    """用 DWM 设置原生标题栏的深色/浅色（Win10 1809+ / Win11 的 DWMWA_USE_IMMERSIVE_DARK_MODE）。"""
    try:
        import ctypes
        hwnd = None
        # 1) pywebview winforms 后端：BrowserView.instances[uid].Handle (WinForms Form)
        try:
            from webview.platforms import winforms as _wf
            if W.get("win") is not None:
                inst = None
                try:
                    inst = _wf.BrowserView.instances.get(W["win"].uid)
                except Exception:
                    pass
                if inst is None:
                    try:
                        inst = list(_wf.BrowserView.instances.values())[0]
                    except Exception:
                        inst = None
                if inst is not None:
                    hwnd = ctypes.c_void_p(inst.Handle.ToInt64())
        except Exception:
            hwnd = None
        if hwnd is None:
            return False
        v = 1 if dark else 0
        try:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(v)), 4)
        except Exception:
            pass
        try:
            # 边框颜色（Win11：sync with theme 2 = dark / 1 = light）
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 38, ctypes.byref(ctypes.c_int(2 if dark else 1)), 4)
        except Exception:
            pass
        return True
    except Exception as e:
        try:
            log(f"标题栏主题设置失败: {e!r}")
        except Exception:
            pass
        return False


W = {"win": None}


def main():

    # ---- 单实例：两个实例会抢同一个 WebView2 目录，窗口会假死 ----
    _ok, _mutex = acquire_single_instance()
    if not _ok:
        # 优先把已有窗口提到前台；只有找不到窗口时才提示（极少数情况）
        if not activate_existing_window("Gallery"):
            _msgbox("Gallery4ComfyUI 已经在运行了。\n\n"
                    "请切换到已打开的窗口；如果要重启，请先把它关掉。")
        return 0
    log("=" * 62)
    log(f"启动 frozen={bool(getattr(sys,'frozen',False))} python={sys.version.split()[0]}")

    try:
        import webview
    except Exception as e:
        _fatal("缺少界面组件 pywebview", str(e))
        return 1

    import config as CFG
    import server as S

    cfg = CFG.load()
    need_cfg = bool(cfg.get("first_run")) or not cfg.get("comfy_output")

    try:
        srv = S.Server(cfg.get("port") or 0)
        port = srv.start()
        log(f"本地服务已启动 {srv.url}")
    except Exception as e:
        _fatal("启动本地服务失败", f"{e}\n\n{traceback.format_exc()}")
        return 1

    start_url = (srv.url.replace("/gallery4comfyui/", "/gallery4comfyui/setup")
                 if need_cfg else srv.url)
    log(f"首屏 = {'设置页' if need_cfg else '图库'}  {start_url}")


    def _boot():
        time.sleep(1.0)
        try:
            import urllib.request
            urllib.request.urlopen(f"http://127.0.0.1:{port}{S.P}/api/boot",
                                   timeout=15).read()
            log("已触发 /api/boot")
        except Exception as e:
            log(f"boot 失败: {e}")

    # ---------------- JS 接口 ----------------
    class Api:
        # ---- 设置页 ----
        def read_config(self):
            c = CFG.load()
            return {"comfy_output": c.get("comfy_output", ""),
                    "webui_root": c.get("webui_root", ""),
                    "data_dir": c.get("data_dir", "")}

        def check_dir(self, path):
            path = (path or "").strip()
            if not path or not os.path.isdir(path):
                return {"ok": False, "exists": False}
            low = path.replace("/", "\\").lower()
            if low.rstrip("\\").endswith("\\output"):
                kind = "看起来是 ComfyUI 输出目录"
            elif os.path.isdir(os.path.join(path, "outputs")):
                kind = "看起来是 SD WebUI 根目录"
            else:
                kind = "目录存在"
            n = 0
            try:
                for dp, _, fns in os.walk(path):
                    for f in fns:
                        if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp",
                                               ".gif", ".mp4", ".webm")):
                            n += 1
                    if n > 5000:
                        break
                if n:
                    kind += f"（约 {n} 个图片文件）"
            except Exception:
                pass
            return {"ok": True, "exists": True, "kind": kind}

        def pick_dir(self, current):
            try:
                from webview import OPEN_DIALOG
                d = W["win"].create_file_dialog(OPEN_DIALOG, directory=current or None)
                if d:
                    return d if isinstance(d, str) else d[0]
            except Exception as e:
                log(f"pick_dir 失败: {e!r}")
            return ""

        def save(self, comfy, webui, data):
            try:
                c = CFG.load()
                v = (comfy or "").strip()
                import os as _os
                # 用户选的是「ComfyUI 根目录」→ 派生 output；也兼容直接选 output 目录
                if v and _os.path.basename(v.rstrip("\\/")).lower() == "output":
                    c["comfy_root"] = _os.path.dirname(v.rstrip("\\/"))
                    c["comfy_output"] = v
                else:
                    c["comfy_root"] = v
                    c["comfy_output"] = _os.path.join(v, "output") if v else ""
                c["webui_root"] = (webui or "").strip()
                c["data_dir"] = (data or "").strip()
                c["first_run"] = False
                CFG.save(c)
                log(f"配置已保存 comfy={c['comfy_output']!r} webui={c['webui_root']!r}")
                S.install_folder_paths()
                return {"ok": True}
            except Exception as e:
                log(f"保存失败: {e!r}")
                return {"ok": False, "error": str(e)}

        def open_gallery(self):
            """设置完成后在**同一个窗口**里跳到图库。"""
            try:
                W["win"].load_url(srv.url)
                log("窗口已切到图库")
            except Exception as e:
                log(f"切图库失败: {e!r}")
                try:
                    W["win"].evaluate_js(f"location.href={json.dumps(srv.url)}")
                except Exception:
                    pass
            threading.Thread(target=_boot, daemon=True).start()
            return {"ok": True}

        # ---- 图库页 ----

        def set_titlebar_theme(self, dark=False):
            """前端主题切换时调用：设置原生标题栏深色/浅色。"""
            ok = _set_titlebar_dark(bool(dark))
            return {"ok": ok}

        def quit(self):
            log("页面请求退出")
            try:
                W["win"].destroy()
            except Exception:
                os._exit(0)

        def open_settings(self):
            try:
                W["win"].load_url(srv.url.replace("/gallery4comfyui/",
                                                  "/gallery4comfyui/setup"))
                log("窗口已切到设置页")
            except Exception as e:
                log(f"切设置页失败: {e!r}")
            return {"ok": True}

    # ---------------- 建窗口（主线程，仅一次）----------------
    wcfg = cfg.get("window") or {}
    # 窗口图标（标题栏 / 任务栏）
    # 注意：这里必须先给 _ICON 兜底 None，否则"文件存在但赋值语句没走到"时
    # 会出现未定义变量，create_window 直接报 NameError。
    _ICON = None
    try:
        _ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.ico")
        if not os.path.isfile(_ico):
            # PyInstaller 打包后资源在 _MEIPASS 里
            _ico = os.path.join(getattr(sys, "_MEIPASS", ""), "app.ico")
        if os.path.isfile(_ico):
            _ICON = _ico
    except Exception:
        _ICON = None

    # ---- WebView2 用户数据目录（localStorage / cookie / 缓存都在这）----
    def _pick_storage_path():
        cands = []
        cands.append(os.path.join(CFG.APP_DIR, "userdata", "webview"))
        la = os.environ.get("LOCALAPPDATA") or ""
        if la:
            cands.append(os.path.join(la, "Gallery4ComfyUI", "webview"))
        for c in cands:
            try:
                os.makedirs(c, exist_ok=True)
                probe = os.path.join(c, ".w_test")
                with open(probe, "w", encoding="utf-8") as f:
                    f.write("x")
                os.remove(probe)
                return c
            except Exception:
                continue
        return None

    _storage = _pick_storage_path()
    if _storage:
        log(f"WebView 存储目录 = {_storage}")

    win = webview.create_window(
        TITLE, start_url,
        width=int(wcfg.get("w") or 1520),
        height=int(wcfg.get("h") or 960),
        min_size=(940, 620),
        background_color="#14161a",
        js_api=Api(),
    )
    W["win"] = win

    def on_closing():
        try:
            b = getattr(win, "bounds", None)
            if b:
                c = CFG.load()
                c["window"] = {"w": int(b[2]), "h": int(b[3]),
                               "x": int(b[0]), "y": int(b[1]),
                               "maximized": bool(getattr(win, "maximized", False))}
                CFG.save(c)
        except Exception:
            pass
        log("窗口关闭，退出")

    win.events.closing += on_closing

    if not need_cfg:
        threading.Thread(target=_boot, daemon=True).start()

    try:
        # ⚠️ 图标参数属于 webview.start()，**不是** create_window()。
        #    这个版本的 pywebview 里 create_window 不收 icon，
        #    传了会直接 TypeError、进程秒退（实测踩过）。
        _start_kw = {"debug": False, "private_mode": False}
        # 固定存储目录：localStorage 才不会跟着 %APPDATA% 漂
        if _storage:
            _start_kw["storage_path"] = _storage
        if _ICON:
            _start_kw["icon"] = _ICON
        webview.start(**_start_kw)
    except Exception as e:
        log(f"窗口异常: {e}\n{traceback.format_exc()}")
        _fatal("窗口启动失败", str(e))
        return 1

    try:
        srv.stop()
    except Exception:
        pass
    log("已退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
