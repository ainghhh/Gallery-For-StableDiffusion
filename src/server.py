# -*- coding: utf-8 -*-
"""
Gallery4ComfyUI 独立桌面版 —— 本地服务

把 gallery_core 的全部能力用 aiohttp 暴露出来，跑在**独立的后台线程**里。
窗口(pywebview)通过 http://127.0.0.1:<port> 访问 —— 与 ComfyUI 完全无关：
它卡、它吃内存，都影响不到出图。
"""
import asyncio
import concurrent.futures
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading

from aiohttp import web
from types import SimpleNamespace

import config as CFG

APP_DIR = CFG.APP_DIR
_cfg = CFG.load()
# _derive_comfy_output 定义在下方 → 这里不能调（会在 import 时 NameError）
# 在 api_settings / api_settings_save 里调即可


def _track_version():
    """记录 last_version；版本变了就标记 just_updated，前端好提示一次。

    只在"曾经记录过旧版本"时才提示 —— 第一次安装不该弹"已更新"。
    """
    try:
        cur = getattr(CFG, "VERSION", "")
        prev = str(_cfg.get("last_version") or "")
        if prev and cur and prev != cur:
            _cfg["just_updated"] = {"from": prev, "to": cur}
        elif _cfg.get("just_updated"):
            _cfg.pop("just_updated", None)
        if cur and prev != cur:
            cfg2 = CFG.load()
            cfg2["last_version"] = cur
            if _cfg.get("just_updated"):
                cfg2["just_updated"] = _cfg["just_updated"]
            CFG.save(cfg2)
            _cfg["last_version"] = cur
    except Exception:
        pass


_track_version()

# gallery_core 的目录约定（必须在 import 之前设好）
os.environ["GALLERY4_USERDATA"] = os.path.join(APP_DIR, "userdata")
if _cfg.get("data_dir"):
    os.environ["GALLERY4_DATA_DIR"] = _cfg["data_dir"]

sys.path.insert(0, os.path.join(APP_DIR, "src"))
sys.path.insert(0, APP_DIR)

import gallery_core as G  # noqa: E402
import lora_info as LI  # noqa: E402
import prompt_tags as PT  # noqa: E402
import llm_recommend as LR  # noqa: E402

P = "/gallery4comfyui"


def _web_dir():
    """前端页面目录。要能同时适应「源码运行」和「打包后的发布版」。

    ⚠️ 这里踩过一个坑：原来直接写 APP_DIR/src/web，而 APP_DIR 是 exe 所在目录。
    开发机上根目录**碰巧有 src/**（源码就在旁边），所以一直没暴露；
    但发布版只有 exe + _internal，用户打开就是
    「setup.html 缺失」——连主界面都进不去。

    查找顺序：
      1. exe 旁边的 src/web           （源码运行 / 开发时）
      2. _internal/src/web            （PyInstaller 打包后，实际在这儿）
      3. sys._MEIPASS/src/web         （onefile 模式的解包目录）
    """
    cands = []
    cands.append(os.path.join(APP_DIR, "src", "web"))
    cands.append(os.path.join(APP_DIR, "_internal", "src", "web"))
    mp = getattr(sys, "_MEIPASS", "")
    if mp:
        cands.append(os.path.join(mp, "src", "web"))
        cands.append(os.path.join(mp, "web"))
    # server.py 自己所在目录（最可靠：它就在 src/ 里）
    cands.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "web"))
    for c in cands:
        if os.path.isfile(os.path.join(c, "index.html")):
            return c
    return cands[0]


WEB_DIR = _web_dir()


# ---------------------------------------------------------------------------
# folder_paths 替身
# ---------------------------------------------------------------------------
def _derive_comfy_output(cfg):
    """comfy_output 留空 → 用 comfy_root\output；comfy_root 留空 → 用已有 comfy_output 反推根。"""
    root = (cfg.get("comfy_root") or "").strip()
    out = (cfg.get("comfy_output") or "").strip()
    if not out and root:
        out = os.path.join(root, "output")
        cfg["comfy_output"] = out
    if not root and out:
        # 若 out 以 output 结尾，反推根
        if os.path.basename(out.rstrip("\\/")).lower() == "output":
            cfg["comfy_root"] = os.path.dirname(out.rstrip("\\/"))
    return cfg


def _models_dir():
    out = (_cfg.get("comfy_output") or "").rstrip("\\/")
    if os.path.basename(out).lower() == "output":
        cand = os.path.join(os.path.dirname(out), "models")
        if os.path.isdir(cand):
            return cand
    return ""


def install_folder_paths():
    G.folder_paths = SimpleNamespace(
        get_output_directory=lambda: (_cfg.get("comfy_output") or "").strip(),
        models_dir=_models_dir(),
    )


def log(msg):
    """写到软件目录的 gallery.log。定义必须在使用之前。"""
    import time as _t
    try:
        with open(os.path.join(APP_DIR, "gallery.log"), "a", encoding="utf-8") as f:
            f.write(f"[{_t.strftime('%Y-%m-%d %H:%M:%S')}] [server] {msg}\n")
    except Exception:
        pass


def sync_settings_to_core():
    """把 config.json 的 webui_root 同步进 gallery_core 的 userdata/settings.json。

    为什么需要：gallery_core 用 webui_outputs_dir() 找 WebUI 图片，它读的是
    userdata/settings.json；而独立版的目录配置在自己的 config.json。
    两边不通 → WebUI 源永远扫不到（实测：start_scan('webui') 返回"来源目录不可用"）。
    """
    try:
        wr = (_cfg.get("webui_root") or "").strip()
        cur = G.load_settings()
        if cur.get("webui_root") == wr:
            return
        if wr and os.path.isdir(wr):
            G.save_settings(wr)
            log(f"webui_root 已同步给 gallery_core: {wr!r}")
        elif not wr and cur.get("webui_root"):
            G.save_settings("")
            log("webui_root 已清空")
    except Exception as e:
        log(f"sync_settings_to_core 失败: {e!r}")


install_folder_paths()
sync_settings_to_core()


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _int(v, d=None):
    try:
        return int(v) if v not in (None, "") else d
    except Exception:
        return d


def _float(v, d=None):
    try:
        return float(v) if v not in (None, "") else d
    except Exception:
        return d


def _json(o, status=200):
    return web.Response(text=json.dumps(o, ensure_ascii=False),
                        content_type="application/json", status=status)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------
# 稳定端口
#
# 为什么必须固定：页面 origin 是 http://127.0.0.1:<端口>，而 localStorage
# 是按 origin 隔离的。端口一变 = 换了一个全新的空存储桶，
# 用户保存的主题 / 幻灯片+音频设置会全部"消失"（其实是读不到了）。
# ---------------------------------------------------------------------------
_PORT_BASE = 51833          # 固定端口起点
_PORT_TRIES = 200           # 往后最多试这么多个


def _port_usable(p):
    """本地回环上这个端口当前能不能 bind。"""
    try:
        p = int(p)
    except Exception:
        return False
    if not (1024 <= p <= 65535):
        return False
    try:
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", p))
        return True
    except OSError:
        return False


_PORT_WAIT_S = 8.0


def wait_port(preferred, timeout=_PORT_WAIT_S):
    """等首选端口空出来。

    场景：刚点了「重启并更新」，旧进程还在退出中，端口还没释放。
    这时如果立刻换端口，origin 就变了 —— 用户的 localStorage 设置会"消失"。
    所以先等一会儿，通常 1~2 秒内就好了。
    """
    import time as _t
    try:
        preferred = int(preferred or 0)
    except Exception:
        return False
    if not preferred:
        return False
    t0 = _t.time()
    while True:
        if _port_usable(preferred):
            return True
        if (_t.time() - t0) >= timeout:
            return False
        _t.sleep(0.25)


def pick_stable_port(preferred=0):
    """挑一个稳定的端口：优先用上次的，被占用了才换。"""
    try:
        preferred = int(preferred or 0)
    except Exception:
        preferred = 0
    if preferred and _port_usable(preferred):
        return preferred
    for off in range(_PORT_TRIES):
        p = _PORT_BASE + off
        if _port_usable(p):
            return p
    # 整段都被占了（极罕见）：退回系统随机
    return free_port()


def persist_port(port):
    """把实际使用的端口写回 config.json，下次启动复用。"""
    try:
        port = int(port)
    except Exception:
        return
    try:
        cur = CFG.load()
        if int(cur.get("port") or 0) == port:
            return
        cur["port"] = port
        if CFG.save(cur):
            log(f"端口已固定为 {port}（下次启动复用，localStorage 设置才不会丢）")
    except Exception as e:
        try:
            log(f"端口写回 config.json 失败: {e!r}")
        except Exception:
            pass


def _roots():
    out = [(_cfg.get("comfy_output") or "").strip(), (_cfg.get("webui_root") or "").strip()]
    r = []
    for p in out:
        if p and os.path.isdir(p):
            try:
                r.append(os.path.realpath(p))
            except Exception:
                pass
    return r


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
async def page(request):
    fp = os.path.join(WEB_DIR, "index.html")
    if not os.path.isfile(fp):
        return web.Response(text="index.html 缺失", status=500)
    return web.FileResponse(fp, headers={"Cache-Control": "no-store"})


async def setup_page(request):
    fp = os.path.join(WEB_DIR, "setup.html")
    if not os.path.isfile(fp):
        return web.Response(text="setup.html 缺失", status=500)
    return web.FileResponse(fp, headers={"Cache-Control": "no-store"})


async def slide_page(request):
    fp = os.path.join(WEB_DIR, "slide.html")
    if not os.path.isfile(fp):
        return web.Response(text="slide.html 缺失", status=500)
    return web.FileResponse(fp, headers={"Cache-Control": "no-store"})


async def static_file(request):
    """给幻灯片页提供 slide.js / slide_rhythm.js。只允许白名单文件名。"""
    name = os.path.basename(request.match_info.get("name", ""))
    if name not in ("slide.js", "slide_rhythm.js", "slide_audio.js", "icons.js"):
        return web.Response(status=404)
    fp = os.path.join(WEB_DIR, name)
    if not os.path.isfile(fp):
        return web.Response(status=404)
    ctype = "application/javascript" if name.endswith(".js") else "text/plain"
    return web.FileResponse(fp, headers={"Content-Type": ctype,
                                         "Cache-Control": "no-store"})


async def api_config(request):
    """给设置页读当前配置。"""
    c = CFG.load()
    return _json({"comfy_output": c.get("comfy_output", ""),
                  "webui_root": c.get("webui_root", ""),
                  "data_dir": c.get("data_dir", "")})


async def api_check_dir(request):
    """检查目录是否存在（设置页实时校验用）。"""
    try:
        data = await request.json()
        path = (data.get("path") or (data.get("args") or [""])[0] or "").strip()
    except Exception:
        path = ""
    if not path:
        return _json({"ok": False, "error": "空路径"})
    exists = os.path.isdir(path)
    kind = ""
    if exists:
        low = path.replace("/", "\\").lower()
        if low.rstrip("\\").endswith("\\output"):
            kind = "ComfyUI 输出目录"
        elif os.path.isdir(os.path.join(path, "output")):
            kind = "ComfyUI 根目录（含 output/）"
        elif os.path.isdir(os.path.join(path, "outputs")):
            kind = "看起来是 SD WebUI 根目录"
        else:
            kind = "目录存在"
        # 顺便数一下图片数量，确认选对了
        try:
            n = 0
            for dp, _, fns in os.walk(path):
                for f in fns:
                    if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".webm")):
                        n += 1
                if n > 5000:
                    break
            if n:
                kind += f"（约 {n} 个图片文件）"
        except Exception:
            pass
    return _json({"ok": exists, "exists": exists, "kind": kind})


async def api_save_dirs(request):
    """设置页保存目录（HTTP 回退路径，供浏览器调试用）。"""
    try:
        data = await request.json()
        if "args" in data and isinstance(data["args"], list):
            a = data["args"] + ["", "", ""]
            data = {"comfy_output": a[0], "webui_root": a[1], "data_dir": a[2]}
    except Exception:
        data = {}
    c = CFG.load()
    for k in ("comfy_root", "comfy_output", "webui_root", "data_dir"):
        if k in data:
            c[k] = str(data[k] or "").strip()
    # args 回退：a[0] 可能是 comfy_root 或 comfy_output —— 若带 output 后缀按 output，否则按根
    _derive_comfy_output(c)
    c["first_run"] = False
    CFG.save(c)
    globals()["_cfg"] = c
    install_folder_paths()
    sync_settings_to_core()          # ← webui_root 要同步给 gallery_core，否则扫不到 WebUI 图
    return _json({"ok": True})


async def api_boot(request):
    """页面打开时调一次：**增量**刷新（保留缓存、立刻可看图），后台补新增。"""
    # 生成耗时只在 ComfyUI 的运行时历史里（PNG 里没有）；抓不到就算了，绝不影响启动
    try:
        threading.Thread(target=refresh_gen_times, daemon=True,
                         name="gen-times").start()
    except Exception:
        pass
    try:
        started = []
        # 极速模式：只扫当前要看的 comfyui，webui/video 等用户切过去再扫
        # （省掉 webui 26094 条的解析与常驻，是最省内存的一刀）
        try:
            _turbo = bool(G.load_settings().get("turbo"))
        except Exception:
            _turbo = False
        _srcs = ("comfyui",) if _turbo else ("comfyui", "webui")
        # refresh=True：内存/缓存已就绪时也起后台增量扫描，扫完自动替换。
        # 关键：gallery_core 现在会在扫描期间先把磁盘缓存装进内存（ready=True），
        # 所以用户打开就能看到原来的图，不用等扫描结束。
        for src in _srcs:
            try:
                r = G.start_scan(src, refresh=True)
                if r and r.get("ok"):
                    started.append(src)
            except Exception as e:
                log(f"  start_scan({src}) 失败: {e!r}")
        # 视频源单独处理（目录是 output/video）
        out = (_cfg.get("comfy_output") or "").strip()
        vdir = os.path.join(out, "video") if out else ""
        if _turbo:
            pass      # 极速模式：视频源等切到「视频」页再扫
        elif vdir and os.path.isdir(vdir):
            try:
                # refresh=True：和 comfyui/webui 一致，启动时也增量捡新增视频
                G.start_scan("video", refresh=True)
                started.append("video")
            except Exception as e:
                log(f"  start_scan(video) 失败: {e!r}")
        return _json({"ok": True, "started": started, "turbo": _turbo,
                      "comfyui": out, "webui": (_cfg.get("webui_root") or "").strip()})
    except Exception as e:
        return _json({"ok": False, "error": str(e)})


