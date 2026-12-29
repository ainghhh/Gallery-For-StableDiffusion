# -*- coding: utf-8 -*-
"""提示词标签库（正式模块，放 gallery/src/prompt_tags.py）。

负责：
  1. 从 WeiLin YAML + Danbooru jsonl 构建分类数据（一次性，缓存到 prompt_categories.json）
  2. 提供：分类树、标签列表（分页）、搜索、别名解析
  3. 内存控制：数据是全量 JSON 一次读（200k 条 ≈ 60 MB 字典），
     可被 release() 释放 —— 和画师库一样，离开 tab 就放掉。

对外 API（server 薄壳调用）：
  list_categories()            -> 分类树（12 大类 + 136 组 + 子组）
  list_tags(cat, group, sub, q, page, page_size, sort) -> {items,total,page}
  build(force=False)           -> 重建 prompt_categories.json
  release()                    -> 释放内存
  loaded()                     -> bool
"""
import json
import os
import re
import threading
import time

_LOCK = threading.Lock()
_DATA = None           # {"categories": [...], "tagmap": {...}, "alias": {...}}
_LOADED_AT = 0.0
_APP_DIR = "."
_WEILIN_DIR = ""

# 内存里的 tagmap 太大，按需只保留分类结构，标签查询时现读 jsonl
_TAG_INDEX = None      # name -> index in jsonl （不随身带全文）


def configure(app_dir=None, weilin_dir=None):
    global _APP_DIR, _WEILIN_DIR
    if app_dir:
        _APP_DIR = app_dir
    if weilin_dir:
        _WEILIN_DIR = weilin_dir


def _paths():
    base = os.path.join(_APP_DIR, "userdata", "prompt_tags")
    return {
        "tags": os.path.join(base, "danbooru-tags.jsonl"),
        "aliases": os.path.join(base, "danbooru-aliases.jsonl"),
        "built": os.path.join(base, "prompt_categories.json"),
    }


# ------------------------------------------------------------------ 解析
def _norm(s):
    return re.sub(r"\s+", "_", str(s or "").strip().lower())


def _load_yaml_tree():
    p = os.path.join(_WEILIN_DIR, "group_tags", "zh_CN.yaml")
    if not os.path.isfile(p):
        return []
    out, top, grp = [], None, None
    for line in open(p, encoding="utf-8", errors="replace"):
        line = line.rstrip("\n")
        m = re.match(r"^- name: (.+)$", line)
        if m:
            top = {"name": m.group(1).strip(), "groups": []}
            out.append(top); grp = None; continue
        m2 = re.match(r"^\s{2}- name: (.+)$", line)
        if m2 and top is not None:
            grp = {"name": m2.group(1).strip(), "tags": {}}
            top["groups"].append(grp); continue
        if grp is not None:
            m3 = re.match(r"^\s{6,}([^#].*?):\s+(.*)$", line)
            if m3 and not line.strip().startswith("- "):
                k, v = m3.group(1).strip(), m3.group(2).strip()
                if k:
                    grp["tags"][k] = v
    return out


def _load_csv_zh():
    p = os.path.join(_WEILIN_DIR, "local_complete_tags", "danbooru-0-zh.csv")
    out = {}
    if not os.path.isfile(p):
        return out
    for line in open(p, encoding="utf-8-sig", errors="replace"):
        parts = line.strip().split(",")
        if len(parts) >= 2 and parts[0]:
            out[parts[0].strip()] = parts[1].strip()
    return out


_TAG_IMAGES = None


def _load_artist_class():
    """artlib 的画师分类：name -> archetype（来自 gallery/data/*_artists_classified.csv）。"""
    out = {}
    base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    for fn in ("sample_artists_classified.csv", "toppost_artists_classified.csv"):
        p = os.path.join(base, fn)
        if not os.path.isfile(p):
            continue
        try:
            import csv
            with open(p, encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    nm = (row.get("name") or "").strip()
                    ar = (row.get("archetype") or "").strip()
                    if nm and ar:
                        out[nm] = ar
        except Exception:
            pass
    return out


def _load_artist_specialty():
    """artlib_specialty.jsonl：name -> {ero_label, specialty, soft_tags...}。"""
    out = {}
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "data", "artlib_specialty.jsonl")
    if not os.path.isfile(p):
        return out
    for line in open(p, encoding="utf-8"):
        try:
            o = json.loads(line)
            nm = (o.get("name") or "").strip()
            if nm:
                out[nm] = o
        except Exception:
            pass
    return out


def _load_copyright_media():
    """copyright_media.jsonl：name -> media（anime|game|manga|live|other）。"""
    out = {}
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "userdata", "prompt_tags", "copyright_media.jsonl")
    if not os.path.isfile(p):
        return out
    for line in open(p, encoding="utf-8"):
        try:
            o = json.loads(line)
            if o.get("media"):
                out[o["name"]] = o["media"]
        except Exception:
            pass
    return out


def _match_copyright(series_name, copy_names):
    """series 名 → copyright tag 名（模糊匹配）。"""
    if not series_name:
        return None
    sn = series_name.strip().lower()
    if sn in copy_names:
        return sn
    for cand in (sn + "_(series)", sn.replace("_", " "), sn + "_series"):
        if cand in copy_names:
            return cand
    # 前缀匹配（如 fate -> fate_(series)）
    for c in copy_names:
        if c.startswith(sn + "(") or c.startswith(sn + "_("):
            return c
    return None


COPYRIGHT_MEDIA_NAMES = {"anime": "动漫", "game": "游戏", "manga": "漫画",
                         "live": "真人", "other": "其他"}


def _load_char_series():
    """角色 -> 所属作品：char_series.jsonl + char_series_retry.jsonl（重抓的成功覆盖）。"""
    out = {}
    base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "userdata", "prompt_tags")
    for fn in ("char_series.jsonl", "char_series_retry.jsonl"):
        p = os.path.join(base, fn)
        if not os.path.isfile(p):
            continue
        for line in open(p, encoding="utf-8"):
            try:
                o = json.loads(line)
            except Exception:
                continue
            s = o.get("series")
            if s:
                out[o["name"]] = s
    return out


def _series_from_name(name):
    """括号角色名里提取作品：artoria_pendragon_(fate) -> fate。"""
    n = (name or "").strip()
    if not n.endswith(")"):
        return None
    i = n.rfind("(")
    if i <= 0:
        return None
    inner = n[i + 1:-1].strip().lower().replace(" ", "_")
    if not inner or "/" in inner:
        return None
    return inner


def _load_tag_images():
    """tag -> {src, file, n}：这个 tag 在本地图库里出现过的图。"""
    global _TAG_IMAGES
    if _TAG_IMAGES is not None:
        return _TAG_IMAGES
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "userdata", "prompt_tags", "tag_images.json")
    try:
        _TAG_IMAGES = json.load(open(p, encoding="utf-8"))
    except Exception:
        _TAG_IMAGES = {}
    return _TAG_IMAGES


