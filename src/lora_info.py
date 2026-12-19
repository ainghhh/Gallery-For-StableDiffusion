# -*- coding: utf-8 -*-
"""LoRA 资料模块（独立文件，避免再往 server.py 里塞大段代码）。

数据来自 WeiLin 插件写在 loras 目录里的 <lora>.safetensors.weilin-info.json：
  { file, path, sha256, trainedWords: [{word,count,metadata}, ...],
    raw: { metadata: {rank, alpha} },
    images: [ { url, width, height, nsfwLevel, positive, model } ] }

images[].url 有两种：
  · https://image.civitai.com/...   远程图床 → 由本地代理抓取并缓存
  · /weilin/prompt_ui/api/...       WeiLin 插件自己的接口 → 转给 ComfyUI 取
"""
import hashlib
import json
import os
import threading
import time

_LOCK = threading.Lock()
_CACHE = {}
_CACHE_AT = 0.0
_TTL = 120.0
_ROOTS_FN = None          # 由 server 注入：返回所有 loras 根目录
_HTTP_OPEN = None         # 由 server 注入：带代理的 GET
_PREVIEW_DIR = None       # 由 server 注入：预览图缓存目录
_COMFY_BASE = None        # 由 server 注入：ComfyUI 地址
_LOG = print


def configure(roots_fn=None, http_open=None, preview_dir=None,
              comfy_base=None, log=None):
    global _ROOTS_FN, _HTTP_OPEN, _PREVIEW_DIR, _COMFY_BASE, _LOG
    if roots_fn is not None:
        _ROOTS_FN = roots_fn
    if http_open is not None:
        _HTTP_OPEN = http_open
    if preview_dir is not None:
        _PREVIEW_DIR = preview_dir
    if comfy_base is not None:
        _COMFY_BASE = comfy_base
    if log is not None:
        _LOG = log


def norm(name):
    """LoRA 名归一：去掉路径与扩展名，小写。"""
    s = str(name or "").strip().replace("\\", "/").split("/")[-1]
    for ext in (".safetensors", ".ckpt", ".pt", ".bin", ".pth", ".sft"):
        if s.lower().endswith(ext):
            s = s[: -len(ext)]
            break
    return s.strip().lower()


def _roots():
    try:
        return _ROOTS_FN() if _ROOTS_FN else []
    except Exception:
        return []


def scan(force=False):
    """扫一遍 loras 目录，返回 {norm名: 资料}。带 TTL 缓存。"""
    global _CACHE, _CACHE_AT
    with _LOCK:
        if not force and _CACHE and (time.time() - _CACHE_AT) < _TTL:
            return _CACHE
    found = {}
    for root in _roots():
        try:
            for dirpath, _dirs, files in os.walk(root):
                for fn in files:
                    if not fn.lower().endswith(".weilin-info.json"):
                        continue
                    fp = os.path.join(dirpath, fn)
                    base = fn[: -len(".weilin-info.json")]
                    key = norm(base)
                    if not key:
                        continue
                    try:
                        j = json.loads(open(fp, encoding="utf-8").read())
                    except Exception:
                        continue
                    found[key] = _pack(j, base, fp)
        except Exception:
            continue
    with _LOCK:
        _CACHE = found
        _CACHE_AT = time.time()
    _LOG(f"LoRA 资料：{len(found)} 个")
    return found


def _pack(j, base, fp):
    imgs = []
    for im in (j.get("images") or [])[:12]:
        if not isinstance(im, dict):
            continue
        u = str(im.get("url") or "").strip()
        if not u:
            continue
        if u.startswith(("http://", "https://")):
            src = "remote"
        elif u.startswith("/"):
            src = "weilin"
        else:
            continue
        imgs.append({
            "url": u, "src": src,
            "w": im.get("width"), "h": im.get("height"),
            "nsfw": im.get("nsfwLevel"),
            "positive": (im.get("positive") or "")[:1200],
            "model": im.get("model") or "",
        })
    words = []
    for w in (j.get("trainedWords") or []):
        if isinstance(w, dict):
            w = w.get("word") or ""
        w = str(w or "").strip()
        if w:
            words.append(w)
    meta = ((j.get("raw") or {}).get("metadata") or {})
    nm = base
    for ext in (".safetensors", ".ckpt", ".pt", ".bin", ".pth", ".sft"):
        if nm.lower().endswith(ext):
            nm = nm[: -len(ext)]
            break
    return {
        "name": nm, "key": norm(base),
        "file": j.get("file") or base, "path": j.get("path") or "",
        "sha256": j.get("sha256") or "",
        "rank": str(meta.get("rank") or ""), "alpha": str(meta.get("alpha") or ""),
        "trainedWords": words[:400], "nWords": len(words),
        "images": imgs, "nImages": len(j.get("images") or []),
        "infoFile": fp,
    }


def listing(force=False):
    """精简清单（不含示例提示词，省流量）。"""
    m = scan(force)
    out = [{
        "key": k, "name": v["name"], "file": v["file"],
        "rank": v["rank"], "alpha": v["alpha"],
        "nWords": v["nWords"], "nImages": v["nImages"],
        "preview": v["images"][0]["url"] if v["images"] else "",
    } for k, v in m.items()]
    out.sort(key=lambda x: x["name"].lower())
    return out


def one(name):
    return scan().get(norm(name))


# ---------------------------------------------------------------- 预览图
def preview_path(url):
    if not _PREVIEW_DIR:
        return None
    key = hashlib.sha1(str(url).encode("utf-8")).hexdigest()
    return os.path.join(_PREVIEW_DIR, key[:2], key + ".jpg")


def allowed_host(url):
    """白名单：只放行 Civitai 图床与本机（WeiLin 插件）。"""
    try:
        host = url.split("/")[2].lower().split(":")[0]
    except Exception:
        return False
    if any(host.endswith(d) for d in ("civitai.com", "civitai.xyz")):
        return True
    return host in ("127.0.0.1", "localhost", "::1")


def resolve_url(url):
    """WeiLin 相对路径 → 绝对地址。

    注意：这类路径的 query 里带 Windows 反斜杠和空格
    （?file=Moss Image\\nai3_v1_step2000.safetensors），
    不编码直接拼 URL 会 400/502，所以要把 query 部分单独编码。
    """
    if not url.startswith("/"):
        return url
    base = _COMFY_BASE() if _COMFY_BASE else ""
    if not base:
        return None
    from urllib.parse import quote, urlsplit, urlunsplit
    sp = urlsplit(url)
    q = sp.query
    if q:
        # 保留 key=value 结构，只把 value 里的特殊字符编码
        parts = []
        for kv in q.split("&"):
            if "=" in kv:
                k, v = kv.split("=", 1)
                parts.append(k + "=" + quote(v, safe=""))
            else:
                parts.append(quote(kv, safe=""))
        q = "&".join(parts)
    path = quote(sp.path, safe="/")
    return base.rstrip("/") + urlunsplit(("", "", path, q, sp.fragment))


def fetch_preview(url):
    """下载并缓存预览图，返回本地文件路径；失败返回 None。"""
    if not _HTTP_OPEN:
        return None
    full = resolve_url(url)
    if not full or not allowed_host(full):
        return None
    out = preview_path(url)
    if out and os.path.isfile(out) and os.path.getsize(out) > 0:
        return out
    data, _h = _HTTP_OPEN(full, timeout=20, tries=2)
    if not data:
        return None
    if out:
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = out + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, out)
        return out
    return None