async def api_status(request):
    try:
        return _json({s: G.scan_status(s) for s in ("comfyui", "webui", "video")})
    except Exception as e:
        return _json({"error": str(e)})


async def api_scan(request):
    """强制重建 / 增量刷新某个源。

    注意 gallery_core.start_scan 的签名是 (source, force=False, refresh=False)，
    root/parser/exts 由它自己按 source 解析 —— 不要自己传目录（传了会错位成 force）。
    """
    q = request.query
    src = q.get("source", "comfyui")
    force = q.get("force", "0") == "1"
    refresh = q.get("refresh", "0") == "1"
    try:
        G.start_scan(src, force=force, refresh=refresh or not force)
        return _json({"ok": True})
    except Exception as e:
        return _json({"ok": False, "error": str(e)})


async def api_gallery(request):
    q = request.query
    try:
        r = G.query(
            q.get("source", "comfyui"),
            q=q.get("q", ""), model=q.get("model", ""), sampler=q.get("sampler", ""),
            lora=q.get("lora", ""),
            steps_min=_int(q.get("steps_min")), steps_max=_int(q.get("steps_max")),
            cfg_min=_float(q.get("cfg_min")), cfg_max=_float(q.get("cfg_max")),
            min_w=_int(q.get("min_w")), min_h=_int(q.get("min_h")),
            fav_only=q.get("fav", "0") == "1",
            sort=q.get("sort", "newest"),
            seed=q.get("seed", ""),
            page=_int(q.get("page"), 1),
            # 上限放宽到 50000：幻灯片要一次拿全部（否则只能看前 1000 张）。
            # 条目只是元数据，几 MB JSON 对本地服务无压力；真正吃内存的图片由前端预载窗口控制。
            page_size=min(_int(q.get("page_size"), 60) or 60, 50000),
            tags=q.get("tags", ""),
            artist=q.get("artist", ""),
            artist_min=_int(q.get("artist_min")),
        )
        if isinstance(r, dict) and isinstance(r.get("items"), list):
            attach_gen(r["items"])
        return _json(r)
    except Exception as e:
        return _json({"error": str(e), "items": [], "total": 0, "ready": False})


async def api_image(request):
    src = request.query.get("source", "comfyui")
    rel = request.query.get("file", "")
    try:
        fp = G.image_path(src, rel)
    except Exception:
        fp = None
    if not fp or not os.path.isfile(fp):
        return web.Response(status=404)
    # 防目录穿越
    try:
        real = os.path.realpath(fp)
        roots = _roots()
        if roots and not any(real == r or real.startswith(r + os.sep) for r in roots):
            return web.Response(status=403)
    except Exception:
        return web.Response(status=403)
    ctype, _ = mimetypes.guess_type(fp)
    low = fp.lower()
    if low.endswith(".webm"):
        ctype = "video/webm"
    elif low.endswith(".mp4"):
        ctype = "video/mp4"
    return web.FileResponse(fp, headers={
        "Content-Type": ctype or "application/octet-stream",
        "Cache-Control": "max-age=86400",
    })


# ---------------------------------------------------------------------------
# 缩略图（幻灯片高速播放用）
# ---------------------------------------------------------------------------
# 60 张/秒时如果每次都解原图（2~3 MB），一秒要读 150 MB —— 必爆。
# 这里按需生成缩略图并缓存到磁盘，第二次直接命中。
_THUMB_LOCK = {}
_THUMB_DIR = None


def _thumb_dir():
    global _THUMB_DIR
    if _THUMB_DIR is None:
        d = os.path.join(APP_DIR, "userdata", "thumbs")
        os.makedirs(d, exist_ok=True)
        _THUMB_DIR = d
    return _THUMB_DIR


async def api_thumb(request):
    """按尺寸给缩略图。size=256/384/512。带磁盘缓存。"""
    import hashlib
    src = request.query.get("source", "comfyui")
    rel = request.query.get("file", "")
    try:
        size = int(request.query.get("size", "384"))
    except Exception:
        size = 384
    size = max(96, min(1024, size))
    # square=1：按 object-fit:cover 语义裁成正方形（网格是正方形格子，
    # 以前不裁 → 竖图只有短边 236px，显示要 308px，糊了）
    square = request.query.get("square") == "1"

    try:
        fp = G.image_path(src, rel)
    except Exception:
        fp = None
    if not fp or not os.path.isfile(fp):
        return web.Response(status=404)
    # 防穿越
    try:
        real = os.path.realpath(fp)
        roots = _roots()
        if roots and not any(real == r or real.startswith(r + os.sep) for r in roots):
            return web.Response(status=403)
    except Exception:
        return web.Response(status=403)

    # 视频 / GIF 不走缩略图（要保留动态），直接给原文件
    if fp.lower().endswith((".webm", ".mp4", ".mov", ".mkv", ".avi", ".gif")):
        return await api_image(request)

    # 结尾的 t3 是缩略图生成逻辑的版本号：改过算法就 +1，
    # 这样老缩略图会自动失效重新生成，不会继续吐旧的（比如透明变黑）那张。
    key = hashlib.sha1(f"{real}|{size}|{os.path.getmtime(fp)}|{os.path.getsize(fp)}|t3"
                       f"|{'sq' if square else 'ar'}".encode("utf-8")).hexdigest()
    out = os.path.join(_thumb_dir(), key[:2], key + ".jpg")
    if os.path.isfile(out):
        return web.FileResponse(out, headers={"Content-Type": "image/jpeg",
                                              "Cache-Control": "max-age=604800"})

    import asyncio
    loop = asyncio.get_event_loop()

    def make():
        try:
            from PIL import Image
            os.makedirs(os.path.dirname(out), exist_ok=True)
            im = Image.open(fp)
            im.draft("RGB", (size, size))          # JPEG 快速降采样（只对 JPEG 有效，但不亏）
            # 手机/图库来的 JPEG 可能带 EXIF 旋转标记，不校正会歪
            try:
                from PIL import ImageOps
                im = ImageOps.exif_transpose(im) or im
            except Exception:
                pass
            # 带透明的图（PNG/WebP）直接 convert("RGB") 会把透明区变黑，
            # 垫一层白底再转，缩略图才不会出现黑边/黑块。
            if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
                try:
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[-1])
                    im = bg
                except Exception:
                    im = im.convert("RGB")
            else:
                im = im.convert("RGB")
            if square:
                # cover：取中间正方形再缩（和 CSS object-fit:cover 一致）
                w, h = im.size
                m = min(w, h)
                if w != h:
                    im = im.crop(((w - m) // 2, (h - m) // 2,
                                  (w - m) // 2 + m, (h - m) // 2 + m))
                im = im.resize((size, size), Image.LANCZOS)
            else:
                im.thumbnail((size, size), Image.LANCZOS)
            tmp = out + ".tmp"
            im.save(tmp, "JPEG", quality=84, optimize=False)
            os.replace(tmp, out)
            return True
        except Exception as e:
            log(f"缩略图失败 {rel}: {e!r}")
            return False

    ok = await loop.run_in_executor(_THUMB_POOL, make)
    if not ok:
        # 生成失败就退回原图，别让播放器卡住
        return await api_image(request)
    return web.FileResponse(out, headers={"Content-Type": "image/jpeg",
                                          "Cache-Control": "max-age=604800"})


async def api_slide_meta(request):
    """幻灯片需要的轻量元信息：总数 + 当前源就绪状态。"""
    src = request.query.get("source", "comfyui")
    try:
        st = G.scan_status(src)
        return _json({"source": src, "total": st.get("total", 0),
                      "ready": st.get("ready", False), "busy": st.get("busy", False)})
    except Exception as e:
        return _json({"error": str(e)})


def _wraps(fn, kw=(), post=False, wrap_items=False):
    """把 query 参数按名字转成 fn 的实参。

    用**关键字**调用而非位置：函数签名顺序变了也不会错位。
    空字符串一律不传（否则覆盖函数默认值，比如 page="" 会炸）。
    数值型参数自动转 int（看函数默认值或参数名推断）。

    自保护：只传函数**签名里真的收**的参数。
    （曾经因为多传了 source 给 stats()，整个统计接口直接 500。）
    """
    import inspect as _ins
    try:
        sig = _ins.signature(fn)
        accepts_kwargs = any(p.kind == _ins.Parameter.VAR_KEYWORD
                             for p in sig.parameters.values())
        allowed = set(sig.parameters.keys())
        defaults = {n: p.default for n, p in sig.parameters.items()
                    if p.default is not _ins.Parameter.empty}
    except Exception:
        sig = None
        accepts_kwargs = True
        allowed = set()
        defaults = {}

    def _cast(name, raw):
        if raw == "" or raw is None:
            return None
        d = defaults.get(name)
        if isinstance(d, int) and not isinstance(d, bool):
            try:
                return int(raw)
            except Exception:
                return d
        if isinstance(d, float):
            try:
                return float(raw)
            except Exception:
                return d
        if isinstance(d, bool):
            return str(raw).lower() in ("1", "true", "yes", "on")
        # 默认值不是基本类型时，按参数名猜
        if name in ("page", "page_size", "min_posts", "limit", "artist_min"):
            try:
                return int(raw)
            except Exception:
                return None
        return raw

    async def h(request):
        try:
            if post:
                try:
                    src = await request.json()
                except Exception:
                    src = {}
            else:
                src = request.query
            kwargs = {}
            for k in kw:
                if not accepts_kwargs and k not in allowed:
                    continue                     # 函数不收这个参数，跳过
                v = _cast(k, src.get(k))
                if v is not None:
                    kwargs[k] = v
            result = fn(**kwargs)
            # 有些接口前端按 {items:[...]} 读（模型 / LoRA / 采样器）。
            # 返回裸数组的话 r.items 是 undefined，下拉就永远是空的。
            if wrap_items and isinstance(result, list):
                result = {"items": result}
            return _json(result)
        except Exception as e:
            # 写进日志，别让错误只藏在 JSON 里没人看得见
            try:
                log(f"接口出错 {getattr(fn, '__name__', fn)}: {e!r}")
            except Exception:
                pass
            return _json({"error": str(e)})
    return h


# ---------------------------------------------------------------------------
# 系统音频节拍（WASAPI 回环，Python 侧采集）
# ---------------------------------------------------------------------------
# 为什么不在页面里采：WebView2 遇到 getUserMedia + desktop 回环会
# **杀掉渲染进程**（RESULT_CODE_KILLED_BAD_MESSAGE），且降级麦克风拿的不是
# "耳机里在放的音频"。所以改到 Python 侧抓，前端只订阅节拍事件。
try:
    import audio_beat as _AB
except Exception as _e:                       # noqa: N816
    _AB = None
    log(f"音频节拍模块加载失败：{_e!r}")


async def api_audio_start(request):
    if _AB is None:
        return _json({"ok": False, "error": "音频模块不可用"}, status=500)
    try:
        sens = int(request.query.get("sensitivity") or 5)
    except Exception:
        sens = 5
    loop = asyncio.get_event_loop()

    def go():
        return _AB.ENGINE.start(sensitivity=sens)

    try:
        # run_in_executor 里的异常默认会被 aiohttp 吞成 500，必须自己抓
        ok = await loop.run_in_executor(None, go)
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        log(f"音频启动失败: {e!r}\n{tb}")
        return _json({"ok": False, "error": f"{type(e).__name__}: {e}"}, status=500)
    st = _AB.ENGINE.status()
    if not ok:
        return _json({"ok": False, "error": st.get("error") or "无法开始采集",
                      **st}, status=500)
    return _json({"ok": True, **st})


async def api_audio_stop(request):
    if _AB is None:
        return _json({"ok": False})
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _AB.ENGINE.stop)
    return _json({"ok": True})


async def api_audio_status(request):
    if _AB is None:
        return _json({"running": False, "error": "音频模块不可用"})
    return _json(_AB.ENGINE.status())


async def api_audio_sensitivity(request):
    if _AB is None:
        return _json({"ok": False})
    try:
        v = int(request.query.get("value") or 5)
    except Exception:
        v = 5
    _AB.ENGINE.sensitivity = max(_AB.SENS_MIN, min(_AB.SENS_MAX, v))
    # 顺便支持在同一个接口上切换阈值模式
    m = (request.query.get("mode") or "").strip().lower()
    if m in ("dynamic", "fixed"):
        _AB.ENGINE.thr_mode = m
    return _json({"ok": True, "sensitivity": _AB.ENGINE.sensitivity,
                  "thr_mode": _AB.ENGINE.thr_mode})


async def api_audio_fixed_db(request):
    """固定模式的门槛（绝对 dB）。数值越大 = 门槛越高 = 越难触发。"""
    if _AB is None:
        return _json({"ok": False})
    raw = request.query.get("value")
    if raw is None:
        return _json({"ok": True, "fixed_db": round(_AB.ENGINE.fixed_db, 1),
                      "range": [_AB.FIXED_DB_MIN, _AB.FIXED_DB_MAX]})
    try:
        v = float(raw)
    except Exception:
        return _json({"ok": False, "error": "value 需要是数字（dB）"})
    v = max(_AB.FIXED_DB_MIN, min(_AB.FIXED_DB_MAX, v))
    _AB.ENGINE.fixed_db = v
    return _json({"ok": True, "fixed_db": round(v, 1),
                  "range": [_AB.FIXED_DB_MIN, _AB.FIXED_DB_MAX]})


async def api_audio_thr_mode(request):
    """切换阈值模式：dynamic（跟随基线）/ fixed（绝对 dB）。"""
    if _AB is None:
        return _json({"ok": False})
    m = (request.query.get("mode") or "dynamic").strip().lower()
    if m not in ("dynamic", "fixed"):
        m = "dynamic"
    _AB.ENGINE.thr_mode = m
    # 切换后清掉基线，让判定从新状态起步，避免拿旧基线算新阈值
    _AB.ENGINE._baseline_db = None
    return _json({"ok": True, "thr_mode": m})


async def api_audio_stream(request):
    """SSE：把节拍与电平推给前端。"""
    if _AB is None:
        return web.Response(status=503, text="audio unavailable")
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    })
    await resp.prepare(request)
    q = _AB.ENGINE.subscribe()

    async def sender():
        # 先给一帧状态，让 UI 立刻有东西显示
        first = _AB.ENGINE.status()
        await resp.write(
            f"data: {json.dumps({'type': 'state', **first}, ensure_ascii=False)}\n\n".encode())
        while True:
            try:
                item = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: q.get(timeout=0.5))
            except Exception:
                item = None
            if item is not None:
                try:
                    await resp.write(
                        f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode())
                except Exception:
                    break
            else:
                # 心跳，防代理断流
                try:
                    await resp.write(b": ping\n\n")
                except Exception:
                    break
    try:
        await sender()
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    finally:
        _AB.ENGINE.unsubscribe(q)
    return resp