def _load_tag_zh_sqlite():
    """ffdkj 的 tag_zh.sqlite（34 万条中英对照）。"""
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "userdata", "prompt_tags", "tag_zh.sqlite")
    out = {}
    if not os.path.isfile(p):
        return out
    try:
        import sqlite3
        conn = sqlite3.connect(p)
        for name, cn in conn.execute("select name, cn_name from tags"):
            if name and cn:
                out[name] = cn
        conn.close()
    except Exception:
        pass
    return out


def _load_dan():
    tags = {}
    f = _paths()["tags"]
    if os.path.isfile(f):
        for line in open(f, encoding="utf-8"):
            if line.strip():
                try:
                    o = json.loads(line)
                    tags[o["name"]] = o
                except Exception:
                    pass
    return tags


def _load_alias():
    out = {}
    f = _paths()["aliases"]
    if os.path.isfile(f):
        for line in open(f, encoding="utf-8"):
            if line.strip():
                try:
                    o = json.loads(line)
                    if o.get("status") == "active":
                        out[o["antecedent_name"]] = o["consequent_name"]
                except Exception:
                    pass
    return out


# ------------------------------------------------------------------ 子分组
COLORS = {"black","blonde","brown","white","grey","gray","purple","blue","red","pink",
          "green","orange","yellow","aqua","silver","golden","multicolored","two-tone",
          "gradient","streaked","platinum","blond"}
LENGTHS = {"long","short","medium","very","absurdly","floor","shoulder","chin","waist","knee"}


def _hair_sub(name):
    n = _norm(name)
    stem = n[:-5] if n.endswith("_hair") else n
    parts = stem.split("_")
    if set(parts) & LENGTHS:
        return "长度"
    if any(p in COLORS for p in parts):
        return "颜色"
    if any(p in ("straight","curly","wavy","messy","disheveled","drill","spiked",
                 "flipped","fluffy","smooth","sleek","frizz","voluminous","bobbed") for p in parts):
        return "形状"
    if any(p in ("ponytail","twintail","twintails","bun","buns","braid","braided",
                 "twist","tied","single","double") for p in parts):
        return "扎法"
    if any(p in ("bangs","fringe","forelock") for p in parts):
        return "刘海"
    if any(p in ("bob","hime","bowl","buzz","undercut","pixie","shag","mohawk",
                 "pompadour","mullet","crew") for p in parts):
        return "剪法"
    if any(p in ("ahoge","antenna","ornament","ribbon","bow","band","clip","pin",
                 "tie","flower","between","over","through") for p in parts):
        return "部件"
    return "其他"


def _eye_sub(name):
    n = _norm(name); parts = n.split("_")
    if any(p in COLORS for p in parts):
        return "颜色"
    if any(p in ("closed","open","wide","half","narrow","squinting","slit","round",
                 "sharp","tareme","tsurime","sanpaku") for p in parts):
        return "形状"
    if any(p in ("looking","glance","stare","gaze") for p in parts):
        return "视线"
    if any(p in ("glasses","eyepatch","eyewear","lens") for p in parts):
        return "配饰"
    return "其他"


SUB_RULES = {"头发": _hair_sub, "眼睛": _eye_sub}

# 通用类（category 0）按 tag 名最后一个词分组
GENERAL_GROUPS = {
    # 人物/身体
    "hair": "头发", "bangs": "头发", "ahoge": "头发", "ponytail": "头发",
    "twintails": "头发", "braid": "头发", "bun": "头发",
    "eyes": "眼睛", "eyelashes": "眼睛", "eyebrows": "眼睛", "pupils": "眼睛",
    "mouth": "嘴", "teeth": "嘴", "tongue": "嘴", "lips": "嘴",
    "ears": "耳朵", "nose": "鼻子", "head": "头",
    "face": "脸", "cheek": "脸", "chin": "脸",
    "neck": "身体", "shoulder": "身体", "arm": "身体", "arms": "身体",
    "hand": "手", "hands": "手", "finger": "手", "fingers": "手", "fist": "手",
    "breasts": "胸部", "breast": "胸部", "nipple": "胸部", "nipples": "胸部",
    "waist": "身体", "hip": "身体", "hips": "身体", "thigh": "腿",
    "thighs": "腿", "leg": "腿", "legs": "腿", "feet": "脚", "foot": "脚",
    "toes": "脚", "knee": "腿", "calves": "腿", "butt": "臀部", "ass": "臀部",
    "skin": "皮肤", "sweat": "汗", "tears": "眼泪",
    "tail": "尾巴", "wings": "翅膀", "horns": "角", "halo": "光环",
    # 服装
    "dress": "服装", "skirt": "服装", "shirt": "服装", "jacket": "服装",
    "coat": "服装", "pants": "服装", "shorts": "服装", "socks": "服装",
    "shoes": "服装", "boots": "服装", "gloves": "服装", "hat": "服装",
    "clothes": "服装", "costume": "服装", "uniform": "服装", "swimsuit": "服装",
    "bikini": "服装", "kimono": "服装", "maid": "服装", "robe": "服装",
    "scarf": "服装", "necktie": "服装", "ribbon": "服装", "belt": "服装",
    "panties": "服装", "bra": "服装", "underwear": "服装", "lingerie": "服装",
    "apron": "服装", "cape": "服装", "collar": "服装", "sleeves": "服装",
    "necklace": "配饰", "earrings": "配饰", "bracelet": "配饰", "ring": "配饰",
    "glasses": "配饰", "mask": "配饰", "headband": "配饰", "hairband": "配饰",
    "hairclip": "配饰", "ornament": "配饰", "jewelry": "配饰",
    # 动作
    "sitting": "动作", "standing": "动作", "lying": "动作", "kneeling": "动作",
    "squatting": "动作", "crouching": "动作", "walking": "动作", "running": "动作",
    "jumping": "动作", "leaning": "动作", "bending": "动作", "stretching": "动作",
    "holding": "动作", "hugging": "动作", "kissing": "动作", "eating": "动作",
    "drinking": "动作", "sleeping": "动作", "smiling": "表情", "laughing": "表情",
    "crying": "表情", "blushing": "表情", "looking": "动作", "staring": "动作",
    # 场景
    "indoors": "场景", "outdoors": "场景", "background": "场景", "sky": "场景",
    "cloud": "场景", "clouds": "场景", "water": "场景", "tree": "场景",
    "trees": "场景", "flower": "场景", "flowers": "场景", "grass": "场景",
    "beach": "场景", "forest": "场景", "mountain": "场景", "city": "场景",
    "street": "场景", "room": "场景", "bed": "家具", "chair": "家具",
    "table": "家具", "desk": "家具", "window": "场景", "door": "场景",
    "wall": "场景", "floor": "场景", "ceiling": "场景",
    "night": "时间", "day": "时间", "sunset": "时间", "sunrise": "时间",
    "moon": "时间", "sun": "时间", "stars": "时间", "rain": "天气",
    "snow": "天气", "fog": "天气", "wind": "天气",
    # 物品
    "weapon": "物品", "sword": "物品", "gun": "物品", "knife": "物品",
    "book": "物品", "food": "物品", "fruit": "物品", "drink": "物品",
    "cup": "物品", "plate": "物品", "bag": "物品", "box": "物品",
    "phone": "物品", "computer": "物品", "camera": "物品",
    # 效果
    "effect": "效果", "light": "效果", "glow": "效果", "sparkle": "效果",
    "blur": "效果", "blurry": "效果", "shadow": "效果", "reflection": "效果",
    "watermark": "水印", "text": "文字", "signature": "文字",
    # 风格
    "style": "风格", "aesthetic": "风格", "monochrome": "风格",
    "grayscale": "风格", "sketch": "风格", "lineart": "风格",
    "watercolor": "风格", "realistic": "风格", "anime": "风格",
    "manga": "风格", "comic": "风格", "pixel": "风格", "chibi": "风格",
}

