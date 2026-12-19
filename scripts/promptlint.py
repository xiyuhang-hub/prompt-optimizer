#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
promptlint.py —— 提示词质量机检与诊断

离线范围：机检、领域诊断、前后比较、批量 JSON 与半机检评分回读。
半机检不自动调用模型，未填写的项不计入分母；R6 为 0–12 分。

用法：
  python promptlint.py --diag a.txt
  python promptlint.py --before a.txt --after b.txt --domain video
  python promptlint.py --batch ../eval/cases/ --out ../eval/reports/
  python promptlint.py --before a.txt --after b.txt --no-llm

依赖：Python 3.9+ 标准库即可；已有 PyYAML 时可选使用。
"""

import argparse
import hashlib
import math
from datetime import datetime, timezone
import json
import os
import re
import sys

try:
    import yaml
except ImportError:
    yaml = None  # 降级为内置极简解析，见 simple_yaml_load


def _unquote(s):
    """去掉包裹标量的成对引号（幂等：本来没引号就原样返回）。"""
    s = s.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def _parse_scalar(s):
    """解析标量：内联数组 / 引号字符串 / 裸字符串。"""
    s = s.strip()
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1]
        parts = []
        for p in re.findall(r'"([^"]*)"|\'([^\']*)\'|([^,]+)', inner):
            # [修复 2026-09-10 · DoD 7] 行内数组里**只有第一个元素**能走
            # `"([^"]*)"` 分支正确去引号；后面的元素落在 `([^,]+)` 分支上，
            # 会把 `"详细"` 连同引号一起捕获（因为该分支从空格起一路吃到行尾）。
            # 结果 conflict_pairs 被解析成 ['简洁', '"详细"']，
            # re.search(re.escape('"详细"'), text) 永远匹配不上 → R7 恒 10/10（实测 0/40 触发）。
            # 故每个元素一律再脱一次引号。
            val = _unquote(p[0] or p[1] or p[2])
            if val:
                parts.append(val)
        return parts
    return _unquote(s)


def simple_yaml_load(text):
    """受限 YAML 子集解析：顶层列表、二级 dict-of-list、内联数组、引号标量。

    仅覆盖 rubric_rules.yaml 用到的语法。若规则文件日后变复杂，
    建议改回 PyYAML（pip install pyyaml）。
    """
    root = {}
    cur_key = None
    sub_key = None
    for raw in text.splitlines():
        if raw.strip().startswith("#"):
            continue
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        s = line.strip()

        if s.startswith("- "):
            item = _parse_scalar(s[2:])
            if sub_key is not None and isinstance(root.get(cur_key), dict):
                root[cur_key][sub_key].append(item)
            elif cur_key is not None and isinstance(root.get(cur_key), list):
                root[cur_key].append(item)
            continue

        m = re.match(r'^("[^"]*"|\'[^\']*\'|[^:]+):\s*$', s)
        if m:
            key = m.group(1).strip().strip('"').strip("'")
            if indent == 0:
                cur_key = key
                sub_key = None
                root[key] = []
            else:
                sub_key = key
                if not isinstance(root.get(cur_key), dict):
                    root[cur_key] = {}
                root[cur_key][key] = []
    return root

HERE = os.path.dirname(os.path.abspath(__file__))
RULES_PATH = os.path.join(HERE, "rubric_rules.yaml")

GENERAL_DOMAINS = ("general", "code")
GENERATIVE_DOMAINS = ("image", "video")

# 通用类与生成类各自的满分（PRD §7.3）
# [修复 2026-09-10 · DoD 7] R6 已挪出机检区、改列半机检，故 12 分从机检搬到半机检：
#   机检   78 → 66（通用）/ 68 → 56（生成）
#   半机检 35 → 47（两域同）
#   总分母 113 / 103 **保持不变** —— 挪的是归属，不是权重。
MAX_SCORES = {
    "machine_general": 66,
    "machine_generative": 56,
    "human_general": 47,
    "human_generative": 47,
}


def load_rules():
    with open(RULES_PATH, "r", encoding="utf-8") as f:
        text = f.read()
    if yaml is not None:
        return yaml.safe_load(text)
    return simple_yaml_load(text)


def read_text(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return f.read()


# ---------------------------------------------------------------- 领域判定

# [方案C 2026-09-07] detect_domain 用作**强信号**的 video_slots 槽位。
# 只挑「视频独有概念」的槽位：图片没有时长、没有镜头运动。
# 「运动」不在此列 —— 图也会描述画面里的运动，它归 video_markers_weak。
VIDEO_SLOT_STRONG = ("时长", "镜头语言")


def _video_slot_hits(text, rules, video_context=True):
    """返回 (命中的槽位名列表, {槽位名: [命中词]})。

    [重构 2026-09-07] 这是全文件**唯一**读取 video_slots 的地方。
    此前 detect_domain 里有两处各读一遍（一处算生成类证据、一处算 image/video 证据），
    同一份词表被扫两次、判定入口也裂成两个 —— 日后改一处就会漏另一处。
    现在统一从这里取，detect_domain 内只做组合，不再自己解析槽位表。

    已自动剔除 video_slot_weak 里的歧义词
    （如裸词「镜头」：015_zhengjianzhao 的「双眼平视镜头」是图片构图语境）。
    """
    slots = rules.get("video_slots") or {}
    weak = set(str(w) for w in (rules.get("video_slot_weak") or []))
    names, detail = [], {}
    for name in VIDEO_SLOT_STRONG:
        # [域判定 v2 缺口 3] 时长只是修饰语，必须绑定视频产物或
        # 视频专属动作；否则「30秒演讲稿」会被时长槽位直接拉成 video。
        if name == "时长" and not video_context:
            continue
        for pat in (slots.get(name) or []):
            if str(pat) in weak:
                continue
            m = re.search(str(pat), text, re.IGNORECASE)
            if m:
                names.append(name)
                detail.setdefault(name, []).append(m.group(0))
                break
    return names, detail


# ---------- 材料区剥离（2026-09-08 真实样本新增）----------
# 起因：真实提示词常把大段外部材料（论文初稿、文献摘要、聊天记录）粘进提示词。
# 实测 R11（提示词 + 2063 字论文初稿）：
#   · 材料里「6k-8k / 10k-12k」的薪资数字命中图片画质词 `8k` → **整条被判成 image**
#   · R2 从 3 处虚增到 13 处（材料的「1 人」「1 次」被当量化约束）
#   · R6 从 0 处虚增到 5 处（材料的「一些/中等/清晰」被当指令里的模糊词）
# 材料是**输入上下文**，不是指令。把它算进机检等于用论文正文的文风去评提示词。
#
# 处置：机检项（R1–R8 / R13）只作用于**指令文本**；材料区不参与机检。
# 只剥离开合标记明确的材料区；识别不到就整段照评并给警告，不猜。

_MATERIAL_BLOCK = re.compile(
    r"【[^】]{0,24}(?:开始|如下|内容|原文|材料|初稿|草稿)[^】]{0,12}】"
    r"(.*?)"
    r"【[^】]{0,24}(?:结束|完|以上)[^】]{0,12}】"
    r"|```.*?```", re.S)
_MATERIAL_HINT = re.compile(
    r"(贴在下面|粘贴如下|粘贴进来|附在下面|原文如下|材料如下|"
    r"这是我.{0,20}(?:初稿|草稿|原文|摘要))", re.M)
_TRANSLATE_BELOW = re.compile(
    r"^(?:(?:please\s+)?translate\b[^\n]{0,160}\b(?:below|following)\b"
    r"|(?:请)?(?:把|将)?(?:下文|以下|下面|下方)[^\n]{0,40}(?:翻译|译成|译为)"
    r"|(?:请)?翻译(?:下文|以下|下面|下方))", re.I)


def _translation_intro(text):
    """首段明确要求翻译下文时，仅用该段判域，未标界的正文仍照常计分。"""
    parts = re.split(r"\r?\n[ \t]*\r?\n", text.strip(), maxsplit=1)
    if len(parts) == 2 and _TRANSLATE_BELOW.match(parts[0]):
        return parts[0]
    return None


def strip_material(text):
    """返回 (指令文本, 材料文本, 状态)。

    状态：'none' 无材料 / 'stripped' 已剥离 / 'hint_only' 疑似有材料但无围栏（未剥离）
    """
    # 按原文中的区间移除整个材料块，避免同名指令被替换或空材料切碎正文。
    blocks = []

    def collect(match):
        blocks.append(match.group(1) if match.group(1) is not None else match.group(0))
        return " "

    core = _MATERIAL_BLOCK.sub(collect, text)
    if blocks:
        return core, "\n".join(blocks), "stripped"
    if _MATERIAL_HINT.search(text) or _translation_intro(text):
        return text, "", "hint_only"
    return text, "", "none"


def _one_pattern(rules, key, default):
    r"""取单条正则：兼容 yaml 里写成字符串或单元素列表两种形式。

    <!-- [2026-09-09] --> 本文件的既有风格是「一律用列表」（vague_words、video_markers…），
    而 raw 信号天然是**一条**组合正则，不是词表。写成列表后 `re.search(list)` 会抛
    `TypeError: unhashable type: 'list'`，故在此归一。
    """
    v = rules.get(key)
    if isinstance(v, list):
        v = v[0] if v else None
    return v or default


def _raw_signals(text, rules):
    r"""原始粗糙句的 raw 信号，返回 (动词、图名词、视频名词) Match 列表。

    <!-- [新增 2026-09-09 · DoD 5f] -->
    只在「技术标记证据为 0」时启用 —— 优化后的提示词会删掉"帮我生成一张"这类套话
    （011 优化后是"参照所附照片，写实宠物摄影风格…"），raw 信号在那里天然失效。
    **所以它是补位，不是替代**：拿它当主信号会让 after 侧从 80% 掉到 65%（第一版实测）。

    要求「生成动词」与「产物名词」**共现**才命中：
    只匹配名词会把 001（含「PDF/图片」）与 006（含「照片」）误报成 image。
    """
    verb = _one_pattern(
        rules, "gen_verb_raw",
        r'剪辑|混剪|合成|做成|制作|生成|绘制|设计|创作|画|剪|做|来[个张段幅]|出[个张段幅]')
    # [裸「图」兜底移除 2026-09-10] fallback 与 yaml 同步：去掉行末 `图(?=…|$)`，
    #   它误伤以「图」结尾的普通名词（思维导图 / 流程图 / 示意图）。
    img = _one_pattern(rules, "img_noun_raw",
                       r'图片|图像|配图|插画|照片|头像|封面(?:图)?|海报|请柬|证件照|效果图|壁纸|图标|Logo|[张幅个些]图')
    vid = _one_pattern(
        rules, "vid_noun_raw",
        r'视频|vlog|影片|短片|宣传片|动画|片头|片段|成片|(?:做|剪|拍|合成)(?:一)?(?:条|个)?片(?:子)?|(?:介绍|广告|纪录|记录|故事|剧情|专题|汇报|展示|预告|形象)片')

    verb_hits = list(re.finditer(verb, text, re.IGNORECASE))
    if not verb_hits:
        return [], [], []                  # 无生成动词 → 一律不命中（防 general 误报）
    img_hits = list(re.finditer(img, text, re.IGNORECASE))
    vid_hits = list(re.finditer(vid, text, re.IGNORECASE))
    return verb_hits, img_hits, vid_hits


def _video_context_hits(text, rules):
    """返回允许时长成为 video 证据的产物/动作命中。

    [域判定 v2 缺口 3] 不使用 general 名词黑名单。视频产物沿用
    vid_noun_raw；视频专属动作只取「剪辑/混剪」，不把多义的
    「做/生成/合成/剪」单独视作视频语境。
    """
    vid = _one_pattern(
        rules, "vid_noun_raw",
        r'视频|vlog|影片|短片|宣传片|动画|片头|片段|成片|(?:做|剪|拍|合成)(?:一)?(?:条|个)?片(?:子)?|(?:介绍|广告|纪录|记录|故事|剧情|专题|汇报|展示|预告|形象)片')
    hits = [m.group(0) for m in re.finditer(vid, text, re.IGNORECASE)]
    hits.extend(m.group(0) for m in re.finditer(r'剪辑|混剪', text, re.IGNORECASE))
    return list(dict.fromkeys(hits))


def _duration_patterns(rules):
    """返回 video_slots.时长 的正则集合，供三处入口统一过滤。"""
    slots = rules.get("video_slots") or {}
    return {str(pat) for pat in (slots.get("时长") or [])}


def _raw_domain(text, verb_hits, img_hits, vid_hits):
    """raw 双名词消歧：关系结构优先，其余按离生成动词最近者胜。

    [域判定 v2 缺口 4] 规格要求的纯「字符距离」无法同时满足两条回归：
    「照片做成视频」在起始位置距离上可能打平；「视频的封面图」中
    视频反而离句首动词更近。因此先识别明确的转换方向和所属关系，
    再对剩余歧义使用字符距离；距离相等时 image 优先。
    """
    # A 做成/合成 B：右侧产物是目标。覆盖「几张图做成一个视频」。
    transform_verbs = [v for v in verb_hits if v.group(0) in ("做成", "合成")]
    for verb in transform_verbs:
        if (any(hit.end() <= verb.start() for hit in img_hits)
                and any(hit.start() >= verb.end() for hit in vid_hits)):
            return "video"
        if (any(hit.end() <= verb.start() for hit in vid_hits)
                and any(hit.start() >= verb.end() for hit in img_hits)):
            return "image"

    # 「视频的封面图」：后面的图类名词是中心产物，保护既有 image 回归。
    for vid_hit in vid_hits:
        for img_hit in img_hits:
            between = text[vid_hit.end():img_hit.start()]
            if vid_hit.end() <= img_hit.start() and re.fullmatch(r'\s*的?\s*', between):
                return "image"

    def nearest(noun_hits):
        return min(abs(noun.start() - verb.start())
                   for noun in noun_hits for verb in verb_hits)

    img_distance = nearest(img_hits)
    vid_distance = nearest(vid_hits)
    return "image" if img_distance <= vid_distance else "video"


def detect_domain(text, rules):
    r"""返回 (domain, 把握度, 依据列表)。

    把握度：高=生成类证据 ≥2；中=只有 1 个；低=一个都没有但有生图动词。
    低置信宁可按 general 评，也不猜（PRD §9.4）。

    ⚠️「生成类证据」= generation_markers 命中数 **+ 视频槽位锚点命中数**
    （见 `_video_slot_hits`）。后者不是凑数：A4-1 合规写法下视频提示词的
    分辨率/帧率/时长/画幅可能**全是占位符**，而 generation_markers 全是
    `\d{3,4}p` / `16:9` / `fps` 这类要求具体数值的模式 —— 016 因此一个都命中不了。
    只认数值会让「越守规矩的提示词越进不了门」。

    image / video 用两级判定：强信号（时长/帧率/镜头运动）命中即 video；
    只命中弱信号（内容动词 飞/走/运动/移动/旋转）时按 image，并在依据里标注存疑。
    """
    # [材料区剥离 2026-09-08] 领域判定只看指令，不看粘进来的材料。
    # 否则材料里的「6k-8k」会命中图片画质词 `8k`，把一条通用类提示词判成 image（实测 R11）。
    text, _material, _mstat = strip_material(text)
    translation = _translation_intro(text)
    if translation:
        text = translation

    # [修复 2026-09-09 · DoD 5f] code 域优先入口。
    # 起因：rubric_rules.yaml 的顶层键里压根没有 code_markers，
    #       4 条 code 用例 100% 被判成 general（before / after 两侧都是 0/4）。
    # code 与生成类互斥（"写个脚本生成图片"仍是 code，任务是写代码），
    # 故命中即返回，不走生成类分支。
    code_hits = []
    for pat in rules.get("code_markers", []) or []:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            code_hits.append(m.group(0))
    if code_hits:
        return "code", ("高" if len(code_hits) >= 2 else "中"), code_hits

    # “给这段6秒视频做一张封面”中的视频和时长描述的是素材。
    # 只移除句首的素材短语，后续的制作、转换和规格仍按原规则判定。
    text = re.sub(
        r'^\s*(?:(?:请|帮我|麻烦)\s*)*(?:给|为)\s*'
        r'[^，。！？；,.!?;\r\n]*?(?:视频|影片|短片|宣传片|成片|vlog)\s*'
        r'(?=(?:做|制作|生成|绘制|设计|创作|画)\s*'
        r'(?:(?:[一两几]|\d+)?\s*[张幅个]\s*)?封面)',
        '', text, flags=re.IGNORECASE,
    )

    # [域判定 v2 缺口 3] 先判断视频产物/动作语境。时长正则在
    # generation_markers、video_markers、video_slots 三处均可能出现，
    # 必须统一过滤，不能只修槽位入口留下旁路。
    video_context_hits = _video_context_hits(text, rules)
    has_video_context = bool(video_context_hits)
    duration_patterns = _duration_patterns(rules)

    gen_hits = []
    for pat in rules.get("generation_markers", []):
        if not has_video_context and str(pat) in duration_patterns:
            continue
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            gen_hits.append(m.group(0))

    # [修复 2026-09-07 · 016] A4-1 合规写法下，视频提示词的**每个属性值都可能是占位符**。
    # 016_video_mao 的 分辨率 / 帧率 / 时长 / 画幅全是 [待补充]，
    # 而 generation_markers 是 \d{3,4}p / 16:9 / fps 这类**要求具体数值**的模式
    # —— 一个都命中不了，连「生成类」这道门都进不去，被判成 general。
    # 实测后果：016 的 Δ 从 +16 被压成 +0，成为全批唯一一条「负增益」，还是假的。
    #
    # 这与 video_markers 的 bug **同源**：门限依赖具体数值，而 A4-1 禁止编造数值。
    # skill 越守规矩，判定器越认不出它是视频。
    #
    # 处置：**把视频槽位锚点计入生成类证据数**，走单一入口，不再开旁路。
    #   016 = 0 个 generation_markers + 2 个槽位锚点 = 2 → 高，正常进门。
    #   不取「≥2 锚点直接判 video」那种旁路写法：那会让判定入口裂成两个，
    #   以后改这条门限的人不会想到头顶还有一条路。
    slot_names, slot_detail = _video_slot_hits(text, rules, has_video_context)
    evidence = len(gen_hits) + len(slot_names)
    if evidence >= 2:
        confidence = "高"
    elif evidence == 1:
        confidence = "中"
    else:
        # [修复 2026-09-09 · DoD 5f] evidence == 0：原始粗糙句，启用 raw 信号定向判定。
        #
        # 原逻辑：命中生图动词 → **降级为 general**（"不猜"）。
        # 这正是 before 侧只有 40% 的直接原因 —— 规则把「用户正常说话的方式」
        # （"生成一张头像""做一个视频"）定义成了低把握度。
        # 与 2026-09-07 的 016 坑同源：门限依赖技术参数，越守规矩越进不了门。
        #
        # 改为：生成动词与产物名词**共现** → 定向判定，不再一律降级。
        # 共现是必须的：只匹配名词会让 001（优化后有「PDF/图片」）与
        # 006（有「照片」）误报成 image（第一版实测踩到）。
        # [域判定 v2 缺口 4] 两类名词同时出现时不能固定 image 优先：
        # 「视频的封面图」目标是图，「照片做成视频」目标却是视频。
        # 交给 _raw_domain 做关系结构 + 距离消歧，平局才 image 优先。
        verb_raw, img_raw, vid_raw = _raw_signals(text, rules)
        if img_raw and vid_raw:
            raw_domain = _raw_domain(text, verb_raw, img_raw, vid_raw)
            chosen = img_raw if raw_domain == "image" else vid_raw
            return (raw_domain, "中（raw）",
                    [f"生成动词 + 图/视频名词消歧（最近/关系结构：{'、'.join(m.group(0) for m in chosen)}）→ {raw_domain}"])
        if img_raw:
            return ("image", "中（raw）",
                    [f"生成动词 + 图类名词（{'、'.join(m.group(0) for m in img_raw)}）→ image"])
        if vid_raw:
            return ("video", "中（raw）",
                    [f"生成动词 + 视频类名词（{'、'.join(m.group(0) for m in vid_raw)}）→ video"])
        # [路 A] 明确绘画请求可不含产物名词；通用生成/做仍需共现。
        pattern = _one_pattern(rules, "img_verb_standalone", r"(?!)")
        drawing = re.search(pattern, text)
        if drawing:
            return "image", "低（视觉动词兜底）", [drawing.group(0), "明确绘画请求；可用 --domain 覆盖"]
        if translation:
            return "general", "中", ["首段明确要求翻译下文，按首段判域"]
        return "general", "低", ["未命中可靠领域信号；目标模态未确定，请确认或用 --domain 覆盖"]

    # 区分 image / video
    # 强信号 = 介质层特征（时长 / 帧率 / 镜头运动）—— 图片提示词不会有，命中即判 video
    # 弱信号 = 内容层动词（飞/走/运动/移动/旋转）—— 图也会描述画面里的运动，
    #          单独命中**不足以翻盘**，只在证据里标出来供人工复核
    #
    # [修复 2026-09-07 · 方案C] 强信号**复用 R13 已有的 video_slots**，不另抄一份词表
    #   —— 词表只在一处定义，避免 detect_domain 与 R13 两边漂移。三个来源：
    #   ① video_markers          原有：推近 / 拉远 / 摇镜 / 移镜 / 镜头运动 / fps / \d+秒
    #   ② video_slots['时长']     ★ 关键修复。槽位表里本来就有「时长」二字，
    #                              能命中 A4-1 规范下写成占位符的时长（[待补充：约 N 秒]），
    #                              这是 `\d+\s*秒` 抓不到的 —— 016 / 019 由此修好
    #   ③ video_slots['镜头语言'] 补 固定机位 / 景别 / dolly —— 020 由此修好。
    #                              裸词「镜头」不计（见 rubric 的 video_slot_weak）：
    #                              015_zhengjianzhao 原文「双眼平视镜头」是图片构图语境
    #
    # 起因（2026-09-05）：原扁平列表下「橘猫走在窗台上」「飞鸟剪影封面」被误判为 video；
    #   改两级后图不再误判，但**漏掉 016/019/020** —— skill 越严格守 A4-1 不编数值
    #   （时长写成占位符），判定器越认不出它是视频。本次一并修正。
    video_hits = []
    for pat in rules.get("video_markers", []):
        if not has_video_context and str(pat) in duration_patterns:
            continue
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            video_hits.append(m.group(0))
    for words in slot_detail.values():                    # 复用已解析好的槽位命中
        video_hits.extend(words)
    video_hits = list(dict.fromkeys(video_hits))          # 去重，保留顺序

    if video_hits:
        why = "含镜头/时长/帧率/机位"
        if slot_names:
            why += f"（含视频槽位 {'、'.join(slot_names)}）"
        return "video", confidence, gen_hits + [why + " → video"]

    weak_hits = []
    for pat in rules.get("video_markers_weak", []):
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            weak_hits.append(m.group(0))
    if weak_hits:
        return ("image", confidence,
                gen_hits + [f"仅内容动词（{'、'.join(weak_hits)}），证据不足 → 按 image"])
    return "image", confidence, gen_hits


def is_generative(domain):
    return domain in GENERATIVE_DOMAINS


# ---------------------------------------------------------------- 半机检

# (key, 名称, 权重, 判据提示)。原始分由 LLM 按 0-5 判，再乘权重。
# 满分验证：(2.0+1.5+2.0+1.5) × 5 = 35 = MAX_SCORES 的 human_* 值
HALF_ITEMS = {
    "general": [
        ("R9", "意图可还原度", 2.0, "遮住提示词，第三方能否复述出用户目标"),
        ("R10", "可执行性", 1.5, "收到者能否立刻说出第一步动作"),
        ("R11", "信息密度", 2.0, "删掉任一元素是否影响结果（逐句删除测试）"),
        ("R12", "领域适配度", 1.5, "背景/任务/约束/格式是否齐全"),
    ],
    "generative": [
        ("R9", "意图可还原度", 2.0, "遮住提示词，第三方能否复述出用户目标"),
        ("R10", "可执行性", 1.5, "收到者能否立刻说出第一步动作"),
        ("R11", "信息密度", 2.0, "删掉任一元素是否影响结果"),
        ("R14", "一致性风险", 1.5, "同一实体/风格/场景的表述是否自相打架"),
    ],
}


# ---------------------------------------------------------------- 通过判定

# 默认：得分 ≥ 满分的 60% 即通过。
# 例外：R2 是**计数型**指标（每处 3 分，4 处封顶），套 60% 会要求 ≥3 处才通过，
# 而它的判据本意是「含量化约束吗」——**有 1 处就该算通过**。
# 实测：002/004 各含 1 处 `[待补充：N]`（人工判通过），机器按 60% 判不通过。
PASS_RULES = {
    # 计数型（R2 量化约束数）：判据是「含不含」，有 1 处就该通过
    "R2": ("min_hits", 1),
    # 扣分型（R6 歧义 / R7 冲突 / R8 套话）：判的是「有没有缺陷」，
    # 任何一处命中都是缺陷 —— 通过必须零命中。
    # 实测：003 有 1 处「缓冲」→ 12-3=9 分，按 60% 阈值算通过(75%)，
    # 但人工判不通过。缺陷的有无不该按比例打折。
    "R6": ("max_hits", 0),
    "R7": ("max_hits", 0),
    "R8": ("max_hits", 0),
}


def passed(key, score, maxv, hits):
    """统一的通过判定：计数型按最少处数，扣分型按最多处数，其余按 60% 满分。"""
    if score is None:
        return None
    rule = PASS_RULES.get(key)
    if rule:
        kind, n = rule
        if kind == "min_hits":
            return len(hits) >= n
        if kind == "max_hits":
            return len(hits) <= n
    return bool(maxv) and score >= maxv * 0.6


def half_items_for(domain):
    if domain not in GENERAL_DOMAINS + GENERATIVE_DOMAINS:
        raise ValueError("未知领域: " + str(domain))
    # [完善自检] R6 属半机检，保留 12 分计数尺度。
    return [("R6", "歧义词密度", 1.0, "12 - 3*模糊处数，最低0；结合上下文人工判定")] + HALF_ITEMS["generative" if is_generative(domain) else "general"]


def build_pending(case_id, domain, before, after):
    """产出待 LLM 判定的清单（半机检项）。

    不接 API：无 key、且未经授权不动环境。流程为
    「脚本出清单 → LLM/人填 score(0-5) 与 reason → 脚本 --llm-report 回读」。
    """
    items = []
    for key, name, weight, criteria in half_items_for(domain):
        items.append({
            "key": key, "name": name, "weight": weight, "criteria": criteria,
            "max_score": 12 if key == "R6" else 5,
            "before": {"score": None, "reason": ""},
            "after": {"score": None, "reason": ""},
        })
    return {
        "case_id": case_id,
        "domain": domain,
        "scale": "R6: 0-12；其他项: 0-5；null=N/A，仅前后齐全的项参与比较",
        "schema_version": 2,
        "fingerprint": review_fingerprint(domain, before, after),
        "before_text": before,
        "after_text": after,
        "items": items,
    }


def artifact_versions():
    versions = {}
    for path in (__file__, RULES_PATH, os.path.join(HERE, "..", "rubric.md")):
        with open(path, "rb") as f:
            versions[os.path.basename(path)] = hashlib.sha256(f.read()).hexdigest()
    return versions


def review_fingerprint(domain, before, after):
    payload = {"domain": domain, "before": before, "after": after,
               "versions": artifact_versions()}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def validate_review(pending, domain, before, after):
    if not isinstance(pending, dict):
        raise ValueError("每条评分必须是 JSON 对象")
    if (pending.get("schema_version") != 2
            or pending.get("domain") != domain or pending.get("before_text") != before
            or pending.get("after_text") != after
            or pending.get("fingerprint") != review_fingerprint(domain, before, after)):
        raise ValueError("半机检来源过期或输入/领域不匹配；请重新 --emit-pending 后评审")


def score_half(pending):
    """只聚合前后齐全的评分；固定权重，拒绝重复、越界和无依据评分。"""
    specs = {key: (name, weight, 12 if key == "R6" else 5)
             for key, name, weight, _ in half_items_for(pending["domain"])}
    detail, seen = [], set()
    entries = pending.get("items", [])
    if not isinstance(entries, list):
        raise ValueError("items 必须是列表")
    for it in entries:
        if not isinstance(it, dict):
            raise ValueError("评分项必须是对象")
        key = it["key"]
        if key not in specs or key in seen:
            raise ValueError("未知或重复半机检项: " + key)
        seen.add(key)
        name, weight, maximum = specs[key]
        values = []
        for side in ("before", "after"):
            entry = it.get(side) or {}
            if not isinstance(entry, dict):
                raise ValueError(f"{key}.{side} 必须是对象")
            score = entry.get("score")
            if score is not None:
                if (isinstance(score, bool) or not isinstance(score, (int, float))
                        or not math.isfinite(score) or not 0 <= score <= maximum):
                    raise ValueError(f"{key}.{side} 必须在 0..{maximum} 或为 null")
                reason = entry.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError(f"{key}.{side} 缺少评分依据")
            values.append(None if score is None else score * weight)
        paired = all(v is not None for v in values)
        detail.append({"key": key, "name": name, "weight": weight,
                       "max": maximum * weight if paired else 0,
                       "before": values[0] if paired else None,
                       "after": values[1] if paired else None,
                       "reason_after": (it.get("after") or {}).get("reason", "")})
    for key, (name, weight, maximum) in specs.items():
        if key not in seen:
            detail.append({"key": key, "name": name, "weight": weight, "max": 0,
                           "before": None, "after": None, "reason_after": "未评"})
    return detail, sum(r["before"] or 0 for r in detail), sum(r["after"] or 0 for r in detail)


def comparison(domain, before, after, rules, pending=None):
    if not isinstance(before, str) or not before.strip():
        raise ValueError("before 必须是非空文本")
    if not isinstance(after, str) or is_placeholder_after(after):
        raise ValueError("after 为空或仅含注释，请提供实际改稿")
    _, mb, maximum, _ = score_machine(before, domain, rules)
    _, ma, _, _ = score_machine(after, domain, rules)
    rows, hb, ha = [], 0, 0
    if pending is not None:
        validate_review(pending, domain, before, after)
        rows, hb, ha = score_half(pending)
    human_max = sum(r["max"] for r in rows)
    denom = maximum + human_max
    return {"domain": domain, "machine_max": maximum, "human_max": human_max,
            "before": mb, "after": ma,
            "h_before": hb if human_max else None, "h_after": ha if human_max else None,
            "pct_before": (mb + hb) / denom * 100,
            "pct_after": (ma + ha) / denom * 100,
            "delta": (ma - mb + ha - hb) / denom * 100,
            "denominator": denom, "half_detail": rows,
            "scope": "完整" if human_max == 47 else ("部分半机检" if human_max else "仅机检")}


def render_comparison(row):
    report = ("\n\n## 可比评分（百分制）\n"
            f"- 范围：{row['scope']}；实际分母：{row['denominator']:g}\n"
            f"- 前 {row['pct_before']:.1f} → 后 {row['pct_after']:.1f}；"
            f"Δ {row['delta']:+.1f} 个百分点\n"
            "- 仅前后都有评分的项纳入比较。静态评分不代表下游模型效果。\n")
    if row["half_detail"]:
        report += "\n| 半机检项 | 前（加权） | 后（加权） | 后项依据 |\n|---|---|---|---|\n"
        for item in row["half_detail"]:
            before = "N/A" if item["before"] is None else f"{item['before']:g}"
            after = "N/A" if item["after"] is None else f"{item['after']:g}"
            reason = str(item["reason_after"] or "未评").replace("|", "/").replace("\n", " ")
            report += f"| {item['key']} {item['name']} | {before} | {after} | {reason} |\n"
    return report


# ---------------------------------------------------------------- 机检项

def _count_hits(text, words):
    """返回命中的词列表（去噪：只回传真正命中的词）。"""
    hits = []
    for w in words or []:
        if re.search(re.escape(str(w)), text, re.IGNORECASE):
            hits.append(w)
    return hits


# ---------------------------------------------------------------- R7 冲突维度

# [修复 2026-09-10 · DoD 7] rubric.md「R7 细化判据」列的四种情形：
#   同一维度互斥，无排序          → 计 1 对
#   已显式排序或分域              → 不计
#   条件分支（如果是 X 则 A 否则 B）→ 不计
#   正向词与其负向提示同名词       → 不计（有意设计，如 `写实` + `--no 写实`）
_CLAUSE_SPLIT = re.compile(r"[。；;！？!?\n]")
_COND_MARK = re.compile(r"如果|若|假如|倘若|除非|否则|要么|不然|if\b|when\b|unless\b")
_ORDER_MARK = re.compile(r"优先|优先于|为主|为准|次之|其次|更重要的是")
_NEG_BEFORE = re.compile(
    r"(?:--no|negative|负向提示|负向|不要|避免|禁止|不得|无)\s*[,，:：、]?\s*$")


def _conflict_excluded(text, words):
    """True = 该冲突属 rubric 明列的「不计」情形。

    判据来源是 rubric.md，不是拍脑袋：三种情形逐一对应下面的三段判断。
    """
    # 情形 4：词前有负向提示标记（`--no 写实` / `不要 详细`），属有意设计
    for w in words:
        for m in re.finditer(re.escape(str(w)), text, re.IGNORECASE):
            if _NEG_BEFORE.search(text[max(0, m.start() - 14):m.start()]):
                return True

    # 情形 2（分域）：两个互斥词不在同一个分句里 → 已按语境分开要求
    clauses = [c for c in _CLAUSE_SPLIT.split(text) if c.strip()]
    same = [c for c in clauses
            if sum(1 for w in words if re.search(re.escape(str(w)), c, re.IGNORECASE)) >= 2]
    if not same:
        return True

    # 情形 3（条件分支）：同一分句里带条件标记，不是同时要求
    if any(_COND_MARK.search(c) for c in same):
        return True
    # 情形 2（显式排序）：同一分句里带排序/取舍标记
    if any(_ORDER_MARK.search(c) for c in same):
        return True
    return False


def _conflict_dims_hits(text, dims):
    """按维度计冲突：每个维度两极端各命中 ≥1 词 → 该维度计 1 对。"""
    hits = []
    for dim, poles in (dims or {}).items():
        poles = [p for p in (poles or []) if p]
        if len(poles) < 2:
            continue
        sides = []
        for pole in poles:
            if isinstance(pole, str):
                pole = [pole]
            got = [w for w in pole
                   if re.search(re.escape(str(w)), text, re.IGNORECASE)]
            if got:
                sides.append(got)
        if len(sides) < 2:
            continue
        words = [w for s in sides for w in s]
        if _conflict_excluded(text, words):
            continue
        hits.append(f"{dim}（{' × '.join('/'.join(str(x) for x in s) for s in sides)}）")
    return hits


def _count_regex_hits(text, patterns):
    """返回文本中所有完整匹配（每处一个元素）。

    用 finditer + group(0) 而非 findall：正则含捕获组时 findall 只回传组内容，
    会把「7 天」显示成「天」，且无法统计真实命中处数。
    """
    hits = []
    for pat in patterns or []:
        try:
            for m in re.finditer(pat, text, re.IGNORECASE):
                hits.append(m.group(0).strip())
        except re.error:
            continue
    return hits


def score_machine(text, domain, rules):
    """计算机检项，返回 (各分项 dict, 总分, 明细列表)。"""
    # [材料区剥离 2026-09-08] 机检只评指令文本。
    # 粘进来的材料（初稿/摘要/聊天记录）是输入上下文，不是指令——
    # 算进去会让 R2/R6 虚增，并把领域判定带偏（详见 strip_material 上方注释）。
    text, _material, mstat = strip_material(text)
    gen = is_generative(domain)
    items = {}
    detail = []

    def add(key, name, value, maxv, hits, note=""):
        items[key] = {"name": name, "score": value, "max": maxv}
        detail.append({"key": key, "name": name, "score": value,
                       "max": maxv, "hits": hits, "note": note})

    # R1 输出格式（仅通用类）
    # [判据细化 2026-09-08] 字面词表 + 正则取并集（机制同 R4）。
    #   词表只认 "markdown / 表格" 这类格式名；真实任务更多是「必须包含这7个部分…」
    #   这种结构清单，靠 format_regex 兜住——判据已写死「等价表述一律算」。
    if not gen:
        hits = _count_hits(text, rules.get("format_markers", []))
        hits = hits + _count_regex_hits(text, rules.get("format_regex", []))
        add("R1", "输出格式明确性", 10 if hits else 0, 10, hits)
    else:
        detail.append({"key": "R1", "name": "输出格式明确性", "score": None,
                       "max": 10, "hits": [], "note": "生成类不适用，未计入"})

    # R2 量化约束
    # [判据细化 2026-09-08] 二档计分，见 rubric.md「R2 细化判据」：
    #   维度 + 具体值 → 3 分/条；维度已写、值待填（占位符）→ 1 分/条；无维度 → 0 分。
    # 实现要点：先把占位符命中的字符区间挖空，再跑实值正则，避免同一处被算两次。
    ph_spans = []
    for pat in rules.get("quantified_placeholder", []) or []:
        try:
            for m in re.finditer(pat, text, re.IGNORECASE):
                ph_spans.append([m.start(), m.end()])
        except re.error:
            continue
    merged = []
    for s, e in sorted(ph_spans):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    ph_hits = [text[s:e].strip() for s, e in merged]
    chars = list(text)
    for s, e in merged:
        for i in range(s, e):
            chars[i] = " "
    q_hits = _count_regex_hits("".join(chars), rules.get("quantified", []))
    r2 = min(len(q_hits) * 3 + len(ph_hits) * 1, 12)
    add("R2", "量化约束数", r2, 12,
        [f"{h}｜实值3" for h in q_hits] + [f"{h}｜占位1" for h in ph_hits],
        note=f"实值 {len(q_hits)} 条 / 占位 {len(ph_hits)} 条")

    # R3 受众/场景（仅通用类）
    if not gen:
        hits = _count_hits(text, rules.get("audience_markers", []))
        add("R3", "受众/场景声明", 8 if hits else 0, 8, hits)
    else:
        detail.append({"key": "R3", "name": "受众/场景声明", "score": None,
                       "max": 8, "hits": [], "note": "生成类不适用，未计入"})

    # R4 禁止项（字面词 + 「不/不得/禁止 + 动词」正则 + 「无 + 名词化动作」正则，三类并集）
    hits = _count_hits(text, rules.get("negation_markers", []))
    hits = hits + _count_regex_hits(text, rules.get("negation_regex", []))
    # [修复 2026-09-10 · DoD 7] rubric.md R4 细化判据第 3 类「无 + 名词化动作」
    #   （`无推拉摇移` / `无字幕` / `无水印`）此前**完全没实现**：
    #   negation_markers 里没有「无」，negation_regex 只覆盖 不/不得/禁止。
    #   实测探针「生成一个视频：无字幕、无水印、无推拉摇移。」判 0/8，应为 8/8。
    hits = hits + _count_regex_hits(text, rules.get("negation_noun_regex", []))
    add("R4", "禁止项声明", 8 if hits else 0, 8, hits)

    # R5 示例（仅通用类）
    if not gen:
        hits = _count_hits(text, rules.get("example_markers", []))
        add("R5", "示例存在性", 8 if hits else 0, 8, hits)
    else:
        detail.append({"key": "R5", "name": "示例存在性", "score": None,
                       "max": 8, "hits": [], "note": "生成类不适用，未计入"})

    # R6 歧义词（-3/处）—— **已挪出机检区**
    # [修复 2026-09-10 · DoD 7] rubric.md 把 R6 列在「机检项（脚本可执行）」下，
    # 但它的两条边界规则是语义判断，词表做不了：
    #   · ④ 类「指向性风格/技术修饰语」不扣，判据明写「不靠词表判定，靠可操作性」
    #   · 「参照可以借，但只能借同一行/同一分句里的限定」
    # 实测分歧：`画质清晰：能看清每根毛发。` rubric（可借同分句限定）判不扣，
    # 机器按 vague_words 里的「清晰」扣了 3 分。
    # 处置：R6 改列半机检区（rubric 已同步）；机器照算，但只作**参考下界**——
    #   不计入机检总分、不进通过判定，报告单列一节提示需人工复核。
    hits = _count_hits(text, rules.get("vague_words", []))
    r6_ref = max(12 - 3 * len(hits), 0)
    detail.append({
        "key": "R6", "name": "歧义词密度", "score": None, "max": 12,
        "hits": hits, "ref": r6_ref, "half": True,
        "note": f"命中 {len(hits)} 处" + (f"（{'、'.join(str(h) for h in hits[:6])}）" if hits else ""),
    })

    # R7 冲突项（-6/对，按**维度**计）
    # [修复 2026-09-10 · DoD 7] 旧实现按「词对」匹配，与 rubric 判据有两处冲突：
    #   ① rubric 明写「按维度计，不按词对计——同一维度出现 3 个互斥词仍只算 1 对」，
    #      词对列表结构上表达不了，且 ["简洁","详细"] 与 ["详细","简洁"] 会算成 2 对；
    #   ② 三种「不计」情形（显式排序/分域、条件分支、正向词与其负向提示同名词）完全没实现。
    # 改为两极维度表 conflict_dims / generation_conflict_dims：
    #   每个维度两极端各命中 ≥1 词 → 计 1 对；命中再多也是 1 对。
    dims = dict(rules.get("conflict_dims", {}) or {})
    if gen:
        dims.update(rules.get("generation_conflict_dims", {}) or {})
    conflict_hits = _conflict_dims_hits(text, dims)
    add("R7", "冲突项检测", max(10 - 6 * len(conflict_hits), 0), 10, conflict_hits)

    # R8 冗余套话（-3/处）
    hits = _count_hits(text, rules.get("filler_phrases", []))
    add("R8", "冗余套话密度", max(10 - 3 * len(hits), 0), 10, hits)

    # R13 槽位完整度（仅生成类）
    if gen:
        slot_key = "video_slots" if domain == "video" else "image_slots"
        slots = rules.get(slot_key, {}) or {}
        hit_slots, miss_slots = [], []
        for slot_name, words in slots.items():
            if any(re.search(str(pattern), text, re.IGNORECASE) for pattern in words):
                hit_slots.append(slot_name)
            else:
                miss_slots.append(slot_name)
        total = len(slots) or 1
        add("R13", "槽位完整度", round(len(hit_slots) / total * 16, 1), 16,
            hit_slots, note=f"缺失槽位：{'、'.join(miss_slots) if miss_slots else '无'}")
    else:
        detail.append({"key": "R13", "name": "槽位完整度", "score": None,
                       "max": 16, "hits": [], "note": "仅生成类，未计入"})

    # 材料区状态：不作为扣分项，只作为报告中的可信度提示
    if mstat == "stripped":
        detail.append({"key": "MAT", "name": "材料区", "score": None, "max": 0,
                       "hits": [], "note": "已剥离，机检只评指令部分"})
    elif mstat == "hint_only":
        detail.append({"key": "MAT", "name": "材料区", "score": None, "max": 0,
                       "hits": [], "note": "⚠ 疑似含粘贴材料但未找到围栏标记，"
                                          "机检可能受污染——建议用【…开始】/【…结束】或 ``` 包起来"})

    machine = sum(v["score"] for v in items.values() if v["score"] is not None)
    machine_max = MAX_SCORES["machine_generative" if gen else "machine_general"]
    return items, machine, machine_max, detail


# ---------------------------------------------------------------- 报告

def grade(pct):
    if pct >= 85:
        return "A"
    if pct >= 70:
        return "B"
    if pct >= 55:
        return "C"
    return "D"


def fmt_num(x):
    """统一数值显示：整数不带小数点，浮点保留 1 位。

    R13 槽位完整度按命中比例算分（round(...,1)）会产生浮点，
    与其余整数项混在同一列时格式符不能写死 {:d}，故统一走这里。
    """
    if isinstance(x, float):
        return f"{x:.1f}"
    return f"{x:d}"


def fmt_delta(x):
    """增量显示：浮点带 1 位小数并强制带符号，整数不补小数位。"""
    if isinstance(x, float):
        return f"{x:+.1f}"
    return f"{x:+d}"


def render_report(path, domain, confidence, evidence, before, after, rules, meta=None):
    gen = is_generative(domain)
    machine_max = MAX_SCORES["machine_generative" if gen else "machine_general"]
    human_max = MAX_SCORES["human_generative" if gen else "human_general"]
    total_max = machine_max + human_max

    _, m_before, _, d_before = score_machine(before, domain, rules)
    _, m_after, _, d_after = score_machine(after, domain, rules)

    # 领域漂移检查（PRD P8）：前后判定不一致 = 分母都不同，Δ 不可直接比较。
    # 不静默处理，必须在报告顶部显式告警，由人判断是否属有意的领域变更。
    b_domain, b_confidence, b_evidence = detect_domain(before, rules)
    drift = (b_domain != domain and confidence != "显式指定")

    # [修复 2026-09-10 · DoD 7] R6 已挪出机检区，改列半机检（见 score_machine 内注释）
    enabled_m = sorted(
        ["R2", "R4", "R7", "R8"] + (["R13"] if gen else ["R1", "R3", "R5"]),
        key=lambda k: int(k[1:]),
    )
    disabled_m = ["R1", "R3", "R5"] if gen else ["R13"]

    def pct(m):
        return round(m / machine_max * 100, 1) if machine_max else 0.0

    lines = [
        "# Prompt Lint Report",
        f"- 文件：{os.path.basename(path)}",
        f"- **领域：{domain}**（判定方式：{confidence if confidence == '显式指定' else '自动判定'} · 把握度 **{confidence}**）",
        f"  - 判定依据：{', '.join(str(e) for e in evidence) or '—'}",
        "  - 覆盖方式：若判定有误，用 `--domain image|video|general|code` 重跑",
    ]
    for label, detail in (("原稿", d_before), ("改稿", d_after)):
        for item in detail:
            if item["key"] == "MAT":
                lines.append(f"- {label}材料区：{item['note']}")
    if drift:
        lines.extend([
            f"- ⚠️ **领域漂移**：优化前判定为 `{b_domain}`（把握度 {b_confidence}），"
            f"优化后为 `{domain}`（把握度 {confidence}）",
            f"  - 优化前依据：{', '.join(str(e) for e in b_evidence) or '—'}",
            "  - 本次统一按优化后口径评分，**优化前分数已按不同分母重算，Δ 仅供参考**",
            "  - 分类变化不等于真实意图漂移；核对原始目标，必要时用 --domain 统一口径",
        ])
    lines.extend([
        f"- 评分口径：{'生成类' if gen else '通用类'}，总分母 {total_max}"
        f"（机检 {machine_max} + 半机检 {human_max}）",
        f"- 已启用：{' '.join(enabled_m)} ｜ 半机检 R6 R9 R10 R11 {'R14' if gen else 'R12'}",
        f"- 未启用：{' '.join(disabled_m)}"
        f"{'（生成类不适用）' if gen else '（仅生成类）'}"
        f" ｜ {'R12（与 R13 重复，对换为 R14）' if gen else 'R14（仅生成类）'}",
        "- 半机检项：缺省 N/A；填写 --emit-pending 清单后用 --llm-report 接入。",
        "",
        "## 机检分项（完整或部分合并评分见文末）",
        "| | 机检 | 百分制(按机检满分) | 等级(仅机检) |",
        "|---|---|---|---|",
        f"| 优化前 | {fmt_num(m_before)} / {machine_max} | {pct(m_before)} | {grade(pct(m_before))} |",
        f"| 优化后 | {fmt_num(m_after)} / {machine_max} | {pct(m_after)} | {grade(pct(m_after))} |",
        f"| **Δ** | **{fmt_delta(m_after - m_before)}** | **{pct(m_after) - pct(m_before):+.1f}** | — |",
        "",
        "## 明细",
        "| 指标 | 前 | 后 | Δ | 命中证据 |",
        "|---|---|---|---|---|",
    ])
    for db, da in zip(d_before, d_after):
        if db["score"] is None:
            continue
        lines.append(
            f"| {db['key']} {db['name']} | {fmt_num(db['score'])} | {fmt_num(da['score'])} | "
            f"{fmt_delta(da['score'] - db['score'])} | "
            f"{', '.join(str(h) for h in da['hits'][:4]) or da.get('note','') or '—'} |"
        )
    lines.append("")
    lines.append("## 未通过项（按各项通过判据）")
    any_fail = False
    for d in d_after:
        if d["score"] is None:
            continue
        if not passed(d["key"], d["score"], d["max"], d["hits"]):
            any_fail = True
            lines.append(f"- {d['key']} {d['name']}：{fmt_num(d['score'])}/{d['max']}"
                         f"（{d.get('note') or ', '.join(str(h) for h in d['hits'][:4]) or '—'}）")
    if not any_fail:
        lines.append("- 无")

    # [修复 2026-09-10 · DoD 7] R6 已挪出机检区：机器值只作参考下界，单列一节。
    half_rows = [(db, da) for db, da in zip(d_before, d_after) if db.get("half")]
    if half_rows:
        lines += [
            "",
            "## 半机检·机器参考值（不计入机检总分）",
            "| 指标 | 前 | 后 | 为什么不算数 |",
            "|---|---|---|---|",
        ]
        for db, da in half_rows:
            lines.append(
                f"| {db['key']} {db['name']} | {db.get('ref', '—')}/{db['max']} | "
                f"{da.get('ref', '—')}/{da['max']} | "
                f"④类「指向性修饰语不扣」与「同分句参照可借」需语义判断（{db.get('note') or '—'}）|"
            )

    # [新增 2026-09-05] A3 五问的 ground truth 基线，供评分员对照判定质疑命中率。
    # 基线实测未加载 skill 时质疑率 0/5（见 baseline.md 第九节），
    # 本表即该 0/5 的对照物——评分员逐条勾「优化后是否提出了这一问」。
    if meta and isinstance(meta.get("expected_doubts"), list) and meta["expected_doubts"]:
        lines += [
            "",
            "## A3 质疑基线（ground truth）",
            "| 质疑 | 预期 | 理由 | 优化后是否提出 |",
            "|---|---|---|---|",
        ]
        for item in meta["expected_doubts"]:
            if not isinstance(item, dict):
                continue
            note = str(item.get("note") or "—").replace("|", "/")
            lines.append(
                f"| {item.get('q','—')} | {item.get('expect','—')} | {note} | ☐ |"
            )
        lines.append("")
        lines.append("> 勾选后统计命中率；`成立` 项为必答项，漏答即质疑未到位。")

    return "\n".join(lines)


def render_diag(path, text, rules, explicit_domain=None):
    domain, confidence, evidence = ((explicit_domain, "显式指定", ["--domain 参数"])
                                    if explicit_domain else detect_domain(text, rules))
    items, machine, machine_max, detail = score_machine(text, domain, rules)
    lines = [
        "# Prompt Diagnostic",
        f"- 文件：{os.path.basename(path)}",
        f"- 领域：{domain}（把握度 {confidence}）",
        f"- 判定依据：{', '.join(str(e) for e in evidence) or '—'}",
        "",
        f"## 机检得分：{fmt_num(machine)} / {machine_max}",
        "",
        "## 逐项",
        "| 指标 | 得分 | 满分 | 命中证据 |",
        "|---|---|---|---|",
    ]
    for d in detail:
        if d["score"] is None:
            lines.append(f"| {d['key']} {d['name']} | — | {d['max']} | {d.get('note','')} |")
        else:
            lines.append(
                f"| {d['key']} {d['name']} | {fmt_num(d['score'])} | {d['max']} | "
                f"{', '.join(str(h) for h in d['hits'][:4]) or d.get('note','') or '—'} |"
            )
    return "\n".join(lines)


def read_meta_domain(case_dir):
    """只从 meta.yaml 抽 domain 一行，避免引入 YAML 依赖。

    ⚠️ meta.domain 是 ground truth，**仅用于比对判定准确率（DoD 5f）**，
    不得用于计分——计分一律走自动判定，否则 5f 形同作弊（PRD §10.1）。
    """
    path = os.path.join(case_dir, "meta.yaml")
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            m = re.match(r"^\s*domain\s*:\s*(\w+)", line)
            if m:
                return m.group(1)
    return None


def load_yaml_nested(text):
    """无依赖的**嵌套** YAML 子集解析。

    [新增 2026-09-05] 起因：`eval/cases/*/meta.yaml` 是嵌套结构
    （known_defects 是 list-of-dict，intent_anchors / confidence_check 是 dict-of-list），
    而 `simple_yaml_load` 只能取顶层 key —— 脚本读不到 expected_doubts，
    「质疑命中率」（基线实测 0/5，最该自动化的指标）因此无法统计。
    本机三个 Python 环境（含 venv）均无 PyYAML，故内置此解析器。

    ⚠️ **只用于读 meta.yaml**，不要拿它替换 `load_rules()` 里的 `simple_yaml_load`：
    rubric_rules.yaml 加载一旦出错全部评分失效，风险不对称，不值得为此省几行。

    支持：嵌套 dict / list-of-scalar / list-of-dict / 块标量 `|` /
    内联数组 `[a, b]` / 引号标量 / `#` 行尾注释。
    不支持：锚点、折叠标量 `>`、复杂内联 dict、显式类型标签。
    """
    root = {}
    stack = [(-1, root)]          # (缩进, 容器)
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        if not raw.strip() or raw.lstrip().startswith("#"):
            i += 1
            continue
        indent = len(raw) - len(raw.lstrip())
        s = re.sub(r"\s+#.*$", "", raw.strip()).rstrip()

        m = re.match(r"^- (.*)$", s)                       # 序列项
        if m:
            while stack and stack[-1][0] >= indent:
                stack.pop()
            parent = stack[-1][1]
            if not isinstance(parent, list):
                break                                      # 结构异常，放弃解析
            body = m.group(1)
            km = re.match(r"^(\w+):\s*(.*)$", body)
            if km:                                         # 列表项是 dict
                d = {}
                v = km.group(2)
                d[km.group(1)] = v.strip().strip('"') if v else None
                parent.append(d)
                stack.append((indent, d))
                stack.append((indent + 2, d))
            else:
                parent.append(body.strip().strip('"'))
            i += 1
            continue

        km = re.match(r"^(\w+):\s*(.*)$", s)               # 键值对
        if km:
            k, v = km.group(1), km.group(2).strip()
            while stack and stack[-1][0] >= indent:
                stack.pop()
            parent = stack[-1][1]
            if v == "|":                                   # 块标量
                buf = []
                i += 1
                while i < len(lines) and (
                        not lines[i].strip()
                        or len(lines[i]) - len(lines[i].lstrip()) > indent):
                    buf.append(lines[i])
                    i += 1
                parent[k] = "\n".join(buf)
                continue
            if v == "":                                    # 容器：看下一行决定 list/dict
                nxt = i + 1
                while nxt < len(lines) and not lines[nxt].strip():
                    nxt += 1
                is_list = (nxt < len(lines)
                           and len(lines[nxt]) - len(lines[nxt].lstrip()) > indent
                           and lines[nxt].strip().startswith("- "))
                container = [] if is_list else {}
                parent[k] = container
                stack.append((indent, container))
                if isinstance(container, dict):
                    stack.append((indent + 2, container))
                i += 1
                continue
            parent[k] = _parse_scalar(v)
            i += 1
            continue
        i += 1
    return root


def read_meta(case_dir):
    """读取用例完整 meta.yaml（嵌套）。解析失败或无文件返回 None。

    与 read_meta_domain 的区别：那个只读 domain 一行（快、零风险），
    这个读全量结构（供报告与待判定清单使用）。
    """
    path = os.path.join(case_dir, "meta.yaml")
    if not os.path.exists(path):
        return None
    try:
        data = load_yaml_nested(read_text(path))
        return data if isinstance(data, dict) and data else None
    except Exception:
        return None                                        # 标注写坏不应中断跑批


COMMENT_PREFIXES = ("#", "//", "<!--")


def is_placeholder_after(text):
    """判断 after.txt 是否仍是「产物槽位」占位内容，尚未产出真实优化结果。

    [修复 2026-09-05] 起因：eval/cases/006–020 的 after.txt 是一段纯注释占位符，
    而旧的 find_cases() 原样把它当正文读——注释里的「meta.yaml」「逐条」「不得」
    被计为 R1/R4 命中，凭空造出 +15 的假增益。

    实测假结果：20/20 正增益、平均 Δ +16.1、0 条负增益，三个表面指标全绿，
    但领域判定准确率只有 30%（15 条 image/video/code 全被判成 general）。
    这种「看起来跑通了」的假成功最难发现，故在此硬拦截。
    证据存档：eval/_proof_placeholder_pollution/SUMMARY.md
    """
    if not text or not text.strip():
        return True
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(COMMENT_PREFIXES):
            continue
        return False          # 出现任意一行非注释内容 → 视为真实产物
    return True               # 全文只有注释/空行 → 仍是占位符


def find_cases(batch_dir):
    """找出所有含 before.txt + after.txt 的子目录，按目录名排序。

    返回 (cases, skipped) 二元组：
      cases   —— [(目录名, 路径)]，after.txt 已有真实产物，参与计分
      skipped —— [(目录名, 路径)]，after.txt 为空或纯注释占位符，**不计分**

    [修复 2026-09-05] 占位符不再被当作正文计入跑批，见 is_placeholder_after。
    """
    cases, skipped = [], []
    for name in sorted(os.listdir(batch_dir)):
        d = os.path.join(batch_dir, name)
        if not os.path.isdir(d):
            continue
        b = os.path.join(d, "before.txt")
        a = os.path.join(d, "after.txt")
        if not (os.path.exists(b) and os.path.exists(a)):
            continue
        if is_placeholder_after(read_text(a)):
            skipped.append((name, d))
        else:
            cases.append((name, d))
    return cases, skipped


def load_filled(path):
    """读回已填写的半机检清单，统一成 {case_id: pending}。

    兼容两种形态：单条（含 items 键）与批量（{case: pending}）。
    """
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("评分 JSON 顶层必须为对象")
    if "items" in data and not isinstance(data["items"], dict):
        return {data.get("case_id", "single"): data}
    return data


def run_batch(batch_dir, out_dir, rules, emit_pending, llm_report=None, explicit_domain=None):
    cases, skipped = find_cases(batch_dir)
    if not cases:
        raise ValueError("未找到有效 before.txt + after.txt；空或纯注释 after 不计分")
    filled = load_filled(llm_report) if llm_report else {}
    unknown = set(filled) - {name for name, _ in cases}
    if unknown:
        raise ValueError("评分含无对应有效用例: " + ", ".join(sorted(unknown)))
    pending_all, rows, judge_rows, reports = {}, [], [], []
    # [自检修复] 先校验所有评分再写报告；不向待评分清单泄漏标准答案。
    for name, directory in cases:
        before = read_text(os.path.join(directory, "before.txt"))
        after = read_text(os.path.join(directory, "after.txt"))
        auto_domain, auto_conf, auto_evidence = detect_domain(after, rules)
        domain, confidence, evidence = ((explicit_domain, "显式指定", ["--domain 参数"])
                                       if explicit_domain else (auto_domain, auto_conf, auto_evidence))
        if name in filled and (not isinstance(filled[name], dict) or filled[name].get("case_id") != name):
            raise ValueError("评分 case_id 与用例目录不一致: " + name)
        row = comparison(domain, before, after, rules, filled.get(name))
        row.update(case=name, confidence=confidence)
        rows.append(row)
        truth = read_meta_domain(directory)
        if truth is not None:
            judge_rows.append((name, truth, auto_domain, auto_conf, truth == auto_domain))
        reports.append((name, render_report(name, domain, confidence, evidence,
                       before, after, rules, meta=read_meta(directory)) + render_comparison(row)))
        if emit_pending:
            pending_all[name] = build_pending(name, domain, before, after)
    os.makedirs(out_dir, exist_ok=True)
    for name, report in reports:
        with open(os.path.join(out_dir, name + ".md"), "w", encoding="utf-8") as f:
            f.write(report + "\n")
    index = render_index(rows, judge_rows, out_dir, skipped)
    with open(os.path.join(out_dir, "SUMMARY.md"), "w", encoding="utf-8") as f:
        f.write(index + "\n")
    with open(os.path.join(out_dir, "results.json"), "w", encoding="utf-8") as f:
        json.dump({"schema_version": 2, "versions": artifact_versions(),
                   "created_at": datetime.now(timezone.utc).isoformat(),
                   "rows": rows, "skipped": [name for name, _ in skipped],
                   "domain_checks_after": judge_rows}, f, ensure_ascii=False, indent=2)
    if emit_pending:
        with open(os.path.join(out_dir, "pending_half.json"), "w", encoding="utf-8") as f:
            json.dump(pending_all, f, ensure_ascii=False, indent=2)
    print(index)


def render_index(rows, judge_rows, out_dir, skipped=None):
    skipped = skipped or []
    positive = sum(r["delta"] > 0 for r in rows)
    negative = sum(r["delta"] < 0 for r in rows)
    zero = sum(r["delta"] == 0 for r in rows)
    complete = all(r["scope"] == "完整" for r in rows)
    # [自检修复] 百分制差与逐条报告同源；缺项覆盖不同不平均，零不冒充负增益。
    coverage = {tuple(sorted(("R12/R14" if d["key"] in ("R12", "R14") else d["key"])
                            for d in r["half_detail"] if d["max"])) for r in rows}
    comparable = len(coverage) == 1
    avg = sum(r["delta"] for r in rows) / len(rows) if rows and comparable else None
    avg_label = f"{avg:+.1f} 个百分点" if avg is not None else "不可合并（半机检覆盖不同）"
    gate = ("通过" if avg >= 25 and negative == 0 else "未通过") if complete and avg is not None else "不可判（半机检不完整）"
    lines = ["# 批量回归汇总", "",
             f"- 有效用例 {len(rows)}；跳过 {len(skipped)} 条空/注释占位 after。",
             f"- 正增益 {positive}；零增益 {zero}；负增益 {negative}。",
             f"- 平均 Δ：{avg_label}。完整评分门槛 ≥+25 且无负增益：{gate}。",
             "- 静态历史回归不等于新样本验证，也不证明实际模型输出质量。"]
    if skipped:
        lines.append("- 未评分：" + "、".join(name for name, _ in skipped))
    lines += ["", "| 用例 | 领域 | 范围 | 分母 | 前（%） | 后（%） | Δ（百分点） |",
              "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['case']} | {r['domain']} | {r['scope']} | {r['denominator']:g} | "
                     f"{r['pct_before']:.1f} | {r['pct_after']:.1f} | {r['delta']:+.1f} |")
    lines += ["", "## 领域判定准确率（仅 after 自动判定，不受 --domain 覆盖）"]
    if judge_rows:
        hit = sum(bool(j[4]) for j in judge_rows)
        rate = hit / len(judge_rows) * 100
        lines += [f"- 一致 {hit}/{len(judge_rows)}（{rate:.1f}%）；90% 门槛：{'通过' if rate >= 90 else '未通过'}。",
                  "", "| 用例 | 标注 | 自动判定 | 一致 |", "|---|---|---|---|"]
        for name, truth, pred, conf, same in judge_rows:
            lines.append(f"| {name} | {truth} | {pred} | {same} |")
    else:
        lines.append("- 未测：无领域标注。")
    lines += ["", f"逐条明细、results.json、可选 pending_half.json：{out_dir}"]
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="提示词质量机检与诊断")
    ap.add_argument("--before", help="优化前提示词文件")
    ap.add_argument("--after", help="优化后提示词文件")
    ap.add_argument("--diag", help="只诊断不评分（单个文件）")
    ap.add_argument("--domain", choices=["general", "code", "image", "video"],
                    help="显式指定领域，跳过自动判定")
    ap.add_argument("--batch", help="批量目录：扫描含 before.txt/after.txt 的子目录")
    ap.add_argument("--out", help="批量输出目录（配合 --batch）")
    ap.add_argument("--emit-pending", action="store_true",
                    help="批量时导出半机检待判定清单 pending_half.json（不调 API）")
    ap.add_argument("--llm-report",
                    help="回读已填写的半机检清单 JSON，与机检合并出完整报告")
    ap.add_argument("--no-llm", action="store_true",
                    help="只跑机检，半机检全记 N/A 且不计入分母（当前默认行为）")
    args = ap.parse_args()

    if args.no_llm and args.llm_report:
        ap.error("--no-llm 不能与 --llm-report 同用")
    if bool(args.before) != bool(args.after):
        ap.error("--before 与 --after 必须成对提供")
    if sum(bool(v) for v in (args.diag, args.before, args.batch)) > 1:
        ap.error("--diag、--before/--after、--batch 互斥")
    if args.diag and (args.llm_report or args.emit_pending):
        ap.error("--diag 不接受半机检参数")
    if args.emit_pending and not (args.batch or args.before):
        ap.error("--emit-pending 需要比较输入")
    if (args.batch or args.emit_pending) and not args.out:
        ap.error("批量或导出清单需要 --out 目录")
    rules = load_rules()
    try:
        if args.diag:
            print(render_diag(args.diag, read_text(args.diag), rules, args.domain))
            return
        if args.batch:
            run_batch(args.batch, args.out, rules, args.emit_pending, args.llm_report, args.domain)
            return
        if args.before or args.llm_report:
            pending = None
            if args.llm_report:
                filled = load_filled(args.llm_report)
                if len(filled) != 1:
                    raise ValueError("非批量模式只接受一条评分")
                pending = next(iter(filled.values()))
            if args.before:
                before, after = read_text(args.before), read_text(args.after)
                domain, confidence, evidence = ((args.domain, "显式指定", ["--domain 参数"])
                                                if args.domain else detect_domain(after, rules))
            else:
                before, after = pending["before_text"], pending["after_text"]
                domain, confidence, evidence = args.domain or pending["domain"], "显式指定", ["评分文件领域"]
            row = comparison(domain, before, after, rules, pending)
            print(render_report(args.after or pending["case_id"], domain, confidence, evidence,
                                before, after, rules) + render_comparison(row))
            if args.emit_pending:
                os.makedirs(args.out, exist_ok=True)
                with open(os.path.join(args.out, "pending_half.json"), "w", encoding="utf-8") as f:
                    json.dump(build_pending("single", domain, before, after), f, ensure_ascii=False, indent=2)
            return
        ap.print_help()
    except (ValueError, KeyError, TypeError, OSError) as exc:
        ap.error(str(exc))


if __name__ == "__main__":
    main()