# ---------------------------------------------------------------------------
# 生成耗时（来自 ComfyUI /history）
#
# PNG 里只有 prompt，没有耗时；耗时只在 ComfyUI 的运行时历史里：
#   messages: [["execution_start", {timestamp}], ["execution_success", {timestamp}]]
# 差值就是这张图的生成时间。outputs 里能拿到输出文件名 → 按文件名建索引。
# ---------------------------------------------------------------------------
# 缩略图专用线程池：**必须限流**。
# 默认 ThreadPoolExecutor 在 24 核机器上是 28 个线程 —— 28 张 PNG 同时解码，
# 每张 4MB 像素缓冲，峰值直接冲到几百 MB（实测峰值提交 1.25GB）。
# 本地 SSD 上 4 个并发已经完全够快，内存峰值能砍掉一大截。
_THUMB_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="thumb")

_GEN_TIMES = {}          # basename -> 毫秒
_GEN_AT = 0.0
_GEN_LOCK = threading.Lock()
_GEN_FILE = os.path.join(APP_DIR, "userdata", "gen_times.json")


def _gen_load():
    """读缓存（上次抓到的结果，跨启动保留）。"""
    global _GEN_TIMES, _GEN_AT
    try:
        if os.path.isfile(_GEN_FILE):
            j = json.loads(open(_GEN_FILE, encoding="utf-8").read())
            m = j.get("map") or {}
            if isinstance(m, dict):
                with _GEN_LOCK:
                    _GEN_TIMES = {str(k): int(v) for k, v in m.items() if v}
                _GEN_AT = float(j.get("at") or 0)
    except Exception:
        pass


def _gen_save():
    try:
        os.makedirs(os.path.dirname(_GEN_FILE), exist_ok=True)
        with _GEN_LOCK:
            payload = {"at": _GEN_AT, "map": dict(_GEN_TIMES)}
        tmp = _GEN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False))
        os.replace(tmp, _GEN_FILE)
    except Exception:
        pass


def _comfy_base():
    """ComfyUI 的地址：config 里的 comfy_api 优先，否则按惯例猜。"""
    u = str(_cfg.get("comfy_api") or "").strip()
    if u:
        return u.rstrip("/")
    return "http://127.0.0.1:8188"


def gen_ms(file):
    """查一张图的生成耗时（毫秒）；没有就返回 None。"""
    if not file:
        return None
    with _GEN_LOCK:
        return _GEN_TIMES.get(os.path.basename(str(file)))


def attach_gen(items):
    """给条目列表补 gen_ms（就地改，返回同一个列表）。"""
    try:
        if not _GEN_TIMES:
            return items
        for it in items or []:
            if isinstance(it, dict) and not it.get("gen_ms"):
                ms = gen_ms(it.get("file"))
                if ms:
                    it["gen_ms"] = ms
    except Exception:
        pass
    return items


def refresh_gen_times(max_items=4000, timeout=8):
    """从 ComfyUI 拉一遍历史，合并进索引。失败就算了，绝不抛。"""
    global _GEN_AT
    import time as _t
    try:
        url = "%s/history?max_items=%d" % (_comfy_base(), int(max_items))
        data, _h = _http_open(url, timeout=timeout, tries=1)
        hist = json.loads(data.decode("utf-8", "replace"))
        if not isinstance(hist, dict):
            return 0
        found = {}
        for _pid, e in hist.items():
            try:
                msgs = ((e.get("status") or {}).get("messages") or [])
                t0 = t1 = None
                for kind, pay in msgs:
                    if kind == "execution_start":
                        t0 = (pay or {}).get("timestamp")
                    elif kind == "execution_success":
                        t1 = (pay or {}).get("timestamp")
                if not t0 or not t1 or t1 < t0:
                    continue
                dur = int(t1 - t0)
                if dur <= 0 or dur > 24 * 3600 * 1000:
                    continue
                for node in (e.get("outputs") or {}).values():
                    for im in (node.get("images") or []):
                        fn = im.get("filename")
                        if fn:
                            found[os.path.basename(str(fn))] = dur
            except Exception:
                continue
        if not found:
            return 0
        with _GEN_LOCK:
            _GEN_TIMES.update(found)
            _GEN_AT = _t.time()
        _gen_save()
        log(f"生成耗时：抓到 {len(found)} 条（累计 {len(_GEN_TIMES)}）")
        return len(found)
    except Exception as e:
        log(f"生成耗时抓取跳过：{e!r}")
        return 0


_gen_load()


# ---------------------------------------------------------------------------
# 更新用的网络工具：代理 + 重试
#
# 为什么值得单独做：国内直连 GitHub 经常是"能连通但很慢/随机断"，
# 一次超时就判失败会让用户永远看不到更新。所以：
#   · 优先用 config.json 里的 update_proxy（如 http://127.0.0.1:7890）
#   · 没有就读 Windows 系统代理（注册表 Internet Settings）
#   · 每个请求最多试 3 次
# ---------------------------------------------------------------------------
def _system_proxy():
    """读 Windows 系统代理（IE/设置里那个）。没有就返回 None。"""
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        try:
            enabled, _ = winreg.QueryValueEx(k, "ProxyEnable")
        except Exception:
            enabled = 0
        try:
            server, _ = winreg.QueryValueEx(k, "ProxyServer")
        except Exception:
            server = ""
        winreg.CloseKey(k)
        if not enabled or not server:
            return None
        # ProxyServer 可能是 "host:port" 或 "http=host:port;https=host:port"
        srv = str(server)
        if "=" in srv:
            parts = dict(p.split("=", 1) for p in srv.split(";") if "=" in p)
            srv = parts.get("https") or parts.get("http") or ""
        srv = srv.strip()
        if not srv:
            return None
        return srv if "://" in srv else "http://" + srv
    except Exception:
        return None


def _update_proxy():
    """本次更新该用的代理：配置优先，其次系统代理。"""
    p = str(_cfg.get("update_proxy") or "").strip()
    if p:
        return p if "://" in p else "http://" + p
    return _system_proxy()