# 带括号的修饰（如 xxx_(cosplay) / xxx_(meme) / xxx_(style)）
PAREN_GROUPS = {
    "cosplay": "cosplay", "meme": "梗图", "style": "风格",
    "outfit": "服装", "variant": "变体", "alt": "变体",
}


# 统一改名（黑名单 IP）
RENAME_ZH = {
    "boku_no_hero_academia": "我的鬼子学院",
    "我的英雄学院": "我的鬼子学院",
}

# 通用类子组 → 父组（中间层）
GROUP_PARENT = {
    # 身体
    "头发": "身体", "眼睛": "身体", "嘴": "身体", "鼻子": "身体",
    "耳朵": "身体", "脸": "身体", "头": "身体", "身体": "身体",
    "腿": "身体", "脚": "身体", "手": "身体", "胸部": "身体",
    "臀部": "身体", "尾巴": "身体", "翅膀": "身体", "角": "身体",
    "皮肤": "身体", "汗": "身体", "眼泪": "身体", "光环": "身体",
    # 服饰
    "服装": "服饰", "配饰": "服饰",
    # 动作表情
    "动作": "动作表情", "表情": "动作表情",
    # 场景环境
    "场景": "场景环境", "时间": "场景环境", "天气": "场景环境", "家具": "场景环境",
    # 物品
    "物品": "物品",
    # 风格效果
    "风格": "风格效果", "效果": "风格效果",
    # 角色衍生
    "角色/作品衍生": "角色衍生", "cosplay": "角色衍生", "梗图": "角色衍生",
    # 文字标记
    "文字": "文字标记", "水印": "文字标记",
    # 其他
    "其他": "其他",
}

# 把「其他」里能按名字收编的词补进 GENERAL_GROUPS（按 最后词）——
# 只加高频、含义明确的；罕见的仍留「其他」
EXTRA_GENERAL = {
    # 身体
    "eye": "眼睛", "ear": "耳朵", "body": "身体", "stomach": "身体", "chest": "身体",
    "back": "身体", "penis": "身体", "pussy": "身体", "collarbone": "身体",
    "sidelocks": "头发", "tattoo": "皮肤", "piercing": "穿戴", "mark": "皮肤",
    # 服饰
    "hood": "服装", "leotard": "服装", "vest": "服装", "suit": "服装", "choker": "配饰",
    "bow": "配饰", "eyewear": "配饰", "helmet": "配饰", "top": "服装", "bodysuit": "服装",
    "sweater": "服装", "pantyhose": "服装", "thighhighs": "服装", "capelet": "服装",
    "cuffs": "服装", "bowtie": "服装", "footwear": "服装", "cutout": "服装",
    "legwear": "服装", "hoodie": "服装", "cloak": "服装", "crown": "配饰",
    "cardigan": "服装", "veil": "服装", "gauntlets": "服装", "headwear": "配饰",
    "pull": "服装", "lift": "服装", "armor": "服装",
    # 物品
    "flag": "物品", "logo": "物品", "ball": "物品", "sign": "物品", "umbrella": "物品",
    "glass": "物品", "pillow": "物品", "bottle": "物品", "card": "物品", "object": "物品",
    "symbol": "物品", "print": "物品",
    # 人物（种群）
    "girl": "身体", "boy": "身体", "animal": "动物", "cat": "动物",
    # 动作
    "pose": "动作",
    # 文字
    "username": "文字",
}

def general_group(name):
    """通用 tag 的分组：先看括号修饰，再看最后一个词。"""
    n = (name or "").lower()
    if n.endswith(")"):
        i = n.rfind("(")
        if i > 0:
            inner = n[i + 1:-1]
            if inner in PAREN_GROUPS:
                return PAREN_GROUPS[inner]
            # 括号里是 IP 名（如 (idolmaster)、(fate)）→ 作品相关
            return "角色/作品衍生"
    parts = n.split("_")
    for w in (parts[-1], parts[-2] if len(parts) > 1 else ""):
        if w in EXTRA_GENERAL:
            return EXTRA_GENERAL[w]
        if w in GENERAL_GROUPS:
            return GENERAL_GROUPS[w]
    return "其他"


# Danbooru category -> 顶层分类名（tagmap.cat 用）
DAN_CAT_NAMES = {0: "通用", 1: "画师", 3: "作品", 4: "角色", 5: "元数据"}


def _subgroup(tag_name, group):
    fn = SUB_RULES.get(group)
    return fn(tag_name) if fn else None


