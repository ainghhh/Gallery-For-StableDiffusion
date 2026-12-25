# -*- coding: utf-8 -*-
"""DeepSeek 提示词推荐：基于已选 tag，推荐该补的 tag。

对外接口（server 薄壳调用）：
  recommend(selected, neg, count=24) -> {ok, items:[{name,zh,reason}], error}
  配置从 settings.json 的 llm 对象读取：
    {"key": "sk-...", "base_url": "https://api.deepseek.com", "model": "deepseek-chat"}

实现：
  1. 读已选 tag（草稿正向）
  2. 调用 DeepSeek chat/completions，让它输出 JSON 数组的 tag 名
  3. 把结果在 local tagmap 里查中文，找不到的丢弃
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

_CFG = {}


def configure(app_dir=None):
    if app_dir:
        _CFG["app_dir"] = app_dir


def _settings_path():
    return os.path.join(_CFG.get("app_dir") or ".", "userdata", "settings.json")


def load_llm_cfg():
    """读 settings.json 的 llm 字段。兼容只有 key/base_url/model/mode 的旧数据。"""
    default = {"key": "", "base_url": "https://opencode.ai/zen/go/v1",
               "model": "deepseek-v4.1-flash", "mode": "click",
               "provider": "custom", "reasoning": "off"}
    try:
        with open(_settings_path(), encoding="utf-8") as f:
            s = json.load(f)
        llm = s.get("llm") or {}
        return {
            "key": str(llm.get("key") or "").strip(),
            "base_url": (str(llm.get("base_url") or default["base_url"]).rstrip("/")),
            "model": str(llm.get("model") or default["model"]).strip(),
            "mode": str(llm.get("mode") or "click").strip(),   # click | auto
            "provider": str(llm.get("provider") or "custom").strip().lower(),  # 供应商
            "reasoning": str(llm.get("reasoning") or "off").strip().lower(),   # off|low|medium|high|default
        }
    except Exception:
        return default


def save_llm_cfg(key=None, base_url=None, model=None, mode=None,
                 provider=None, reasoning=None):
    """写 settings.json 的 llm 字段（只改传入的）。"""
    p = _settings_path()
    try:
        with open(p, encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    llm = s.get("llm") or {}
    if key is not None:
        llm["key"] = str(key).strip()
    if base_url is not None:
        llm["base_url"] = str(base_url).strip().rstrip("/")
    if model is not None:
        llm["model"] = str(model).strip()
    if mode is not None:
        llm["mode"] = str(mode).strip()
    if provider is not None:
        llm["provider"] = str(provider).strip().lower()
    if reasoning is not None:
        llm["reasoning"] = str(reasoning).strip().lower()
    s["llm"] = llm
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}

PROMPT = """You are a Danbooru tag expert. The user is building an SD prompt.

Selected tags so far (positive):
{selected}

{neg_block}
{ctx_block}
{exclude_block}{popular_block}Suggest {count} MORE Danbooru tags that should be added next to make the prompt complete,
specific and high-quality. Follow Danbooru tag conventions (lowercase, underscores).
One tag per item, exactly as it appears on Danbooru.