def _http_open(url, headers=None, timeout=15, tries=3, on_chunk=None):
    """GET 一个 URL，带代理与重试。返回 (bytes, headers)。

    on_chunk(bytes_so_far, total) 用于下载进度；不传就一次性读完。
    """
    import time as _t
    import urllib.request as _u
    proxy = _update_proxy()
    handlers = []
    if proxy:
        handlers.append(_u.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.append(_u.ProxyHandler({}))
    opener = _u.build_opener(*handlers)
    hdrs = {"User-Agent": "Gallery4ComfyUI", "Accept": "*/*"}
    hdrs.update(headers or {})

    last = None
    for attempt in range(tries):
        try:
            req = _u.Request(url, headers=hdrs)
            with opener.open(req, timeout=timeout) as r:
                total = 0
                try:
                    total = int(r.headers.get("Content-Length") or 0)
                except Exception:
                    pass
                if on_chunk is None:
                    data = r.read()
                    return data, dict(r.headers)
                buf = bytearray()
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    try:
                        on_chunk(len(buf), total)
                    except Exception:
                        pass
                return bytes(buf), dict(r.headers)
        except Exception as e:
            last = e
            if attempt < tries - 1:
                _t.sleep(1.5 * (attempt + 1))
    raise last


def _prune_backups(keep=3):
    """backups/ 只留最近 keep 份 pre_update_*，别越攒越多。"""
    try:
        bdir = os.path.join(APP_DIR, "backups")
        if not os.path.isdir(bdir):
            return
        files = [f for f in os.listdir(bdir)
                 if f.startswith("pre_update_") and f.lower().endswith(".zip")]
        files.sort(key=lambda f: os.path.getmtime(os.path.join(bdir, f)), reverse=True)
        for f in files[keep:]:
            try:
                os.remove(os.path.join(bdir, f))
            except Exception:
                pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 更新检查（GitHub Releases）
#
# 设计要求：**绝不能影响主功能**
#   · 任何异常都吞掉，只返回 ok=False + 人话错误
#   · 8 秒超时，不阻塞（前端异步调用）
#   · 结果缓存 30 分钟，避免 GitHub 匿名接口限流（60 次/小时）
#   · 只"检查"，不自动下载、不自动替换文件
# ---------------------------------------------------------------------------
_GITHUB_REPO = "ainghhh/Gallery-For-StableDiffusion"
_UPDATE_CACHE = {"at": 0.0, "data": None}
_UPDATE_TTL = 300.0           # 5 分钟（发布新版本后尽快发现；接口失败会自动回退网页源）


def _ver_tuple(v):
    """'v1.3.14' / '1.3.14' / '1.3.14-rc1' → (1,3,14)，不可解析时返回 (0,)"""
    try:
        t = str(v or "").strip().lstrip("vV")
        m = re.match(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", t)
        if not m:
            return (0,)
        return tuple(int(x or 0) for x in m.groups())
    except Exception:
        return (0,)


def _gh_web_release_info():
    """不走 GitHub API 的最新 Release 查询（releases.atom + expanded_assets HTML）。
    用于 API 匿名限流（403）/ 404 / 解析失败时回退；返回结构与 API 响应相近。"""
    import html as _html
    import urllib.parse as _up
    base = "https://github.com/%s" % _GITHUB_REPO
    hdr = {"Accept": "application/atom+xml", "User-Agent": "Gallery4ComfyUI-UpdateCheck"}
    raw, _h = _http_open(base + "/releases.atom", headers=hdr, timeout=12, tries=2)
    xml = raw.decode("utf-8", "replace")
    ents = re.findall(r"<entry>(.*?)</entry>", xml, re.S)
    if not ents:
        raise ValueError("Release feed 为空")
    ent = ents[0]
    m = re.search(r"<id>tag:github\.com,2008:Repository/\d+/([^<]+)</id>", ent)
    tag = _html.unescape(m.group(1)).strip() if m else ""
    if not tag:
        m = re.search(r'href="[^"]*/releases/tag/([^"/]+)"', ent)
        tag = _html.unescape(m.group(1)).strip() if m else ""
    if not tag:
        raise ValueError("Release feed 没返回版本号")
    m = (re.search(r'<link[^>]+rel="alternate"[^>]+href="([^"]+)"', ent)
         or re.search(r'<link[^>]+href="([^"]+)"[^>]+rel="alternate"', ent))
    url = _html.unescape(m.group(1)) if m else (base + "/releases/tag/" + _up.quote(tag))
    m = re.search(r"<updated>([^<]+)</updated>", ent)
    published = m.group(1).strip() if m else ""
    notes = ""
    m = re.search(r"<content[^>]*>(.*?)</content>", ent, re.S)
    if m:
        t = _html.unescape(m.group(1))
        t = re.sub(r"<(?:br|/p|/li|/h[1-6])\b[^>]*>", "\n", t, flags=re.I)
        t = re.sub(r"<[^>]+>", "", t)
        t = _html.unescape(t)
        t = re.sub(r"[ \t]+\n", "\n", t)
        t = re.sub(r"\n{3,}", "\n\n", t).strip()
        notes = t[:4000]
    asset_url, asset_name = "", ""
    try:
        raw2, _h2 = _http_open(
            base + "/releases/expanded_assets/" + _up.quote(tag, safe=""),
            headers={"Accept": "text/html", "User-Agent": "Gallery4ComfyUI-UpdateCheck"},
            timeout=12, tries=2)
        ht = raw2.decode("utf-8", "replace")
        hrefs = re.findall(r'href="([^"]*/releases/download/[^"]+)"', ht)
        zip_href = next((x for x in hrefs if x.lower().split("?")[0].endswith(".zip")), "")
        if zip_href:
            zip_href = _html.unescape(zip_href)
            asset_url = zip_href if zip_href.startswith("http") else "https://github.com" + zip_href
            asset_name = _up.unquote(asset_url.split("?")[0].rsplit("/", 1)[-1])
    except Exception:
        pass
    assets = ([{"name": asset_name, "browser_download_url": asset_url, "size": 0}]
              if asset_url else [])
    return {"tag_name": tag, "html_url": url, "body": notes,
            "published_at": published, "assets": assets}


async def api_update_check(request):
    """检查有没有新版本。永不抛异常。
    API 被匿名限流（403）或 404 时自动回退到网页版 Release 渠道。"""
    import time as _t
    force = (request.query.get("force") or "").lower() in ("1", "true", "yes")
    now = _t.time()
    if (not force and _UPDATE_CACHE["data"] is not None
            and (now - _UPDATE_CACHE["at"]) < _UPDATE_TTL):
        return _json(_UPDATE_CACHE["data"])

    cur = getattr(CFG, "VERSION", "0.0.0")
    out = {"ok": False, "current": cur, "latest": "", "has_update": False,
           "url": "https://github.com/%s/releases" % _GITHUB_REPO,
           "notes": "", "published_at": "", "error": "", "cached": False,
           "source": ""}
    try:
        j = None
        src = "api"
        try:
            gh_headers = {"Accept": "application/vnd.github+json",
                          "User-Agent": "Gallery4ComfyUI-UpdateCheck"}
            try:
                raw, _h = _http_open(
                    "https://api.github.com/repos/%s/releases/latest" % _GITHUB_REPO,
                    headers=gh_headers, timeout=12, tries=3)
                j = json.loads(raw.decode("utf-8", "replace"))
            except Exception as e1:
                if "404" not in str(e1):
                    raise
                raw, _h = _http_open(
                    "https://api.github.com/repos/%s/releases?per_page=10" % _GITHUB_REPO,
                    headers=gh_headers, timeout=12, tries=3)
                arr = json.loads(raw.decode("utf-8", "replace"))
                cand = [x for x in (arr or [])
                        if isinstance(x, dict) and not x.get("draft") and not x.get("prerelease")]
                if not cand:
                    raise ValueError("没有找到正式发布版本")
                j = cand[0]
        except Exception:
            # 匿名 API 限流 403 / 404 / 解析失败：回退到 github.com 网页渠道
            j = _gh_web_release_info()
            src = "web"
        if not isinstance(j, dict):
            raise ValueError("GitHub 返回的不是 JSON 对象")
        latest = str(j.get("tag_name") or "").strip()
        if not latest:
            raise ValueError("GitHub 未返回版本号")
        out["latest"] = latest
        out["url"] = str(j.get("html_url") or out["url"])
        out["notes"] = str(j.get("body") or "")[:4000]
        out["published_at"] = str(j.get("published_at") or "")
        out["has_update"] = _ver_tuple(latest) > _ver_tuple(cur)
        asset_url, asset_size, asset_name = "", 0, ""
        for a in (j.get("assets") or []):
            nm = str(a.get("name") or "")
            if nm.lower().endswith(".zip"):
                asset_url = str(a.get("browser_download_url") or "")
                try:
                    asset_size = int(a.get("size") or 0)
                except Exception:
                    asset_size = 0
                asset_name = nm
                break
        out["asset_url"] = asset_url
        out["asset_size"] = asset_size
        out["asset_name"] = asset_name
        out["can_auto_update"] = bool(asset_url)
        out["source"] = src
        out["ok"] = True
        out["error"] = ""
        _UPDATE_CACHE["data"] = out
        _UPDATE_CACHE["at"] = now
    except Exception as e:
        msg = str(e)
        low = msg.lower()
        if "403" in msg or "rate limit" in low:
            out["error"] = "GitHub 接口限流，稍后再试"
        elif "timed out" in low or "timeout" in low:
            out["error"] = "网络超时"
        elif "urlopen error" in low or "getaddrinfo" in low or "connection" in low:
            px = _update_proxy()
            out["error"] = ("连不上 GitHub（网络或代理问题）"
                            + ("；当前代理：" + px if px else "；没检测到系统代理，可在 config.json 里设 update_proxy"))
        elif "404" in msg:
            out["error"] = "仓库或 Release 不存在"
        else:
            out["error"] = "检查失败：" + msg[:120]
        if _UPDATE_CACHE["data"] is not None:
            cached = dict(_UPDATE_CACHE["data"])
            cached["cached"] = True
            cached["error"] = out["error"]
            return _json(cached)
    return _json(out)


async def api_open_url(request):
    """用系统默认浏览器打开链接。

    安全约束：只允许打开本仓库的 GitHub 页面（严格前缀白名单），
    不接受任意 URL —— 避免被拼出 file:// / 命令行注入之类的东西。
    """
    try:
        u = (request.query.get("url") or "").strip()
        allow = ("https://github.com/ainghhh/Gallery-For-StableDiffusion",)
        if not u.startswith(allow):
            return _json({"ok": False, "error": "不允许的地址"})
        import webbrowser
        webbrowser.open(u)
        return _json({"ok": True})
    except Exception as e:
        return _json({"ok": False, "error": str(e)})


# ---------------------------------------------------------------------------
# 一键更新：下载 → 校验 → 备份 → 生成替换脚本 → 重启
#
# 为什么用外部 .bat 而不是自己替换：Windows 上正在运行的 exe 不能覆盖。
# 所以先写一个批处理，等本进程退出后再替换文件，最后启动新版。
# ---------------------------------------------------------------------------
_UPDATE_STAGING = os.path.join(APP_DIR, "_update_staging")
_UP = {
    "stage": "idle",      # idle / downloading / extracting / backing_up / ready / applying / error
    "percent": 0,
    "message": "",
    "error": "",
    "version": "",
    "backup": "",
    "auto": True,
}
_UP_LOCK = threading.Lock()


def _up_set(**kw):
    with _UP_LOCK:
        _UP.update(kw)


def _safe_extract(zf, dest):
    """解压前逐个校验成员路径，挡住 ../ 越界和绝对路径。"""
    base = os.path.realpath(dest)
    for m in zf.namelist():
        name = m.replace("\\", "/")
        parts = [x for x in name.split("/") if x not in ("", ".")]
        if name.startswith("/") or ".." in parts or (parts and ":" in parts[0]):
            raise ValueError("压缩包含非法路径：" + m)
        target = os.path.realpath(os.path.join(dest, *parts))
        if not (target == base or target.startswith(base + os.sep)):
            raise ValueError("压缩包越界：" + m)
    zf.extractall(dest)


def _backup_userdata(old_ver, new_ver):
    """把不可再生的用户数据打成 zip（收藏在 folders.json，必须保住）。

    故意**不含** userdata/index、userdata/thumbs、userdata/webview ——
    这几个是缓存，体积大且能重建。
    """
    import time as _t
    import zipfile as _zf
    bdir = os.path.join(APP_DIR, "backups")
    os.makedirs(bdir, exist_ok=True)
    stamp = _t.strftime("%Y%m%d_%H%M%S")
    name = "pre_update_%s_to_%s_%s.zip" % (old_ver or "?", new_ver or "?", stamp)
    out = os.path.join(bdir, name)
    with _zf.ZipFile(out, "w", _zf.ZIP_DEFLATED) as z:
        cfgp = os.path.join(APP_DIR, "config.json")
        if os.path.isfile(cfgp):
            z.write(cfgp, "config.json")
        ud = os.path.join(APP_DIR, "userdata")
        if os.path.isdir(ud):
            for f in sorted(os.listdir(ud)):
                p = os.path.join(ud, f)
                if os.path.isfile(p):
                    z.write(p, "userdata/" + f)
        dd = os.path.join(APP_DIR, "data")
        if os.path.isdir(dd):
            for root, _dirs, files in os.walk(dd):
                for f in files:
                    p = os.path.join(root, f)
                    rel = os.path.relpath(p, APP_DIR).replace("\\", "/")
                    try:
                        z.write(p, rel)
                    except Exception:
                        pass
    return out


def _powershell_exe():
    """找 powershell.exe（优先完整路径）。"""
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    p = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if os.path.isfile(p):
        return p
    return "powershell"


def _build_updater_ps1(app_dir, stage, new_ver, pid):
    r"""生成替换脚本（PowerShell 版）。

    为什么不批处理：
      · `tasklist` 在无控制台（DETACHED）下会挂死，等待循环永远不退出
      · 批处理里 `%date%` / `%time%` 还会跟 Python 的 % 格式化打架
    PowerShell 的 Get-Process 不依赖控制台，稳定得多。

    安全边界：
      · 只替换 Gallery4ComfyUI.exe / app.ico / _internal/
      · config.json 用点名复制，绝不被更新包里的空模板覆盖
      · data/ 只做「新增+覆盖」（/E），**从不删除**用户的自定义画师库
      · userdata/（收藏）、backups/ 一条命令都不碰
      · 等不到进程退出（90 秒）就**放弃替换**并拉回旧版，绝不留下半装状态
    """
    src = os.path.join(stage, "Gallery4ComfyUI")
    exe_name = "Gallery4ComfyUI.exe"
    ps1_path = os.path.join(app_dir, "_apply_update.ps1")

    L = r"""$ErrorActionPreference = 'Continue'
$app = $PSScriptRoot
$log = Join-Path $app '_update_run.log'
function L($m) {
    try { Add-Content -Path $log -Value ("[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $m) -Encoding utf8 } catch {}
}
$targetPid = __PID__
$src       = '__SRC__'
$exe       = Join-Path $app '__EXE__'
$stage     = '__STAGE__'

L "updater start (waiting pid=$targetPid)"

# ---- 1) 等旧进程退出（最多 90 秒）----
$deadline = (Get-Date).AddSeconds(90)
while ((Get-Date) -lt $deadline) {
    if (-not (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 400
}
if (Get-Process -Id $targetPid -ErrorAction SilentlyContinue) {
    L "TIMEOUT waiting for process, abort and keep OLD version"
    try { Start-Process -FilePath $exe } catch {}
    exit 1
}
L "app exited, replacing program files"

# ---- 1.5) 先把旧 exe 存一份，出问题可以一键回滚 ----
try {
    if (Test-Path $exe) { Copy-Item $exe ($exe + '.old') -Force }
    L "old exe saved as .old"
} catch { L "WARN could not backup old exe: $_" }

# ---- 2) 替换 _internal（程序目录，可以镜像）----
& robocopy "$src\_internal" "$app\_internal" /MIR /R:3 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
$rc1 = $LASTEXITCODE
L "robocopy _internal exit=$rc1"

# ---- 3) 只点名 exe / ico：config.json 绝不会被覆盖 ----
& robocopy $src $app '__EXE__' app.ico /R:3 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
$rc2 = $LASTEXITCODE
L "robocopy exe exit=$rc2"

# ---- 4) data 只增不删（保留用户的自定义画师库）----
if (Test-Path "$src\data") {
    & robocopy "$src\data" "$app\data" /E /R:3 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
    $rc3 = $LASTEXITCODE
    L "robocopy data exit=$rc3"
}

if ($rc1 -ge 8 -or $rc2 -ge 8) {
    L "ERROR copy failed, restart OLD version"
    try { Start-Process -FilePath $exe } catch {}
    exit 1
}

# ---- 5) 启动新版 + 清理 ----
L "starting new version __VER__"
Start-Sleep -Milliseconds 400
try { Start-Process -FilePath $exe } catch { L "ERROR start failed: $_" }
Start-Sleep -Seconds 2
try { Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue } catch {}
L "updater done"
try { Remove-Item $PSCommandPath -Force -ErrorAction SilentlyContinue } catch {}
"""

    L = (L.replace("__PID__", str(int(pid)))
          .replace("__SRC__", src)
          .replace("__EXE__", exe_name)
          .replace("__STAGE__", stage)
          .replace("__VER__", str(new_ver or "")))
    # utf-8-sig：PowerShell 5.1 读无 BOM 的 UTF-8 会按 ANSI 解
    with open(ps1_path, "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write(L)
    return ps1_path


def _do_update(url, new_ver, old_ver, expect_size=0):
    """后台执行：下载 → 校验 → 解压 → 备份。全部成功才置 ready。"""
    import urllib.request
    import zipfile as _zf
    stage_dir = _UPDATE_STAGING
    try:
        # 清理上次残留
        if os.path.isdir(stage_dir):
            import shutil as _sh
            _sh.rmtree(stage_dir, ignore_errors=True)
        os.makedirs(stage_dir, exist_ok=True)

        _up_set(stage="downloading", percent=0, message="正在下载更新包…", error="")
        dl = os.path.join(stage_dir, "download.zip")

        def _prog(sofar, total):
            if total:
                pct = min(99, int(sofar * 100 / total))
                _up_set(percent=pct, message="正在下载… %d%%" % pct)
            else:
                _up_set(percent=min(95, sofar // (400 * 1024)),
                        message="正在下载… %.1f MB" % (sofar / 1048576.0))

        data, _hdrs = _http_open(url, timeout=60, tries=3, on_chunk=_prog)
        with open(dl, "wb") as f:
            f.write(data)
        got = len(data)
        if got < 1024:
            raise ValueError("下载内容过小（%d 字节），可能网络异常" % got)
        if expect_size and got != expect_size:
            # 大小不符通常是代理/镜像返回了错误页，宁可停下也不装半个包
            raise ValueError("下载大小不符（期望 %d，实际 %d）" % (expect_size, got))

        _up_set(stage="extracting", percent=0, message="正在校验并解压…")
        with _zf.ZipFile(dl) as z:
            bad = z.testzip()
            if bad:
                raise ValueError("压缩包损坏（%s）" % bad)
            _safe_extract(z, stage_dir)
        try:
            os.remove(dl)
        except Exception:
            pass

        # 结构校验：必须真的有 exe 和 _internal
        exe_in = os.path.join(stage_dir, "Gallery4ComfyUI", "Gallery4ComfyUI.exe")
        if not os.path.isfile(exe_in):
            raise ValueError("更新包结构不对：没找到 Gallery4ComfyUI.exe")
        if not os.path.isdir(os.path.join(stage_dir, "Gallery4ComfyUI", "_internal")):
            raise ValueError("更新包结构不对：没找到 _internal 目录")

        _up_set(stage="backing_up", percent=0, message="正在备份你的收藏和配置…")
        bk = _backup_userdata(old_ver, new_ver)
        _prune_backups(3)

        _up_set(stage="ready", percent=100,
                message="更新包已就绪，点击「重启并更新」完成",
                version=new_ver, backup=bk, error="")
    except Exception as e:
        import traceback
        log("一键更新失败: %r\n%s" % (e, traceback.format_exc()))
        _up_set(stage="error", percent=0,
                message="", error=str(e)[:300], auto=False)


async def api_update_apply(request):
    """开始下载更新包（后台）。不会自动重启。"""
    try:
        if _UP["stage"] in ("downloading", "extracting", "backing_up"):
            return _json({"ok": True, "stage": _UP["stage"]})
        info = _UPDATE_CACHE["data"]
        if not info or not info.get("asset_url"):
            # 没有缓存就现查一次
            fake = await api_update_check(SimpleNamespace(query={"force": "1"}))
            info = _UPDATE_CACHE["data"] or {}
        if not info.get("asset_url"):
            return _json({"ok": False, "error": "没找到可下载的发布包，请手动下载",
                          "url": info.get("url") or ""})
        if not info.get("has_update"):
            return _json({"ok": False, "error": "当前已是最新版本"})
        _up_set(stage="downloading", percent=0, message="准备下载…",
                error="", version=info.get("latest", ""), auto=True)
        threading.Thread(
            target=_do_update,
            args=(info["asset_url"], info.get("latest", ""), info.get("current", ""),
                  int(info.get("asset_size") or 0)),
            daemon=True, name="gallery-update").start()
        return _json({"ok": True, "stage": "downloading"})
    except Exception as e:
        log("api_update_apply 出错: %r" % (e,))
        return _json({"ok": False, "error": str(e)[:200]})


async def api_update_progress(request):
    with _UP_LOCK:
        return _json(dict(_UP))


async def api_update_rollback(request):
    """把 Gallery4ComfyUI.exe.old 换回来并重启。

    用在哪里：新版万一有问题（比如启动就崩），用户还能回到上一版。
    旧 exe 是更新时自动留下的；_internal 不回滚（换回去一般也够用）。
    """
    try:
        old = os.path.join(APP_DIR, "Gallery4ComfyUI.exe.old")
        if not os.path.isfile(old):
            return _json({"ok": False, "error": "没有可回滚的旧版本"})
        ps1 = os.path.join(APP_DIR, "_rollback.ps1")
        exe_name = "Gallery4ComfyUI.exe"
        L = r"""$ErrorActionPreference = 'Continue'
$app = $PSScriptRoot
$log = Join-Path $app '_update_run.log'
function L($m) { try { Add-Content -Path $log -Value ("[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $m) -Encoding utf8 } catch {} }
$pid0 = __PID__
$exe  = Join-Path $app '__EXE__'
$old  = $exe + '.old'
L "rollback start (waiting pid=$pid0)"
$deadline = (Get-Date).AddSeconds(90)
while ((Get-Date) -lt $deadline) {
    if (-not (Get-Process -Id $pid0 -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 400
}
if (Get-Process -Id $pid0 -ErrorAction SilentlyContinue) { L "rollback TIMEOUT"; exit 1 }
try { Copy-Item $old $exe -Force; L "rolled back exe" } catch { L "rollback copy failed: $_"; exit 1 }
Start-Sleep -Milliseconds 400
try { Start-Process -FilePath $exe } catch { L "rollback start failed: $_" }
L "rollback done"
try { Remove-Item $PSCommandPath -Force -ErrorAction SilentlyContinue } catch {}
""".replace("__PID__", str(os.getpid())).replace("__EXE__", exe_name)
        with open(ps1, "w", encoding="utf-8-sig", newline="\r\n") as f:
            f.write(L)
        subprocess.Popen(
            [_powershell_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-File", ps1],
            cwd=APP_DIR,
            creationflags=0x08000000 | 0x00000200,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, close_fds=True)
        threading.Timer(0.8, lambda: os._exit(0)).start()
        return _json({"ok": True})
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})


async def api_update_restart(request):
    """写替换脚本 → 脱离父进程启动 → 本进程退出。"""
    try:
        if _UP["stage"] != "ready":
            return _json({"ok": False, "error": "更新包还没准备好"})
        app_dir = APP_DIR
        exe = os.path.join(app_dir, "Gallery4ComfyUI.exe")
        ps1 = _build_updater_ps1(app_dir, _UPDATE_STAGING,
                                 _UP.get("version", ""), os.getpid())
        _up_set(stage="applying", percent=100, message="正在重启并替换文件…")
        log("开始应用更新：%s" % ps1)
        # 千万不要用 DETACHED_PROCESS(0x8)：实测会让子进程直接不干活。
        # 用 CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP：无窗口、且独立于本进程。
        subprocess.Popen(
            [_powershell_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-File", ps1],
            cwd=app_dir,
            creationflags=0x08000000 | 0x00000200,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, close_fds=True)
        threading.Timer(0.8, lambda: os._exit(0)).start()
        return _json({"ok": True})
    except Exception as e:
        log("api_update_restart 出错: %r" % (e,))
        _up_set(stage="ready", error=str(e)[:200])
        return _json({"ok": False, "error": str(e)[:200]})


def _mem_report(detail=False):
    """内存诊断：进程占用 + Python 对象按类型统计 + 大缓存规模。

    用来回答"这一 GB 到底是什么"。detail=True 时做 gc 扫描（几百毫秒）。
    """
    import gc
    import sys
    out = {}
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        # ⚠️ 必须声明 argtypes/restype：不声明的话 64 位 HANDLE 会按 32 位传，
        #    句柄出错 → 函数静默返回全 0（我第一版就是这么踩的）。
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        h = k32.GetCurrentProcess()
        psapi = ctypes.WinDLL("psapi")
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE,
                                               ctypes.POINTER(PMC),
                                               wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        ok = psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb)
        if not ok:
            raise OSError(ctypes.get_last_error(), "GetProcessMemoryInfo 失败")
        out["mem"] = {
            "ws_mb": round(pmc.WorkingSetSize / 1048576, 1),
            "peak_ws_mb": round(pmc.PeakWorkingSetSize / 1048576, 1),
            "commit_mb": round(pmc.PagefileUsage / 1048576, 1),
            "peak_commit_mb": round(pmc.PeakPagefileUsage / 1048576, 1),
        }
    except Exception as e:
        out["mem_error"] = str(e)[:120]

    try:
        # ⚠️ 这里**不能**调 G.get_index()：它会把磁盘缓存读进内存，
        #    诊断接口自己就会把 webui 那 26094 条加载起来（实测把省下的 50MB 又吃回去了）。
        #    只用 scan_status 报「已经加载了多少」。
        sizes = {}
        for src in ("comfyui", "webui", "video"):
            try:
                st = G.scan_status(src)
                sizes[src] = int(st.get("total") or 0) if st.get("ready") else 0
            except Exception:
                sizes[src] = 0
        out["index_items"] = sizes
        try:
            out["loaded_by"] = dict(getattr(G, "_LOADED_BY", {}) or {})
        except Exception:
            pass
        out["gen_times"] = len(_GEN_TIMES)
        out["threads"] = threading.active_count()
    except Exception:
        pass

    if detail:
        try:
            objs = gc.get_objects()
            agg = {}
            for o in objs:
                tn = type(o).__name__
                try:
                    sz = sys.getsizeof(o)
                except Exception:
                    continue
                a = agg.get(tn)
                if a is None:
                    agg[tn] = [1, sz]
                else:
                    a[0] += 1
                    a[1] += sz
            top = sorted(agg.items(), key=lambda kv: -kv[1][1])[:15]
            out["objects"] = [{"type": k, "count": v[0],
                               "mb": round(v[1] / 1048576, 2)} for k, v in top]
            out["gc_total_objects"] = len(objs)
            out["gc_shallow_mb"] = round(sum(v[1] for v in agg.values()) / 1048576, 1)
        except Exception as e:
            out["objects_error"] = str(e)[:120]
    return out


# ---------------------------------------------------------------------------
# LoRA 资料接口（实现都在 lora_info.py，这里只是薄壳）
# ---------------------------------------------------------------------------
def _lora_roots_for_li():
    roots = []
    try:
        roots.extend(G._lora_roots("comfyui") or [])
    except Exception:
        pass
    for key in ("comfy_lora_dir", "lora_dir"):
        v = str(_cfg.get(key) or "").strip()
        if v:
            roots.append(v)
    out, seen = [], set()
    for r in roots:
        if r and os.path.isdir(r):
            k = os.path.normcase(os.path.abspath(r))
            if k not in seen:
                seen.add(k)
                out.append(r)
    return out


def _lora_comfy_base():
    u = str(_cfg.get("comfy_api") or "").strip()
    if u:
        return u.rstrip("/")
    po = str(_cfg.get("comfy_port") or "").strip()
    if po:
        return "http://127.0.0.1:" + po
    return "http://127.0.0.1:8188"


def lora_init():
    """把 server 的能力注入 lora_info（必须在处理请求前调用一次）。"""
    LI.configure(
        roots_fn=_lora_roots_for_li,
        http_open=_http_open,
        preview_dir=os.path.join(APP_DIR, "userdata", "lora_preview"),
        comfy_base=_lora_comfy_base,
        log=log,
    )


async def api_lora_list(request):
    try:
        force = request.query.get("force") == "1"
        items = await asyncio.get_event_loop().run_in_executor(None, LI.listing, force)
        return _json({"ok": True, "items": items, "total": len(items)})
    except Exception as e:
        return _json({"ok": False, "items": [], "error": str(e)[:200]})


async def api_lora_info(request):
    try:
        names = request.query.getall("name", []) or []
        if not names:
            raw = request.query.get("names", "")
            names = [x for x in raw.split("|") if x.strip()]
        out = [v for v in (LI.one(n) for n in names[:20]) if v]
        return _json({"ok": True, "items": out})
    except Exception as e:
        return _json({"ok": False, "items": [], "error": str(e)[:200]})


async def api_lora_preview(request):
    """预览图代理：Civitai 图床 + WeiLin 插件接口，抓一次落盘缓存。"""
    url = str(request.query.get("u") or "").strip()
    if not url:
        return web.Response(status=400)
    try:
        loop = asyncio.get_event_loop()
        path = await loop.run_in_executor(None, LI.fetch_preview, url)
        if path and os.path.isfile(path):
            return web.FileResponse(path, headers={
                "Content-Type": "image/jpeg", "Cache-Control": "max-age=604800"})
        return web.Response(status=502)
    except Exception as e:
        log(f"LoRA 预览图失败 {url[:60]}: {e!r}")
        return web.Response(status=502)


# ---------------------------------------------------------------------------
# 提示词标签库（实现都在 prompt_tags.py）
# ---------------------------------------------------------------------------
def prompt_tags_init():
    """把 app 的路径注入 prompt_tags。"""
    try:
        wl = ""
        cfg_wl = str(_cfg.get("weilin_dir") or "").strip()
        if cfg_wl and os.path.isdir(cfg_wl):
            wl = cfg_wl
        else:
            # 从 comfyui 输出目录反推 custom_nodes/weilin-comfyui-prompt-all-in-one
            out = str(_cfg.get("comfy_output") or "").strip()
            if out:
                cand = os.path.join(os.path.dirname(out), "custom_nodes",
                                    "weilin-comfyui-prompt-all-in-one")
                if os.path.isdir(cand):
                    wl = cand
        PT.configure(app_dir=APP_DIR, weilin_dir=wl)
        return wl
    except Exception as e:
        log(f"prompt_tags_init 失败: {e!r}")
        return ""


async def api_prompt_categories(request):
    try:
        return _json(PT.list_categories())
    except Exception as e:
        return _json({"categories": [], "error": str(e)[:200]})


async def api_prompt_tags(request):
    try:
        q = request.query
        return _json(PT.list_tags(
            cat=q.get("cat") or None,
            group=q.get("group") or None,
            sub=q.get("sub") or None,
            q=q.get("q", ""),
            page=int(q.get("page", "1") or 1),
            page_size=int(q.get("page_size", "60") or 60),
            sort=q.get("sort", "count"),
            src=q.get("src") or None,
            has_image=q.get("has_image") == "1",
            series=q.get("series") or None,
            media=q.get("media") or None,
            user_parent=q.get("user_parent", None),
        ))
    except Exception as e:
        return _json({"items": [], "total": 0, "error": str(e)[:200]})


async def api_prompt_tags_release(request):
    try:
        return _json(PT.release())
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})





# ── 用户自定义（大类/小类/tag/收藏/提示词库）────────────────────────────
async def api_user_custom(request):
    try:
        return _json({"ok": True, "data": PT.user_custom()})
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})