# ------------------------------------------------------------------ 构建
def build(force=False):
    """构建 prompt_categories.json。返回路径。"""
    paths = _paths()
    yaml_tree = _load_yaml_tree()
    dan = _load_dan()
    alias = _load_alias()
    zh = _load_csv_zh()
    # ffdkj 的 34 万中文表（覆盖率 99%）—— 优先用它
    try:
        zh2 = _load_tag_zh_sqlite()
        for k, v in zh2.items():
            zh[k] = v
    except Exception:
        pass

    def resolve(name):
        n = _norm(name)
        if n in dan:
            return n
        if n in alias and alias[n] in dan:
            return alias[n]
        for cand in (n.replace("_", " "), n.replace(" ", "_")):
            if cand in dan:
                return cand
        return None

    cats = []
    for top in yaml_tree:
        if "测试" in top["name"]:
            continue
        tcats = {"id": top["name"], "name": top["name"], "groups": []}
        for grp in top["groups"]:
            gobj = {"name": grp["name"], "tags": []}
            for tag, cn in grp["tags"].items():
                r = resolve(tag)
                nm = r or _norm(tag)
                entry = {"src": "weilin", "name": nm, "zh": zh.get(nm) or cn}
                if r and r in dan:
                    entry["post_count"] = dan[r].get("post_count", 0)
                    entry["category"] = dan[r].get("category")
                gobj["tags"].append(entry)
            tcats["groups"].append(gobj)
        cats.append(tcats)

    in_wl = set()
    for c in cats:
        for g in c["groups"]:
            for t in g["tags"]:
                in_wl.add(t["name"])

    tagmap = {}
    char_series_wl = _load_char_series()
    for c in cats:
        for g in c["groups"]:
            for t in g["tags"]:
                # ffdkj 的 34 万条更准（WeiLin 有错译，如 highres=厚涂）
                best_zh = zh.get(t["name"]) or t.get("zh", "")
                e = {
                    "zh": best_zh, "cat": c["name"], "group": g["name"],
                    "sub": _subgroup(t["name"], g["name"]),
                    "post_count": t.get("post_count", 0),
                    "category": t.get("category"), "src": "weilin",
                }
                if t.get("category") == 4 or g["name"] in ("二次元角色", "角色"):
                    ser = _series_from_name(t["name"]) or char_series_wl.get(t["name"])
                    if ser:
                        e["series"] = ser
                tagmap[t["name"]] = e
    char_series = _load_char_series()
    artist_class = _load_artist_class()
    artist_spec = _load_artist_specialty()
    copy_media = _load_copyright_media()
    for name, o in dan.items():
        if name in in_wl:
            continue
        # Danbooru 全量也分桶：按它的 category
        cat = o.get("category")
        top = DAN_CAT_NAMES.get(cat, "其他")
        grp = general_group(name) if cat == 0 else ""
        entry = {
            "zh": zh.get(name.replace("_", " "), zh.get(name, "")),
            "cat": top, "group": grp, "sub": None,
            "post_count": o.get("post_count", 0),
            "category": cat, "src": "danbooru",
        }
        if cat == 4:
            ser = _series_from_name(name) or char_series.get(name)
            if ser:
                entry["series"] = ser
        if cat == 1:
            entry["group"] = artist_class.get(name) or "其他画师"
            sp = artist_spec.get(name)
            if sp:
                if sp.get("ero_label"):
                    entry["sub"] = sp["ero_label"]
                if sp.get("specialty"):
                    entry["specialty"] = sp["specialty"]
        if cat == 3:
            m = copy_media.get(name)
            if m:
                entry["media"] = COPYRIGHT_MEDIA_NAMES.get(m, m)
            # 作品也按「首字母/起首」粗分？留空
        tagmap[name] = entry

    # ── 角色 media：通过 series 找 copyright 的 media ──
    if copy_media:
        copy_names = {k for k, v in tagmap.items() if v.get("category") == 3}
        for nm, v in tagmap.items():
            if v.get("category") != 4:
                continue
            ser = v.get("series")
            if not ser:
                continue
            cn = _match_copyright(ser, copy_names)
            if cn and copy_media.get(cn):
                v["media"] = COPYRIGHT_MEDIA_NAMES.get(copy_media[cn], copy_media[cn])

    out = {"categories": cats, "tagmap": tagmap, "alias": alias,
           "meta": {"weilin_tags": len(in_wl), "danbooru_tags": len(dan),
                    "total": len(tagmap)}}
    os.makedirs(os.path.dirname(paths["built"]), exist_ok=True)
    tmp = paths["built"] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    os.replace(tmp, paths["built"])
    return paths["built"]


def _ensure():
    """加载已构建数据到内存。"""
    global _DATA, _LOADED_AT
    with _LOCK:
        if _DATA is not None:
            return _DATA
        p = _paths()["built"]
        if not os.path.isfile(p):
            build()
        with open(p, encoding="utf-8") as f:
            _DATA = json.load(f)
        _LOADED_AT = time.time()
        try:
            _apply_rename_zh(_DATA.get('tagmap') or {})
        except Exception:
            pass
        return _DATA


def release():
    global _DATA, _LOADED_AT
    with _LOCK:
        _DATA = None
        _LOADED_AT = 0.0
    return {"ok": True, "released": True}


def loaded():
    return _DATA is not None


# ------------------------------------------------------------------ 查询
# ------------------------------------------------------------------ 用户自定义
# 数据模型（v2，无限层级）：
#   nodes: [{"id":"n1","name":"大类","parent":"","order":0}, ...]
#          parent="" 表示顶层；parent 为父节点 id
#   tags:  [{"name":"tag","zh":"中文","parent":"n1","order":0}, ...]
#          parent="" 表示直接挂在顶层（无分类）
#   favs:  ["tag1", ...]
#   prompts: [{"title":"...","text":"..."}]
_USER_CUSTOM = None
_USER_LOCK = __import__("threading").Lock()


def _uc_path():
    base = os.path.join(_APP_DIR, "userdata", "prompt_tags")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "user_custom.json")


def _uc_migrate(raw):
    """把旧的 cats/groups/tags 结构迁移成新 nodes/tags。"""
    d = {"nodes": [], "tags": [], "favs": [], "prompts": [], "cat_renames": {},
         "element_favs": [], "element_fav_seeded": False}
    if not isinstance(raw, dict):
        return d
    # 新格式：含 nodes 键 → 直接采用
    if isinstance(raw.get("nodes"), list):
        for k in d:
            if isinstance(raw.get(k), list):
                d[k] = raw[k]
        if isinstance(raw.get("cat_renames"), dict):
            d["cat_renames"] = {str(a): str(b) for a, b in raw["cat_renames"].items()
                                if str(a).strip() and str(b).strip()}
        if raw.get("element_fav_seeded"):
            d["element_fav_seeded"] = True
        return d
    # 迁移时 favs/prompts 原样保留
    if isinstance(raw.get("favs"), list):
        d["favs"] = raw["favs"]
    if isinstance(raw.get("prompts"), list):
        d["prompts"] = raw["prompts"]
    if isinstance(raw.get("element_favs"), list):
        d["element_favs"] = raw["element_favs"]
    # 旧格式：cats → 顶层节点；groups → 子节点；tags.cat/group → 挂到对应节点
    id_by_name = {}
    for i, c in enumerate(raw.get("cats") or []):
        nm = (c.get("name") or "").strip()
        if nm:
            nid = "c_%d" % len(d["nodes"])
            d["nodes"].append({"id": nid, "name": nm, "parent": "", "order": len(d["nodes"])})
            id_by_name[nm] = nid
    for g in raw.get("groups") or []:
        cat = (g.get("cat") or "").strip()
        grp = (g.get("group") or "").strip()
        if not grp:
            continue
        pid = id_by_name.get(cat, "")
        gid = "g_%d" % len(d["nodes"])
        d["nodes"].append({"id": gid, "name": grp, "parent": pid, "order": len(d["nodes"])})
        id_by_name[cat + "\x00" + grp] = gid
    for t in raw.get("tags") or []:
        nm = (t.get("name") or "").strip()
        if not nm:
            continue
        cat = (t.get("cat") or "").strip()
        grp = (t.get("group") or "").strip()
        pid = id_by_name.get(cat + "\x00" + grp) or id_by_name.get(cat) or ""
        d["tags"].append({"name": nm, "zh": (t.get("zh") or "").strip(),
                          "parent": pid, "order": len(d["tags"])})
    return d