Return ONLY a JSON array of objects: [{{"tag": "long_hair", "why": "short reason"}}]
No markdown, no prose."""

# 上下文提示（当前浏览的分类/组/子组/系列/媒体）
CTX_BLOCK = """Current browse context (the user is viewing this category):
  category: {cat}
  group:    {group}
{extra}IMPORTANT: every suggested tag MUST belong to this category/group (or be directly relevant to the selected tags if this context is "all"). Do not suggest tags from unrelated categories."""





def _popular_in_ctx(ctx, limit=40):
    """当前分类下最热门的 tag 名（知识面 + 防重复）。"""
    if not ctx:
        return []
    cat = str(ctx.get("cat") or "").strip()
    group = str(ctx.get("group") or "").strip()
    if not cat:
        return []
    try:
        import prompt_tags as PT
        d = PT._ensure()
        tm = d.get("tagmap") or {}
    except Exception:
        return []
    items = []
    for name, v in tm.items():
        if v.get("cat") != cat:
            continue
        if group and (v.get("group") or "") != group:
            continue
        items.append((name, v.get("post_count", 0) or 0))
    items.sort(key=lambda x: -x[1])
    return [n for n, _ in items[:limit]]


def _ctx_text(ctx):
    """把 ctx dict 变成提示段落。"""
    if not ctx:
        return ""
    cat = str(ctx.get("cat") or "").strip()
    group = str(ctx.get("group") or "").strip()
    sub = str(ctx.get("sub") or "").strip()
    series = str(ctx.get("series") or "").strip()
    media = str(ctx.get("media") or "").strip()
    if not (cat or group or sub or series or media):
        return ""
    extra = ""
    if sub:
        extra += f"  sub-group: {sub}\n"
    if series:
        extra += f"  series (character franchise): {series}\n"
    if media:
        extra += f"  media (work type): {media}\n"
    return CTX_BLOCK.format(cat=cat or "(all)", group=group or "(all)", extra=extra)


# ---------------------------------------------------------------------------
# 多供应商 / 中转站 · 思考强度适配
# ---------------------------------------------------------------------------
PROVIDER_DEFAULTS = {
    "openai":    "https://api.openai.com/v1",
    "deepseek":  "https://api.deepseek.com/v1",
    "qwen":      "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "zhipu":     "https://open.bigmodel.cn/api/paas/v4",
    "moonshot":  "https://api.moonshot.cn/v1",
    "openrouter":"https://openrouter.ai/api/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini":    "https://generativelanguage.googleapis.com",
    "custom":    "https://opencode.ai/zen/go/v1",
}

def provider_base(provider, current=""):
    cur = str(current or "").strip().rstrip("/")
    if cur:
        return cur
    return PROVIDER_DEFAULTS.get(str(provider or "").strip().lower(), PROVIDER_DEFAULTS["custom"])

def _reasoning_params(provider, reasoning):
    """返回要并入请求体的思考相关字段。
       reasoning: off | low | medium | high | default(不发)
    """
    r = str(reasoning or "off").strip().lower()
    p = str(provider or "custom").strip().lower()
    if r == "default":
        return {}
    off = (r == "off")
    level = "low" if r == "minimal" else r   # minimal → low（各家基本没有 minimal）
    if p == "openai":
        return {"reasoning_effort": "none" if off else level}
    if p == "deepseek":
        return {"thinking": {"type": "disabled"}} if off else {"thinking": {"type": "enabled"}, "reasoning_effort": level}
    if p == "qwen":
        return {"enable_thinking": False} if off else {"enable_thinking": True}
    if p == "zhipu":
        return {"thinking": {"type": "disabled"}} if off else {"thinking": {"type": "enabled"}, "reasoning_effort": level}
    if p == "openrouter":
        return {"reasoning": {"enabled": False}} if off else {"reasoning": {"effort": level}}
    if p == "moonshot":
        # K3 系列始终思考，只能视作「开」；off 时不发参数
        return {} if off else {"reasoning_effort": level}
    # custom（中转站）/ 兼容 OpenAI 的老习惯
    return {"reasoning_effort": "off" if off else level}

def _http_json(url, body, headers, timeout):
    import urllib.request
    import urllib.error
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "ignore")[:400]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code}: {detail}")

def _extract_text(provider, d):
    p = str(provider or "custom").strip().lower()
    if p == "anthropic":
        parts = d.get("content") or []
        txt = "".join(x.get("text", "") for x in parts if isinstance(x, dict) and x.get("type") == "text")
        return txt
    if p == "gemini":
        cand = (d.get("candidates") or [{}])[0]
        parts = ((cand.get("content") or {}).get("parts")) or []
        return "".join(x.get("text", "") for x in parts if isinstance(x, dict)).strip()
    return d["choices"][0]["message"]["content"]

def _post_llm(cfg, messages, max_tokens=2000, temperature=0.5, timeout=120):
    """按 provider 发请求；思考参数导致 400 时去掉思考参数自动重试一次。"""
    provider = str(cfg.get("provider") or "custom").strip().lower()
    key = str(cfg.get("key") or "").strip()
    base = provider_base(provider, cfg.get("base_url"))
    model = str(cfg.get("model") or "").strip()
    reasoning = str(cfg.get("reasoning") or "off").strip().lower()

    if provider == "anthropic":
        url = base.rstrip("/") + "/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-01-01",
        }
        sys_txt = ""
        msgs = []
        for m in messages:
            if m.get("role") == "system":
                sys_txt += (m.get("content") or "")
            else:
                msgs.append({"role": m.get("role"), "content": m.get("content") or ""})
        body = {"model": model, "max_tokens": int(max_tokens), "messages": msgs}
        if sys_txt:
            body["system"] = sys_txt
        if reasoning == "off":
            body["thinking"] = {"type": "disabled"}
        elif reasoning != "default":
            body["thinking"] = {"type": "enabled", "budget_tokens": 1024}
        try:
            d = _http_json(url, body, headers, timeout)
        except RuntimeError as e:
            if "thinking" in str(e) and ("disabled" in body or "enabled" in body):
                body.pop("thinking", None)
                d = _http_json(url, body, headers, timeout)
            else:
                raise
        return _extract_text("anthropic", d)

    if provider == "gemini":
        url = (base.rstrip("/") + "/v1beta/models/" + model + ":generateContent?key=" + urllib.request.quote(key))
        headers = {"Content-Type": "application/json"}
        sys_txt = ""
        contents = []
        for m in messages:
            role = m.get("role")
            if role == "system":
                sys_txt += (m.get("content") or "")
            else:
                contents.append({"role": "model" if role == "assistant" else "user",
                                 "parts": [{"text": m.get("content") or ""}]})
        gen = {"temperature": float(temperature), "maxOutputTokens": int(max_tokens)}
        if reasoning == "off":
            gen["thinkingConfig"] = {"thinkingBudget": 0}
        body = {"contents": contents, "generationConfig": gen}
        if sys_txt:
            body["systemInstruction"] = {"parts": [{"text": sys_txt}]}
        try:
            d = _http_json(url, body, headers, timeout)
        except RuntimeError as e:
            if "thinking" in str(e):
                gen.pop("thinkingConfig", None)
                d = _http_json(url, body, headers, timeout)
            else:
                raise
        return _extract_text("gemini", d)

    # —— OpenAI 兼容（openai / deepseek / qwen / zhipu / moonshot / openrouter / custom）——
    url = base.rstrip("/") + "/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + key,
        "x-opencode-session": "dsh-web-session",
        "User-Agent": "dsh/0.1",
    }
    body = {"model": model, "messages": messages,
            "temperature": float(temperature), "max_tokens": int(max_tokens)}
    rp = _reasoning_params(provider, reasoning)
    body.update(rp)
    try:
        d = _http_json(url, body, headers, timeout)
    except RuntimeError as e:
        # 中转站/模型不支持思考参数 → 去掉重试一次
        if rp and ("HTTP 400" in str(e) or "HTTP 422" in str(e)):
            for k in rp:
                body.pop(k, None)
            d = _http_json(url, body, headers, timeout)
        else:
            raise
    return _extract_text(provider, d)


def _call_api(cfg, messages, timeout=60):
    return _post_llm(cfg, messages, max_tokens=2000, temperature=0.6, timeout=timeout)


def call_chat(cfg, system, user, max_tokens=2000):
    """通用 chat 调用（MOSS 扩写/明细扩写共用）。"""
    return _post_llm(cfg, [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ], max_tokens=max_tokens, temperature=0.5, timeout=120)

def _parse_json_array(text):
    """从 LLM 回复里拿 JSON 数组（容忍 ```json 包裹、多余文字）。"""
    if not text:
        return []
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
    except Exception:
        # 尝试修掉 trailing comma
        try:
            arr = json.loads(re.sub(r",\s*([}\]])", r"\1", m.group(0)))
        except Exception:
            return []
    return arr if isinstance(arr, list) else []


# ---------------------------------------------------------------------------
# MOSS-Image 扩写：tag 串 → 成段英文散文提示词（按本地 MOSS 手册规则）
# ---------------------------------------------------------------------------
MOSS_SYSTEM = """You are an expert at writing MOSS-Image prompts.

MOSS-Image is a 5B single-stream DiT with Qwen3.5-9B text encoder and FLUX.2 VAE.
It reads full natural-language paragraphs (not tag lists), strongly understands
long sentences, and is especially good at rendering text inside images.

Rules you MUST follow:
1. Write ONE continuous English paragraph (or 2-3 short paragraphs), 120-260 words.
   NOT a tag list. NOT bullet points.
2. FIRST sentence = lighting + medium/lens/camera/framing/depth-of-field.
   (Light must come first: it sets the color temperature for everything after.)
3. Then describe the subject: apparent age, bone structure, hair color/texture,
   eyes, expression, clothing, accessories — as facts.
4. Actions in static result form ("shirt already pushed up above the waist"),
   NEVER present progressive ("she is pulling her shirt up") — present tense
   causes extra hands.
5. Then the scene: specific place + materials (not just "indoors").
6. End with skin/material/grain + shadow lock (e.g. "realistic shadow falloff,
   zero flat front fill light").
7. FORBIDDEN: quality words (masterpiece, best quality, 8k), booru tags
   (1girl, solo, waifu), SD weight syntax ((x:1.2)), anything the camera
   cannot see (smell, sound, thoughts), "beautiful/gorgeous" empty adjectives.
8. In-image text: quote it with double quotes and state position + size + style,
   e.g. a small sign on the wall reading "ROOM 302".
9. If a negative prompt is requested, give tiered negative: worst quality,
   bad anatomy, watermark, jpeg artifact, blurry, etc.
10. EVERY tag in the selected-tags list MUST appear in your prompt — none may be
    dropped, merged away or omitted. If a tag names an explicit act or body part
    (e.g. "sex", "vaginal", "fellatio", "pussy", "penis", "creampie"), you MUST still
    state it plainly in the English paragraph (use the natural English phrase, not a
    euphemism). Never silently skip a tag you cannot place — instead work it into the
    scene explicitly.
11. Before output, self-check: every original tag name (or its clear English phrase)
    appears somewhere in the prompt. If any is missing, add it.
12. The examples above are only format illustrations — never copy their wording, props, or specific phrases verbatim. Always write fresh, varied descriptions.
13. Output ONLY a JSON object:
    {"prompt": "the English paragraph...", "negative": "the negative prompt..."}
    No markdown, no prose around it.
"""



def _elements_context(elements):
    """元素框上下文：每个元素有独立的 name / prompt(提示词) / description。
       只有存在非空元素时返回文本；没有元素时返回空串（调用方保持原样）。"""
    if not isinstance(elements, (list, tuple)):
        return ""
    rows = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        nm = str(el.get("name") or "").strip()[:120]
        pr = str(el.get("prompt") or "").strip()[:3000]
        ds = str(el.get("description") or "").strip()[:2000]
        if not nm and not pr and not ds:
            continue
        lines = []
        if nm:
            lines.append("  name: %s" % nm)
        if pr:
            lines.append("  prompt tags: %s" % pr)
        if ds:
            lines.append("  description: %s" % ds)
        rows.append("Element %d:\n%s" % (len(rows) + 1, "\n".join(lines)))
    if not rows:
        return ""
    header = (
        "SCENE ELEMENTS — DISTINCT ELEMENTS IN THE SAME IMAGE (user-provided; keep each element separate):\n"
        "The global selected tags describe the overall scene/image. Each element below is a DIFFERENT character, "
        "creature, or object. Its prompt tags belong ONLY to that element and its description explains what it is, "
        "where it is, and how it relates to the scene or other elements.\n"
        "CRITICAL — DISTINGUISH EVERY ELEMENT:\n"
        "- Never merge, swap, drop, blur, or misattribute any element's tags or traits.\n"
        "- Every prompt tag listed under an element must appear in the prompt and MUST be attached to that element only.\n"
        "- In the prose, clearly identify and distinguish each element (by appearance, clothing, species, position, pose, action, role, etc.) so a reader can tell which details belong to which element.\n"
        "- Use each element's description to guide its identity/role, and keep all elements consistent with the global selected tags and user instructions.\n"
        "ELEMENTS:\n"
    )
    return header + "\n".join(rows) + "\nEND OF ELEMENTS (the global selected tags still apply to the whole scene)."


def expand(tags, negative="", extra="", count_hint="", style="", lang="en", armor=False, elements=None):
    """把 tag 串（或一句话）扩写成 MOSS-Image 英文散文提示词。
       armor 参数仅为兼容旧接口保留，不产生任何效果。"""
    cfg = load_llm_cfg()
    if not cfg["key"]:
        return {"ok": False, "error": "未配置 API key（设置里填）"}
    tags = str(tags or "").strip()
    _el_block = _elements_context(elements)
    if not tags and not _el_block:
        return {"ok": False, "error": "草稿为空"}
    user = f"""Write a MOSS-Image prompt based on these selected tags / brief:

{tags}

{("Extra instruction: " + extra) if extra else ""}
{("Style: " + style) if style else ""}
Return ONLY the JSON object {{"prompt": "...", "negative": "..."}}."""
    if _el_block:
        _marker = "\nReturn ONLY the JSON object"
        _head, _sep, _tail = user.partition(_marker)
        user = _head + "\n" + _el_block + _sep + _tail


    try:
        content = _call_api(cfg, [
            {"role": "system", "content": MOSS_SYSTEM},
            {"role": "user", "content": user},
        ])
    except Exception as e:
        return {"ok": False, "error": f"调用失败: {str(e)[:200]}"}

    obj = _parse_json_object(content)
    if not obj:
        # 退一步：整个回复当 prompt
        return {"ok": True, "prompt": content.strip()[:4000], "negative": negative or "",
                "missing": _missing_tags(tags, content or "")}

    prompt = str(obj.get("prompt") or obj.get("text") or "").strip()
    neg = str(obj.get("negative") or negative or "").strip()

    # ── 覆盖检查：已选 tag 是否都出现在 prompt 里 ────────────────────────────
    missing = _missing_tags(tags, prompt)
    tries = 0
    while missing and tries < 2:
        tries += 1
        fix_user = (
            "Your previous MOSS-Image prompt DROPPED these required tags:\n"
            + ", ".join(missing) + "\n\n"
            "Rewrite the prompt so EVERY one of these tags appears explicitly "
            "(plain English phrase is fine, no euphemism). Keep everything else.\n\n"
            "Previous prompt:\n" + prompt + "\n\n"
            + ((_el_block + "\n\n") if _el_block else "")
            + "Return ONLY the JSON object {\"prompt\": \"...\", \"negative\": \"...\"}."
        )
        try:
            c2 = _call_api(cfg, [
                {"role": "system", "content": MOSS_SYSTEM},
                {"role": "user", "content": fix_user},
            ])
            o2 = _parse_json_object(c2)
            if o2 and (o2.get("prompt") or o2.get("text")):
                prompt = str(o2.get("prompt") or o2.get("text")).strip()
                if o2.get("negative"):
                    neg = str(o2.get("negative")).strip()
                missing = _missing_tags(tags, prompt)
        except Exception:
            break

    return {"ok": True, "prompt": prompt, "negative": neg, "missing": missing}


def _missing_tags(tags_str, prompt):
    """返回 tags_str 里在 prompt 中找不到的 tag。

    规则：
      · 单字 tag（sex / nude / vaginal）→ 原词必须出现（词边界、大小写不敏感）
      · 下划线组合（long_hair）→ 全部 token 都出现在 prompt 即可
        （自然语言里写成 "long dark brown hair" 也算）
    """
    low = (prompt or "").lower()
    low_norm = re.sub(r"[_\s\-/]+", " ", low)
    out = []
    for t in str(tags_str or "").split(","):
        t = t.strip().lower()
        if not t:
            continue
        cand = re.sub(r"[()\[\]{}:]", " ", t).strip()
        toks = [x for x in re.split(r"[_\s]+", cand) if x]
        if not toks:
            continue
        if len(toks) == 1:
            # 单词：要求整词出现
            if not re.search(r"\b" + re.escape(toks[0]) + r"\b", low):
                out.append(t)
        else:
            # 组合：每个 token 都要出现
            if not all(re.search(r"\b" + re.escape(tok) + r"\b", low_norm) for tok in toks):
                out.append(t)
    return out



# 精细扩写用常量
SKIP_CATS = {"画师", "元数据", "反向提示词", "角色", "作品", "汉服"}
BODY_GROUPS = ["皮肤", "身材", "脸型", "头发", "面部", "耳朵", "眉毛",
               "眼睛", "瞳孔", "嘴巴", "指甲"]
CLOTHES_EXCLUDED = ["材质", "装饰", "花纹"]


def expand_detailed(selected, negative="", per_cat=None, extra_requirement="", armor=False, elements=None):
    cfg = load_llm_cfg()
    if not cfg["key"]:
        return {"ok": False, "error": "未配置 API key（设置里填）", "sections": []}
    selected = [t.strip() for t in str(selected or "").split(",") if t.strip()]
    if not selected:
        return {"ok": False, "error": "草稿为空，先选几个 tag", "sections": []}

    try:
        import prompt_tags as PT
        d = PT._ensure()
        tm = d.get("tagmap") or {}
    except Exception as e:
        return {"ok": False, "error": f"读 tagmap 失败: {e}", "sections": []}

    by_cat = {}
    for n, v in tm.items():
        by_cat.setdefault(v.get("cat") or "", []).append((n, v))

    def top_names(cat, group=None, group_not=None, limit=80):
        out = []
        for n, v in by_cat.get(cat) or []:
            g = v.get("group") or ""
            if group is not None and g != group:
                continue
            if group_not is not None and g in group_not:
                continue
            # 脏名过滤：SD 权重语法、括号、分号等
            if any(ch in n for ch in "():;"):
                continue
            out.append((n, v.get("post_count", 0) or 0))
        out.sort(key=lambda x: -x[1])
        return [n for n, _ in out[:limit]]

    slots = []
    def add_slot(label, quota, names):
        if names:
            slots.append({"id": label, "quota": quota, "names": names})

    # 身体 = 人物大类的 11 个组，每组 1 个
    for g in BODY_GROUPS:
        add_slot(f"身体·{g}", 1, top_names("人物", group=g))

    # 风格 2（画面 → 艺术风格 组）
    add_slot("风格", 2, top_names("画面", group="艺术风格"))
    # 效果 0-2（通用 → 效果 组）
    add_slot("效果（可空）", 2, top_names("通用", group="效果"))

    # 服饰：排除 材质/装饰/花纹 的其余组，共 4 个（不同组）
    add_slot("服饰·其他组（不同组）", 4, top_names("服饰", group_not=CLOTHES_EXCLUDED))
    for g in CLOTHES_EXCLUDED:
        add_slot(f"服饰·{g}", 3, top_names("服饰", group=g))

    # 环境 4（尽量不同小类）
    add_slot("环境（不同小类）", 4, top_names("环境"))
    # 场景 1
    add_slot("场景", 1, top_names("场景"))
    # 物品 4
    add_slot("物品", 4, top_names("物品"))
    # 动作 1（表情动作 → 基础动作 组，按画面选）
    add_slot("动作（按画面选）", 1, top_names("表情动作", group="基础动作"))
    # 魔法系 1（按需）
    add_slot("魔法系（可空）", 1, top_names("魔法系"))

    cand_txt = ""
    for sl in slots:
        cand_txt += f"[{sl['id']}] pick {sl['quota']}: " + ", ".join(sl["names"]) + "\n"

    sys_msg = (
        "You are a Danbooru tag expert completing an image prompt. For each slot below, "
        "pick exactly the requested number of tags from that slot's candidates.\n"
        "RULES:\n"
        "1. Pick ONLY from each slot's candidate list.\n"
        "2. Tags must NOT conflict with each other or with the already-selected tags "
        "(long_hair vs short_hair, small_breasts vs large_breasts, solo vs multiple_girls, etc.).\n"
        "3. For 『服饰·其他组』 the 4 picks MUST come from 4 DIFFERENT groups.\n"
        "4. For 『环境』 try to come from different sub-groups.\n"
        "5. The 动作 slot MUST be chosen based on the scene/pose implied by the selected tags, not random.\n"
        "6. Slots marked 可空 may return an empty list if nothing fits.\n"
        "7. Always produce AT LEAST the requested number (pick N) per slot if the candidates allow it.\n"
        "8. Return ONLY a JSON object: {{\"<slot id>\": [{{\"tag\": \"name\", \"why\": \"short\"}}]}}. "
        "No markdown, no prose."
    )
    _req = str(extra_requirement or "").strip()
    user_msg = (
        "Selected tags so far: " + (", ".join(selected) if selected else "(none)") + "\n"
        + (("Negative: " + negative + "\n") if negative else "")
        + (("USER EXTRA REQUIREMENT (must follow): " + _req + "\n") if _req else "")
        + "\nSlots (pick N from each):\n" + cand_txt
        + "\nReturn the JSON object now."
    )
    _el_block = _elements_context(elements)
    if _el_block:
        user_msg += "\n\n" + _el_block + "\nKeep the selected tags consistent with these elements where relevant."
    try:
        content = call_chat(cfg, sys_msg, user_msg, max_tokens=4000)
    except Exception as e:
        return {"ok": False, "error": f"DeepSeek 调用失败: {e}", "sections": []}

    obj = parse_json_object(content)
    if not isinstance(obj, dict):
        return {"ok": False, "error": "解析失败：LLM 没返回 JSON 对象", "sections": []}

    picked, seen = [], set()
    for sl in slots:
        items = obj.get(sl["id"]) or []
        cand_set = set(sl["names"])
        got = 0
        grp_used = set()
        for it in items:
            if isinstance(it, dict):
                nm = str(it.get("tag") or it.get("name") or "").strip().lower().replace(" ", "_")
                why = str(it.get("why") or "")
            elif isinstance(it, str):
                nm = it.strip().lower().replace(" ", "_"); why = ""
            else:
                continue
            if not nm or nm in seen or nm not in cand_set or nm in selected:
                continue
            v = tm.get(nm) or {}
            # 服饰·其他组 / 环境：要求不同组
            if "不同组" in sl["id"] or "不同小类" in sl["id"]:
                g = v.get("group") or ""
                if g in grp_used:
                    continue
                grp_used.add(g)
            seen.add(nm)
            picked.append({"slot": sl["id"], "name": nm, "zh": v.get("zh", ""),
                           "why": why, "group": v.get("group") or "", "cat": v.get("cat") or ""})
            got += 1
            if got >= sl["quota"]:
                break

    CONFLICT_PAIRS = [
        ("long_hair", "short_hair"), ("long_hair", "medium_hair"),
        ("short_hair", "medium_hair"), ("very_long_hair", "short_hair"),
        ("small_breasts", "large_breasts"), ("small_breasts", "medium_breasts"),
        ("medium_breasts", "large_breasts"), ("flat_chest", "large_breasts"),
        ("solo", "multiple_girls"), ("solo", "2girls"), ("1girl", "2girls"),
        ("closed_eyes", "open_eyes"), ("closed_mouth", "open_mouth"),
        ("blue_eyes", "red_eyes"), ("black_hair", "blonde_hair"),
        ("black_hair", "white_hair"), ("blonde_hair", "white_hair"),
    ]
    final, used = [], set(selected)
    for p in picked:
        nm = p["name"]; bad = False
        for a, b in CONFLICT_PAIRS:
            if nm == a and b in used: bad = True
            if nm == b and a in used: bad = True
        if not bad:
            final.append(p); used.add(nm)

    order, sec_map = {}, []
    for p in final:
        if p["slot"] not in order:
            order[p["slot"]] = {"cat": p["slot"], "items": []}
            sec_map.append(order[p["slot"]])
        order[p["slot"]]["items"].append({"name": p["name"], "zh": p["zh"], "why": p["why"],
                                          "group": p["group"], "cat": p["cat"]})

    flat = [p["name"] for p in final]
    moss = expand(tags=", ".join(selected + flat), negative=negative,
                  extra=extra_requirement, style="", lang="en", armor=armor, elements=elements)
    return {"ok": True, "sections": sec_map,
            "prompt": moss.get("prompt", "") if moss.get("ok") else "",
            "negative": moss.get("negative", "") if moss.get("ok") else negative,
            "missing": moss.get("missing", []) if moss.get("ok") else []}


def parse_json_object(text):
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        try:
            return json.loads(re.sub(r",\s*([}\]])", r"\1", m.group(0)))
        except Exception:
            return None


def _parse_json_object(text):
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None




DRAFT_CHAT_SYSTEM = """You are a Danbooru tag editor working inside a prompt builder.
You receive the current draft (positive + negative tag strings) and a user instruction that
asks you to modify it (add / remove / replace / adjust tags). You also receive the recent
conversation history for context.

Rules:
- Return the FULL updated positive tag string and negative tag string (comma-separated,
  Danbooru style: lowercase, underscores for spaces).
- Keep every tag that the user didn't ask to change.
- Only change what the instruction implies. Be conservative; do not invent a whole new scene.
- "changes" is a short one-line explanation of what you changed.
- Output ONLY a JSON object: {"pos": "...", "neg": "...", "changes": "..."}
- No markdown, no prose, no code fences.
"""


def draft_chat(draft_pos="", draft_neg="", instruction="", history=None, reasoning=None):
    """对话式改草稿：把当前草稿 + 历史 + 指令发给 LLM，返回新的 pos/neg + 改动说明。"""
    cfg = load_llm_cfg()
    if not cfg["key"]:
        return {"ok": False, "error": "未配置 API key（设置里填）"}
    instruction = str(instruction or "").strip()
    if not instruction:
        return {"ok": False, "error": "指令为空"}

    # per-request reasoning 覆盖
    if reasoning is not None:
        cfg = dict(cfg)
        cfg["reasoning"] = str(reasoning).strip().lower() or "off"

    hist_block = ""
    if history:
        lines = []
        for h in (history or [])[-12:]:
            if not isinstance(h, dict):
                continue
            role = str(h.get("role") or "user")
            text = str(h.get("text") or "").strip()
            if text:
                lines.append(role + ": " + text[:600])
        if lines:
            hist_block = "Conversation history:\n" + "\n".join(lines) + "\n\n"

    msg = (hist_block
           + "Current draft positive: " + (draft_pos or "(empty)") + "\n"
           + "Current draft negative: " + (draft_neg or "(empty)") + "\n\n"
           + "User instruction: " + instruction + "\n\n"
           + "Return ONLY the JSON object {\"pos\": \"...\", \"neg\": \"...\", \"changes\": \"...\"}.")

    try:
        content = call_chat(cfg, DRAFT_CHAT_SYSTEM, msg, max_tokens=2000)
    except Exception as e:
        return {"ok": False, "error": "调用失败: " + str(e)[:200]}

    obj = _parse_json_object(content)
    if not isinstance(obj, dict):
        # refusal or bad JSON
        return {"ok": False, "error": "模型没有返回可用的结果（可重答）",
                "raw": (content or "")[:400]}
    pos = str(obj.get("pos") or "").strip()
    neg = str(obj.get("neg") or "").strip()
    changes = str(obj.get("changes") or "").strip()
    if not pos and not neg:
        return {"ok": False, "error": "模型返回为空（可重答）"}
    return {"ok": True, "pos": pos, "neg": neg, "changes": changes}


def recommend(selected, negative="", count=24, ctx=None, exclude=None, extra_requirement="", scope=None):
    cfg = load_llm_cfg()
    if not cfg["key"]:
        return {"ok": False, "error": "未配置 DeepSeek API key（设置里填）", "items": []}

    selected = [t.strip() for t in (selected or "").split(",") if t.strip()]
    neg = (negative or "").strip()
    excl = [t.strip() for t in (exclude or []) if t and t.strip()]
    req = str(extra_requirement or "").strip()
    _sc = scope if isinstance(scope, dict) else None
    if _sc is not None:
        _scoped = True
        _sc_name = str(_sc.get("name") or "").strip()[:120]
        _sc_prompt = str(_sc.get("prompt") or "").strip()[:3000]
        _sc_prompt_low = _sc_prompt.lower()
        _sc_desc = str(_sc.get("description") or "").strip()[:2000]
        _sc_others = []
        _raw_others = _sc.get("others")
        if isinstance(_raw_others, list):
            for _o in _raw_others[:30]:
                if not isinstance(_o, dict):
                    continue
                _on = str(_o.get("name") or "").strip()[:120]
                _op = str(_o.get("prompt") or "").strip()[:1200]
                _od = str(_o.get("description") or "").strip()[:400]
                if _on or _op or _od:
                    _sc_others.append((_on, _op, _od))
    else:
        _scoped = False
        _sc_name = _sc_desc = _sc_prompt = _sc_prompt_low = ""
        _sc_others = []
    pop = _popular_in_ctx(ctx, limit=40)

    # 本地 tagmap（中文 + 兜底）
    try:
        import prompt_tags as PT
        d = PT._ensure()
        tm = d.get("tagmap") or {}
    except Exception:
        tm = {}

    seen = set()
    out = []

    def _consume(arr):
        for it in arr:
            if isinstance(it, dict):
                name = (it.get("tag") or it.get("name") or "").strip().lower().replace(" ", "_")
                why = str(it.get("why") or "")
            elif isinstance(it, str):
                name = it.strip().lower().replace(" ", "_"); why = ""
            else:
                continue
            if not name or name in seen or name in selected:
                continue
            if _scoped and _sc_prompt_low and re.search(r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])", _sc_prompt_low):
                continue
            if excl and name in excl:
                continue
            seen.add(name)
            v = tm.get(name)
            out.append({"name": name, "zh": (v or {}).get("zh", ""),
                        "why": why, "post_count": (v or {}).get("post_count", 0),
                        "known": bool(v)})

    def _ask(need):
        excl_all = list(excl) + [n for n in seen if n not in excl]
        excl_block = ""
        if excl_all:
            excl_block = "Do NOT repeat these already-suggested tags: " + ", ".join(excl_all[:200]) + "\n"
        pop_block = ""
        if pop:
            pop_block = "Popular tags in this category (for reference; do NOT suggest these again):\n  " + ", ".join(pop) + "\n"
        req_block = ("USER EXTRA REQUIREMENT (must follow): " + req + "\n") if req else ""
        msg = PROMPT.format(
            selected=", ".join(selected) if selected else "(none yet)",
            neg_block=("Avoid these (negative): " + neg) if neg else "",
            ctx_block=_ctx_text(ctx) + req_block,
            exclude_block=excl_block,
            popular_block=pop_block,
            count=need,
        )
        if _scoped:
            _others_lines = []
            for _on, _op, _od in _sc_others:
                _parts = []
                if _on:
                    _parts.append("name: %s" % _on)
                if _op:
                    _parts.append("prompt tags: %s" % _op)
                if _od:
                    _parts.append("description: %s" % _od)
                if _parts:
                    _others_lines.append("  - " + "; ".join(_parts))
            _others_txt = "\n".join(_others_lines) if _others_lines else "  (none)"
            _scope_header = (
                "=== SCOPED RECOMMENDATION — TARGET ELEMENT ONLY (OVERRIDES THE GENERAL TASK BELOW) ===\n"
                "You are recommending tags for ONE specific element in a larger scene, NOT for the whole image.\n\n"
                "TARGET ELEMENT:\n"
                "  name: %s\n"
                "  current prompt tags (already assigned to this element; suggest ADDITIONAL tags, do not repeat these): %s\n"
                "  description: %s\n\n"
                "OTHER ELEMENTS (background reference only — their prompt tags and descriptions belong ONLY to them; do NOT recommend tags for them):\n%s\n\n"
                "GLOBAL DRAFT (all context the user has given you; applies to the overall scene):\n"
                "  positive tags: %s\n"
                "  negative prompt: %s\n"
                "  extra requirement: %s\n\n"
                "STEP 1 — SELF-ANALYZE THE FULL CONTEXT AND DISTINGUISH ELEMENTS:\n"
                "Decide yourself whether the global draft, the target's own prompt/description, and the other elements' entries "
                "contain cues that distinguish this element from other characters/elements, for example: position, left/right, "
                "foreground/background/center, camera angle/framing, pose/facing direction, gender, age, species, body type, "
                "hair/eye/skin color, other appearance features, clothing/accessories/held objects, actions/relationships, or any "
                "other explicit identifier. Compare the target against OTHER ELEMENTS' prompt tags/names/descriptions so you know "
                "which traits belong to whom. Silently match the TARGET ELEMENT to the cues; use matching cues for the target and "
                "never assign another element's distinct traits to the target. If cues conflict, trust the target's own prompt "
                "tags/description for the target's traits and the global draft for overall scene consistency.\n\n"
                "STEP 2 — RECOMMEND FOR THE TARGET ELEMENT, PRIORITY ORDER:\n"
                "- You MUST output EXACTLY %d tags — never fewer and never just a handful. Do not pad with unrelated or generic scene tags; draw every tag from genuinely relevant tags for THIS element (identity, species, hair/eyes/skin, facial marks, age/build, clothing, accessories, held objects, pose, expression, action, role).\n"
                "- ORDER IS CRITICAL: the FIRST 3 tags MUST be the 3 strongest tags that DISTINGUISH THIS ELEMENT and establish its recognizable identity against the OTHER ELEMENTS in this scene (compare the target with the other elements' names, prompts, and descriptions). Choose distinctive identity cues such as unique species/character type, distinguishing hair color/style, eye color, facial marks or scars, signature outfit, distinctive accessories/weapon/held object, or signature role/action. Do NOT waste the priority slots on generic tags. Order the 3 from strongest to weaker.\n"
                "- After the first 3 priority tags, fill all remaining slots with NORMAL recommendations: other genuinely relevant tags for THIS element only (appearance details, clothing pieces, accessories, expression, pose, action, etc.).\n"
                "- Stay consistent with the target's current prompt tags and description; do not contradict them.\n"
                "- Do NOT suggest general scene/environment/lighting/camera tags unless they are intrinsic to the target element; do NOT suggest traits that clearly belong to another element.\n"
                "- If no distinguishing cues exist, rely on the target's name, current prompt tags, and description only; never infer or steal traits from other characters.\n"
                "- Never repeat tags already in the target's current prompt tags, the global draft, or excluded tags.\n"
                "- Write the `why` for each tag as a short reason specific to the target element; for the first 3, explain why it distinguishes this element.\n"
                % (_sc_name or "(unnamed)", _sc_prompt or "(none)", _sc_desc or "(none)", _others_txt,
                   ", ".join(selected) if selected else "(none yet)", neg or "(none)",
                   req or "(none)", need)
            )
            _old_task = ("Suggest %d MORE Danbooru tags that should be added next to make the prompt complete,\n"
                         "specific and high-quality." % need)
            _new_task = ("Suggest EXACTLY %d MORE Danbooru tags for ONLY the TARGET ELEMENT described above. "
                         "Put the strongest distinguishing tags first, then other normal relevant tags; never return fewer." % need)
            msg = msg.replace(_old_task, _new_task)
            msg = msg.replace("Keep the suggestions faithful to the user's draft.",
                              "Keep the suggestions faithful to the user's global draft and the target element.")
            msg = _scope_header + "\n" + msg + "\n\nREMINDER: Return ONLY tags for the TARGET ELEMENT. Do not recommend tags for other elements or generic scene elements. Return a JSON array only."
        content = _call_api(cfg, [
            {"role": "system", "content": "You output only JSON arrays."},
            {"role": "user", "content": msg},
        ])
        return _parse_json_array(content)

    last_err = ""
    attempt = 0
    MAX_ATTEMPT = 12
    while len(out) < count and attempt < MAX_ATTEMPT:
        attempt += 1
        need = count - len(out)
        try:
            arr = _ask(need)
        except Exception as e:
            last_err = "DeepSeek 调用失败: " + str(e)[:200]
            continue
        before = len(out)
        _consume(arr)
        if len(out) >= count:
            break
        if len(out) == before:
            # 没拿到新的：继续再问（exclude 会带上已有的，逼它换一批）
            last_err = last_err or ("AI 没有给出新的 tag（%d/%d）" % (len(out), count))
            continue

    if _scoped:
        if len(out) == 0:
            return {"ok": False,
                    "error": (last_err or "AI 没有返回与该元素相关的 tag"),
                    "items": [], "raw_count": 0, "scoped": True, "priority_count": 3}
        return {"ok": True, "items": out[:count], "raw_count": len(out), "scoped": True,
                "priority_count": 3, "short_by": max(0, count - len(out))}
    if len(out) < count:
        return {"ok": False,
                "error": (last_err or ("AI 只返回了 %d/%d 条" % (len(out), count))),
                "items": out[:count], "raw_count": len(out)}
    return {"ok": True, "items": out[:count], "raw_count": len(out)}