async def api_user_element_fav(request):
    try:
        d = await request.json()
        act = (d.get("action") or "add").strip()
        if act == "del":
            r = PT.uc_del_element_fav(str(d.get("id") or "").strip())
        else:
            r = PT.uc_add_element_fav((d.get("parent") or "").strip(), d.get("name") or "", d.get("prompt") or "", d.get("description") or "")
        r["custom"] = PT.user_custom()
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})


async def api_user_cat(request):
    try:
        d = await request.json()
        act = (d.get("action") or "add").strip()
        if act == "del":
            r = PT.uc_del_cat((d.get("name") or "").strip())
        else:
            r = PT.uc_add_cat((d.get("name") or "").strip())
        r["custom"] = PT.user_custom()
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})

async def api_user_group(request):
    try:
        d = await request.json()
        act = (d.get("action") or "add").strip()
        cat = (d.get("cat") or "").strip()
        grp = (d.get("group") or "").strip()
        if act == "del":
            r = PT.uc_del_group(cat, grp)
        else:
            r = PT.uc_add_group(cat, grp)
        r["custom"] = PT.user_custom()
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})

async def api_user_tag(request):
    try:
        d = await request.json()
        act = (d.get("action") or "add").strip()
        if act == "del":
            r = PT.uc_del_tag((d.get("name") or "").strip())
        else:
            parent = (d.get("parent") or "").strip()
            # 兼容旧字段 cat/group（转成 parent id）
            if not parent:
                cat = (d.get("cat") or "").strip()
                grp = (d.get("group") or "").strip()
                if cat or grp:
                    uc = PT.user_custom()
                    for n in uc.get("nodes") or []:
                        if n.get("name") == (grp or cat):
                            parent = n.get("id") or ""
                            break
            _nm = (d.get("name") or "").strip()
            _zh = (d.get("zh") or "").strip()
            if _nm and not _zh:
                # 中文留空 → 后台自动生成（单 tag 翻译 / 长串总结）
                try:
                    _cfg = LR.load_llm_cfg()
                    if _cfg.get("key"):
                        _sys = ("You are a naming assistant for Danbooru-style image prompt tags. "
                                "Given an English tag or a comma-separated tag string, produce ONE "
                                "short Simplified-Chinese title (2-12 chars, no quotes). "
                                "If the input is a long tag string / description, SUMMARISE it into "
                                "a concise Chinese phrase. Output ONLY the Chinese text — no punctuation.")
                        _out = await _run_llm(LR.call_chat, _cfg, _sys, "Tags: " + _nm, 64)
                        _out = (_out or "").strip().strip('"').strip("'").splitlines()
                        _zh = _out[0].strip() if _out else ""
                        if _zh:
                            _zh = _zh[:24]
                except Exception:
                    _zh = ""
            r = PT.uc_add_tag(_nm, _zh, parent)
            if _zh:
                r["zh"] = _zh
        r["custom"] = PT.user_custom()
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})