_ELEMENT_FAV_ROOT_NAME = "元素收藏"
_ELEMENT_FAV_ROOT_KIND = "element_fav_root"
_ELEMENT_FAV_PRESETS = [
    ("el_fav_people", "人物", {
        "id": "ef_sample_swordsman", "name": "银发剑士",
        "prompt": "silver_hair, long_hair, black_coat, long_sword",
        "description": "站在前景右侧，冷静警觉的剑士",
    }),
    ("el_fav_outfit", "服装配饰", {
        "id": "ef_sample_coat", "name": "黑色长风衣",
        "prompt": "black_coat, long_coat, belt",
        "description": "黑色长风衣，腰间束带，衣摆微湿",
    }),
    ("el_fav_action", "动作姿态", {
        "id": "ef_sample_stance", "name": "按剑而立",
        "prompt": "standing, hand_on_hilt, serious",
        "description": "在前景站立，手按剑柄，冷静警觉",
    }),
    ("el_fav_item", "物件道具", {
        "id": "ef_sample_sword", "name": "长剑",
        "prompt": "long_sword, unsheathed, steel_blade",
        "description": "一把冷色钢制长剑，剑身细长",
    }),
    ("el_fav_animal", "动物", {
        "id": "ef_sample_cat", "name": "黑猫",
        "prompt": "black_cat, yellow_eyes, sitting",
        "description": "后景窗台上的黑猫，金色眼睛",
    }),
]


def _el_uniq_node_id(nodes, base):
    used = {n.get("id") for n in nodes}
    cid = base
    k = 2
    while cid in used:
        cid = "%s_%d" % (base, k)
        k += 1
    return cid


def _el_uniq_fav_id(favs, base):
    used = {f.get("id") for f in favs}
    fid = base
    k = 2
    while fid in used:
        fid = "%s_%d" % (base, k)
        k += 1
    return fid


def _el_fav_root_node(d):
    nodes = d.get("nodes") or []
    for n in nodes:
        if n.get("kind") == _ELEMENT_FAV_ROOT_KIND:
            return n
    for n in nodes:
        if not (n.get("parent") or "") and n.get("name") == _ELEMENT_FAV_ROOT_NAME:
            return n
    return None


def _el_fav_subtree_ids(d, nid):
    nodes = d.get("nodes") or []
    ids = {str(nid)}
    changed = True
    while changed:
        changed = False
        for n in nodes:
            p = n.get("parent") or ""
            i = n.get("id")
            if p and p in ids and i and i not in ids:
                ids.add(i)
                changed = True
    return ids


def _uc_seed_element_favs(d):
    """首次初始化：建独立顶层「元素收藏」，下放几个预设分类，各放一个简单例子。
    只在 element_fav_seeded 不为真时执行；用户之后删除分类/例子不会再自动补回。"""
    changed = False
    if not isinstance(d.get("element_favs"), list):
        d["element_favs"] = []
        changed = True
    if d.get("element_fav_seeded"):
        return changed
    nodes = d.setdefault("nodes", [])
    root = _el_fav_root_node(d)
    if root is None:
        rid = _el_uniq_node_id(nodes, "el_fav_root")
        root = {"id": rid, "name": _ELEMENT_FAV_ROOT_NAME, "parent": "", "order": -1}
        nodes.append(root)
        changed = True
    if root.get("kind") != _ELEMENT_FAV_ROOT_KIND:
        root["kind"] = _ELEMENT_FAV_ROOT_KIND
        changed = True
    if root.get("name") != _ELEMENT_FAV_ROOT_NAME:
        root["name"] = _ELEMENT_FAV_ROOT_NAME
        changed = True
    if root.get("parent"):
        root["parent"] = ""
        changed = True
    children = [n for n in nodes if (n.get("parent") or "") == root["id"]]
    maxord = max([int(n.get("order") or 0) for n in children] + [0])
    favs = d["element_favs"]
    for i, (base_id, cname, sample) in enumerate(_ELEMENT_FAV_PRESETS):
        child = next((n for n in children if n.get("name") == cname), None)
        if child is None:
            cid = _el_uniq_node_id(nodes, base_id)
            child = {"id": cid, "name": cname, "parent": root["id"], "order": maxord + i + 1}
            nodes.append(child)
            children.append(child)
            changed = True
        exists = any((f.get("parent") or "") == child["id"] and (f.get("name") or "") == sample["name"]
                     for f in favs)
        if not exists:
            fid = _el_uniq_fav_id(favs, sample["id"])
            favs.append({
                "id": fid, "name": sample["name"], "prompt": sample["prompt"],
                "description": sample["description"], "parent": child["id"],
                "order": 0, "ts": int(__import__("time").time()),
            })
            changed = True
    d["element_fav_seeded"] = True
    return True


def _uc_load(force=False):
    global _USER_CUSTOM
    with _USER_LOCK:
        if _USER_CUSTOM is not None and not force:
            return _USER_CUSTOM
        p = _uc_path()
        raw = {}
        try:
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    raw = json.load(f)
        except Exception:
            raw = {}
        d = _uc_migrate(raw)
        try:
            _need_seed = _uc_seed_element_favs(d)
        except Exception:
            _need_seed = False
        if _need_seed:
            try:
                _p = _uc_path()
                _tmp = _p + ".tmp"
                with open(_tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False, indent=1)
                os.replace(_tmp, _p)
            except Exception:
                pass
        if force:
            return d
        _USER_CUSTOM = d
        return _USER_CUSTOM


def _uc_save(d):
    global _USER_CUSTOM
    with _USER_LOCK:
        p = _uc_path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
        _USER_CUSTOM = d
    return d


def user_custom():
    """前端编辑用：返回整份 user_custom。"""
    return _uc_load(force=True)


def _uc_find_node(d, nid):
    for n in d["nodes"]:
        if n.get("id") == nid:
            return n
    return None


