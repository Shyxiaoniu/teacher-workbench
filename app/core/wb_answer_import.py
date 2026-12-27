#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""答案文件解析与按题号一一匹配（2026-12-16）。

支持 .txt/.md 纯文本、.doc/.docx 段落/表格、.xlsx 表格。
.doc 为老式二进制格式，用本机 LibreOffice 转 docx 后再提取文本。
识别格式（每行一题）：
  1. A          1、A          1) A          (1) A
  1. 答案：A    1. A  解析：因为…
  1 A 因为…（空格分隔）
  题号 | 答案 | 解析
  1 | A | 因为…
答案/解析列也认「答案:」「参考答案:」「解析:」「答案解析:」。
匹配规则：题号精确匹配试卷题目上的题号（导入时保留在第 n 项的题号），
没有题号时用题干文本兜底（前缀匹配）。同一题号出现多次 → 标记冲突，不写入。
"""
import re, json

_QNO = re.compile(r"^\s*(?:第\s*)?(\d+)\s*(?:[.、．)）:：](?!\d)|\s[-—|]\s|\s)\s*(.*)$")
_ANS_LABEL = re.compile(r"^\s*(?:参考)?答案\s*[:：]?\s*(.*)$")
_ANA_LABEL = re.compile(r"^\s*(?:答案)?解析\s*[:：]?\s*(.*)$")
_OPT = re.compile(r"^[A-Za-z]{1,6}$|^[对错√×✓xX]$|^true|false|^[A-Za-z](?:[,，、]\s*[A-Za-z])+$", re.I)


def doc_blob_to_text(blob):
    """老式 .doc（二进制 OLE）→ 纯文本：本机 LibreOffice 转 docx 再读段落/表格。
    失败返回 None（调用方再走文本兜底）。"""
    import os, subprocess, tempfile, shutil
    so = None
    for c in ("/usr/bin/soffice", "/usr/bin/libreoffice"):
        if os.path.exists(c):
            so = c
            break
    if not so:
        try:
            so = subprocess.run(["sh", "-c", "command -v soffice || command -v libreoffice"],
                                capture_output=True, text=True, timeout=5).stdout.strip() or None
        except Exception:
            so = None
    if not so:
        return None
    tmpdir = tempfile.mkdtemp(prefix="wbansdoc_")
    try:
        src = os.path.join(tmpdir, "ans.doc")
        with open(src, "wb") as fh:
            fh.write(blob)
        profile = os.path.join(tmpdir, "lo_profile")
        cmd = [so, "-env:UserInstallation=file://" + profile,
               "--headless", "--norestore", "--convert-to", "docx",
               "--outdir", tmpdir, src]
        try:
            subprocess.run(cmd, capture_output=True, timeout=90)
        except Exception:
            pass
        out = os.path.join(tmpdir, "ans.docx")
        if not os.path.exists(out) or os.path.getsize(out) < 100:
            return None
        from office_import import read_office
        with open(out, "rb") as fh:
            r = read_office("ans.docx", fh.read())
        if not r.get("ok"):
            return None
        lines = []
        for para in (r.get("paragraphs") or []):
            if para:
                lines.append(str(para))
        # 表格：read_docx 返回 tables（二维数组），题号/答案表就在这里
        for table in (r.get("tables") or []):
            for row in table:
                lines.append(" | ".join(str(c or "") for c in row))
        for row in (r.get("rows") or []):
            lines.append(" | ".join(str(c or "") for c in row))
        return "\n".join(lines) if lines else None
    except Exception:
        return None
    finally:
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:
            pass


def _split_answer_rest(rest):
    """把 'A 解析：因为…' 拆成 (答案, 解析)。"""
    rest = (rest or "").strip()
    m = re.search(r"\s+(?:答案)?解析\s*[:：]\s*(.*)$", rest)
    analysis = ""
    if m:
        analysis = m.group(1).strip()
        rest = rest[:m.start()].strip()
    m = _ANS_LABEL.match(rest)
    if m:
        rest = (m.group(1) or "").strip()
    if not analysis:
        m = re.search(r"\s+解析\s*[:：]?\s*(.*)$", rest)
        if m:
            analysis = m.group(1).strip()
            rest = rest[:m.start()].strip()
    return rest, analysis


def parse_answer_table_lines(text):
    """识别 Word 表格答案：一行「题号 | 1 | 2 | …」紧接一行「答案 | A | C | …」，
    按列配对。判断题的 √/× 统一转成 对/错。返回条目列表。"""
    out = []
    lines = [l.strip() for l in str(text or "").split("\n")]
    i = 0
    while i < len(lines) - 1:
        a = [x.strip() for x in lines[i].split("|")]
        b = [x.strip() for x in lines[i + 1].split("|")]
        if a and b and a[0] in ("题号", "序号", "题 号") and b[0] in ("答案", "参考答案", "正确答案"):
            nums, ans = a[1:], b[1:]
            for n, v in zip(nums, ans):
                m = re.match(r"^(\d+)$", n)
                if not m or not v:
                    continue
                vv = v.replace("√", "对").replace("✗", "错").replace("×", "错")
                out.append({"no": int(m.group(1)), "answer": vv, "analysis": ""})
            i += 2
            continue
        i += 1
    return out


def parse_answer_text(text):
    text = str(text or "").replace("\u200b", "").replace("\ufeff", "") \
                .replace("\r\n", "\n").replace("\r", "\n")
    out, cur = [], None
    out.extend(parse_answer_table_lines(text))
    seen_nos = {e["no"] for e in out}
    for raw in text.split("\n"):
        line = raw.rstrip()
        if not line.strip():
            continue
        m = _QNO.match(line)
        if m and (re.search(r"[.、．)）:：]", line[:len(line) - len(m.group(2))]) or "|" in line[:12]):
            no = int(m.group(1))
            if no in seen_nos:
                continue
            rest = m.group(2).strip()
            if "|" in rest:
                parts = [x.strip() for x in rest.split("|")]
                ans, analysis = parts[0], (parts[1] if len(parts) > 1 else "")
                if len(parts) > 2:
                    analysis = " | ".join(parts[1:])
            else:
                ans, analysis = _split_answer_rest(rest)
            cur = {"no": no, "answer": ans, "analysis": analysis}
            out.append(cur)
            continue
        if cur is not None:
            am = _ANA_LABEL.match(line)
            if am:
                cur["analysis"] = (cur.get("analysis", "") + " " + (am.group(1) or "")).strip()
                continue
            if not cur.get("answer") and _OPT.match(line.strip()):
                cur["answer"] = line.strip()
                continue
            # 续行若是「纯答案字母 + （N分）」，视为下一道题的答案（自动编号题，题号未提取）
            am2 = re.match(r"^([A-Za-z]{1,6})\s*[（(]\s*\d+(?:\.\d+)?\s*分\s*[)）]\s*$", line.strip())
            if cur.get("answer") and am2:
                cur = {"no": int(cur.get("no") or 0) + 1,
                       "answer": am2.group(1).upper(), "analysis": ""}
                out.append(cur)
                continue
            if cur.get("answer"):
                cur["analysis"] = (cur.get("analysis", "") + " " + line.strip()).strip()
    # 统一清掉答案里的分值标注（如「B（2分）」→「B」），避免匹配时对不上
    for e in out:
        a = str(e.get("answer") or "")
        e["answer"] = re.sub(r"\s*[（(]\s*\d+(?:\.\d+)?\s*分\s*[)）]", "", a).strip()
    return out


def _title_hint(q):
    t = str(q.get("title") or "").strip()
    return re.sub(r"\s+", "", t)[:18]


def match_answers(paper, entries):
    """按题号把答案匹配到试卷题目，返回 (matches, report)。
    支持「选择题/判断题」分段：同名题号用 section 区分，避免串位。"""
    qs = (paper or {}).get("questions") or []
    # 统计试卷里每种题型的出现顺序：判断题题号常从 1 重启
    type_totals = {}
    for q in qs:
        if q.get("type") not in ("desc", "table"):
            type_totals[q.get("type")] = type_totals.get(q.get("type"), 0) + 1
    single_like = ("single", "multiple", "blank", "essay", "match", "image")
    by_key = {}
    for i, q in enumerate(qs):
        if q.get("type") in ("desc", "table"):
            continue
        no = q.get("qno") if isinstance(q.get("qno"), int) and q.get("qno", 0) < 9000 else (i + 1)
        sec = "判断题" if q.get("type") == "judge" else "选择题"
        by_key.setdefault((sec, no), []).append(q)
    duplicates, unmatched, matches = [], [], []
    used = set()
    for e in entries:
        no = int(e.get("no") or 0)
        sec = e.get("section") or ""
        keys = []
        a_val = str(e.get("answer") or "")
        judge_val = bool(re.search(r"[√×✓]|正确|错误|^对$|^错$", a_val))
        if sec == "判断题" or (not sec and judge_val):
            keys = [("判断题", no), ("选择题", no)]
        elif sec:
            keys = [("选择题", no), ("判断题", no)]
        else:
            keys = [("选择题", no), ("判断题", no)]
        cands = []
        for k in keys:
            if k in by_key:
                cands = by_key[k]
                break
        if not cands:
            unmatched.append({"no": no, "answer": e.get("answer"), "reason": "试卷没有这个题号"})
            continue
        if len(cands) > 1:
            duplicates.append({"no": no, "answer": e.get("answer"), "reason": "试卷题号重复"})
            continue
        q = cands[0]
        key = str(q.get("id") or "")
        if key in used:
            duplicates.append({"no": no, "answer": e.get("answer"), "reason": "同一题多次给答案"})
            continue
        used.add(key)
        matches.append({"id": key, "no": no, "title": _title_hint(q),
                        "type": q.get("type"), "section": sec,
                        "answer": e.get("answer", ""),
                        "analysis": e.get("analysis", "")})
    for i, q in enumerate(qs):
        if q.get("type") in ("desc", "table"):
            continue
        no = q.get("qno") if isinstance(q.get("qno"), int) and q.get("qno", 0) < 9000 else (i + 1)
        if str(q.get("id") or "") not in used:
            unmatched.append({"no": no, "title": _title_hint(q), "reason": "答案文件缺这题"})
    report = {"total_questions": sum(1 for q in qs if q.get("type") not in ("desc", "table")),
              "answer_rows": len(entries), "matched": len(matches),
              "unmatched": unmatched, "conflicts": duplicates}
    return matches, report


def apply_answers(paper, matches):
    """把匹配结果写回 paper.questions，按题型规范化答案。"""
    import copy
    p = copy.deepcopy(paper)
    idx = {str(q.get("id") or ""): q for q in p.get("questions") or []}
    applied = 0
    for m in matches:
        q = idx.get(str(m.get("id") or ""))
        if not q:
            continue
        ans = str(m.get("answer") or "").strip()
        t = str(q.get("type") or "single")
        if t == "multiple":
            q["answer"] = [x.strip() for x in re.split(r"[,，、\s]+", ans) if x.strip()]
        elif t == "judge":
            low = ans.lower()
            q["answer"] = "对" if low in ("对", "√", "✓", "t", "true", "y", "yes", "1", "a", "正确") else "错"
        elif t == "match":
            pairs = []
            for ln in re.split(r"[;；\n]+", ans):
                if "=" in ln:
                    l, r = ln.split("=", 1)
                    if l.strip() and r.strip():
                        pairs.append([l.strip(), r.strip()])
            q["answer"] = pairs or ans
            if pairs:
                q["pairs"] = [{"l": l, "r": r} for l, r in pairs]
        else:
            q["answer"] = ans
        q["analysis"] = str(m.get("analysis") or "").strip()
        applied += 1
    return p, applied


# 一行多题的切分点：空白/竖线后紧跟「数字.」或「数字、」
_MULTI_SPLIT = re.compile(r'(?<=\S)\s+(?=\d{1,3}\s*[.、．)）|｜])|[|｜]\s*(?=\d{1,3}\s*[.、．)）|｜])')
_QA = re.compile(r'^\s*(?:第\s*)?(\d{1,3})\s*[.、．)）:：|｜]\s*(.*)$')


def scan_all_answers(text):
    """从整份试卷文本里扫描所有带题号的答案（含一行多题、答案区）。"""
    text = str(text or "").replace("\u200b", "").replace("\ufeff", "")
    found = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        # 分节标签：选择题（第1—40题）/ 判断题（第1—20题）
        mm = re.match(r"^\s*(选择题|判断题|单选题|单选题部分|判断题部分)\s*(?:（.*）)?\s*$", line)
        if mm:
            found.append({"_section": mm.group(1), "no": 0, "answer": "", "analysis": ""})
            continue
        ma_only = re.match(r"^\s*(?:答案)?解析\s*[:：]\s*(.*)$", line)
        if ma_only and found:
            found[-1]["analysis"] = (found[-1].get("analysis", "") + " " + ma_only.group(1)).strip()
            continue
        for seg in _MULTI_SPLIT.split(line):
            seg = (seg or "").strip()
            m = _QA.match(seg)
            if not m:
                # 形如 1.【答案】A / 1.【答案】√（正确）
                m2 = re.match(r"^\s*(?:第\s*)?(\d{1,3})\s*[.、．)）]?\s*【\s*答案\s*】\s*(.*)$", seg)
                if m2:
                    found.append({"no": int(m2.group(1)), "answer": m2.group(2).strip(), "analysis": ""})
                continue
            no, rest = int(m.group(1)), m.group(2).strip()
            rest = re.sub(r"^【\s*答案\s*】\s*", "", rest).strip()
            analysis = ""
            ma = re.search(r'(?:答案)?解析\s*[:：]\s*(.*)$', rest)
            if ma:
                analysis = ma.group(1).strip()
                rest = rest[:ma.start()].strip()
            found.append({"no": no, "answer": rest, "analysis": analysis})
    out, seen, last_section = [], {}, ""
    for e in found:
        if e.get("_section"):
            last_section = e["_section"]
            continue
        sec = last_section
        a = str(e.get("answer") or "")
        if not sec and re.search(r"[√×✓]|正确|错误|^对$|^错$", a):
            sec = "判断题"
        # 答案必须是「字母 / 对错 / 短文本」；长句（题干被误当答案）直接丢弃
        av = str(e.get("answer") or "").strip()
        if not av or len(av) > 120 or re.search(r"^(?:下列|以下哪项|下列说法|根据材料|根据材料|如图|在.*中，)", av):
            continue
        e["section"] = sec
        n = (sec, e["no"])          # 选择题/判断题题号各自独立，不能混在一起去重
        if n in seen:
            old = seen[n]
            if not old.get("analysis") and e.get("analysis"):
                old["analysis"] = e["analysis"]
            if not old.get("answer") and e.get("answer"):
                old["answer"] = e["answer"]
        else:
            seen[n] = dict(e)
            out.append(seen[n])
    for e in out:
        e["no"] = e["no"]
    return out


def merge_embedded_answers(paper, texts):
    """把试卷内自带答案按题号回填。返回 (paper, applied, warnings)。"""
    import copy
    p = copy.deepcopy(paper)
    entries = []
    for t in (texts or []):
        entries.extend(scan_all_answers(t))
    if not entries:
        return p, 0, ["试卷里没读到自带答案（若答案在表格里请确保是 Word 表格题）"]
    matches, report = match_answers(p, entries)
    idx = {str(q.get("id") or ""): q for q in p.get("questions") or []}
    applied, warns = 0, []
    for m in matches:
        q = idx.get(str(m["id"]))
        if not q:
            continue
        old = str(q.get("answer") or "").strip()
        new = str(m.get("answer") or "").strip()
        if old and old != new:
            warns.append("第 %s 题答案冲突（卷内已有 %s，答案区 %s），保留原有"
                         % (m["no"], old[:12], new[:12]))
            continue
        q["answer"] = m["answer"]
        if m.get("analysis"):
            q["analysis"] = m["analysis"]
        applied += 1
    # 按题型规范答案（多选数组 / 判断对错 / 填空备选）
    for q in p.get("questions") or []:
        t = q.get("type")
        a = q.get("answer")
        if t == "multiple" and not isinstance(a, list):
            q["answer"] = [x.strip() for x in re.split(r"[,，、\s]+", str(a or "")) if x.strip()]
        elif t == "judge" and not isinstance(a, list):
            low = str(a or "").strip().lower()
            if low in ("对", "正确", "√", "✓", "t", "true", "y", "yes", "1", "a"):
                q["answer"] = "对"
            elif low in ("错", "错误", "×", "x", "f", "false", "no", "0", "b"):
                q["answer"] = "错"
        elif t == "blank" and isinstance(a, str) and "|" in a:
            parts = [x.strip() for x in a.split("|") if x.strip()]
            q["answer"] = parts[0] if parts else ""
            q["accept"] = parts[1:]
    if report.get("conflicts"):
        warns.append("答案区有 %d 处题号冲突，未写入" % len(report["conflicts"]))
    return p, applied, warns