async def api_user_fav(request):
    try:
        d = await request.json()
        r = PT.uc_toggle_fav((d.get("name") or "").strip())
        r["custom"] = PT.user_custom()
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})

async def api_user_prompt(request):
    try:
        d = await request.json()
        act = (d.get("action") or "add").strip()
        if act == "del":
            r = PT.uc_del_prompt(int(d.get("index") or 0))
        else:
            _ti = (d.get("title") or "").strip()
            _tx = (d.get("text") or "").strip()
            if not _ti and _tx:
                # 标题留空 → 用 LLM 给提示词起个短标题
                try:
                    _cfg = LR.load_llm_cfg()
                    if _cfg.get("key"):
                        _sys = ("You name AI image prompts. Read the prompt and return ONE short "
                                "Simplified-Chinese title (2-10 chars, no quotes, no punctuation). "
                                "US-ASCII/English prompt → 中文标题。只输出标题文字。")
                        _out = await _run_llm(LR.call_chat, _cfg, _sys,
                                              "Prompt: " + _tx[:1500], 32)
                        _ti = (_out or "").strip().strip('"').strip("'").splitlines()
                        _ti = _ti[0].strip() if _ti else ""
                        if _ti:
                            _ti = _ti[:24]
                except Exception:
                    _ti = ""
            r = PT.uc_add_prompt(_ti, _tx, (d.get("parent") or "").strip())
        r["custom"] = PT.user_custom()
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})



def _run_llm(fn, *args, **kwargs):
    """在线程池里跑同步 LLM 调用，避免阻塞 aiohttp 事件循环。"""
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except Exception:
        return fn(*args, **kwargs)
    return loop.run_in_executor(None, lambda: fn(*args, **kwargs))


async def api_user_catrename(request):
    """官方大类重命名：{old, new} → cat_renames 映射（new 空 = 恢复原名）"""
    try:
        d = await request.json()
        r = PT.uc_rename_cat((d.get("old") or "").strip(), (d.get("new") or "").strip())
        r["custom"] = PT.user_custom()
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})


async def api_user_node(request):
    """用户树节点：add / del / rename / move"""
    try:
        d = await request.json()
        act = (d.get("action") or "add").strip()
        if act == "del":
            r = PT.uc_del_node((d.get("id") or "").strip())
        elif act == "rename":
            r = PT.uc_rename_node((d.get("id") or "").strip(), (d.get("name") or "").strip())
        elif act == "move":
            r = PT.uc_move_node((d.get("id") or "").strip(),
                                (d.get("parent") or "").strip(),
                                (d.get("before") or "").strip())
        else:
            r = PT.uc_add_node((d.get("name") or "").strip(),
                               (d.get("parent") or "").strip())
        r["custom"] = PT.user_custom()
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})


async def api_llm_name_tag(request):
    """AI 给一段英文 tag 串起中文名（长串就是总结）。"""
    try:
        d = await request.json()
        text = (d.get("text") or "").strip()
        if not text:
            return _json({"ok": False, "error": "内容空"})
        cfg = LR.load_llm_cfg()
        if not cfg.get("key"):
            return _json({"ok": False, "error": "未配置 API key"})
        sys_msg = ("You are a naming assistant for Danbooru-style image prompt tags. "
                   "Given an English tag or a comma-separated tag string, produce ONE "
                   "short Simplified-Chinese title (2-12 chars, no quotes). "
                   "If the input is a long tag string / description, SUMMARISE it into "
                   "a concise Chinese phrase. Output ONLY the Chinese text — no punctuation.")
        user_msg = "Tags: " + text
        content = await _run_llm(LR.call_chat, cfg, sys_msg, user_msg, 64)
        name = (content or "").strip().strip('"').strip("'").splitlines()
        name = name[0].strip() if name else ""
        if not name:
            return _json({"ok": False, "error": "AI 没给出名字"})
        return _json({"ok": True, "name": name[:24]})
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})



async def api_llm_recommend(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        ctx = {
            "cat": data.get("cat") or "",
            "group": data.get("group") or "",
            "sub": data.get("sub") or "",
            "series": data.get("series") or "",
            "media": data.get("media") or "",
        }
        excl = data.get("exclude") or []
        if isinstance(excl, str):
            excl = [x.strip() for x in excl.split(",") if x.strip()]
        _scope = data.get("scope")
        if not isinstance(_scope, dict):
            _scope = None
        r = await _run_llm(LR.recommend,
            selected=data.get("selected", ""),
            negative=data.get("negative", ""),
            count=int(data.get("count", 24) or 24),
            ctx=ctx,
            exclude=excl,
            extra_requirement=data.get("extra_requirement", ""),
            scope=_scope,
        )
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200], "items": []})


async def api_llm_config(request):
    """GET 返回 llm 配置状态（不暴露 key 全文）。"""
    try:
        cfg = LR.load_llm_cfg()
        has = bool(cfg.get("key"))
        key = cfg.get("key") or ""
        masked = (key[:6] + "…" + key[-3:]) if len(key) > 12 else ("***" if has else "")
        return _json({"ok": True, "configured": has, "key_masked": masked,
                      "base_url": cfg.get("base_url"), "model": cfg.get("model"),
                      "mode": cfg.get("mode") or "click",
                      "provider": cfg.get("provider") or "custom",
                      "reasoning": cfg.get("reasoning") or "off"})
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})


async def api_llm_config_save(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        r = LR.save_llm_cfg(
            key=data.get("key") if "key" in data and data.get("key") != "" else None,
            base_url=data.get("base_url"),
            model=data.get("model"),
            mode=data.get("mode"),
            provider=data.get("provider"),
            reasoning=data.get("reasoning"),
        )
        cur = LR.load_llm_cfg()
        return _json({"ok": bool(r.get("ok", True)), "configured": bool(cur.get("key")),
                      "base_url": cur.get("base_url"), "model": cur.get("model"),
                      "mode": cur.get("mode") or "click",
                      "provider": cur.get("provider") or "custom",
                      "reasoning": cur.get("reasoning") or "off",
                      "error": r.get("error")})
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})



async def api_llm_draft_chat(request):
    """对话式改草稿（多轮带历史，可 per-request 覆盖思考强度）。"""
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        r = await _run_llm(LR.draft_chat,
            draft_pos=data.get("draft_pos", ""),
            draft_neg=data.get("draft_neg", ""),
            instruction=data.get("instruction", ""),
            history=data.get("history") or [],
            reasoning=data.get("reasoning") or None,
        )
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})


def _clean_history_elements(raw):
    """历史记录里保存的元素：只保留非空字段，限制长度，保持顺序。"""
    out = []
    if not isinstance(raw, list):
        return out
    for e in raw[:50]:
        if not isinstance(e, dict):
            continue
        nm = str(e.get("name") or "").strip()[:160]
        pr = str(e.get("prompt") or "").strip()[:4000]
        ds = str(e.get("description") or "").strip()[:2000]
        if nm or pr or ds:
            out.append({"name": nm, "prompt": pr, "description": ds})
    return out


async def api_expansion_history(request):
    """扩写历史（最近 1000 轮）+ 每轮匹配的图。mode=strict(默认)|loose"""
    try:
        mode = (request.query.get("mode") or "strict").lower()
        strict = mode != "loose"
        items = await _run_llm(G.load_expansion_history)
        matched = await _run_llm(G.match_expansion_images, items, strict=strict)
        return _json({"ok": True, "items": list(reversed(matched))})
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200], "items": []})


async def api_llm_expand(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        _armor = bool(data.get("armor", False))
        _elements = data.get("elements") or []
        if not isinstance(_elements, list):
            _elements = []
        r = await _run_llm(LR.expand,
            tags=data.get("tags", ""),
            negative=data.get("negative", ""),
            extra=data.get("extra", ""),
            style=data.get("style", ""),
            armor=_armor,
            elements=_elements,
        )
        try:
            if isinstance(r, dict) and r.get("ok"):
                _rec = {
                    "kind": "expand",
                    "draft": data.get("tags", ""),
                    "draft_neg": data.get("negative", ""),
                    "extra": data.get("extra", ""),
                    "prompt": r.get("prompt", "") or "",
                    "negative": r.get("negative", "") or "",
                    "armor": _armor,
                    "ts": int(__import__("time").time()),
                }
                _he = _clean_history_elements(_elements)
                if _he:
                    _rec["elements"] = _he
                G.append_expansion_history(_rec)
        except Exception:
            pass
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200]})