def uc_add_node(name, parent=""):
    """新建节点（顶层或任意父下）。parent 是父节点 id。"""
    name = (name or "").strip()
    parent = (parent or "").strip()
    if not name:
        return {"ok": False, "error": "名字空"}
    d = _uc_load(force=True)
    if parent and not _uc_find_node(d, parent):
        parent = ""
    # 同父下重名 → 报错
    for n in d["nodes"]:
        if (n.get("parent") or "") == parent and n.get("name") == name:
            return {"ok": False, "error": "同层已存在同名"}
    nid = "n%d" % (len(d["nodes"]) + 1)
    while _uc_find_node(d, nid):
        nid = nid + "x"
    order = max([n.get("order") or 0 for n in d["nodes"] if (n.get("parent") or "") == parent] + [-1]) + 1
    d["nodes"].append({"id": nid, "name": name, "parent": parent, "order": order})
    _uc_save(d)
    return {"ok": True, "id": nid, "data": d}


def uc_del_node(nid):
    """删除节点及其所有子孙节点 + 挂着的 tags。"""
    nid = (nid or "").strip()
    d = _uc_load(force=True)
    # 收集子孙
    dead = set([nid])
    changed = True
    while changed:
        changed = False
        for n in d["nodes"]:
            if n.get("id") not in dead and (n.get("parent") or "") in dead:
                dead.add(n.get("id"))
                changed = True
    d["nodes"] = [n for n in d["nodes"] if n.get("id") not in dead]
    d["tags"] = [t for t in d["tags"] if (t.get("parent") or "") not in dead]
    if isinstance(d.get("element_favs"), list):
        d["element_favs"] = [f for f in d["element_favs"] if (f.get("parent") or "") not in dead]
    _uc_save(d)
    return {"ok": True, "data": d}


def uc_rename_node(nid, name):
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "名字空"}
    d = _uc_load(force=True)
    n = _uc_find_node(d, nid)
    if not n:
        return {"ok": False, "error": "节点不存在"}
    n["name"] = name
    _uc_save(d)
    return {"ok": True, "data": d}



def uc_rename_cat(old, new):
    """官方大类重命名：cat_renames[旧名] = 新名。new 空或等于旧名 → 清除映射。"""
    old = (old or "").strip()
    new = (new or "").strip()
    if not old:
        return {"ok": False, "error": "缺旧名"}
    d = _uc_load(force=True)
    rn = d.setdefault("cat_renames", {})
    if not new or new == old:
        rn.pop(old, None)
    else:
        # 防止冲突：新名不能和其他类的（新）名重复
        used = set()
        for c in (d.get("cat_renames") or {}).values():
            used.add(c)
        # 原名也不能和别人名字撞
        for k in list(rn):
            if k != old and rn.get(k) == new:
                return {"ok": False, "error": "名字已被占用：" + new}
        rn[old] = new
    _uc_save(d)
    return {"ok": True, "data": d, "name": new or old}


def uc_move_node(nid, parent="", before_id=""):
    """移动/排序节点：改 parent 或调整同层顺序（before_id 为空→排到末尾）。"""
    nid = (nid or "").strip()
    parent = (parent or "").strip()
    d = _uc_load(force=True)
    n = _uc_find_node(d, nid)
    if not n:
        return {"ok": False, "error": "节点不存在"}
    # 防止移到自己子孙里
    cur = parent
    while cur:
        if cur == nid:
            return {"ok": False, "error": "不能移到自己内部"}
        pn = _uc_find_node(d, cur)
        cur = (pn.get("parent") or "") if pn else ""
    n["parent"] = parent
    sibs = [x for x in d["nodes"] if (x.get("parent") or "") == parent and x.get("id") != nid]
    sibs.sort(key=lambda x: (x.get("order") or 0))
    if before_id:
        for i, x in enumerate(sibs):
            if x.get("id") == before_id:
                sibs.insert(i, n)
                break
        else:
            sibs.append(n)
    else:
        sibs.append(n)
    for i, x in enumerate(sibs):
        x["order"] = i
    _uc_save(d)
    return {"ok": True, "data": d}


def uc_add_tag(name, zh="", parent=""):
    """在节点（parent id）下加 tag；parent="" 顶层。"""
    name = (name or "").strip()
    parent = (parent or "").strip()
    if not name:
        return {"ok": False, "error": "tag 名空"}
    d = _uc_load(force=True)
    if parent and not _uc_find_node(d, parent):
        parent = ""
    for t in d["tags"]:
        if t.get("name") == name:
            t["zh"] = (zh or "").strip()
            t["parent"] = parent
            _uc_save(d)
            return {"ok": True, "data": d, "updated": True}
    order = len([t for t in d["tags"] if (t.get("parent") or "") == parent])
    d["tags"].append({"name": name, "zh": (zh or "").strip(),
                      "parent": parent, "order": order})
    _uc_save(d)
    return {"ok": True, "data": d}


def uc_del_tag(name):
    d = _uc_load(force=True)
    d["tags"] = [t for t in d["tags"] if t.get("name") != name]
    _uc_save(d)
    return {"ok": True, "data": d}


def uc_toggle_fav(name):
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "空"}
    d = _uc_load(force=True)
    favs = d["favs"]
    if name in favs:
        favs.remove(name)
        on = False
    else:
        favs.append(name)
        on = True
    _uc_save(d)
    return {"ok": True, "fav_on": on, "data": d}


def uc_add_prompt(title, text, parent=""):
    title = (title or "").strip()
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "内容空"}
    d = _uc_load(force=True)
    # 归属（类 id / 空 = 未归类）；与 tags 的 parent 同规则
    parent = (parent or "").strip()
    if parent:
        if not any(n.get("id") == parent for n in (d.get("nodes") or [])):
            parent = ""
    d["prompts"].append({"title": title, "text": text, "parent": parent})
    _uc_save(d)
    return {"ok": True, "data": d}


def uc_del_prompt(i):
    d = _uc_load(force=True)
    if 0 <= int(i) < len(d["prompts"]):
        d["prompts"].pop(int(i))
    _uc_save(d)
    return {"ok": True, "data": d}


# 兼容旧调用名（服务器/前端可能仍引用）
def uc_add_cat(name):
    return uc_add_node(name, "")


def uc_del_cat(name):
    d = _uc_load(force=True)
    for n in list(d["nodes"]):
        if (n.get("parent") or "") == "" and n.get("name") == name:
            return uc_del_node(n["id"])
    return {"ok": True, "data": d}


def uc_add_group(cat, group):
    d = _uc_load(force=True)
    pid = ""
    for n in d["nodes"]:
        if (n.get("parent") or "") == "" and n.get("name") == cat:
            pid = n["id"]
            break
    if not pid:
        r = uc_add_node(cat, "")
        if not r.get("ok"):
            return r
        pid = r["id"]
    return uc_add_node(group, pid)


