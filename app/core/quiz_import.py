#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
班级工作台 2.0 · 整份试卷导入解析（2.0.38+）

目标：老师把一份现成试卷（.txt / .md / .json，或直接粘贴）一次导入，
自动解析出全部题目，不用逐题手工添加。

支持的「标准试卷格式」（界面里可一键填入示例，问号气泡里有完整说明）
-------------------------------------------------------------------
    # 试卷名称：七年级信息科技第一单元检测
    # 课程：信息科技

    一、单选题（每题 5 分）
    1. 下列设备中属于输入设备的是（  ）
    A. 键盘
    B. 显示器
    C. 音箱
    D. 打印机
    答案：A

    2. [多选] 下列属于输出设备的是（5分）
    A. 显示器  ![选项图](data:image/png;base64,...)
    B. 音箱
    答案：A,B

    二、填空题（每题 5 分）
    3. 我国的首都是____。
    答案：北京|北平

    三、判断题（每题 5 分）
    4. 二进制只有 0 和 1。
    答案：对

    四、简答题（每题 10 分）
    5. 说说算法在生活中的一个例子。
    答案：言之有理即可

    五、图片上传题（每题 5 分）
    6. 上传你的作品截图。

规则：
  · 题号 1. / 1、/ 1) / 第1题 都认；
  · 题型可写在题目里 [单选]，也可由「一、单选题（每题 N 分）」分节统一指定；
  · 分值写（5分）/ [5分] / 5分，分节里带「每题 N 分」则作为默认；
  · 选项 A. / A、/ A） / A: 都认；答案多选用 A,C 或 AC；
  · 填空允许多个等价答案用 | 分隔；判断题对/错/√/× 都认；

  · 题干与选项都能带图片：Markdown ![说明](URL 或 data:image/...;base64,...)；
    写在题干行或紧随的独立行 → 题干图片；写在选项行 → 该选项图片。

也支持直接导入 JSON：
  · 本工作台导出的试卷 {title, course, questions:[{id,type,title,score,options,answer,...}]}
  · 旧随堂测格式 {quiz:{intro, questions:[{q, options, answer, score}]}}