async def api_llm_expand_detailed(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        _armor = bool(data.get("armor", False))
        _elements = data.get("elements") or []
        if not isinstance(_elements, list):
            _elements = []
        r = await _run_llm(LR.expand_detailed,
            selected=data.get("selected", ""),
            negative=data.get("negative", ""),
            per_cat=int(data.get("per_cat", 5) or 5),
            extra_requirement=data.get("extra_requirement", ""),
            armor=_armor,
            elements=_elements,
        )
        try:
            if isinstance(r, dict) and r.get("ok"):
                _rec = {
                    "kind": "expand_detailed",
                    "draft": data.get("selected", ""),
                    "draft_neg": data.get("negative", ""),
                    "extra": data.get("extra_requirement", ""),
                    "prompt": r.get("prompt", "") or "",
                    "negative": r.get("negative", "") or "",
                    "armor": _armor,
                    "ts": int(__import__("time").time()),
                }
                _he = _clean_history_elements(_elements)
                if _he:
                    _rec["elements"] = _he
                G.append_expansion_history(_rec)
        except Exception:
            pass
        return _json(r)
    except Exception as e:
        return _json({"ok": False, "error": str(e)[:200], "sections": []})


def build_app():
    import traceback as _tb

    @web.middleware
    async def _err_mw(request, handler):
        """兜底：把任何未处理异常写进日志。
        否则 aiohttp 只回一句 "500 Internal Server Error"，
        日志里什么都没有 —— 排查会变成瞎猜（这次就吃过亏）。"""
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except Exception as e:
            log(f"[500] {request.method} {request.path} -> {type(e).__name__}: {e}\n"
                + _tb.format_exc())
            return web.Response(text="500 " + type(e).__name__ + ": " + str(e),
                                status=500)

    app = web.Application(client_max_size=64 * 1024 * 1024, middlewares=[_err_mw])
    app.router.add_get(P + "/", page)
    app.router.add_get(P + "/setup", setup_page)
    app.router.add_get(P + "/slide", slide_page)
    app.router.add_get(P + "/w/{name}", static_file)
    app.router.add_get(P + "/api/config", api_config)
    app.router.add_post(P + "/api/check_dir", api_check_dir)
    app.router.add_post(P + "/api/save_dirs", api_save_dirs)
    app.router.add_get(P + "/api/boot", api_boot)
    app.router.add_get(P + "/api/status", api_status)
    app.router.add_get(P + "/api/scan", api_scan)
    app.router.add_get(P + "/api/gallery", api_gallery)
    app.router.add_get(P + "/api/image", api_image)
    app.router.add_get(P + "/api/thumb", api_thumb)
    app.router.add_get(P + "/api/slide/meta", api_slide_meta)
    app.router.add_post(P + "/api/audio/start", api_audio_start)
    app.router.add_post(P + "/api/audio/stop", api_audio_stop)
    app.router.add_get(P + "/api/audio/status", api_audio_status)
    app.router.add_post(P + "/api/audio/sensitivity", api_audio_sensitivity)
    app.router.add_get(P + "/api/audio/sensitivity", api_audio_sensitivity)
    app.router.add_post(P + "/api/audio/fixed-db", api_audio_fixed_db)
    app.router.add_get(P + "/api/audio/fixed-db", api_audio_fixed_db)
    app.router.add_post(P + "/api/audio/thr-mode", api_audio_thr_mode)
    app.router.add_get(P + "/api/audio/stream", api_audio_stream)

    # 参数名 -> gallery_core 函数名
    GETS = {
        # 路由 -> (gallery_core 函数名, 要接收的参数名)
        # ⚠️ 参数名必须写全，否则前端传了也会被丢掉（画师翻页就是这么坏的）
        # ⚠️ 参数名也必须**和函数签名一致**，多了会 TypeError（stats 就是不收参的）
        "stats": ("stats", ()),
        "models": ("models", ("source",)),
        "samplers": ("samplers", ("source",)),
        "loras": ("loras", ("source",)),
        "artists": ("artists", ("source", "sort", "search", "page", "page_size", "fav_only")),
        # 注意：folders 不在这里 —— 它需要包一层 {folders:...}，
        # 由下面专门的 api_folders_get 处理
        "chain": ("chain_list", ()),
        "artlib/facets": ("artlib_facets", ()),
        "artlib/search": ("artlib_search", ("q", "archetype", "origin", "subject",
                                            "theme", "technique", "composition",
                                            "rating", "min_posts", "sort", "page", "page_size")),
    }
    # 这三条前端按 {items:[...]} 读，必须包一层（其余接口返回 dict 或前端不用）
    _ITEM_ROUTES = {"models", "samplers", "loras"}
    for route, (fn, kw) in GETS.items():
        f = getattr(G, fn, None)
        if f is None:
            continue
        app.router.add_get(
            P + "/api/" + route,
            _wraps(f, kw, wrap_items=(route in _ITEM_ROUTES)))

    if hasattr(G, "folder_images"):
        # 注意：folder_images(name, source="") 里 name 是**必需**参数，
        # 空值不能像其它可选参数那样跳过，否则会 TypeError。
        async def api_folder_images(request):
            try:
                # 前端发的是 ?folder=xxx（不是 name=），只读 name 会永远拿到空文件夹
                name = (request.query.get("folder")
                        or request.query.get("name") or "")
                # 不传 source 时**不要**默认成 comfyui —— 收藏可能来自 WebUI，
                # 按单源过滤会让收藏星标和收藏页漏掉另一半。
                src = request.query.get("source") or ""
                # 前端按 {items:[...]} 读（r.items.map）；返回裸数组会抛异常，
                # 导致 DEFAULT_FAVS 一直为空 → 卡片上的收藏星标永远不亮。
                return _json({"items": attach_gen(G.folder_images(name, src))})
            except Exception as e:
                log(f"folder_images 出错: {e!r}")
                return _json({"items": [], "total": 0, "error": str(e)})
        app.router.add_get(P + "/api/folders/images", api_folder_images)

    # 画师库本地预览封面：names 是逗号分隔的一串画师名，要拆成列表再传。
    # （之前这里只传了 source，names 被丢掉，导致画师库卡片全是占位符 🎨）
    async def api_artlib_preview(request):
        try:
            raw = request.query.get("names", "") or ""
            names = [n.strip() for n in raw.split(",") if n.strip()]
            src = request.query.get("source", "comfyui")
            if not names:
                return _json({})
            return _json(G.artlib_preview(src, names))
        except Exception as e:
            return _json({"error": str(e)})

    if hasattr(G, "artlib_preview"):
        app.router.add_get(P + "/api/artlib/preview", api_artlib_preview)

    # ---- 之前漏掉的接口（插件版有、独立版没有，导致收藏/标签/元数据全废）----
    def _safe_name_(s):
        """去掉路径穿越，只取文件名部分（保留子目录，因为 file 里带子目录）。"""
        s = (s or "").replace("\\", "/").lstrip("/")
        parts = [p for p in s.split("/") if p and p not in (".", "..")]
        return "/".join(parts)

    async def api_folders_of(request):
        """这张图属于哪些收藏夹。前端灯箱的收藏按钮靠它拿状态 ——
        之前没这个接口，前端 .then() 直接抛错，收藏按钮就成了死的。"""
        try:
            src = request.query.get("source", "comfyui")
            file = _safe_name_(request.query.get("file", ""))
            return _json({"folders": G.folder_contains(src, file)})
        except Exception as e:
            return _json({"folders": [], "error": str(e)})

    async def api_tags(request):
        try:
            src = request.query.get("source", "comfyui")
            search = request.query.get("search", "")
            limit = min(int(request.query.get("limit") or 200), 2000)
            return _json({"items": G.tag_stats(src, search=search, limit=limit)})
        except Exception as e:
            return _json({"items": [], "error": str(e)})

    async def api_meta(request):
        try:
            src = request.query.get("source", "comfyui")
            file = _safe_name_(request.query.get("file", ""))
            return _json({"metadata": G.raw_metadata(src, file), "gen_ms": gen_ms(file)})
        except Exception as e:
            return _json({"metadata": None, "error": str(e)})

    async def api_artists_tags(request):
        try:
            src = request.query.get("source", "comfyui")
            tag = request.query.get("tag", "")
            mx = int(request.query.get("max") or 400)
            lim = int(request.query.get("limit") or 40)
            return _json({"items": G.artist_top_tags(src, tag, max_show=mx, limit=lim)})
        except Exception as e:
            return _json({"items": [], "error": str(e)})

    async def api_open_folder(request):
        """在文件管理器里打开图片所在文件夹。"""
        try:
            src = request.query.get("source", "comfyui")
            file = _safe_name_(request.query.get("file", ""))
            fp = G.image_path(src, file)
            if not fp or not os.path.isfile(fp):
                return _json({"error": "not found"}, status=404)
            d = os.path.dirname(fp)
            if sys.platform == "win32":
                os.startfile(d)          # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", d])
            else:
                subprocess.Popen(["xdg-open", d])
            return _json({"ok": True, "dir": d})
        except Exception as e:
            return _json({"error": str(e)}, status=500)

    app.router.add_get(P + "/api/folders/of", api_folders_of)
    app.router.add_get(P + "/api/tags", api_tags)
    app.router.add_get(P + "/api/meta", api_meta)
    app.router.add_get(P + "/api/artists/tags", api_artists_tags)
    app.router.add_get(P + "/api/image/open-folder", api_open_folder)

    # 收藏夹列表：前端读的是 r.folders，所以必须包一层
    # （原来走 GETS 直传 folder_list()，返回的是裸 dict，前端拿到 undefined → 列表全空）
    async def api_folders_get(request):
        try:
            return _json({"folders": G.folder_list()})
        except Exception as e:
            return _json({"folders": {}, "error": str(e)})

    app.router.add_get(P + "/api/folders", api_folders_get)

    # 收藏夹增删改（前端 /api/folders 用 POST）
    # ⚠️ 前端删除时传的是 {action:"delete", name}，不是 folder —— 两个都收
    async def api_folders_post(request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        try:
            act = (data.get("action") or "").lower()
            name = data.get("folder") or data.get("name") or ""
            to = data.get("to") or data.get("new_name") or data.get("new") or ""
            if act == "add":
                G.folder_add(name, data.get("items") or [])
            elif act == "remove":
                G.folder_remove(name, data.get("items") or [])
            elif act == "create":
                G.folder_create(name)
            elif act == "delete":
                G.folder_delete(name)
            elif act == "rename":
                G.folder_rename(name, to)
            return _json({"ok": True, "folders": G.folder_list()})
        except Exception as e:
            return _json({"ok": False, "error": str(e)}, status=500)

    app.router.add_post(P + "/api/folders", api_folders_post)

    # 设置某位画师的封面（画师库里右键「设为封面」用）
    async def api_artist_cover(request):
        try:
            data = await request.json()
            tag = (data.get("tag") or "").strip()
            file = (data.get("file") or "").strip()
            if not tag or not file:
                return _json({"ok": False, "error": "缺 tag/file"})
            G.save_artist_cover(tag, file)
            return _json({"ok": True})
        except Exception as e:
            return _json({"ok": False, "error": str(e)})

    if hasattr(G, "save_artist_cover"):
        app.router.add_post(P + "/api/artists/cover", api_artist_cover)

    # ---- 画师：收藏 / 备注 / 权重 ----
    def _post_json(fn, keys2):
        """把 JSON body 的字段转成 fn 的关键字实参。"""
        async def h(request):
            try:
                data = await request.json()
            except Exception:
                data = {}
            try:
                kw = {}
                for src_key, fn_key, caster in keys2:
                    v = data.get(src_key)
                    if caster and v is not None:
                        try:
                            v = caster(v)
                        except Exception:
                            v = None
                    if v is not None:
                        kw[fn_key] = v
                return _json(fn(**kw))
            except Exception as e:
                return _json({"ok": False, "error": str(e)})
        return h

    if hasattr(G, "save_artist_fav"):
        app.router.add_post(P + "/api/artists/fav", _post_json(
            G.save_artist_fav, [("tag", "tag", None), ("on", "on", bool)]))
    if hasattr(G, "save_artist_note"):
        app.router.add_post(P + "/api/artists/note", _post_json(
            G.save_artist_note, [("tag", "tag", None), ("note", "note", None)]))
    if hasattr(G, "save_artist_weight"):
        app.router.add_post(P + "/api/artists/weight", _post_json(
            G.save_artist_weight, [("tag", "tag", None), ("weight", "weight", float)]))

    # ---- 画师库内存释放 ----
    async def api_artlib_release(request):
        try:
            return _json(G.artlib_release())
        except Exception as e:
            return _json({"ok": False, "error": str(e)})

    if hasattr(G, "artlib_release"):
        app.router.add_get(P + "/api/artlib/release", api_artlib_release)
        app.router.add_post(P + "/api/artlib/release", api_artlib_release)

    # ---- 画师串（收藏的画师组合）----
    async def api_chains(request):
        try:
            return _json({"chains": G.chain_list(), "artists": G.chain_artists_flat()})
        except Exception as e:
            return _json({"chains": [], "artists": [], "error": str(e)})

    async def api_chains_save(request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        try:
            return _json(G.chain_fav_save(data or {}))
        except Exception as e:
            return _json({"ok": False, "error": str(e)})

    async def api_chains_delete(request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        try:
            return _json(G.chain_fav_delete((data or {}).get("id", "")))
        except Exception as e:
            return _json({"ok": False, "error": str(e)})

    if hasattr(G, "chain_list"):
        app.router.add_get(P + "/api/chains", api_chains)
    if hasattr(G, "chain_fav_save"):
        app.router.add_post(P + "/api/chains/save", api_chains_save)
    if hasattr(G, "chain_fav_delete"):
        app.router.add_post(P + "/api/chains/delete", api_chains_delete)

    # ---- 文件系统浏览（「打开文件夹」用）----
    async def api_fs_drives(request):
        out = []
        for c in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            p = c + ":\\"
            if os.path.isdir(p):
                out.append(p)
        return _json({"drives": out})

    async def api_fs_list(request):
        """列目录：给前端「选择文件夹」用。

        权限策略：
          scope=any  → 允许浏览任意路径（设置页选目录 / 打包选输出位置）
          默认       → 只允许已配置的图片根目录（图库内的「打开文件夹」）

        ⚠️ 这里踩了两个坑，都让「选目录」彻底不可用：
          1) 一律限制在图片根目录内 → 设置页选 ComfyUI 目录、打包选输出目录都被判「越权」
          2) 自己手写 dirs 返回的是**字符串数组**，而前端按对象用（d.name / d.has_outputs）
             → 即使不越权，目录列表也是空的、名字还显示 undefined
        现在统一交给 gallery_core.list_dir()，它返回的结构就是前端要的
        （带 has_outputs / has_models 标记，方便用户认出 WebUI 根目录）。
        """
        p = (request.query.get("path") or "").strip()
        scope = (request.query.get("scope") or "").strip().lower()
        if not p:
            return _json({"path": "", "parent": None, "dirs": []})
        if not os.path.isdir(p):
            return _json({"error": "目录不存在", "path": p, "parent": None, "dirs": []})
        if scope != "any":
            roots = _roots()
            try:
                real = os.path.realpath(p)
                if roots and not any(real == r or real.startswith(r + os.sep) for r in roots):
                    return _json({"error": "越权访问", "path": p, "parent": None, "dirs": []})
            except Exception:
                return _json({"error": "越权访问", "path": p, "parent": None, "dirs": []})
        return _json(G.list_dir(p))

    async def api_fs_mkdir(request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        p = (data.get("path") or "").strip()
        name = (data.get("name") or "").strip()
        if not p:
            return _json({"ok": False, "error": "缺路径"})
        # 前端传的是 {path: 当前目录, name: 新文件夹名} —— 必须拼起来。
        # 原来只 makedirs(path)，把"新建文件夹"变成了对当前目录的空操作，
        # 返回还是 ok:true，用户看着成功其实什么都没建。
        if name:
            name = name.replace("\\", "/").split("/")[-1].strip()
            if not name:
                return _json({"ok": False, "error": "名称无效"})
            p = os.path.join(p, name)
        if not os.path.isdir(os.path.dirname(p) or "."):
            return _json({"ok": False, "error": "父目录不存在"})
        try:
            os.makedirs(p, exist_ok=True)
            return _json({"ok": True, "path": p})
        except Exception as e:
            return _json({"ok": False, "error": str(e)})

    async def api_fs_open_dir(request):
        """用系统资源管理器打开目录。

        同时支持两种调用方式：
          · GET  /api/fs/open-dir?path=<绝对目录>      ← 前端实际用的是这个
          · POST  {"file": "...", "source": "comfyui"}  ← 从图条目反推目录

        ⚠️ 原来只做成 POST+JSON，而前端（灯箱「所在位置」、打包完成后自动打开）
        用的是 GET+?path= —— 所以这个功能一直是坏的（404/405）。
        """
        q = request.query
        rel = (q.get("file") or "").strip()
        src = q.get("source") or "comfyui"
        abs_path = (q.get("path") or "").strip()

        if not abs_path and request.method == "POST":
            try:
                data = await request.json()
            except Exception:
                data = {}
            rel = (data.get("file") or rel).strip()
            src = data.get("source") or src
            abs_path = (data.get("path") or "").strip()

        if abs_path:
            target = abs_path
        else:
            root = {"comfyui": (_cfg.get("comfy_output") or "").strip(),
                    "webui": (_cfg.get("webui_root") or "").strip()}.get(src, "")
            target = root
            if rel and root:
                cand = os.path.join(root, os.path.dirname(rel.replace("/", os.sep)))
                if os.path.isdir(cand):
                    target = cand

        if not target or not os.path.isdir(target):
            return _json({"ok": False, "error": "目录不存在"})
        try:
            os.startfile(target)          # noqa: S606 —— 只打开用户自己选的目录
            return _json({"ok": True, "path": target})
        except Exception as e:
            return _json({"ok": False, "error": str(e)})

    # ---- 打包导出（独立版原先缺失，前端调 /api/zip 一直 404）----
    def _pack_images(data):
        """收集文件 + 写 zip。在后台线程跑，不阻塞服务。

        body: {target, items}          → 打包选中的图
              {target, query}          → 打包筛选结果全部
              by_model: true           → 按大模型分子目录
              name: "xxx"              → 指定 zip 名（默认带时间戳）
        """
        import zipfile
        import datetime as _dt

        target = (data.get("target") or "").strip()
        if not target or not os.path.isdir(target):
            return {"error": "目标目录不存在（先在弹窗里选一个文件夹）", "_code": 400}
        by_model = bool(data.get("by_model", False))
        entries = []          # (磁盘路径, 子目录)
        n_candidates = 0

        if data.get("items"):
            for it in data["items"]:
                fp = G.image_path(it.get("source", "comfyui"),
                                  _safe_name_(it.get("file", "")))
                if fp:
                    entries.append((fp, ""))
        elif data.get("query"):
            q = data["query"]
            src = q.get("source", "comfyui")
            # 索引还没建好就打包 → query 拿不到数据，会变成 500 或"没有可打包的图片"。
            # 给个明确提示，别让用户看着报错猜。
            try:
                st = G.scan_status(src)
                if st.get("total") and not st.get("ready"):
                    return {"error": "索引还在构建中（%s/%s），等它扫完再打包"
                                     % (st.get("scanned", 0), st.get("total", 0)),
                            "_code": 409}
            except Exception:
                pass
            try:
                r = G.query(
                    src,
                    q=q.get("q", ""), model=q.get("model", ""),
                    sampler=q.get("sampler", ""), lora=q.get("lora", ""),
                    steps_min=_int(q.get("steps_min")), steps_max=_int(q.get("steps_max")),
                    cfg_min=_float(q.get("cfg_min")), cfg_max=_float(q.get("cfg_max")),
                    min_w=_int(q.get("min_w")), min_h=_int(q.get("min_h")),
                    fav_only=q.get("fav", "0") == "1", tags=q.get("tags", ""),
                    sort="newest", page=1, page_size=10000,
                )
            except Exception as e:
                return {"error": "查询图片失败：%s" % e, "_code": 500}
            n_candidates = len(r.get("items", []))
            for it in r.get("items", []):
                fp = G.image_path(src, _safe_name_(it.get("file", "")))
                if fp:
                    sub = str(it.get("model") or "未分类") if by_model else ""
                    entries.append((fp, sub))
        else:
            return {"error": "没有指定要打包的图片", "_code": 400}

        if not entries:
            msg = "没有可打包的图片"
            if n_candidates:
                msg += "（候选 %d 个，但磁盘上都找不到文件）" % n_candidates
            return {"error": msg, "_code": 400}

        ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        zname = (data.get("name") or "").strip()
        if zname:
            safe_n = re.sub(r'[\\/:*?"<>|]', "_", zname).strip() or "gallery_export"
            zpath = os.path.join(target, safe_n + ".zip")
            if os.path.exists(zpath):
                zpath = os.path.join(target, "%s_%s.zip" % (safe_n, ts))
        else:
            zpath = os.path.join(target, "gallery_export_%s.zip" % ts)

        try:
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
                seen = set()
                for fp, sub in entries:
                    name = os.path.basename(fp)
                    if name in seen:                 # 不同目录下同名文件，加序号避免覆盖
                        name = "%d_%s" % (len(seen), name)
                    seen.add(name)
                    if sub:
                        safe = re.sub(r'[\\/:*?"<>|]', "_", sub).strip() or "未分类"
                        z.write(fp, os.path.join(safe, name))
                    else:
                        z.write(fp, name)
            return {"ok": True, "zip": zpath, "count": len(entries), "_code": 200}
        except Exception as e:
            return {"ok": False, "error": str(e), "_code": 500}

    async def api_zip(request):
        try:
            data = await request.json()
        except Exception:
            return _json({"error": "bad json"}, status=400)
        loop = asyncio.get_event_loop()
        resp = await loop.run_in_executor(None, _pack_images, data)
        code = resp.pop("_code", 200)
        return _json(resp, status=code)

    app.router.add_get(P + "/api/fs/drives", api_fs_drives)
    app.router.add_get(P + "/api/fs/list", api_fs_list)
    app.router.add_post(P + "/api/fs/mkdir", api_fs_mkdir)
    app.router.add_post(P + "/api/fs/open-dir", api_fs_open_dir)
    app.router.add_get(P + "/api/fs/open-dir", api_fs_open_dir)
    app.router.add_post(P + "/api/zip", api_zip)

    # ---- 本软件特有：设置读写（改的就是自己的 config.json）----
    async def api_settings(request):
        c = CFG.load()
        # ⚠️ 这几个必须从 settings.json 真读。原来写死成 "anima"/"incremental"，
        #    设置页改了也读不回默认值以外的东西 —— 就是"设置记不住"的根因。
        try:
            st = G.load_settings()
        except Exception:
            st = {}
        _derive_comfy_output(c)
        return _json({
            "comfy_root": c.get("comfy_root", ""),
            "comfy_output": c["comfy_output"], "webui_root": c["webui_root"],
            "data_dir": c["data_dir"],
            "configured": bool(c["comfy_output"]),
            "artist_format": st.get("artist_format") or "anima",
            "scan_mode": st.get("scan_mode") or "incremental",
            "turbo": bool(st.get("turbo")),
            "app": True,
        })

    async def api_settings_save(request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        c = CFG.load()
        for k in ("comfy_root", "comfy_output", "webui_root", "data_dir"):
            if k in data:
                c[k] = str(data[k] or "").strip()
        _derive_comfy_output(c)
        if data.get("port"):
            c["port"] = _int(data["port"], 0)
        # 额外设置（画师串格式 / 扫描模式 / 极速模式）走 gallery_core 落盘。
        # ⚠️ 之前这几个字段只在请求体里，从没往下传 —— 设置页改了记不住。
        extra = {}
        for k in ("artist_format", "scan_mode", "turbo"):
            if k in data:
                extra[k] = data[k]
        if extra:
            try:
                G.save_settings(extra=extra)
            except Exception as e:
                log(f"设置保存失败: {e!r}")
        c["first_run"] = False
        CFG.save(c)
        globals()["_cfg"] = c
        install_folder_paths()
        sync_settings_to_core()      # ← 同上，改完目录要立刻生效
        return _json({"ok": True})

    app.router.add_get(P + "/api/settings", api_settings)
    app.router.add_post(P + "/api/settings", api_settings_save)

    # ---- 本软件特有：开机自检 / 结束自己 ----


    async def api_mem(request):
        try:
            return _json(_mem_report(request.query.get("detail") == "1"))
        except Exception as e:
            return _json({"ok": False, "error": str(e)[:200]})

    # ---------------------------------------------------------------------------
# LoRA 资料（来自 WeiLin 插件写在 loras 目录里的 <name>.safetensors.weilin-info.json）
#
# 文件结构（实测）：
#   { file, path, sha256, trainedWords: [...],
#     raw: { metadata: {rank, alpha, ...} },
#     images: [ { url: Civitai 远程地址, width, height, nsfwLevel,
#                 positive, model, ... } ] }
# 预览图是**远程 URL**（image.civitai.com），直连可能被墙或防盗链，
# 所以由本地服务中转 + 落盘缓存（/api/lora/preview）。


    async def api_diag(request):
        return _json({
            "app_dir": APP_DIR,
            "comfy_output": _cfg.get("comfy_output"),
            "comfy_ok": os.path.isdir((_cfg.get("comfy_output") or "").strip() or "\0"),
            "webui_root": _cfg.get("webui_root"),
            "webui_ok": os.path.isdir((_cfg.get("webui_root") or "").strip() or "\0"),
            "data_dir": _cfg.get("data_dir"),
            "data_ok": os.path.isdir((_cfg.get("data_dir") or "").strip() or "\0"),
            "artlib_installed": bool(getattr(G, "_data_file", lambda n: "")("artists.jsonl")),
            "frozen": bool(getattr(sys, "frozen", False)),
            "version": getattr(CFG, "VERSION", ""),
            "just_updated": _cfg.get("just_updated") or None,
            "can_rollback": os.path.isfile(os.path.join(APP_DIR, "Gallery4ComfyUI.exe.old")),
        })

    async def api_quit(request):
        threading.Timer(0.4, lambda: os._exit(0)).start()
        return _json({"ok": True})

    app.router.add_get(P + "/api/diag", api_diag)
    app.router.add_get(P + "/api/mem", api_mem)
    app.router.add_post(P + "/api/llm/recommend", api_llm_recommend)
    app.router.add_post(P + "/api/llm/expand", api_llm_expand)
    app.router.add_get(P + "/api/expansion/history", api_expansion_history)
    app.router.add_post(P + "/api/llm/draft_chat", api_llm_draft_chat)
    app.router.add_post(P + "/api/llm/expand_detailed", api_llm_expand_detailed)
    app.router.add_get(P + "/api/llm/config", api_llm_config)
    app.router.add_post(P + "/api/llm/config", api_llm_config_save)
    app.router.add_get(P + "/api/prompt/categories", api_prompt_categories)
    app.router.add_get(P + "/api/prompt/tags", api_prompt_tags)
    app.router.add_get(P + "/api/prompt/tags/release", api_prompt_tags_release)
    app.router.add_get(P + "/api/prompt/user/custom", api_user_custom)
    app.router.add_post(P + "/api/prompt/user/cat", api_user_cat)
    app.router.add_post(P + "/api/prompt/user/group", api_user_group)
    app.router.add_post(P + "/api/prompt/user/tag", api_user_tag)
    app.router.add_post(P + "/api/prompt/user/fav", api_user_fav)
    app.router.add_post(P + "/api/prompt/user/prompt", api_user_prompt)
    app.router.add_post(P + "/api/prompt/user/node", api_user_node)
    app.router.add_post(P + "/api/prompt/user/element_fav", api_user_element_fav)
    app.router.add_post(P + "/api/prompt/user/catrename", api_user_catrename)
    app.router.add_post(P + "/api/llm/name_tag", api_llm_name_tag)
    app.router.add_get(P + "/api/lora/list", api_lora_list)
    app.router.add_get(P + "/api/lora/info", api_lora_info)
    app.router.add_get(P + "/api/lora/preview", api_lora_preview)
    app.router.add_get(P + "/api/update/check", api_update_check)
    app.router.add_get(P + "/api/open-url", api_open_url)
    app.router.add_post(P + "/api/update/apply", api_update_apply)
    app.router.add_get(P + "/api/update/progress", api_update_progress)
    app.router.add_post(P + "/api/update/restart", api_update_restart)
    app.router.add_post(P + "/api/update/rollback", api_update_rollback)
    app.router.add_post(P + "/api/quit", api_quit)
    lora_init()   # 把 server 的根目录/HTTP/缓存注入 lora_info
    prompt_tags_init()   # 注入 prompt_tags 的路径
    LR.configure(app_dir=APP_DIR)
    return app


# ---------------------------------------------------------------------------
# 后台服务
# ---------------------------------------------------------------------------
class Server:
    def __init__(self, port=None):
        # 稳定端口：优先沿用配置里的；被占用时**先等几秒**（旧实例可能正在退出），
        # 真的等不到才换 —— 换端口等于换 localStorage 的 origin，代价很大。
        _pref = _int(port) or _int(_cfg.get("port"))
        if _pref and wait_port(_pref):
            self.port = _pref
            persist_port(self.port)
        elif _pref:
            self.port = pick_stable_port(0)
            log(f"端口 {_pref} 等了 {_PORT_WAIT_S:.0f}s 仍被占用，"
                f"改用 {self.port} 并记入配置（设置会从新端口重新开始）")
            persist_port(self.port)
        else:
            self.port = pick_stable_port(0)
            persist_port(self.port)
        self.loop = None
        self.runner = None
        self._thread = None
        self._ready = threading.Event()

    def start(self):
        def run():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)

            async def main():
                app = build_app()
                last_err = None
                for attempt in range(4):
                    try:
                        self.runner = web.AppRunner(app, access_log=None)
                        await self.runner.setup()
                        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()
                        if attempt:
                            persist_port(self.port)   # 换过端口 → 记下来
                        last_err = None
                        break
                    except OSError as ex:
                        last_err = ex
                        log(f"端口 {self.port} 绑定失败（{ex}），换一个重试")
                        try:
                            await self.runner.cleanup()
                        except Exception:
                            pass
                        self.port = pick_stable_port(0)
                if last_err is not None:
                    raise last_err
                self._ready.set()
                while True:
                    await asyncio.sleep(3600)

            try:
                self.loop.run_until_complete(main())
            except Exception:
                import traceback
                log("HTTP 服务异常退出:\n" + traceback.format_exc())
                self._ready.set()

        self._thread = threading.Thread(target=run, daemon=True, name="gallery-http")
        self._thread.start()
        self._ready.wait(timeout=20)
        return self.port

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}{P}/"

    def stop(self):
        try:
            if self.loop and self.runner:
                asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result(timeout=5)
        except Exception:
            pass