def uc_del_group(cat, group):
    d = _uc_load(force=True)
    for n in list(d["nodes"]):
        if n.get("name") == group:
            pn = _uc_find_node(d, n.get("parent") or "")
            if pn and pn.get("name") == cat:
                return uc_del_node(n["id"])
    return {"ok": True, "data": d}


def list_categories():
    d = _ensure()
    out = []
    # Danbooru 全量的 5 个大类（没有 WeiLin 的 group 结构）
    extra_counts = {}
    for v in d["tagmap"].values():
        if v.get("src") == "danbooru":
            c = v.get("cat") or "其他"
            extra_counts[c] = extra_counts.get(c, 0) + 1
    # 每个 Danbooru 大类的 group 分布（通用有自动分组；角色按 series）
    extra_groups = {}
    series_counts = {}
    for name, v in d["tagmap"].items():
        if v.get("src") != "danbooru":
            if v.get("series"):
                series_counts[v["series"]] = series_counts.get(v["series"], 0) + 1
            continue
        c = v.get("cat") or "其他"
        if c == "角色":
            ser = v.get("series")
            if ser:
                series_counts[ser] = series_counts.get(ser, 0) + 1
            continue
        if c == "作品":
            med = v.get("media") or "未分类"
            dct = extra_groups.setdefault(c, {})
            dct[med] = dct.get(med, 0) + 1
            continue
        g = v.get("group") or ""
        if g:
            dct = extra_groups.setdefault(c, {})
            dct[g] = dct.get(g, 0) + 1
    # 角色大类的 groups：先按 media（动漫/游戏/漫画/真人），再按 series
    media_counts = {}
    for v in d["tagmap"].values():
        if v.get("category") == 4 and v.get("media"):
            media_counts[v["media"]] = media_counts.get(v["media"], 0) + 1
    char_series = sorted(series_counts.items(), key=lambda x: -x[1])[:200]
    # media 组名带前缀 "【媒体】" 区分（用 name 前加标记，前端可识别）
    ch = {}
    for k in ("游戏", "动漫", "漫画", "真人"):
        if media_counts.get(k):
            ch[k] = media_counts[k]
    for k, n in char_series:
        ch[k] = n
    extra_groups["角色"] = ch
    # series 的中文名（从 tagmap 的 copyright 查：name 本身或 name_(series)）
    tm_all = d["tagmap"]
    series_zh = {}
    for k, _ in char_series:
        cand = [k, k + "_(series)", k.replace("_", " ")]
        for cnd in cand:
            v = tm_all.get(cnd)
            if v and v.get("zh"):
                series_zh[k] = v["zh"]
                break
    for _k, _v in list(series_zh.items()):
        if _k in RENAME_ZH:
            series_zh[_k] = RENAME_ZH[_k]
    extra_groups_zh = series_zh
    for cname in ("通用", "画师", "作品", "角色", "元数据"):
        if extra_counts.get(cname):
            gl = extra_groups.get(cname, {})
            glist = sorted(gl.items(), key=lambda x: -x[1])
            groups = []
            if cname == "角色":
                # media 组强制在前（游戏/动漫/漫画/真人）
                media_items = [(k, v) for k, v in glist if k in ("游戏", "动漫", "漫画", "真人")]
                other_items = [(k, v) for k, v in glist if k not in ("游戏", "动漫", "漫画", "真人")]
                glist = media_items + other_items
            for k, v in glist:
                g = {"name": k, "count": v, "subs": []}
                if k in ("游戏", "动漫", "漫画", "真人") and cname == "角色":
                    g["media"] = True
                if cname == "通用":
                    g["parent"] = GROUP_PARENT.get(k, "其他")
                if extra_groups_zh.get(k):
                    g["zh"] = extra_groups_zh[k]
                groups.append(g)
            out.append({"name": cname, "groups": groups,
                        "count": extra_counts[cname], "src": "danbooru"})
    for c in d["categories"]:
        groups = []
        for g in c["groups"]:
            subs = {}
            for t in g["tags"]:
                sub = t.get("sub") or ""
                subs[sub] = subs.get(sub, 0) + 1
            groups.append({"name": g["name"], "count": len(g["tags"]),
                           "subs": [{"name": k, "count": v} for k, v in subs.items() if k]})
        out.append({"name": c["name"],
                    "groups": groups,
                    "count": sum(g["count"] for g in groups)})
    # ── 用户自定义：★ 收藏（放最前，永远第一）──
    uc = _uc_load()
    fav_count = len(uc.get("favs") or [])
    out.insert(0, {"name": "★ 收藏", "groups": [], "count": fav_count, "src": "user",
                   "is_custom": True})
    # 官方大类重命名映射（cat_renames：原名 → 新名）
    rn = uc.get("cat_renames") or {}
    if rn:
        for item in out:
            nm = item.get("name")
            if nm in rn and rn[nm]:
                item["orig"] = nm
                item["name"] = rn[nm]
    # 用户树（无限层级）直接以 nodes 形式返回，前端用它渲染「我的分类」
    return {"categories": out, "meta": d["meta"],
            "user": {"nodes": uc.get("nodes") or [], "tags": uc.get("tags") or []}}


def _apply_rename_zh(tm):
    """把 tagmap 里含「我的英雄学院」的 zh 改成「我的鬼子学院」。"""
    if not RENAME_ZH:
        return
    for k, v in tm.items():
        z = v.get("zh")
        if not z:
            continue
        if z in RENAME_ZH:
            v["zh"] = RENAME_ZH[z]
        elif "我的英雄学院" in z:
            v["zh"] = z.replace("我的英雄学院", "我的鬼子学院")


def uc_add_element_fav(parent, name, prompt, description):
    """收藏一个元素到「元素收藏」下指定子分类（parent 非法则落到根上）。"""
    name = str(name or "").strip()[:200]
    prompt = str(prompt or "").strip()[:4000]
    description = str(description or "").strip()[:2000]
    if not (name or prompt or description):
        return {"ok": False, "error": "元素内容为空"}
    d = _uc_load(force=True)
    root = _el_fav_root_node(d)
    if not root:
        return {"ok": False, "error": "元素收藏未初始化"}
    root_id = root.get("id")
    parent = str(parent or "").strip()
    if parent not in _el_fav_subtree_ids(d, root_id):
        parent = root_id
    favs = d.setdefault("element_favs", [])
    for f in favs:
        if ((f.get("parent") or "") == parent and (f.get("name") or "") == name
                and (f.get("prompt") or "") == prompt and (f.get("description") or "") == description):
            return {"ok": True, "id": f.get("id"), "existing": True, "data": d}
    fid = _el_uniq_fav_id(favs, "ef_%d" % int(__import__("time").time() * 1000))
    order = max([int(f.get("order") or 0) for f in favs if (f.get("parent") or "") == parent] + [-1]) + 1
    favs.append({"id": fid, "name": name, "prompt": prompt, "description": description,
                 "parent": parent, "order": order, "ts": int(__import__("time").time())})
    _uc_save(d)
    return {"ok": True, "id": fid, "data": d}


