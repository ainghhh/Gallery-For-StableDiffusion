# Gallery4ComfyUI

<p>
  <img alt="Version" src="https://img.shields.io/badge/version-v1.5.1-3b6ef5">
  <img alt="License" src="https://img.shields.io/badge/license-MIT-green">
  <img alt="ComfyUI" src="https://img.shields.io/badge/ComfyUI-0.3x+-blueviolet">
  <img alt="Dependencies" src="https://img.shields.io/badge/dependencies-none-orange">
  <img alt="Platform" src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-lightgrey">
</p>

**双来源 AI 绘图作品图库** —— 把 ComfyUI 与 Stable Diffusion WebUI 的输出图片集中管理。

浏览、搜索、筛选、收藏、打包，全部在一个界面里完成。

[中文](#中文) | [English](#english)

<br>

![主界面](docs/screenshots/01_comfyui_en.jpg)

<br>

## 两种形态

| 形态 | 适合场景 | 启动方式 |
|---|---|---|
| **独立桌面版** | 只想看图，不想开 ComfyUI | 双击 `Gallery4ComfyUI.exe` |
| **ComfyUI 插件** | 画完立刻想看 | 节点上点「打开图库」 |

> **懒启动**：插件形态下 ComfyUI 启动时零开销（只注册节点，不扫描、不占资源）。
>
> 点开图库才建索引，后台增量进行，首次之后的打开都是秒开。

<br>

---

<br>

## 功能总览

| 模块 | 能力 |
|---|---|
| 数据源 | ComfyUI / WebUI / 视频 / 画师 / 画师库 / 收藏，六个标签页 |
| 搜索 | 文件名 + 正向提示词 + 负向提示词，毫秒级内存过滤 |
| 高级搜索 | tag 统计补全、多 tag 组合（AND）、tag 黑名单、面板可折叠 |
| 筛选 | 画师数 / 采样器 / 步数 / CFG / 尺寸，网格密度与每页数量 |
| 排序 | 最新 / 最旧 / 随机 / 文件名 |
| 收藏 | 多收藏夹、三个视图、拖拽归档、拉框多选批量操作 |
| 灯箱 | 键盘导航、复制提示词/图片、下载、PNG 元数据、定位文件、全屏 |
| 画师 | 本地画师聚合卡片 + 画师权重栏（生成加权画师串） |
| 画师库 | 内置 Danbooru 48,531 位画师，五维筛选 + 关键词搜索 |
| 打包 | 按 LoRA 分组 / 打包选中 / 打包全部结果 |
| 统计 | 各来源的模型分布（按出图数量降序） |
| 提示词 | Danbooru 20 万 tag + 中文、分类树、自定义分类/提示词、草稿、**多元素**、**元素收藏**、AI 推荐/扩写、对话改草稿、历史数据（含元素） |
| 画师格式 | Anima `@画师名`（默认）/ Illustrious / NoobAI / NAI `artist:画师名`，全界面统一 |
| AI | 多供应商 API 配置（OpenAI / Anthropic / Gemini / DeepSeek / 通义 / 智谱 / Kimi / OpenRouter / 中转站），思考强度默认 off |
| 外观 | 浅色/深色主题、网格密度三档、中英双语（English / 中文） |
| 幻灯片 | 四种播放模式、11 种转场（**附加功能**，见文末） |

<br>

---

<br>

# 功能详解

<br>

## 数据源

顶部六个标签页，互斥切换：

| 标签 | 内容 |
|---|---|
| **ComfyUI** | ComfyUI `output/` 下的出图 |
| **WebUI** | SD WebUI `outputs/` 下的出图 |
| **视频** | 出图目录里的 mp4 / webm 等，自动关联同名 png 读取元数据 |
| **画师** | 把你自己图库里的画师聚合成卡片 |
| **画师库** | 内置的 Danbooru 画师资料库（48,531 位） |
| **收藏** | 收藏夹 + 收藏的画师 + 收藏的画师串 |

顶栏还有两个下拉：**模型筛选**、**LoRA 筛选**。

<br>

## 搜索

搜索框支持三个字段同时匹配：

- 文件名
- 正向提示词（positive prompt）
- 负向提示词（negative prompt）

输入即时过滤，不走网络请求，**毫秒级响应**。

<br>

## 高级搜索

点搜索框旁的「**高级**」进入全屏高级搜索面板。

![高级搜索](docs/screenshots/10_advanced_search_en.jpg)

<br>

**左侧面板：**

- **tag 统计补全** —— 从你**历史图片**里统计所有出现过的 tag，按使用次数降序排列，每个 tag 后面标明用过多少次
- **多 tag 组合** —— 点选多个 tag 是 **AND** 关系（同时包含才显示）
- **tag 黑名单** —— 把不关心的 tag 屏蔽掉，被屏蔽的不再出现在统计里，也不参与筛选
- **继承普通搜索的全部条件** —— 模型 / 采样器 / 步数 / CFG / 尺寸 / 排序 / 每页数量
- **可折叠** —— 点 ◀ 箭头收起左侧，结果区向左平滑延伸覆盖（带动画）

**右侧：** 结果网格，支持多选后批量操作。

<br>

## 筛选与排序

点顶栏「**筛选**」展开筛选条，全部条件可组合：

| 条件 | 说明 |
|---|---|
| **画师数 ≥** | 不限 / 2 / 3 / 4 / 5。用来筛「多画师」或「画师串」作品 |
| **采样器** | euler / dpmpp_2m 等 |
| **步数** | 范围（≥ / ≤） |
| **CFG** | 范围（≥ / ≤） |
| **宽 / 高** | 最小尺寸（≥） |
| **排序** | 最新 / 最旧 / 随机 / 文件名 |
| **网格** | 小 / 中 / 大 三档密度 |
| **每页** | 30 / 60 / 120 / 240 |

底部有「**重置**」按钮一键清空所有条件。

<br>

**分页**：顶部与底部各有一条分页栏，支持首页 / 上一页 / 下一页 / 末页 / 直接输入页码跳转。

<br>

## 收藏夹

<br>

**加入收藏**的方式：

1. 灯箱里点星标 → 进「默认收藏」
2. 灯箱下方的收藏夹按钮 → 指定夹
3. 画师页 / 画师库的「收藏画师」与「收藏这个画师串」

<br>

**收藏页功能：**

| 功能 | 说明 |
|---|---|
| **新建收藏夹** | 建任意多个夹 |
| **三个视图** | `全部` / `只看画师` / `只看画师串` —— 图片、画师、画师串分开看 |
| **拖拽归档** | 把图片直接拖进收藏夹 |
| **拉框多选** | 空白处拖出选框，框选多张后批量拖入 / 移出 |
| **批量操作栏** | 选中后显示「已选 N 张」，可打包选中 / 打包全部结果 / 取消选择 |
| **分页** | 收藏多了也不卡 |

<br>

## 灯箱

![灯箱](docs/screenshots/07_lightbox_en.jpg)

<br>

点任意图片进入灯箱查看原图。

**按钮：**

| 按钮 | 作用 |
|---|---|
| **下载** | 保存原图 |
| **复制提示词** | 复制正向提示词到剪贴板 |
| **复制图片** | 把图片本身复制到剪贴板（可直接粘贴进聊天框） |
| **PNG 信息** | 查看 PNG 里的原始 metadata（完整 prompt / workflow） |
| **原图** | 在浏览器里打开原图 |
| **所在位置** | 打开文件所在文件夹并选中 |
| **全屏** | 全屏观看 |

<br>

**键盘：**

- `←` `→` 上一张 / 下一张
- `Esc` 关闭

<br>

## 画师

「**画师**」标签页把你**自己图库里的画师**聚合成卡片。

<br>

**卡片内容：**

- **封面** —— 该画师作品的代表图，右下角标注作品数（如 `1/377`）
- **风格描述** —— 从作品里分析出来的风格总结（如「欧美成人漫画 · 平涂描线」）
- **特征 tag** —— 反复出现的题材标签（台词气泡 / 漫画分镜 / 巨乳 / 黑皮 等）
- **`@画师名`** —— 可直接复制的 Danbooru 格式标签
- **统计** —— 收录图数量、本图库内数量、当前权重

<br>

**排序**：按图片数 / 按最后使用 / 按首次使用 / 按名字 / 随机

**筛选**：搜索画师名、只看收藏画师

<br>

### 画师权重栏

右侧的「画师权重栏」是画师页的核心工具：

| 操作 | 作用 |
|---|---|
| 点卡片加入 | 把画师加进画师串 |
| **随机权重** | 一键给串里所有画师加随机权重 |
| **清空** | 重置画师串 |
| 提示词框 | 实时生成可用的 `@画师:权重` 串 |
| **复制** | 复制到剪贴板 |
| **收藏这个画师串** | 存进「画师串收藏」，下次直接取用 |

> 顶部圆圈显示当前画师串的总权重，方便控制整体浓度。

<br>

## 画师库

「**画师库**」是内置的 Danbooru 画师资料库，**48,531 位画师 / 5,239 位已分类**。

<br>

和「画师」页的区别：

- **画师页** —— 只看**你图库里的**画师
- **画师库** —— **全网公开数据**，可以拿来发现新画师

<br>

**五维筛选 + 关键词搜索：**

| 筛选 | 示例选项 |
|---|---|
| **类型**（archetype） | 综合向插画师 / R18 情色向 / 同人角色专精 / 原创角色设计师 / 日常治愈系 / 单色线稿派 / 兽耳亚人专精 … |
| **来源**（origin） | 同人为主 / 原创与同人混合 / 原创为主 |
| **向性**（rating） | 全年龄向 / 轻度色气 / 情色向 / 硬核 R18 |
| **主体**（subject） | 群像多人 / 男性主体 / 女性主体 / 非人物静物 / 双人 CP |
| **技法**（technique） | 单色灰度漫画分镜 / 线稿速写 / 特效后期 … |
| **题材/版权** | 关键词搜索 |

每项后面标注数量，方便判断分布。

<br>

**排序**：作品数 ↓ / 作品数 ↑ / 按名字 / 随机

<br>

**卡片内容：**

- 封面 + 风格描述（如「速绘平涂 · 舰娘泳装 · 截腿构图」）
- 特征 tag（差分丰富 / 线条干净 / 泳装比基尼 / 大腿特写擦边 …）
- 简介文字
- **作品数 + 尺度标签**（如 `18,794` `全年龄向`）
- **分类标签**（同人角色专精 等）

画师库同样共享右侧的「画师权重栏」，可以边浏览边组画师串。

<br>

## 提示词工作台

「**提示词**」标签页是完整的 Danbooru tag 工作台：

| 部分 | 说明 |
|---|---|
| **分类树** | 左侧：官方大类 / 组 / 子组，文件夹式展开；自定义分类可无限层级、拖动排序、改名、新建 |
| **标签网格** | 中间：tag 卡片（英文 tag、中文名、热度），点一下加入当前输入目标（全局草稿或选中的元素）；「＋ 新建提示词」卡片用于新建自定义提示词 |
| **草稿** | 右侧（独立滚动）：正向 / 负向 / 额外要求，带字段小标题；复制、清空（同时清空元素行与选中状态）；自动保存；**已选 tag 默认折叠**，点标题展开积木块（★ 收藏 / ✕ 移除） |
| **元素** | 右侧草稿区：每个元素一整行，含名称、**独立提示词框**、**独立描述**、☆/★ 收藏按钮；点圆钮选中后，点 tag / 推荐 / 全类加入都只进这个元素；不选中（默认）进全局；右键可限定推荐 / 删除；可留空、无类型 |
| **元素收藏** | 左侧顶层分类「元素收藏」（与通用、画师同级，可展开细分、新建/重命名/删除/拖动子类）；预置 人物/服装配饰/动作姿态/物件道具/动物 各 1 个示例；点元素行 ☆ 选分类收藏，点收藏卡片直接加入元素（内容相同不重复） |
| **搜索** | 按 tag 名 / 中文搜索；「只看有图」可显示本地有图的 tag 并配缩略图；历史 tag 按使用次数 |
| **AI 推荐** | 按草稿推荐相关 tag；3 轮去重、必须凑满 24 条；选中元素时进入限定模式：发送完整全局草稿 + 目标/其他元素的提示词与描述，只推荐该元素；**前 3 条为优先区分该元素的红框推荐**，其余正常推荐；不选中元素时与原全局推荐一致 |
| **AI 扩写** | 草稿 → MOSS-Image 自然语言提示词；有元素时把各元素的名称 / 提示词 / 描述一起发给 AI，要求明确区分不同元素并归到各自元素；「全类扩写」遍历各类按配额挑 tag；无元素时与旧版一致 |
| **对话改草稿 / 历史数据** | 工具栏「对话改草稿」支持分支、重答、删除消息、思考强度；草稿框底部「历史数据」保留最近 1000 轮扩写记录和匹配图片（严格/宽松匹配、历史灯箱）；扩写/全类扩写会同时保存本次元素，卡片与灯箱显示元素，点「发送到提示词工作台」连同元素一起恢复 |

![提示词工作台](docs/screenshots/02_prompt_workbench_en.jpg)

**界面精简**：提示词 / 画师 / 画师库 / 收藏视图会隐藏顶栏里只属于图库的搜索、筛选、排序、网格、刷新与索引进度条，切回图库自动恢复；提示词工具栏收进卡片两行（搜索/排序/只看有图；推荐/扩写/全类扩写/对话改草稿）。

**布局**：右栏草稿区宽约 340–410px，右侧草稿和左侧分类树在视口内独立滚动，不用跟着页面滑到底；「已选 tag」默认折叠成一行（显示数量），点开才显示积木块。

<br>

## AI 推荐与 API 配置

在**设置 → API 配置…** 里配置一个 LLM 供应商（可选）：

| 供应商 | 默认 Base URL |
|---|---|
| OpenAI | `https://api.openai.com/v1` |
| Anthropic (Claude) | `https://api.anthropic.com` |
| Google Gemini | `https://generativelanguage.googleapis.com` |
| DeepSeek | `https://api.deepseek.com/v1` |
| 通义千问（阿里云百炼） | `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| 智谱 GLM | `https://open.bigmodel.cn/api/paas/v4` |
| Kimi（Moonshot） | `https://api.moonshot.cn/v1` |
| OpenRouter | `https://openrouter.ai/api/v1` |
| 中转站 / 自定义（OpenAI 兼容） | 自行填写 Base URL |

**思考强度**默认 `off`。各家的「关闭思考」参数不同，程序自动换算：

| 供应商 | 关闭思考（off） | 开启（low / medium / high） |
|---|---|---|
| OpenAI | `reasoning_effort: "none"` | `reasoning_effort` |
| DeepSeek | `thinking: {"type":"disabled"}` | `thinking: enabled` + `reasoning_effort` |
| 通义千问 | `enable_thinking: false` | `enable_thinking: true` |
| 智谱 GLM | `thinking: {"type":"disabled"}` | `thinking: enabled` + `reasoning_effort` |
| Gemini | `thinkingConfig.thinkingBudget = 0` | 默认（思考预算） |
| Anthropic | `thinking: {"type":"disabled"}` | `thinking: enabled` |
| OpenRouter | `reasoning: {"enabled": false}` | `reasoning: {"effort": ...}` |
| 自定义 / 中转站 | `reasoning_effort: "off"` | `reasoning_effort` |

> 模型/中转站若拒绝思考参数（HTTP 400/422），会自动去掉该参数重试一次。

![API 配置](docs/screenshots/06_api_config_en.jpg)

<br>

## 画师串格式

「设置 → **画师串格式**」决定画师 tag 在所有地方（显示 / 复制 / 画师串 / 画师卡片）的样子：

| 格式 | 示例 |
|---|---|
| **Anima（默认）** | `@fujita kakuji`（下划线转空格） |
| Illustrious | `artist:fujita_kakuji` |
| NoobAI | `artist:fujita_kakuji` |
| NAI | `artist:fujita_kakuji` |

**画师识别**：提示词里的 `@画师名` 与 `artist:画师名` 都会识别，且视为**同一个人**（不会重复统计）。

<br>

## 打包导出

三种打包方式：

| 按钮 | 范围 |
|---|---|
| **LoRA**（顶栏） | 当前 LoRA 的全部图片，按大模型名分子目录 |
| **打包选中** | 只打包当前选中的图 |
| **打包全部结果** | 当前筛选结果全部打包 |

导出为 zip，内部按大模型分目录，方便归档。

<br>

## 统计

点顶栏「统计」按钮查看**模型分布** —— 按当前数据源分别统计，每个模型后面标注出图数量，按数量降序排列。

用来快速看出自己主要在用哪个大模型。

<br>

## 设置与外观

![设置](docs/screenshots/05_settings_en.jpg)

<br>

| 功能 | 说明 |
|---|---|
| **主题** | 浅色 / 深色一键切换 |
| **网格密度** | 小 / 中 / 大三档，按屏幕大小选 |
| **语言** | 中文 / English 实时切换，无需刷新；首次启动跟随系统语言 |

<br>

---

<br>

# 安装

<br>

## 独立桌面版（推荐）

1. 解压到任意目录（**建议不要放 C 盘根目录**，避免权限问题）
2. 双击 `Gallery4ComfyUI.exe`
3. 首次运行会引导选择 **ComfyUI 输出目录**（不确定就点「浏览」）
4. 开始看图

> 免安装、免 Python、免依赖。
>
> 首次打开会建索引，之后秒开。

<br>

## ComfyUI 插件

1. 把 `Gallery4ComfyUI` 文件夹放进 `ComfyUI/custom_nodes/`
2. 重启 ComfyUI
3. 在画布中添加节点「**Gallery4ComfyUI**」（分类 Anima）
4. 点击节点上的「**打开图库**」按钮

<br>

首次打开会引导配置 **SD WebUI 根目录**（含 `outputs` 文件夹的目录）；

跳过则只用 ComfyUI 来源，之后可在页面右上角 ⚙ 随时配置。

> 兼容 ComfyUI 0.3x+。SD WebUI 来源是可选功能，不配置也能用。

<br>

## 环境要求

| | 要求 |
|---|---|
| 系统 | Windows 10 / 11（64 位） |
| 独立版 | **无需 Python，无需任何依赖** |
| 插件版 | ComfyUI 0.3x+；依赖无（只用 ComfyUI 内置的 aiohttp） |

<br>

## 数据与存储

所有运行时数据都在软件目录下的 `userdata/`，**不影响任何原有文件**：

| 路径 | 内容 |
|---|---|
| `userdata/index/*.json` | 索引缓存（增量：只重读变化的文件，二次打开秒开） |
| `userdata/thumbs/` | 缩略图缓存 |
| `userdata/settings.json` | 设置（目录配置、AI 供应商/模型/Key/思考强度） |
| `userdata/prompt_tags/` | 提示词 tag 库（Danbooru 20 万 tag + 中文） |
| `userdata/favorites.json` | 收藏夹 |
| `config.json` | 路径配置（仅独立版，在软件根目录） |

> 删掉 `userdata/` 不会丢图，只会让下次打开重新建索引。

<br>

## 常见问题

<br>

**Q：图库打开了但没有图片？**

检查设置里的「ComfyUI 输出目录」是否指向正确的 `output` 文件夹。

<br>

**Q：图片加载慢？**

首次打开要建索引。索引建好后会缓存到 `userdata/`，之后秒开。

<br>

**Q：改了图片目录，怎么重新扫描？**

顶栏「🔄 ComfyUI」/「🔄 WebUI」按钮可强制重建索引；

「↻ 新增」只扫增量。

<br>

**Q：画师库是空的？**

画师库需要 `data/` 目录下的数据文件（随发布版附带）。

如果你是自己 clone 源码，需要把数据文件放到软件根目录的 `data/` 下。

<br>

---

<br>

# 附加功能：幻灯片

> 这是**附加功能**，图库本身不需要它。

图库顶栏「其他功能」→「幻灯片」打开独立播放窗口。

<br>

## 播放模式

| 模式 | 说明 |
|---|---|
| **每秒 N 张** | 固定速率，最高 60 张/秒 |
| **每张 N 秒** | 固定停留时长 |
| **自适应** | 按方向键打节奏，打 3 下后照你的节奏自动播 |
| **跟音乐** | 跟着电脑正在播放的音频切图 |

<br>

## 跟音乐模式

按电脑**正在播放的音频**的高峰切图 —— 耳机里放什么就抓什么。

<br>

- 采集的是**系统音频输出**（WASAPI 回环），**不是麦克风**
- **无需任何权限弹窗**
- 阈值两种判定方式：
  - **动态**：阈值跟着音乐自身的响度起伏走。实测音量差 100 倍时，触发结果完全一致
  - **固定**：绝对 dB 门槛，适合想卡一个明确标准的场景
- 灵敏度 1–50 可调
- 实时显示识别到的 BPM
- 自动跳过没有鼓点的前奏

<br>

**使用**：切到「🎵 音乐」→ 点「开始听」→ 播放音乐即可。

<br>

## 转场

11 种：

瞬切 / 淡入淡出 / 左右滑 / 上下滑 / 缩放推拉 / 翻卡 3D / 时钟擦除 / 百叶窗 / 像素化 / 节奏型 / 随机

<br>

## 控制

| 按键 | 作用 |
|---|---|
| `←` `↑` | 上一张 |
| `→` `↓` | 下一张 |
| `空格` | 播放 / 暂停 |
| `Esc` | 退出 |

播放时鼠标静止 2 秒，界面自动隐藏；移动鼠标恢复。

<br>

---

<br>

## 检查更新 / 一键更新

- 启动后自动检查，点版本号（右上角 `v1.x.x`）也可手动强制检查；发现新版本时版本徽标高亮并显示更新条
- 检查走 GitHub Releases：匿名 API 被限流（403）/ 404 / 解析失败时自动回退到 `github.com` 的 `releases.atom` + `expanded_assets` 网页源，不再只依赖 API 限额
- 服务端检查结果缓存 5 分钟；静默检查发现新版本也会显示更新条
- 更新条可一键下载当前发布包：校验 zip → 备份 `userdata` → 退出替换 → 自动重启；失败可回滚上一版 exe；也可以点「手动下载」

<br>

---

<br>

## 更新日志

见 [CHANGELOG.md](CHANGELOG.md)

<br>

## 致谢

- **WeiLin** —— 部分提示词与画师库数据（`userdata/prompt_tags`、画师库数据）由 WeiLin 整理提供，非常感谢！
- Danbooru tag 数据库与画师公开数据
- ComfyUI 与 SD WebUI 社区

<br>

---

<br>

# English

A fast local gallery + prompt workbench for **ComfyUI** (and optional SD WebUI) outputs. Windows desktop app (PyWebView / WebView2 / Python).

## Features

- **Sources**: ComfyUI output / SD WebUI outputs / videos / artists / artist DB / favorites
- **Search & filters**: filename + positive/negative prompts, model, LoRA, sampler, steps, CFG, size, artist count; sort & grid density; paging
- **Favorites**: multiple folders, drag to folder, marquee multi-select, batch pack
- **Lightbox**: keyboard nav, copy prompt/image, download, PNG metadata, open location, fullscreen
- **Artists**: artist cards with cover, weight bar, artist chains; **Artists DB** (Danbooru 48k artists) with 5-dimension filters
- **Prompt workbench**: Danbooru 200k tag database with Chinese names, category tree (unlimited nested custom categories), custom prompt cards, draft (positive/negative/extra requirement); **elements**: one row per character/object with its own name, prompt box, description and ☆/★ favorite button — select a row and tags/recommendations go into it (unselected = global), right-click to limit recommendations or delete; **element favorites**: a top-level tree next to ★ Favorites / General / Artists with 5 preset subcategories (人物 / 服装配饰 / 动作姿态 / 物件道具 / 动物) and one sample each; click a favorite to add it as an element (deduplicated); history records store and restore elements; **AI recommendations**: 3-round dedup, must fill 24; when an element is selected it uses the full global draft plus every element's prompt/description and recommends only for that element, with the **top 3 distinguishing tags framed in red**; **AI expansion (MOSS)**: passes elements so the model distinguishes and correctly attributes each one; draft chat (branches/regenerate/reasoning effort); expansion history (last 1000 rounds)
- **Prompt workbench layout**: right draft column 340–410px wide with its own sticky scroll; selected tags are collapsed by default (click to expand); gallery-only search/filters/stats/index bar are hidden in Prompt/Artist/Artists DB/Favorites views and restored in the gallery; prompt toolbar is a compact two-row card
- **Clear & UI polish**: 清空 clears draft text, all element rows, active element and expansion output; favorites are kept; improved fonts (UI + mono prompt font), card-based draft/element/history styling; light/dark themes
- **Update check**: falls back from the anonymous GitHub API (403 rate limit) to github.com `releases.atom` + `expanded_assets` HTML; cache 5 minutes; update bar is shown whenever a new release is found even on silent auto-check; version tag highlights when an update is available
- **Artist formats**: Anima `@artist name` (default) / Illustrious / NoobAI / NAI `artist:name` — applied everywhere; `@name` and `artist:name` are recognized as the same artist
- **AI providers**: OpenAI / Anthropic / Gemini / DeepSeek / Qwen / Zhipu GLM / Kimi / OpenRouter / custom relay; reasoning effort default **off** (per-provider "off" parameter converted automatically)
- **Slideshow**: 4 playback modes (fps / sec-per-frame / adaptive / music beat via WASAPI), 11 transitions
- **UI**: light/dark theme, English / 简体中文 (auto by system language on first run)

## Screenshots

![Main](docs/screenshots/01_comfyui_en.jpg)
![Prompt workbench](docs/screenshots/02_prompt_workbench_en.jpg)
![Artists](docs/screenshots/03_artists_en.jpg)
![Artists DB](docs/screenshots/04_artlib_en.jpg)
![Lightbox](docs/screenshots/07_lightbox_en.jpg)
![Slideshow](docs/screenshots/09_slideshow_en.jpg)
![API config](docs/screenshots/06_api_config_en.jpg)
![Advanced search](docs/screenshots/10_advanced_search_en.jpg)

## Install

1. Download the portable zip from **Releases** and extract it
2. Run `Gallery4ComfyUI.exe`
3. Pick your ComfyUI root folder (the one containing `output/`)
4. Done — images are scanned and indexed locally

## Local data & privacy

Settings, index cache, thumbnails, favorites and API key stay in `userdata/` next to the exe. Nothing is uploaded. Release zips contain no personal data.

## License

MIT

## 许可

MIT License，见 [LICENSE](LICENSE)