"""

import json
import re

TYPE_ALIAS = {
    "单选": "single", "单选题": "single", "选择题": "single", "单项选择": "single", "single": "single",
    "多选": "multiple", "多选题": "multiple", "多项选择": "multiple", "multiple": "multiple",
    "填空": "blank", "填空题": "blank", "blank": "blank",
    "判断": "judge", "判断题": "judge", "judge": "judge",
    "连线": "essay", "连线题": "essay", "match": "essay",
    "简答": "essay", "简答题": "essay", "essay": "essay",
    "综合题": "essay", "综合应用": "essay", "综合应用题": "essay",
    "综合应用能力": "essay", "综合应用能力题": "essay",
    "图片": "image", "图片题": "image", "图片上传": "image",
    "图片上传题": "image", "image": "image",
    "说明": "desc", "题目说明": "desc", "材料": "desc", "导语": "desc", "desc": "desc",
    "表格": "table", "表格题": "table", "table": "table",
}
TYPE_CN = {"single": "单选题", "multiple": "多选题", "blank": "填空题",
           "judge": "判断题", "essay": "简答题", "image": "图片上传",
           "desc": "题目说明", "table": "表格题"}

# 分节标题：一、单选题（每题 5 分） / 【多选题】 / 二、判断题（共10小题，每小题2分…）
# 2026-12-16：真实试卷标题括号里常有「请按题号…本题共25小题，每小题2分」，旧正则只认
# 「（每题 N 分）」导致整节没切成判断题/综合题，题也被当成填空。放宽为「一个括号说明」，
# 分值再从括号里单独提取。
_SECTION = re.compile(
    r"^\s*(?:[一二三四五六七八九十]+[、.．]\s*|[（(]?[一二三四五六七八九十]+[)）]\s*)?"
    r"[【\[]?\s*(单选|单选题|选择题|单项选择|多选|多选题|多项选择|填空|填空题|判断|判断题|"
    r"连线|连线题|简答|简答题|综合题|综合应用|综合应用题|综合应用能力|综合应用能力题|"
    r"图片|图片题|图片上传|图片上传题|single|multiple|blank|judge|match|essay|image)"
    r"\s*[】\]]?\s*(?:题)?\s*(?:[（(]([^）)]*)[)）])?\s*$")
_SEC_SCORE = re.compile(r"每[^，,。；;]{0,10}?(\d+(?:\.\d+)?)\s*分")
# 题目起始行：1. / 1、/ 1) / 第1题 / (1)
_QSTART = re.compile(r"^\s*(?:第\s*(\d+)\s*题|[（(]?(\d+)[)）]?[.、．:：]|(\d+)\s*[（(]\d+[)）])\s*(.*)$")
# 题型内联标记：[单选] / 【多选】
_INLINE_TYPE = re.compile(r"^\s*[【\[]\s*([^\]】]{1,8})\s*[】\]]\s*")
# 分值：（5分）/ [5分] / 5分
_SCORE = re.compile(r"[（(\[]\s*(\d+(?:\.\d+)?)\s*分\s*[)）\]]|(\d+(?:\.\d+)?)\s*分")
# 选项：A. / A、/ A）/ A:
_OPT = re.compile(r"^\s*([A-Za-z])\s*[.、．)）：:]\s*(.*)$")
# 一行多个选项：A. xx   B. yy   C. zz —— 用「前面的空白/分号 + 字母 + 标点」定位
_OPT_MARK = re.compile(r"(?:^|[\s;；])([A-Za-z])\s*[.、．)）:：]\s*")
# 无题号题干的信号：括号空位 / （多选）/ 小问序号（1）（2）
_QBLANK = re.compile(r"[（(]\s*[)）]")
_MULTI_TAG = re.compile(r"[（(]\s*多选\s*[)）]")
_SUBITEM = re.compile(r"^\s*[（(]\s*\d+\s*[)）]")
_END_CHARS = "。？！？!）)】]:：；;"
# 答案行
_ANS = re.compile(r"^\s*(?:参考)?答案\s*[:：]\s*(.*)$|^\s*[【\[]\s*答案\s*[】\]]\s*(.*)$")
# 解析行（2.0.38+）：答案解析，只有老师开放时才随答案一起给学生看
_ANALYSIS = re.compile(r"^\s*(?:答案)?解析\s*[:：]\s*(.*)$")
# 图片：![...](...)
_IMG = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
# 元信息
_META = re.compile(r"^\s*#\s*(试卷名称|课程|说明|标题)\s*[:：]\s*(.*)$")


_SUBQ = re.compile(r"(?:^|\s)[（(](\d+)[)）]\s*")

# ---- 内嵌答案 / 彩色标注答案（2026-12-18）------------------------------
# Word / Excel 里用红字标出的答案由 office_import 包成 [[ANS]]…[[/ANS]]，
# 这里统一抽出来；纯文本里写在题干括号或「答案：」里的也走同一套识别。
_ANS_OPEN = "[[ANS]]"
_ANS_CLOSE = "[[/ANS]]"
_ANS_MARK_RE = re.compile(re.escape(_ANS_OPEN) + r"(.*?)" + re.escape(_ANS_CLOSE), re.S)
_PLACEHOLDER_RE = re.compile(r"^[_\s＿—－\-—?？·…]*$")
_PAREN_RE = re.compile(r"[（(]([^()（）]{1,60})[)）]")
_INLINE_ANS_RE = re.compile(r"(?:【\s*)?(?:参考)?答案(?:\s*】)?\s*[:：]?\s*")
_JUDGE_TRUE_WORDS = ("对", "正确", "是", "√", "✓", "t", "true", "y", "yes", "1", "a")
_JUDGE_FALSE_WORDS = ("错", "错误", "否", "×", "x", "f", "false", "n", "no", "0", "b")
_CIRCLED_RE = re.compile(r"[①②③④⑤⑥⑦⑧⑨⑩]")


def _norm_combo(v):
    """①② / ① ② / ①、② → ①②，便于和选项文本比对。"""
    return "".join(ch for ch in str(v or "") if ch in "①②③④⑤⑥⑦⑧⑨⑩")


def strip_answer_marks(s, placeholder=""):
    """去掉彩色答案标记，返回 (干净文本, [答案片段])。"""
    text = str(s if s is not None else "")
    found = []

    def _rep(m):
        v = _clean_answer_value(m.group(1))
        if v:
            found.append(v)
        return placeholder if placeholder else ""

    return _ANS_MARK_RE.sub(_rep, text), found


def _clean_answer_value(v):
    v = str(v if v is not None else "").strip()
    v = re.sub(r"^【\s*答案\s*】\s*", "", v)
    v = re.sub(r"^(?:参考)?答案\s*[:：]?\s*", "", v)
    return v.strip().strip("：:,.，。;；()（）")


def extract_inline_label(text):
    """题干里直接写「答案：A」「【答案】北京」→ (干净题干, 答案)。"""
    text = str(text or "")
    m = _INLINE_ANS_RE.search(text)
    if not m:
        return text, ""
    rest = text[m.end():]
    # 「答案解析：因为…」不是答案本体，留给解析行处理
    if re.match(r"^\s*(?:答案)?解析\s*[:：]", rest):
        return text, ""
    # 「答案是（对）」「答案为北京」也按答案标签识别
    rest = re.sub(r"^\s*(?:是|为)\s*", "", rest)
    stop = re.search(r"[）)。；;】\]]", rest)
    val = _clean_answer_value(rest[:stop.start()] if stop else rest)
    if not val:
        return text, ""
    if stop and stop.group(0) in ("）", "】", "]"):
        tail = rest[stop.end():]
    else:
        tail = rest[stop.start():] if stop else ""
    return text[:m.start()] + tail, val


def _answer_like(v, q):
    v = _clean_answer_value(v)
    if not v or _PLACEHOLDER_RE.match(v):
        return False
    if re.fullmatch(r"\d+(?:\.\d+)?\s*分?", v):
        return False
    if v in ("多选", "单选", "判断题", "填空题", "简答题", "说明", "如图", "下图",
             "上图", "解析", "答案", "共") or "答案" in v or "解析" in v:
        return False
    if v.startswith(("IMG:", "[[IMG")) or len(v) > 40:
        return False
    t = str((q or {}).get("type") or "")
    opts = (q or {}).get("options") or []
    if t in ("single", "multiple"):
        keys = {str(o.get("key") or "").upper() for o in opts if isinstance(o, dict)}
        texts = {str(o.get("text") or "").strip() for o in opts if isinstance(o, dict)}
        up = v.upper()
        combo = _norm_combo(v)
        if up in keys or v in texts:
            return True
        if combo and any(combo == _norm_combo(x) for x in texts):
            return True
        if re.fullmatch(r"[A-Z](?:\s*[,，、/]\s*[A-Z])+", up):
            return all(x in keys for x in re.findall(r"[A-Z]", up))
        return False
    if t == "judge":
        return v.lower() in _JUDGE_TRUE_WORDS + _JUDGE_FALSE_WORDS
    return True


def extract_paren_answer(text, q):
    """题干括号里填了答案 → (留空位的题干, 答案)。"""
    text = str(text or "")
    for m in reversed(list(_PAREN_RE.finditer(text))):
        v = m.group(1).strip()
        if not _answer_like(v, q):
            continue
        return text[:m.start()] + "（ ）" + text[m.end():], _clean_answer_value(v)
    return text, ""


def normalize_inline_answer(val, q):
    """按题型把抽出来的答案规范成系统内部格式，返回 (answer, accept)。"""
    v = _clean_answer_value(val)
    t = str((q or {}).get("type") or "")
    opts = (q or {}).get("options") or []
    if t == "multiple":
        if re.fullmatch(r"[A-Ha-h\s,，、/]+", v):
            return [x.upper() for x in re.findall(r"[A-Ha-h]", v)], []
        return [x.strip() for x in re.split(r"[,，、/\s]+", v) if x.strip()], []
    if t == "judge":
        low = v.lower()
        if low in _JUDGE_TRUE_WORDS:
            return "对", []
        if low in _JUDGE_FALSE_WORDS:
            return "错", []
        return v, []
    m = re.match(r"^([A-Ha-h])[.、．)）:：]", v)
    if t == "single" and m:
        return m.group(1).upper(), []
    if t in ("single", "multiple"):
        # 组合选项：A ①② / B ①③ —— 答案写 ①② 或 A 都能命中
        mapped = []
        for part in re.split(r"[,，、/\s]+", v):
            c = _norm_combo(part)
            if not c:
                continue
            for o in opts:
                if isinstance(o, dict) and c == _norm_combo(o.get("text")):
                    k = str(o.get("key") or "").upper()
                    if k and k not in mapped:
                        mapped.append(k)
                    break
        if mapped:
            return (mapped if t == "multiple" else mapped[0]), []
        for o in opts:
            if isinstance(o, dict) and v == str(o.get("text") or "").strip():
                return str(o.get("key") or "").upper(), []
    parts = [x.strip() for x in re.split(r"[|｜]", v) if x.strip()]
    return (parts[0] if parts else v), (parts[1:] if parts else [])


def _marks_are_noise(paper):
    """整份试卷正文都被标红（如红色字体排版）时，彩色标记不是答案标注。
    统计 [[ANS]] 覆盖字符占正文比例，超过 30% 即判定为「非答案彩标」，
    此时只去标记壳，绝不抠掉题干/选项文字。"""
    chunks = []
    for q in (paper.get("questions") or []):
        if not isinstance(q, dict):
            continue
        chunks.append(str(q.get("title") or ""))
        for o in (q.get("options") or []):
            if isinstance(o, dict):
                chunks.append(str(o.get("text") or ""))
        for sb in (q.get("subQuestions") or []):
            if isinstance(sb, dict):
                chunks.append(str(sb.get("text") or ""))
    text = "\n".join(chunks)
    if not text:
        return False
    inner = sum(len(m.group(1)) for m in _ANS_MARK_RE.finditer(text))
    return inner > 0 and inner / max(1, len(text)) > 0.30


def apply_inline_answers(paper):
    """把内嵌/彩色答案回填到题目，并把答案从题干里清掉，防止泄题。"""
    if not isinstance(paper, dict):
        return paper, 0, []
    # 整卷红字排版：只去 [[ANS]] 壳，保留全部正文，不把题干当答案抠掉
    if _marks_are_noise(paper):
        def _strip_all(v):
            if isinstance(v, str):
                return v.replace(_ANS_OPEN, "").replace(_ANS_CLOSE, "")
            if isinstance(v, list):
                return [_strip_all(x) for x in v]
            if isinstance(v, dict):
                return {k: _strip_all(x) for k, x in v.items()}
            return v
        return {k: _strip_all(v) for k, v in paper.items()}, 0, []
    n = 0
    for q in (paper.get("questions") or []):
        if not isinstance(q, dict):
            continue
        raw_title = str(q.get("title") or "")
        if q.get("type") == "desc":
            # 说明/材料里的红字是强调，不是答案：只去掉 [[ANS]] 壳，不抠文字
            title, marks = strip_answer_marks(raw_title)
        else:
            title, marks = strip_answer_marks(raw_title, placeholder="（ ）")
            # 整段题干被标红时抠完只剩括号 → 只去标记壳，保留题干文字
            body = re.sub(r"[（(）)\s＿_—－?？·…]", "", title)
            if not body and marks:
                title, _ = strip_answer_marks(raw_title)
                marks = []
        title = re.sub(r"[（(]\s*[（(]\s*[)）]\s*[)）]", "（ ）", title)
        opt_marks = []
        for o in (q.get("options") or []):
            if not isinstance(o, dict):
                continue
            # 选项里被标色 = 「这个是正确答案」，选项文字本身要留着给学生看，
            # 只把 [[ANS]] 标记壳去掉、记下答案字母即可。用空占位会把选项文字删空。
            raw_opt = str(o.get("text") or "")
            clean, om = strip_answer_marks(raw_opt)
            if _ANS_OPEN in raw_opt:
                clean = raw_opt.replace(_ANS_OPEN, "").replace(_ANS_CLOSE, "").strip()
            # 去掉选项文字里重复的字母前缀（如「A. 4层」→「4层」）
            clean = re.sub(r"^[A-Za-z]\s*[.、．)）]\s*", "", clean).strip()
            o["text"] = clean
            if om:
                opt_marks.append((str(o.get("key") or "").upper(), om[0]))
        title, label_val = extract_inline_label(title)
        paren_val, extra_accept = "", []
        if not label_val:
            title, paren_val = extract_paren_answer(title, q)
            # 「（CPU）|中央处理器」：括号里是主答案，竖线后是等价答案
            am = re.search(r"（\s*\）\s*[|｜]\s*([^。；;]+)", title)
            if am and paren_val:
                extra_accept = [x.strip() for x in re.split(r"[|｜]", am.group(1)) if x.strip()]
                title = title[:am.start()] + "（ ）" + title[am.end():]
        title = re.sub(r"[，,、]\s*([。.;；])", r"\1", title)
        q["title"] = title

        for sb in (q.get("subQuestions") or []):
            if not isinstance(sb, dict):
                continue
            st, smarks = strip_answer_marks(sb.get("text"), placeholder="（ ）")
            st = re.sub(r"[（(]\s*[（(]\s*[)）]\s*[)）]", "（ ）", st)
            st, slap = extract_inline_label(st)
            spare = ""
            if not slap:
                st, spare = extract_paren_answer(st, {"type": sb.get("type") or q.get("type"),
                                                       "options": q.get("options") or []})
            sb["text"] = st
            if not sb.get("answer"):
                val = slap or spare or (smarks[0] if smarks else "")
                if val:
                    av, acc = normalize_inline_answer(
                        val, {"type": sb.get("type") or q.get("type"),
                              "options": q.get("options") or []})
                    sb["answer"] = av
                    if acc and not sb.get("accept"):
                        sb["accept"] = acc
                    n += 1

        if not q.get("answer"):
            val = label_val or paren_val
            if not val and marks:
                val = marks[0]
            if not val and opt_marks:
                val = (",".join(k for k, _ in opt_marks if k)
                       if q.get("type") == "multiple" else (opt_marks[0][0] if opt_marks else ""))
            if val:
                av, acc = normalize_inline_answer(val, q)
                q["answer"] = av
                acc = list(acc) + list(extra_accept)
                if acc and not q.get("accept"):
                    q["accept"] = acc
                n += 1
    return paper, n, (["内嵌 / 彩色答案自动识别 %d 题" % n] if n else [])


def split_subquestions(title):
    """把合并题干按 (1)(2)(3) 拆成小题。返回 (总题干, [{no,text,score,imgs}]) 或 (title, [])。"""
    t = str(title or "").strip()
    marks = list(_SUBQ.finditer(t))
    # 至少 2 个从 1 开始连续的小题才算
    if len(marks) < 2:
        return t, []
    nos = [int(m.group(1)) for m in marks]
    if nos[0] != 1 or nos != list(range(1, len(nos) + 1)):
        return t, []
    head = t[:marks[0].start()].strip()
    subs = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(t)
        seg = t[m.end():end].strip()
        if not seg:
            continue
        sc = 0.0
        sm = re.search(r"[（(]\s*(\d+(?:\.\d+)?)\s*分\s*[)）]", seg)
        if sm:
            try: sc = float(sm.group(1))
            except Exception: sc = 0.0
        imgs = [int(x) for x in re.findall(r"\[\[IMG:(\d+)\]\]", seg)]
        # 小题文本去掉分值标注，保留图片占位符（渲染时按位置显示）
        clean = re.sub(r"[（(]\s*\d+(?:\.\d+)?\s*分\s*[)）]", "", seg).strip()
        # 小题里的 ①②③ 等更细子项不再拆开：整段作为该小题题干保留，
        # 是否含嵌套子项用标记记录，供导入后前端提示老师手动处理。
        nested = bool(re.search(r"[①②③④⑤⑥⑦⑧⑨⑩]|[（(]\d+[)）]", clean))
        subs.append({"no": int(m.group(1)), "text": clean,
                     "nested": nested, "score": sc, "imgs": imgs})
    return head, subs


def _mk_id(n):
    return "q%d_%s" % (n, "imp")


def _clean_title(s, score_text):
    s = (s or "").strip()
    if score_text:
        s = s.replace(score_text, " ")
    s = _IMG.sub(" ", s)
    return " ".join(s.split()).strip()


def _tokenize_imgs(s, imgs):
    """把 markdown 图片换成 [[IMG:n]] 占位符，图片按出现顺序存进 imgs。"""
    s = str(s or "")
    out, pos = [], 0
    for m in _IMG.finditer(s):
        out.append(s[pos:m.start()])
        imgs.append(m.group(1).strip())
        out.append(" [[IMG:%d]] " % (len(imgs) - 1))
        pos = m.end()
    out.append(s[pos:])
    return "".join(out)


def _score_of(line, default):
    m = _SCORE.search(line or "")
    if not m:
        return default
    try:
        return float(m.group(1) or m.group(2))
    except Exception:
        return default


def _section_score(note):
    """从分节说明取每题分值：优先「每小题2分」；其次「共2题…共30分」均分。"""
    note = note or ""
    # 优先：本题共2题…共30分 → 均分（每空2分只是填空小项，不是整题分）
    mq = re.search(r"共\s*(\d+)\s*题", note)
    mt = re.search(r"共\s*(\d+(?:\.\d+)?)\s*分", note)
    if mq and mt:
        try:
            n = int(mq.group(1)); total = float(mt.group(1))
            if n > 0 and total >= n:
                return round(total / n, 2)
        except Exception:
            pass
    m = _SEC_SCORE.search(note)
    if m:
        try:
            return float(m.group(1))
        except Exception:
            pass
    return None


def _title_done(s):
    """题干末尾是否已有句号等收尾标点：没有就说明是 Word 换行断开的续行。"""
    s = (s or "").rstrip()
    return not s or s[-1] in _END_CHARS


def _join_title(a, b):
    """续行拼接：中文之间不加空格（Word 断行常在词中间截断）。"""
    a, b = (a or "").rstrip(), (b or "").strip()
    if not a:
        return b
    if not b:
        return a
    if re.search(r"[\u4e00-\u9fff，。；：、）】]$", a) and re.match(r"^[\u4e00-\u9fff]", b):
        return a + b
    return a + " " + b


def _strip_qno(s):
    """题干前缀里可能残留题号（题干和 A 选项同行时），剥掉返回 (号, 纯题干)。"""
    m = _QSTART.match(s or "")
    if not m:
        return 0, (s or "").strip()
    return int(m.group(1) or m.group(2) or m.group(3) or 0), (m.group(4) or "").strip()


def _split_stem_options(line, imgs):
    """一行可能同时有题干和 A./B./C./D.：图片转占位符，按原位置保留。"""
    # 纯图片行不在这里 tokenize，交给后面的「图片行」分支处理，避免重复收图
    if not _OPT_MARK.search(_tokenize_imgs(line, [])):
        return (line or "").strip(), []
    s = _tokenize_imgs(line, imgs)
    marks = list(_OPT_MARK.finditer(s))
    if not marks:
        return s.strip(), []
    prefix = s[:marks[0].start()].strip()
    opts = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(s)
        seg = s[m.end():end].strip().strip(";；")
        txt = " ".join(seg.split()).strip()
        if txt:
            opts.append({"key": m.group(1).upper(), "text": txt})
    return prefix, opts


def _stem_like(line, next_line):
    """无题号的题干识别：括号空位/（多选）/后面紧跟选项行。"""
    s = (line or "").strip()
    if not s or _OPT.match(s) or _ANS.match(s) or _ANALYSIS.match(s):
        return False
    if _SUBITEM.match(s):          # （1）（2）是小问，不是新题
        return False
    # ①②③ 是组合选择题的题干项（A ①② / B ①③），不是新的独立题
    if _CIRCLED_RE.match(s):
        return True
    if _QBLANK.search(s) or _MULTI_TAG.search(s):
        return True
    return bool(_OPT.match((next_line or "").strip()))


def _new_question(n, rest, qtype, score, imgs=None, section=""):
    """构造一道新题（内联 [多选] / (2分) / 题干图片 都在这里处理）。"""
    t, sc = qtype, score
    im = _INLINE_TYPE.match(rest)
    if im and im.group(1).strip() in TYPE_ALIAS:
        t = TYPE_ALIAS[im.group(1).strip()]
        rest = rest[im.end():]
    score_hit = _SCORE.search(rest) if t not in ("desc", "table") else None
    sc = _score_of(rest, sc) if t not in ("desc", "table") else 0.0
    title = " ".join(rest.split()).strip()
    if t == "desc":
        sc = 0.0
    q = {"id": _mk_id(n), "_n": n, "type": t or "single", "title": title,
         "score": sc, "options": [], "pairs": [], "answer": "",
         "accept": [], "hint": "", "analysis": "",
         "_score_explicit": bool(score_hit), "_sub_scores": [],
         "_imgs": list(imgs or []), "qno": n, "section": section}
    if t == "judge":
        # 卷面判断题常以「（  ）」开头，那只是作答括号，不是题干内容
        q["title"] = re.sub(r"^\s*[（(]\s*[)）]\s*", "", q["title"]).strip()
        q["options"] = [{"key": "A", "text": "对"}, {"key": "B", "text": "错"}]
        q["judge"] = True
    return q


def parse_paper_text(text, default_title="导入试卷"):
    """解析整份试卷文本。返回 {ok, paper, warnings, errors}。"""
    # Word 常把选项前的空格存成零宽空格 U+200B，必须清掉才能识别 A./B. 选项标记
    text = str(text or "").replace("\u200b", "").replace("\ufeff", "") \
                .replace("\r\n", "\n").replace("\r", "\n").strip()
    # 整卷正文都是红字（彩色字体排版）时，[[ANS]] 不是答案标注：
    # 必须在解析前只去标记壳、保留全文，否则整段题干会被当成答案抠空
    if text:
        _inner = sum(len(m.group(1)) for m in _ANS_MARK_RE.finditer(text))
        if _inner / max(1, len(text)) > 0.30:
            text = text.replace(_ANS_OPEN, "").replace(_ANS_CLOSE, "")
    if not text:
        return {"ok": False, "errors": ["试卷内容是空的"], "warnings": [], "paper": None}

    # ---- JSON 直通 ----
    if text.lstrip().startswith("{"):
        try:
            d = json.loads(text)
        except Exception as e:
            return {"ok": False, "errors": ["JSON 解析失败：%s" % e], "warnings": [], "paper": None}
        return _from_json(d, default_title)

    meta = {"title": default_title, "course": "", "desc": ""}
    lines, warns = [], []
    for ln in text.split("\n"):
        m = _META.match(ln)
        if m:
            k, v = m.group(1), m.group(2).strip()
            if k in ("试卷名称", "标题"):
                meta["title"] = v or default_title
            elif k == "课程":
                meta["course"] = v
            elif k == "说明":
                meta["desc"] = v
            continue
        lines.append(ln)

    questions, cur, sec_type, sec_score = [], None, "", 5.0
    sec_name = [""]
    seq = [1]
    answer_lines, in_answer_zone = [], [False]
    context, context_imgs, seen_section = [], [], [False]
    intro_lines = []          # 卷首文字 → 试卷说明，不是题目说明
    aux_seq = [9000]          # 说明/表格题的伪题号，不占卷面题号

    def add_context(s):
        """把试卷里的情境/材料/考试说明收进说明块，原文不丢。"""
        v = (s or "").strip()
        if not v:
            return
        v = _tokenize_imgs(v, context_imgs)
        if re.match(r"^(?:情境|材料一?|材料二?|背景材料|资料)[一二三四五六七八九十]*[：:]", v):
            context.append(v)
        elif context and not _title_done(context[-1]):
            context[-1] = _join_title(context[-1], v)
        else:
            context.append(v)

    def flush_context():
        if not context:
            return
        text = "\n".join(x for x in context if x.strip()).strip()
        context[:] = []
        if not text:
            return
        n = aux_seq[0]
        aux_seq[0] += 1
        q = {"id": _mk_id(n), "qno": n, "_n": n, "type": "desc", "title": text,
             # 情境/材料是卷首说明，不属于任何大题；统一归到「卷首说明」，
             # 避免编辑器里多个情境块都显示「一、单选题」造成重复大题的错觉。
             "section": "卷首说明",
             "score": 0, "options": [], "pairs": [], "answer": "",
             "accept": [], "hint": "", "analysis": ""}
        if context_imgs:
            q["images"] = list(context_imgs)
            context_imgs[:] = []
        questions.append(q)

    def flush():
        nonlocal cur
        if cur is None:
            return
        q = cur
        cur = None
        if not q["title"] and not q.get("title_image"):
            warns.append("第 %d 题没有题干，已跳过" % q["_n"])
            return
        t = q["type"]
        if t in ("single", "multiple"):
            if not q["options"]:
                warns.append("第 %d 题是%s但没有选项，已改为填空题" % (q["_n"], TYPE_CN[t]))
                q["type"] = "blank"
            elif not q.get("answer"):
                pass   # 答案可能在文末答案区，回填后再统一提示
        elif t in ("blank", "judge", "essay") and not q.get("answer"):
            pass   # 同上，延后到自带答案回填之后
        elif t == "match" and q.get("pairs"):
            q["answer"] = [[p["l"], p["r"]] for p in q["pairs"]]
        # 综合大题常把分值写在 (1)(2)(3) 小问里，题干本身没写分值：求和作为整题分值
        subs = q.pop("_sub_scores", [])
        if subs and not q.pop("_score_explicit", False):
            q["score"] = float(sum(subs))
        else:
            q.pop("_score_explicit", None)
        # 题干写「如图/下图」时，夹在选项里的图片是整题配图，移到题干
        if re.search(r"(?:如图|下图|上图|图中|图所示|如下图所示)", q.get("title") or ""):
            moved = []
            for o in (q.get("options") or []):
                t = str(o.get("text") or "")
                if "[[IMG:" in t:
                    for tok in re.findall(r"\[\[IMG:\d+\]\]", t):
                        moved.append(tok)
                        o["text"] = t.replace(tok, " ").strip()
                        t = o["text"]
            if moved:
                q["title"] = _join_title(q["title"], " ".join(moved))
        # 题干里的 (1)(2)(3) 小题拆成 subQuestions，便于逐小题编辑/展示
        head, subs = split_subquestions(q.get("title") or "")
        if subs:
            q["title"] = head
            q["subQuestions"] = subs
        imgs = q.pop("_imgs", [])
        if imgs:
            q["images"] = imgs
        q.pop("_n", None)
        # 保证 id 唯一：不同分节可能复用同一题号（如判断 1-20 / 单选 1-40）
        base = str(q.get("id") or "")
        if any(str(x.get("id")) == base for x in questions):
            q["id"] = "%s_%d" % (base, len(questions) + 1)
        questions.append(q)

    def make_cur(n, rest, imgs=None):
        flush_context()
        # 同题号的子问（36（1）/36（2)）合并到同一题，不重复建题
        if cur is not None and cur.get("qno") == int(n or 0) and cur.get("type") not in ("desc", "table"):
            cur["title"] = _join_title(cur["title"], rest)
            for im in (imgs or []):
                cur["_imgs"].append(im)
            return cur
        flush()
        n = int(n or seq[0])
        seq[0] = max(seq[0], n + 1)
        return _new_question(n, rest, sec_type, sec_score, imgs, sec_name[0])

    def add_opts(opts):
        nonlocal cur
        if cur is None or not opts:
            return
        if cur["type"] == "judge":
            return                      # 判断题固定「对/错」，不追加卷面里的 A/B
        if cur["type"] == "essay":
            cur["type"] = "multiple" if _MULTI_TAG.search(cur["title"]) else "single"
        if cur["type"] not in ("single", "multiple"):
            return
        seen = {o["key"] for o in cur["options"]}
        for o in opts:
            if o["key"] not in seen:
                cur["options"].append(o)
                seen.add(o["key"])

    # Word 里情境说明常以「…根据以上材料，请回答 1-5 题：」结尾，不是题干
    _CONTEXT_TAIL = re.compile(
        r"(?:请回答(?:\s*\d+\s*[-—]\s*\d+\s*题)?[:：]?|根据以上(?:情境|材料)[，,]?[:：]?)\s*$")

    _ANS_ZONE = re.compile(r"^\s*(?:[一二三四五六七八九十]+[、.]\s*)?(?:【\s*)?"
                           r"(?:参考)?答案(?:与解析)?(?:\s*】)?\s*[:：]?\s*$"
                           r"|^\s*(?:答题卡|评卷记录|=+评卷记录=+)\s*$")
    for idx, raw in enumerate(lines):
        line = raw.rstrip()
        if not line.strip():
            continue
        if _ANS_ZONE.match(line):
            flush_context(); flush()
            in_answer_zone[0] = True
            continue
        if in_answer_zone[0]:
            answer_lines.append(line)
            continue
        # 情境导语 / “请回答 1-5 题”/ 卷首说明：保留为「题目说明」，不当成题目作答
        if re.match(r"^\s*(?:情境|材料一?|材料二?|背景材料|资料)[一二三四五六七八九十]*[：:]", line) \
                or (_CONTEXT_TAIL.search(line) and not _QBLANK.search(line)):
            flush()
            add_context(line)
            continue
        if not seen_section[0] and cur is None and idx > 0 and not _SECTION.match(line) \
                and not _OPT.match(line) and not _ANS.match(line) \
                and not _IMG.match(line.strip()):
            intro_lines.append(line.strip())   # 卷首说明 → paper.desc
            continue
        nxt = ""
        for j in range(idx + 1, len(lines)):
            if lines[j].strip():
                nxt = lines[j].strip()
                break

        # 分节：先收尾上一节最后一题，再切题型 / 默认分值
        sm = _SECTION.match(line)
        if sm and not _QSTART.match(line):
            flush_context()
            flush()
            seen_section[0] = True
            sm_sec = re.match(r"^\s*([一二三四五六七八九十]+)\s*[、.]\s*(.*)$", line)
            if sm_sec:
                sec_name[0] = sm_sec.group(1) + "、" + re.sub(r"[（(].*$", "", sm_sec.group(2)).strip()
            else:
                sec_name[0] = re.sub(r"^\s*[一二三四五六七八九十]+[、.]\s*", "", line).strip()
            key = sm.group(1).strip()
            new_type = TYPE_ALIAS.get(key)
            if new_type:
                sec_type = new_type
            sc = _section_score(sm.group(2) or "")
            if sc is not None:
                sec_score = sc
            continue

        # 解析行（要放在答案行之前判断：`答案解析：` 不会被答案正则吃掉）
        an = _ANALYSIS.match(line)
        if an and cur is not None:
            cur["analysis"] = an.group(1).strip()
            continue

        # 答案行
        am = _ANS.match(line)
        if am and cur is not None:
            val = (am.group(1) or am.group(2) or "").strip()
            # 同一行写了「答案：B 解析：…」时把解析拆出来
            ma = re.search(r"\s*(?:答案)?解析\s*[:：]\s*(.*)$", val)
            if ma:
                cur["analysis"] = ma.group(1).strip()
                val = val[:ma.start()].strip()
            cur["answer"] = val
            if cur["type"] == "blank" and "|" in val:
                parts = [x.strip() for x in val.split("|") if x.strip()]
                cur["answer"] = parts[0] if parts else ""
                cur["accept"] = parts[1:]
            if cur["type"] == "multiple":
                cur["answer"] = [x.strip() for x in re.split(r"[,，、\s]+", val) if x.strip()]
            continue

        # 图片下方的字母标注行（如「E.网线E.网线D.手机D.手机C.路由器…」）是图的说明，
        # 不是真正的选项；反向重复且含多个选项标记时并入题干，避免变成乱码选项。
        if cur is not None:
            # 找所有「字母.」标记（含无空格的，如 D.手机）
            labs = re.findall(r"([A-Ea-e])[.、．]", line)
            if len(labs) >= 3:
                # 每个字母都重复出现≥2 → 是图片字母标注，不是选项
                cnt = {}
                for x in labs: cnt[x.upper()] = cnt.get(x.upper(), 0) + 1
                if all(v >= 2 for v in cnt.values()):
                    cur["title"] = _join_title(cur["title"], _clean_title(line, ""))
                    continue
        # 选项行：一行可写 4 个选项，题干和首个选项也可能同行
        cur_imgs = cur["_imgs"] if cur is not None else []
        prefix, opts = _split_stem_options(line, cur_imgs)
        if opts:
            if prefix:
                if _stem_like(prefix, nxt):
                    pno, prefix = _strip_qno(prefix)
                    cur = make_cur(pno or seq[0], prefix)
                elif cur is not None:
                    if not _title_done(cur["title"]):
                        cur["title"] = _clean_title(_join_title(cur["title"], prefix), "")
                    elif cur["options"]:
                        cur = make_cur(seq[0], prefix, cur_imgs)
                    else:
                        cur["title"] = _clean_title(_join_title(cur["title"], prefix), "")
                else:
                    cur = make_cur(seq[0], prefix)
            elif cur is None:
                cur = make_cur(seq[0], "", cur_imgs)
            add_opts(opts)
            continue

        # 连线配对行：左=右
        if cur is not None and cur["type"] == "match" and re.match(r"^\s*[^=]+=[^=]+\s*$", line):
            l, r = line.split("=", 1)
            if l.strip() and r.strip():
                cur.setdefault("pairs", []).append({"l": l.strip(), "r": r.strip()})
            continue

        # 图片行：按原位置留占位符，绝不丢图
        if _IMG.match(line.strip()):
            if cur is None:
                # 还没有题目（情境说明区）：图片归到说明块，不能丢
                for im in _IMG.finditer(line):
                    context_imgs.append(im.group(1).strip())
                    context.append("[[IMG:%d]]" % (len(context_imgs) - 1))
                continue
            for im in _IMG.finditer(line):
                cur["_imgs"].append(im.group(1).strip())
                tok = "[[IMG:%d]]" % (len(cur["_imgs"]) - 1)
                if cur["options"]:
                    cur["options"][-1]["text"] = _join_title(cur["options"][-1]["text"], tok)
                else:
                    cur["title"] = _join_title(cur["title"], tok)
            continue

        # 带题号的新题
        qm = _QSTART.match(line)
        if qm:
            n = int(qm.group(1) or qm.group(2) or qm.group(3) or seq[0])
            cur = make_cur(n, qm.group(4) or "")
            continue

        # 无题号题干：括号空位 / 下一行是选项 / （1）之类小问跳过
        stem = _stem_like(line, nxt)
        if not stem and cur is None and _QBLANK.search(nxt or "") \
                and not _title_done(line) and not _CONTEXT_TAIL.search(line):
            stem = True                    # Word 把题干首行截断了，下一行才有括号
        if stem:
            # ①②③ 组合选择题的题干项：跟在刚建的题后面，哪怕上一行以分值括号收尾，
            # 也要并进同一道题，不能另起一题把选项拆走。
            if _CIRCLED_RE.match(line.strip()) and cur is not None and not cur["options"]:
                cur["title"] = _clean_title(_join_title(cur["title"], line), "")
            elif cur is not None and not cur["options"] and not _title_done(cur["title"]):
                cur["title"] = _clean_title(_join_title(cur["title"], line), "")
            else:
                cur = make_cur(seq[0], line)
            continue

        # 情境说明里的嵌图文字（如「元宵节，全民行通济…![图]」）也要收进说明块
        if cur is None and _IMG.search(line) and not _IMG.match(line.strip()):
            add_context(line)
            continue

        # 题干续行 / 小问 / 其它文字
        if cur is not None:
            # 小问里的（N分）累加到整题分值（综合应用题 40. 的小问共 20 分）
            if _SUBITEM.match(line):
                sm_score = _SCORE.search(line)
                if sm_score:
                    try:
                        cur["_sub_scores"].append(
                            float(sm_score.group(1) or sm_score.group(2)))
                    except (TypeError, ValueError):
                        pass
            # 选项行以逗号结尾时，下一行是该选项的续行（如 D. …，+ 提升用户体验。）
            if cur["options"] and cur["options"][-1]["text"].rstrip().endswith(("，", ",", "、")) \
                    and not _SUBITEM.match(line) and not re.match(r"^[①-⑨]", line):
                cur["options"][-1]["text"] = _join_title(cur["options"][-1]["text"], line)
            elif not cur["title"] and not _OPT.match(line):
                cur["title"] = _clean_title(line, "")
            else:
                cur["title"] = _clean_title(_join_title(cur["title"], line), "")

    flush_context()
    flush()
    if not questions:
        return {"ok": False, "errors": ["没解析出任何题目，请检查题号格式（如 1. 题干）"],
                "warnings": warns, "paper": None}

    # 内嵌答案（题干括号 / 「答案：」/ Word 彩色标注）回填，并从题干清掉
    _cleaned, n_inline, w_inline = apply_inline_answers({"questions": questions})
    questions = _cleaned.get("questions") or questions
    if n_inline:
        warns.extend(w_inline)

    # 判断题的答案统一成「对 / 错」
    for q in questions:
        if q.get("judge"):
            a = str(q.get("answer") or "").strip()
            low = a.lower()
            if low in ("a", "√", "t", "true", "yes", "1"):
                a = "对" if a not in ("A", "a") else "A"
            elif low in ("b", "×", "x", "f", "false", "no", "0"):
                a = "错" if a not in ("B", "b") else "B"
            q["answer"] = a
            q.pop("judge", None)
        # 图片上传 / 简答不给分值外答案
        if q["type"] == "image":
            q["answer"] = ""

    if intro_lines and not meta["desc"]:
        # 过滤掉「单项选择题 40 题　判断题 20 题」这类大题概述，它属于大题信息，不是试卷说明
        _overview = re.compile(
            r"^(?:[一二三四五六七八九十]+[、.]\s*)?"
            r"(?:单项选择题|单选题|多项选择题|选择题|判断题|填空题|简答题)\s*\d+\s*题"
            r"(?:[\s\u3000]*(?:单项选择题|单选题|选择题|判断题|填空题|简答题)\s*\d+\s*题)*"
            r"(?:[\s\u3000]*覆盖[^。；;]*?)?\s*$")
        meta["desc"] = "\n".join(x for x in intro_lines
                                  if x.strip() and not _overview.match(x.strip())).strip()
    paper = {"title": meta["title"], "course": meta["course"],
             "desc": strip_answer_marks(meta["desc"])[0],
             "no_mode": "section", "questions": questions}
    # 卷内自带答案：紧跟题目的已在上面写入，这里再按题号扫一遍答案区/末尾答案
    try:
        from wb_answer_import import merge_embedded_answers
        # 只读答案区；全文再扫会重复命中同一行造成假冲突
        # 合并成一个文本块，跨行的「解析：」才能挂到上一条答案
        emb_text = "\n".join(answer_lines) if answer_lines else text
        paper, n_emb, w_emb = merge_embedded_answers(paper, [emb_text])
        if n_emb:
            warns.append("卷内自带答案自动匹配 %d 题" % n_emb)
            warns.extend(w_emb[:5])
    except Exception as e:
        warns.append("自带答案匹配跳过：%s" % e)
    for q in questions:
        if q.get("type") in ("single", "multiple", "blank", "judge", "essay") \
                and not q.get("answer"):
            warns.append("第 %s 题缺答案，自动判分时会算 0 分" % (q.get("qno") or "?"))
        for sb in (q.get("subQuestions") or []):
            if isinstance(sb, dict) and sb.get("nested"):
                warns.append("第 %s 题的第 %s 小题里含 ①②③ 等子项，系统不拆开，请手动拆成独立小题"
                             % (q.get("qno") or "?", sb.get("no") or "?"))
                break
    return {"ok": True, "paper": paper, "warnings": warns, "errors": []}


def _from_json(d, default_title):
    """兼容工作台导出的试卷 JSON 与旧随堂测配置。"""
    warns = []
    if not isinstance(d, dict):
        return {"ok": False, "errors": ["JSON 根节点不是对象"], "warnings": [], "paper": None}
    src = d.get("quiz") if isinstance(d.get("quiz"), dict) else d
    qs = src.get("questions") or []
    if not isinstance(qs, list) or not qs:
        return {"ok": False, "errors": ["JSON 里没有 questions 题目数组"], "warnings": [], "paper": None}
    out, n = [], 0
    for raw in qs:
        if not isinstance(raw, dict):
            continue
        n += 1
        q = dict(raw)
        q.setdefault("id", _mk_id(n))
        q.setdefault("type", "single")
        if q["type"] not in TYPE_CN:
            q["type"] = "single"
        if "title" not in q and "q" in q:
            q["title"] = q.get("q") or ""
        q.setdefault("title", "")
        q.setdefault("score", 5)
        opts = []
        for o in (q.get("options") or []):
            if isinstance(o, dict):
                opts.append({"key": str(o.get("key") or ""), "text": str(o.get("text") or ""),
                             **({"image": o["image"]} if o.get("image") else {})})
            else:
                opts.append({"key": chr(64 + len(opts) + 1), "text": str(o)})
        q["options"] = opts
        q.setdefault("pairs", [])
        q.setdefault("answer", "")
        q.setdefault("accept", [])
        q.setdefault("hint", "")
        out.append(q)
    if not out:
        return {"ok": False, "errors": ["JSON 里没有有效题目"], "warnings": [], "paper": None}
    paper = {"title": str(d.get("title") or src.get("title") or default_title),
             "course": str(d.get("course") or ""),
             "desc": strip_answer_marks(str(d.get("desc") or src.get("intro") or ""))[0],
             "questions": out}
    return {"ok": True, "paper": paper, "warnings": warns, "errors": []}


# ---------------------------------------------------------------------------
# 表格型试卷：Word 表格 / Excel 工作表统一按这套表头解析
# ---------------------------------------------------------------------------
TABLE_ALIAS = {
    "题号": "no", "序号": "no", "no": "no", "number": "no", "num": "no",
    "题型": "type", "类型": "type", "type": "type",
    "题干": "title", "题目": "title", "试题": "title", "title": "title",
    "question": "title", "题干内容": "title",
    "答案": "answer", "正确答案": "answer", "参考答案": "answer", "answer": "answer",
    "分值": "score", "分数": "score", "score": "score", "points": "score",
    "解析": "analysis", "答案解析": "analysis", "试题解析": "analysis",
    "analysis": "analysis",
    "选项": "options", "全部选项": "options", "options": "options",
    "图片": "image", "题干图片": "image", "image": "image",
}
_OPT_HEAD = re.compile(r"^选项\s*([a-z])$")
_OPT_INLINE = re.compile(r"(?:^|[\s;；])([A-Za-z])[.、．)）:：]\s*")
_JUDGE_TRUE = ("对", "正确", "√", "✓", "t", "true", "y", "yes", "1", "a")


def _norm_head(s):
    s, _ = strip_answer_marks(s)
    s = str(s or "").strip().lower()
    for a, b in (("（", "("), ("）", ")"), ("：", ":"), ("　", ""), (" ", ""),
                 ("\t", ""), ("\n", "")):
        s = s.replace(a, b)
    return s


def _maybe_img(v):
    """单元格值 → (文字, 图片URL)。支持 Markdown 图片 / dataURL / 图片链接。"""
    s = str(v or "").strip()
    if not s:
        return "", ""
    m = _IMG.search(s)
    if m:
        return _IMG.sub(" ", s).strip(), m.group(1).strip()
    if re.match(r"^data:image/", s, re.I):
        return "", s
    if re.match(r"^https?://\S+\.(png|jpe?g|gif|webp|bmp|svg)(\?\S*)?$", s, re.I):
        return "", s
    return s, ""


def _judge_norm(s):
    v = str(s or "").strip()
    low = v.lower()
    if low in _JUDGE_TRUE:
        return "对"
    return "错"


def _split_options(text):
    """把一格里的全部选项拆开。支持 `A. xx B. yy` 一行写、也支持每行一个。"""
    t = str(text or "").strip()
    if not t:
        return []
    marks = list(_OPT_INLINE.finditer(t))
    if not marks:
        lines = [x.strip() for x in re.split(r"[\r\n]+", t) if x.strip()]
        return [{"key": chr(65 + i), "text": x} for i, x in enumerate(lines)]
    out = []
    for i, m in enumerate(marks):
        start = m.end()
        end = marks[i + 1].start() if i + 1 < len(marks) else len(t)
        val = t[start:end].strip().strip(";；")
        if val:
            out.append({"key": m.group(1).upper(), "text": val})
    return out


def _pick_question_table(tables):
    """在 Word 的多个表里挑最像「题目表」的那个（表头命中列数最多）。"""
    best, best_n = None, 0
    for t in (tables or []):
        if not t:
            continue
        head = [_norm_head(x) for x in (t[0] or [])]
        n = sum(1 for h in head if h in TABLE_ALIAS or _OPT_HEAD.match(h))
        if n > best_n:
            best, best_n = t, n
    return best if best_n >= 2 else None


def parse_table_rows(rows, default_title="导入试卷"):
    """表格型试卷（Excel 一行一题 / Word 表格）→ 与文本格式同结构的 paper。

    标准表头（中英文都认，顺序随意，缺列自动跳过）：
      题号 | 题型 | 题干 | 选项A..F | 选项 | 答案 | 分值 | 解析 | 题干图片
    · 没有「选项A/B」列时，可在「选项」一格里用 A. xx B. yy 全部写完；
    · 连线题在「选项」或「答案」里每行写 `左=右`；
    · 判断题答案 对/错/√/×/A/B 都认。
    """
    raw_rows = [[str(c if c is not None else "").strip() for c in r]
                for r in (rows or [])]
    rows2 = [r for r in raw_rows if any(r)]
    if not rows2:
        return {"ok": False, "errors": ["表格是空的"], "warnings": [], "paper": None}

    hi, head = -1, None
    for i, r in enumerate(rows2[:8]):
        cells = [_norm_head(x) for x in r]
        hits = sum(1 for h in cells if h in TABLE_ALIAS or _OPT_HEAD.match(h))
        if hits >= 2 and any(h in ("题干", "题目", "试题", "题型") for h in cells):
            hi, head = i, r
            break
    if hi < 0:
        return {"ok": False, "warnings": [],
                "errors": ["没找到表头行：请让第一行包含「题型」「题干」「答案」等列名"
                           "（详见导入弹窗里的模板说明）"],
                "paper": None}

    colmap, optcols = {}, {}
    for ci, h in enumerate(head):
        n = _norm_head(h)
        if not n:
            continue
        if n in TABLE_ALIAS:
            colmap.setdefault(TABLE_ALIAS[n], ci)
            continue
        m = _OPT_HEAD.match(n)
        if m:
            optcols[m.group(1)] = ci
        elif len(n) == 1 and n.isalpha():
            optcols[n] = ci

    questions, warns = [], []
    for ri in range(hi + 1, len(rows2)):
        r = rows2[ri]

        def cell(k):
            v = r[colmap[k]] if k in colmap and colmap[k] < len(r) else ""
            # 答案 / 解析 / 题型列里的颜色标记只当答案值，不留标记原文；
            # 题干和选项列保留标记，交给 apply_inline_answers 统一回填。
            if k in ("answer", "analysis", "type", "score"):
                v, _ = strip_answer_marks(v)
            return v
        title_raw = cell("title")
        type_raw = cell("type")
        if not title_raw and not type_raw:
            continue

        t = TYPE_ALIAS.get(_norm_head(type_raw), "")
        if not t:
            t = TYPE_ALIAS.get(str(type_raw).strip(), "")
        opts = []
        for k in sorted(optcols):
            txt, img = _maybe_img(r[optcols[k]] if optcols[k] < len(r) else "")
            if txt or img:
                one = {"key": k.upper(), "text": txt}
                if img:
                    one["image"] = img
                opts.append(one)
        all_opts_raw = cell("options")
        if not opts and all_opts_raw:
            if "=" in all_opts_raw and not re.search(r"[A-Za-z][.、．)）:：]", all_opts_raw):
                t = t or "essay"
            else:
                for o in _split_options(all_opts_raw):
                    txt, img = _maybe_img(o["text"])
                    one = {"key": o["key"], "text": txt}
                    if img:
                        one["image"] = img
                    opts.append(one)
        if not t:
            t = "single" if opts else "essay"

        title, title_img = _maybe_img(title_raw)
        if not title and not title_img:
            continue
        extra_img = cell("image").strip()
        if extra_img and not title_img:
            _, title_img = _maybe_img(extra_img)

        ans_raw = cell("answer").strip()
        answer, accept, pairs = "", [], []
        if t == "multiple":
            answer = [x.strip() for x in re.split(r"[,，、/\s]+", ans_raw) if x.strip()]
        elif t == "blank":
            parts = [x.strip() for x in ans_raw.split("|") if x.strip()]
            answer = parts[0] if parts else ""
            accept = parts[1:]
        elif t == "judge":
            answer = _judge_norm(ans_raw)
        elif t == "match":
            # 配对可能写在「选项」单列、答案列，或「选项A/选项B」各自的格里
            src = all_opts_raw or ans_raw or "\n".join(str(o.get("text") or "") for o in opts)
            for ln in re.split(r"[\r\n;；]+", src):
                if "=" in ln:
                    l, rr = ln.split("=", 1)
                    if l.strip() and rr.strip():
                        pairs.append({"l": l.strip(), "r": rr.strip()})
            answer = [[p["l"], p["r"]] for p in pairs]
            opts = []            # 连线题不用普通选项，学生端按左项 + 右项候选渲染
        elif t == "image":
            answer = ""
        else:
            answer = ans_raw

        try:
            sc = float(re.sub(r"[^\d.]", "", cell("score")) or 5)
        except Exception:
            sc = 5.0
        q = {"id": _mk_id(len(questions) + 1), "type": t, "title": title,
             "score": max(0.0, sc), "options": opts, "pairs": pairs,
             "answer": answer, "accept": accept, "hint": "",
             "analysis": cell("analysis").strip()}
        if title_img:
            q["title_image"] = title_img
        if t in ("single", "multiple") and not opts:
            warns.append("第 %d 行是%s但没有选项，已改为填空题" % (ri - hi, TYPE_CN.get(t, t)))
            q["type"] = t = "blank"
        if t in ("single", "multiple", "blank", "judge") and not answer:
            warns.append("第 %d 行缺答案，自动判分时会算 0 分" % (ri - hi))
        questions.append(q)

    if not questions:
        return {"ok": False, "errors": ["表格里没读到题目行"], "warnings": warns, "paper": None}
    title = default_title
    for r in rows2[:hi]:
        for c in r:
            if c and len(c) > 2:
                title = c
                break
        if title != default_title:
            break
    paper = {"title": title, "course": "", "desc": "", "questions": questions}
    paper, n_inline, w_inline = apply_inline_answers(paper)
    warns.extend(w_inline)
    return {"ok": True, "warnings": warns, "paper": paper}


def _doc_via_soffice(blob, default_title):
    """用本机 LibreOffice 把 .doc 转 .docx，再走完整解析（保留表格/图片）。失败返回 None。"""
    import os, subprocess, tempfile, shutil
    so = None
    for c in ("/usr/bin/soffice", "/usr/bin/libreoffice"):
        if os.path.exists(c):
            so = c; break
    if not so:
        try:
            so = subprocess.run(["sh", "-c", "command -v soffice || command -v libreoffice"],
                                capture_output=True, text=True, timeout=5).stdout.strip() or None
        except Exception:
            so = None
    if not so:
        return None
    tmpdir = tempfile.mkdtemp(prefix="wbdoc2docx_")
    try:
        src = os.path.join(tmpdir, "input.doc")
        with open(src, "wb") as fh:
            fh.write(blob)
        # 独立 user profile，避免与常驻 soffice 实例抢锁导致转换失败
        profile = os.path.join(tmpdir, "lo_profile")
        cmd = [so, "-env:UserInstallation=file://" + profile,
               "--headless", "--norestore", "--convert-to", "docx",
               "--outdir", tmpdir, src]
        try:
            subprocess.run(cmd, capture_output=True, timeout=90)
        except Exception:
            pass
        out = os.path.join(tmpdir, "input.docx")
        if not os.path.exists(out) or os.path.getsize(out) < 100:
            return None
        with open(out, "rb") as fh:
            docx_blob = fh.read()
        return parse_office_blob("converted.docx", docx_blob, default_title)
    except Exception:
        return None
    finally:
        try: shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception: pass


def apply_table_answers(paper, tables):
    """卷末「题号/答案/解析」答案表回填到题目（按题型分段、题号匹配）。
    只填空答案，不覆盖题干内嵌答案；判断题 √/× 转 对/错。"""
    if not paper or not tables:
        return 0
    qs = paper.get("questions") or []
    ans_tables = []
    for tb in tables:
        if not tb:
            continue
        head = [_norm_head(x) for x in (tb[0] or [])]
        if "题号" in head and "答案" in head:
            qi, ai = head.index("题号"), head.index("答案")
            an = head.index("解析") if "解析" in head else -1
            rows = []
            for r in tb[1:]:
                if not r or qi >= len(r) or ai >= len(r):
                    continue
                no = str(r[qi] or "").strip()
                if not no.isdigit():
                    continue
                ans = str(r[ai] or "").strip().replace("√", "对").replace("×", "错")
                ana = str(r[an] or "").strip() if an >= 0 and an < len(r) else ""
                rows.append((int(no), ans, ana))
            if rows:
                ans_tables.append(rows)
    if not ans_tables:
        return 0
    # 按题型分段：题号回落或题型变化即新段（单选1-20 / 判断1-10 ...）
    segs, cur, prev = [], [], None
    for q in qs:
        if q.get("type") in ("desc", "table"):
            continue
        no, t = int(q.get("qno") or 0), q.get("type")
        if cur and (no <= prev[0] or t != prev[1]):
            segs.append(cur)
            cur = []
        cur.append(q)
        prev = (no, t)
    if cur:
        segs.append(cur)
    n = 0
    for rows, seg in zip(ans_tables, segs):
        m = {no: (ans, ana) for no, ans, ana in rows}
        for q in seg:
            if str(q.get("answer") or "").strip():
                continue
            hit = m.get(int(q.get("qno") or 0))
            if hit:
                q["answer"] = hit[0]
                if hit[1] and not q.get("analysis"):
                    q["analysis"] = hit[1]
                n += 1
        # 题号重启的段（如判断题 21-30 对答案表 1-10）：行数一致时按段内顺序对应
        if len(rows) == len(seg) and any(not str(q.get("answer") or "").strip() for q in seg):
            for q, (_, ans, ana) in zip(seg, rows):
                if str(q.get("answer") or "").strip():
                    continue
                q["answer"] = ans
                if ana and not q.get("analysis"):
                    q["analysis"] = ana
                n += 1
    return n


def parse_office_blob(filename, blob, default_title="导入试卷"):
    """Office 文件 → 与 parse_paper_text 同结构的结果（含 degraded 标记）。

    .docx 优先按表格解析（一行一题最稳），没有题目表才退回段落文本；
    .xlsx 读第一个工作表；.doc 走纯文本兜底；.xls 直接给出另存指引。
    """
    from office_import import read_office
    r = read_office(filename, blob)
    if not r.get("ok"):
        return {"ok": False, "errors": [r.get("msg") or "文件读取失败"],
                "warnings": [], "paper": None, "kind": r.get("kind"),
                "degraded": bool(r.get("degraded"))}
    kind = r.get("kind")
    res = None
    if kind in ("xlsx", "xls"):
        res = parse_table_rows(r.get("rows") or [], default_title)
    elif kind == "docx":
        tbl = _pick_question_table(r.get("tables") or [])
        if tbl:
            res = parse_table_rows(tbl, default_title)
        if not res or not res.get("ok"):
            res = parse_paper_text(r.get("text") or "", default_title)
            # 卷末「题号/答案/解析」表回填答案
            if res.get("ok") and r.get("tables"):
                apply_table_answers(res["paper"], r["tables"])
            # 没有被当成「题目表」的 Word 表格也别丢：作为题目说明保留原文
            if res.get("ok") and r.get("tables"):
                qs = res["paper"].setdefault("questions", [])
                for ti, tb in enumerate(r["tables"]):
                    if not tb or tb is tbl:
                        continue
                    _h = [_norm_head(x) for x in (tb[0] or [])]
                    if "题号" in _h and "答案" in _h:   # 答案表不作为题目展示
                        continue
                    rows = [[str(c or "").strip() for c in row]
                            for row in tb if any(str(c or "").strip() for c in row)]
                    if not rows:
                        continue
                    n = 9000 + ti
                    qs.append({"id": "qtbl%d_%s" % (ti, _mk_id(n)), "qno": n, "type": "table",
                               "title": "试卷表格（按原卷排版）", "score": 0,
                               "rows": rows, "options": [], "pairs": [], "answer": "",
                               "accept": [], "hint": "", "analysis": ""})
    elif kind == "doc":
        # 老 .doc：优先用 LibreOffice 转成 .docx 走完整解析（表格/图片都保留），
        # 转不了再退回纯文本兜底。
        conv = _doc_via_soffice(blob, default_title)
        # 转换成功（拿到 docx 结构）就用它，即使没解析出题也好过乱序的纯文本
        if conv and conv.get("kind") == "docx":
            if not conv.get("ok"):
                conv["warnings"] = list(conv.get("warnings") or []) + [
                    "这个 .doc 里没识别到标准题目格式，请检查内容或另存为 .docx"]
            conv.setdefault("warnings", []).insert(
                0, "老版 .doc 已自动转换为 .docx 解析（表格 / 图片已保留）")
            return conv
        res = parse_paper_text(r.get("text") or "", default_title)
        res.setdefault("warnings", []).append(
            "老版 .doc 未能自动转换，仅按纯文本提取；建议另存为 .docx 后重新导入")
    if res is None:
        res = {"ok": False, "errors": ["这个文件里没有可解析的试卷内容"],
               "warnings": [], "paper": None}
    # Word 表格里的答案区（题号|答案|解析）也拿来按题号回填
    if res and res.get("ok") and r.get("tables"):
        table_texts = []
        for tb in (r.get("tables") or []):
            for row in (tb or []):
                cells = [str(c or "").strip() for c in row]
                if cells and re.match(r"^\s*\d{1,3}\s*[.、．)）]?\s*$", cells[0]):
                    table_texts.append(" ".join(cells))
        if table_texts:
            try:
                from wb_answer_import import merge_embedded_answers
                res["paper"], n, w = merge_embedded_answers(res["paper"], table_texts)
                if n:
                    res.setdefault("warnings", []).append("表格答案自动匹配 %d 题" % n)
                    res["warnings"].extend(w[:5])
            except Exception:
                pass
    res["kind"] = kind
    res["degraded"] = bool(r.get("degraded"))
    if r.get("degraded") and res.get("ok"):
        res.setdefault("warnings", []).append(
            "老版格式已按纯文本提取，复杂排版与图片可能丢失；建议另存为 .docx / .xlsx")
    return res


SAMPLE = """# 试卷名称：七年级信息科技第一单元检测
# 课程：信息科技

一、单选题（每题 5 分）
1. 下列设备中，属于输入设备的是（  ）
A. 键盘
B. 显示器
C. 音箱
D. 打印机
答案：A

2. 计算机中负责运算与控制的核心部件是（  ）
A. 内存
B. CPU
C. 硬盘
D. 显示器
答案：B

二、多选题（每题 5 分）
3. 下列属于输出设备的是（  ）
A. 显示器
B. 键盘
C. 打印机
D. 鼠标
答案：A,C

三、填空题（每题 5 分）
4. 计算机内部采用____进制表示数据。
答案：二|二进制

四、判断题（每题 5 分）
5. 二进制只有 0 和 1 两个数字。
答案：对

五、简答题（每题 10 分）
6. 举一个生活中用到算法的例子。
答案：言之有理即可

六、图片上传题（每题 5 分）
7. 上传你本课作品的截图。
"""