def uc_del_element_fav(fid):
    fid = str(fid or "").strip()
    d = _uc_load(force=True)
    before = len(d.get("element_favs") or [])
    d["element_favs"] = [f for f in (d.get("element_favs") or []) if f.get("id") != fid]
    if len(d["element_favs"]) != before:
        _uc_save(d)
    return {"ok": True, "removed": before - len(d["element_favs"]), "data": d}


def list_tags(cat=None, group=None, sub=None, q="", page=1, page_size=60,
              sort="count", src=None, has_image=False, series=None, media=None,
              user_parent=None):
    d = _ensure()
    tm = d["tagmap"]
    img = _load_tag_images() if has_image else None

    uc = _uc_load()
    uc_tags = uc.get("tags") or []
    favs = uc.get("favs") or []

    # 用户自定义节点下的 tags（user_parent = 节点 id）
    if user_parent is not None and user_parent != "":
        up = str(user_parent)
        out = [t for t in uc_tags if (t.get("parent") or "") == up]
        q3 = (q or "").lower().strip()
        if q3:
            out = [t for t in out
                   if q3 in (t.get("name") or "").lower() or q3 in (t.get("zh") or "").lower()]
        out.sort(key=lambda t: (t.get("order") or 0))
        ps = max(1, min(500, int(page_size)))
        start = (max(1, int(page)) - 1) * ps
        return {"items": [{"name": t.get("name"), "zh": t.get("zh", ""),
                           "cat": "自定义", "group": "", "sub": "",
                           "post_count": 0, "src": "user",
                           "category": 0, "series": "", "media": ""}
                          for t in out[start:start + ps]],
                "total": len(out), "page": max(1, int(page)), "page_size": ps}

    # 「★ 收藏」：只返回 favs（zh 可从自定义 tag 取）
    _uc_by_name = {}
    for _ut in (uc.get("tags") or []):
        _n = (_ut.get("name") or "").strip()
        if _n:
            _uc_by_name[_n] = _ut
    if cat == "★ 收藏":
        q2 = (q or "").lower().strip()
        out = []
        for nm in favs:
            nm_l = nm.lower()
            _u = _uc_by_name.get(nm) or {}
            base = tm.get(nm) or {"zh": _u.get("zh", ""), "cat": _u.get("cat") or "收藏",
                                  "group": _u.get("group"), "post_count": 0}
            if not base.get("zh") and _u.get("zh"):
                base = dict(base, zh=_u["zh"])
            if q2 and q2 not in nm_l:
                if not (base.get("zh") and q2 in base["zh"].lower()):
                    continue
            out.append((nm, base))
        if sort == "name": out.sort(key=lambda x: x[0])
        total = len(out)
        ps = max(1, min(500, int(page_size)))
        start = (max(1, int(page)) - 1) * ps
        return {"items": [{"name": n, "zh": v.get("zh", ""), "cat": v.get("cat"),
                           "group": v.get("group"), "sub": v.get("sub"),
                           "post_count": v.get("post_count", 0), "src": v.get("src"),
                           "category": v.get("category"), "series": v.get("series"),
                           "media": v.get("media"), "fav": True}
                          for n, v in out[start:start + ps]],
                "total": total, "page": max(1, int(page)), "page_size": ps}

    items = []
    q = (q or "").lower().strip()
    # 自定义 tag 合并进候选（用 tagmap 同名则覆盖 zh）
    all_tm = dict(tm)
    for ut in uc_tags:
        un = (ut.get("name") or "").strip()
        if not un:
            continue
        base = dict(all_tm.get(un) or {})
        base.update({
            "zh": (ut.get("zh") or base.get("zh") or ""),
            "cat": (ut.get("cat") or base.get("cat") or "自定义"),
            "group": (ut.get("group") or base.get("group") or ""),
            "src": "user",
            "post_count": base.get("post_count", 0),
        })
        all_tm[un] = base

    # 官方大类重命名：入参 cat 如果是新名 → 映射回原名去比较
    _orig_cat = cat
    if cat:
        _rn = uc.get("cat_renames") or {}
        for _o, _n in _rn.items():
            if _n == cat:
                _orig_cat = _o
                break
    for name, v in all_tm.items():
        if has_image and not img.get(name):
            continue
        if _orig_cat and v.get("cat") != _orig_cat:
            continue
        if group and v.get("group") != group:
            continue
        if sub and (v.get("sub") or "") != sub:
            continue
        if series and (v.get("series") or "") != series:
            continue
        if media and (v.get("media") or "") != media:
            continue
        if src and v.get("src") != src:
            continue
        if q:
            hit = q in name.lower() or q in (v.get("zh") or "").lower()
            if not hit:
                continue
        items.append((name, v))

    # 别名搜索：q 是某个别名 → 把它的 consequent 也带出来
    alias_hit_names = []
    if q:
        for a, b in (d.get("alias") or {}).items():
            if q and q in a.lower():
                if b in tm and b not in [x[0] for x in items]:
                    alias_hit_names.append((b, tm[b], a))
        for b, v, a in alias_hit_names:
            items.append((b, dict(v, alias_of=a)))

    if sort == "count":
        items.sort(key=lambda x: x[1].get("post_count", 0), reverse=True)
    elif sort == "name":
        items.sort(key=lambda x: x[0])
    elif sort == "zh":
        items.sort(key=lambda x: (x[1].get("zh") or "", x[0]))

    total = len(items)
    page = max(1, int(page))
    ps = max(1, min(500, int(page_size)))
    start = (page - 1) * ps
    chunk = items[start:start + ps]
    return {
        "items": [dict({"name": n, "zh": v.get("zh", ""), "cat": v.get("cat"),
                        "group": v.get("group"), "sub": v.get("sub"),
                        "post_count": v.get("post_count", 0),
                        "src": v.get("src"), "category": v.get("category"),
                        "series": v.get("series"), "media": v.get("media")},
                       **({"img": img.get(n)} if img and img.get(n) else {}),
                       **({"alias_of": v.get("alias_of")} if v.get("alias_of") else {}))
                  for n, v in chunk],
        "total": total, "page": page, "page_size": ps,
    }


def resolve_tag(name):
    """一个名字（含别名/空格写法）解析成 Danbooru 真名。找不到返回 None。"""
    d = _ensure()
    n = _norm(name)
    if n in d["tagmap"]:
        return n
    al = d.get("alias") or {}
    if n in al:
        return al[n]
    # 空格 / 下划线
    for cand in (n.replace("_", " "), n.replace(" ", "_")):
        if cand in d["tagmap"]:
            return cand
        if cand in al:
            return al[cand]
    return None
