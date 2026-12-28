#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
班级工作台 2.0 · 测验/检测数据层（quiz_store.py，2.0.38）

为什么独立一份 quiz.json
------------------------
试卷里带**正确答案与分值**，提交里带**分数与逐题判定**。这两类数据绝不能进
STORE 的 29 表同步体系——/api/v2/sync?scope=student 会把表按班级下发给学生端，
学生打开开发者工具就能提前看到答案、改掉自己的分数。所以：

  · 教师端、学生端一律走 /api/v2/quiz/* 鉴权接口；
  · 学生端拿到的试卷是**服务端裁剪过的**（剥掉 answer / accept / score 判定细节）；
  · 提交由服务端判分，客户端上报的 score 一律不认；
  · 全量备份单独带一个 quiz 段（与 typing / activity 同款），换设备不丢。

三处入口、一份数据（统一口径，勿各算各的）
------------------------------------------
  1. 大屏（上课页）= 实时收件看板：只看「谁交了 / 交到哪个窗口」，
     不显示答案、不显示分数、不算正确率（延续 2.0.32 定版）。
  2. 测验/检测页 = 唯一的分析入口：逐题正确率、分数、按班提交与成绩。
  3. 成绩页 = 汇总分析：把某次测验某班成绩导入成一场考试，之后走既有成绩分析。
  三者都读这里的 submissions，**同一名学生同一次发布只算最后一次提交**
  （与学习单「按人去重留最新」一致），不重复计数、不另算一套分。

落盘：临时文件 + os.replace 原子替换，一把 RLock 保证多线程安全。
时间：一律服务端本地时间（server.py 的 now_str 是唯一时间源）。
"""

import json
import os
import time
import hashlib
import threading
import copy

# 题型。desc 是「题目说明」：只读展示，不算题、不计分、不需作答；
# essay / image 需要人工批阅，不参与自动判分。
TYPES = ("single", "multiple", "blank", "judge", "match", "essay", "image", "file", "web", "desc", "table")
AUTO_TYPES = ("single", "multiple", "blank", "judge", "match")
TYPE_NAMES = {
    "single": "单选题", "multiple": "多选题", "blank": "填空题",
    "judge": "判断题", "match": "连线题", "essay": "简答题", "image": "图片上传",
    "file": "文件上传", "web": "网页设计", "desc": "题目说明", "table": "表格题",
}
# 题干 / 选项图片直接以 dataURL 放在 quiz.json 里（免新增静态路由、学生端可直接渲染）。
# 单张上限按字符数估：约 400KB 的二进制 → base64 约 55 万字符。
MAX_IMAGE_CHARS = 600000

_JUDGE_TRUE = ("对", "正确", "是", "√", "true", "t", "yes", "y", "a", "1")
_JUDGE_FALSE = ("错", "错误", "否", "×", "x", "false", "f", "no", "n", "b", "0")


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _norm(v):
    """答案归一化：去首尾空格、折叠连续空白、英文转小写。"""
    return " ".join(str(v if v is not None else "").strip().split()).lower()


def _judge(v):
    n = _norm(v)
    if n in _JUDGE_TRUE:
        return True
    if n in _JUDGE_FALSE:
        return False
    return None


def _as_set(v):
    if isinstance(v, (list, tuple)):
        return set(_norm(x) for x in v if _norm(x))
    s = _norm(v)
    if not s:
        return set()
    # 兼容 "A,C" / "A，C" / "A C" 三种常见写法
    for sep in (",", "，", "|", "、", " "):
        if sep in s:
            return set(x for x in (_norm(p) for p in s.split(sep)) if x)
    return {s}


def _question_options(q):
    """题目选项 → [(标签, 文本)]，兼容字符串 / {key,text} / {label,title}。
    判断题固定展示 A 对 / B 错，避免老数据里残留的单选项 A 被误认成选择题。"""
    if str(q.get("type") or "") == "judge":
        return [("A", "对"), ("B", "错")]
    out = []
    for i, o in enumerate(q.get("options") or []):
        if isinstance(o, dict):
            label = str(o.get("key") or o.get("label") or chr(65 + i)).strip()
            text = str(o.get("text") or o.get("title") or o.get("value") or "").strip()
        else:
            label, text = str(o).strip(), ""
        if label or text:
            out.append((label, text))
    if not out:
        t = str(q.get("type") or "")
        if t == "judge":
            out = [("正确", ""), ("错误", "")]
    return out


def _answer_option(qtype, value):
    """答案 → 选项标签。判断题把 对/错/√/×/A/B 统一成 A/B。"""
    if str(qtype or "") == "judge":
        j = _judge(value)
        if j is True:
            return "a"
        if j is False:
            return "b"
        return ""
    return _norm(value)


def _option_aliases(label, text):
    """一个选项可能被学生写成 A、A.、或选项文本，都归到同一项。"""
    out = set()
    for v in (label, text):
        n = _norm(v)
        if n:
            out.add(n)
        # A. / A、 这类序号前缀
        if len(n) > 1 and n[1] in ".,、:：":
            out.add(n[0])
    return out


def _match_pairs(q):
    """连线题的正确配对：优先 answer 里的 [[左,右]...]，否则用 pairs 字段。"""
    ans = q.get("answer")
    out = []
    if isinstance(ans, list):
        for p in ans:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                out.append((_norm(p[0]), _norm(p[1])))
    if not out:
        for p in (q.get("pairs") or []):
            if isinstance(p, dict):
                out.append((_norm(p.get("l")), _norm(p.get("r"))))
            elif isinstance(p, (list, tuple)) and len(p) >= 2:
                out.append((_norm(p[0]), _norm(p[1])))
    return out


def _student_match(v, lefts):
    """学生连线答案兼容两种格式：{左:右} 或 [[左,右],...]。"""
    out = {}
    if isinstance(v, dict):
        for k, r in v.items():
            if _norm(k):
                out[_norm(k)] = _norm(r)
    elif isinstance(v, list):
        for p in v:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                out[_norm(p[0])] = _norm(p[1])
            elif isinstance(p, dict):
                out[_norm(p.get("l"))] = _norm(p.get("r"))
    return {k: out.get(k, "") for k in lefts}

def _blank_values(v):
    """填空作答 -> 逐空列表。兼容列表、顿号/逗号串、单值。"""
    if isinstance(v, (list, tuple)):
        return [_norm(x) for x in v]
    s = str(v if v is not None else "").strip()
    if not s:
        return []
    for sep in ("|", "，", ",", "、", ";"):
        if sep in s:
            return [_norm(x) for x in s.split(sep) if _norm(x)]
    return [_norm(s)]


def _sample_text(v, limit=40):
    """作答示例统一转成人看得懂的一行文本：数组/对象不直接 JSON 化。"""
    if v is None:
        return ""
    if isinstance(v, (list, tuple, set)):
        return "、".join(_sample_text(x, limit) for x in v if x not in (None, ""))[:limit * 3]
    if isinstance(v, dict):
        if str(v.get("type") or "") == "files" or isinstance(v.get("files"), list):
            names = [str((f or {}).get("name") or f) for f in (v.get("files") or []) if f]
            return "、".join(names)[:limit * 3] or "（未上传文件）"
        if v.get("url"):
            return str(v.get("name") or "图片")
        parts = []
        for k in ("label", "text", "answer", "name", "no"):
            if v.get(k) not in (None, ""):
                parts.append(str(v[k]))
        return ("·".join(parts) or "作答对象")[:limit * 3]
    return str(v)[:limit * 3]


def _subs_of(ans):
    """从父题答案里取小题答卷 {no(str): answer}。"""
    if isinstance(ans, dict) and isinstance(ans.get("_subs"), dict):
        return ans.get("_subs")
    return {}


def _grade_with_subs(q, ans):
    """父题含小题：逐个小题判分。返回 (每题结果, 得分, 满分, needs_grade)。
    主观小题(correct=None)不计自动分，标 needs_grade，留待人工批分。
    """
    subs = q.get("subQuestions") or []
    subs_ans = _subs_of(ans)
    results, got_sum, full_sum, needs = [], 0.0, 0.0, False
    for sb in subs:
        if not isinstance(sb, dict):
            continue
        no = str(sb.get("no") or (len(results) + 1))
        one_ans = subs_ans.get(no)
        if one_ans is None and no.isdigit():
            one_ans = subs_ans.get(str(int(no)))
        ok, got, correct = grade_question(sb, one_ans)
        try:
            full = float(sb.get("score") or 0)
        except Exception:
            full = 0.0
        if full < 0:
            full = 0.0
        full_sum += full
        if correct is None:
            needs = True
        else:
            got_sum += (full if ok else 0.0)
        results.append({"no": no, "type": sb.get("type"), "text": sb.get("text"),
                        "score": full, "correct": correct, "got": got,
                        "answer": one_ans, "right_answer": sb.get("answer"),
                        "blanks": sb.get("blanks"), "blank_alts": sb.get("blank_alts"),
                        "accept": sb.get("accept")})
    return (results, round(got_sum, 2), round(full_sum, 2), needs)


def _recalc_sub_parent(q, d):
    """人工批分后重算含小题父题的 got / correct / needs 标记。
    d 是 detail[qid]（含 subs 列表，每项可能有 manual=True + manual_got）。
    返回 (needs_grade_of_this_q)。
    """
    subs = q.get("subQuestions") or []
    got_sum, needs = 0.0, False
    for sb, one in zip([x for x in subs if isinstance(x, dict)], d.get("subs") or []):
        try:
            cap = float(sb.get("score") or 0)
        except Exception:
            cap = 0.0
        if one.get("manual"):
            g = max(0.0, min(float(one.get("manual_got") or 0), cap))
            one["got"] = g
            one["correct"] = None
            got_sum += g          # 已批主观小题得分计入父题总分
        elif one.get("correct") is None:
            needs = True          # 未批主观小题仍需批阅
        else:
            got_sum += float(one.get("got") or 0)
    d["got"] = round(got_sum, 2)
    graded_subs = [x for x in (d.get("subs") or []) if x.get("correct") is not None or x.get("manual")]
    d["correct"] = None if needs else all(x.get("correct") is True for x in graded_subs)
    return needs


def grade_question(q, ans):
    """单题判分，返回 (是否满分, 得分, 是否正确/bool|None)。

    None 表示需要人工批阅（简答 / 图片上传），这种题不计入已判分总分。
    """
    score = q.get("score")
    try:
        full = float(score)
    except Exception:
        full = 0.0
    if full < 0:
        full = 0.0
    t = str(q.get("type") or "single")
    if t not in AUTO_TYPES:
        return (False, 0.0, None)

    ok = False
    if t == "single":
        ok = bool(_norm(ans)) and _norm(ans) == _norm(q.get("answer"))
    elif t == "multiple":
        want, got = _as_set(q.get("answer")), _as_set(ans)
        ok = bool(want) and want == got
    elif t == "blank":
        blanks = q.get("blanks") or []
        if isinstance(blanks, list) and len(blanks) > 1:
            alts = q.get("blank_alts") or []
            gotv = _blank_values(ans)
            if len(gotv) < len(blanks):
                ok = False
            else:
                ok = True
                for k, want in enumerate(blanks):
                    acc = [_norm(want)]
                    if k < len(alts) and isinstance(alts[k], list):
                        acc += [_norm(x) for x in alts[k]]
                    acc = set(x for x in acc if x)
                    if not acc or gotv[k] not in acc:
                        ok = False; break
        else:
            accept = [_norm(q.get("answer"))]
            for a in (q.get("accept") or []):
                accept.append(_norm(a))
            ok = bool(_norm(ans)) and _norm(ans) in set(x for x in accept if x)
    elif t == "judge":
        want, got = _judge(q.get("answer")), _judge(ans)
        ok = want is not None and got is not None and want == got
    elif t == "match":
        pairs = _match_pairs(q)
        lefts = [l for l, _ in pairs]
        got = _student_match(ans, lefts)
        ok = bool(pairs) and all(got.get(l) == r for l, r in pairs)
    return (ok, full if ok else 0.0, bool(ok))


def grade_paper(paper, answers):
    """整卷判分。返回 (score, full_auto, detail, needs_grade)。

    full_auto 只统计可自动判分的题（简答/图片另需人工批），
    所以「提交后立即显示分数」显示的是客观题得分，界面必须写清楚口径。
    """
    answers = answers if isinstance(answers, dict) else {}
    detail, score, full_auto, needs = {}, 0.0, 0.0, False
    for q in (paper.get("questions") or []):
        qid = str(q.get("id") or "")
        if not qid:
            continue
        if str(q.get("type") or "") in ("desc", "table"):
            continue                      # 说明块/表格题不判分、不进成绩明细
        subs = q.get("subQuestions") or []
        if isinstance(subs, list) and subs:
            sub_results, got, full, sub_needs = _grade_with_subs(q, answers.get(qid))
            agg_correct = None if sub_needs else all(x.get("correct") is True for x in sub_results)
            detail[qid] = {"correct": agg_correct, "got": got,
                           "answer": answers.get(qid), "subs": sub_results}
            full_auto += full
            score += got
            if sub_needs:
                needs = True
            continue
        ok, got, correct = grade_question(q, answers.get(qid))
        # 保留学生原始作答：教师端「提交与成绩」要做逐题选项分布分析。
        # 老提交没有这个字段，统计端会自动跳过，不影响历史成绩。
        detail[qid] = {"correct": correct, "got": got, "answer": answers.get(qid)}
        if correct is None:
            needs = True
            continue
        full_auto += float(q.get("score") or 0)
        score += got
    return (round(score, 2), round(full_auto, 2), detail, needs)


def _paper_full(paper):
    """试卷满分：有小题的父题按各小题分数之和计（父题自身 score 不再另算），
    避免父题 score + 小题 score 双重累加导致满分虚高。"""
    total = 0.0
    for q in (paper.get("questions") or []):
        if str(q.get("type") or "") in ("desc", "table"):
            continue
        subs = q.get("subQuestions") or []
        if isinstance(subs, list) and subs:
            total += sum(float(x.get("score") or 0) for x in subs if isinstance(x, dict))
        else:
            total += float(q.get("score") or 0)
    return round(total, 2)


def _question_score(q):
    """单题分值：有小题时按小题分数之和，避免父题 score 重复计分。"""
    if not isinstance(q, dict):
        return 0.0
    subs = q.get("subQuestions") or []
    if isinstance(subs, list) and subs:
        return round(sum(float(x.get("score") or 0) for x in subs if isinstance(x, dict)), 2)
    return float(q.get("score") or 0)


def _canonical_quiz_file_url(u):
    """把历史测试污染过的协作取图 URL 还原成学生/教师通用文件 URL。"""
    s = str(u or "")
    if not s.startswith("/api/v2/quiz/teacher/assigned-file"):
        return s
    q = s.split("?", 1)[1] if "?" in s else ""
    keep = []
    for part in q.split("&"):
        if not part:
            continue
        if part.split("=", 1)[0] in ("owner", "pub", "task"):
            continue
        keep.append(part)
    return "/api/v2/quiz/file" + ("?" + "&".join(keep) if keep else "")


def _canonicalize_submission_urls(obj):
    if isinstance(obj, dict):
        for k, v in list(obj.items()):
            if k == "url" and isinstance(v, str):
                obj[k] = _canonical_quiz_file_url(v)
            else:
                _canonicalize_submission_urls(v)
    elif isinstance(obj, list):
        for v in obj:
            _canonicalize_submission_urls(v)


class QuizStore(object):
    """每个教师账号一个实例（由 WorkspaceProxy 懒加载），路径 <工作区>/quiz.json。"""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {"papers": {}, "publishes": {}, "submissions": [],
                     "bank": {}, "seq": 0}   # bank = 试题库（2.0.38+）
        self._load()

    # ---------------------------------------------------------------- 落盘
    def _load(self):
        self._locked = False
        try:
            import enc_ctx as ENC
            d = ENC.read_json_file(self.path, domain="json")
            if isinstance(d, dict):
                self.data = {
                    "papers": d.get("papers") if isinstance(d.get("papers"), dict) else {},
                    "publishes": d.get("publishes") if isinstance(d.get("publishes"), dict) else {},
                    "submissions": d.get("submissions") if isinstance(d.get("submissions"), list) else [],
                    "bank": d.get("bank") if isinstance(d.get("bank"), dict) else {},
                    "seq": int(d.get("seq") or 0),
                }
        except FileNotFoundError:
            return
        except Exception:
            # 密文未解锁 / 文件坏了都不能让服务起不来：标记锁定，
            # FEK 到位后回调重新装载；解锁前拒绝写，避免抹掉真实题库。
            try:
                self._locked = bool(ENC.is_encrypted_path(self.path))
            except Exception:
                self._locked = False

    def _save(self):
        import enc_ctx as ENC
        # 2026-12-28：_locked 按「磁盘文件是否密文」动态校正。
        # 未启用文件加密的账号（如 teacher-test01/t14）其 quiz.json 是明文，
        # 实例却可能因全局 ENC.available() 误标 _locked=True，导致分享/删除时
        # 误报「数据密钥不可用」，而数据其实已可正常写入。
        if getattr(self, "_locked", False) and not ENC.is_encrypted_path(self.path):
            self._locked = False
        if getattr(self, "_locked", False):
            if not ENC.get_fek():
                raise ENC.NoFekError("数据密钥不可用（请重新登录后再保存）")
            self._load()
            self._locked = False
        ENC.write_json_file(self.path, self.data, domain="json")

    def _next(self, prefix):
        self.data["seq"] = int(self.data.get("seq") or 0) + 1
        return "%s%d" % (prefix, self.data["seq"])

    def snapshot(self):
        with self.lock:
            if "bank" not in self.data:
                self.data["bank"] = {}
            return json.loads(json.dumps(self.data, ensure_ascii=False))

    def restore(self, data):
        """全量备份恢复：只认结构完整的段，坏数据一律不覆盖本机。"""
        if not isinstance(data, dict):
            return 0
        with self.lock:
            papers = data.get("papers") if isinstance(data.get("papers"), dict) else None
            publishes = data.get("publishes") if isinstance(data.get("publishes"), dict) else None
            subs = data.get("submissions") if isinstance(data.get("submissions"), list) else None
            if papers is None or publishes is None or subs is None:
                return 0
            self.data = {"papers": papers, "publishes": publishes,
                         "submissions": subs,
                         "bank": data.get("bank") if isinstance(data.get("bank"), dict) else {},
                         "seq": int(data.get("seq") or 0)}
            self._save()
            return len(papers) + len(publishes) + len(subs)

    # ---------------------------------------------------------------- 试卷
    def papers(self):
        with self.lock:
            out = []
            for v in self.data["papers"].values():
                d = dict(v)
                # 旧数据 total 可能按「父题自身 score」固化（漏算小题），
                # 读取时按当前规则动态重算，避免显示的分与小题之和不一致。
                d["total"] = _paper_full(d)
                out.append(d)
            return out

    def paper(self, pid):
        with self.lock:
            p = self.data["papers"].get(str(pid))
            if not p:
                return None
            d = dict(p)
            # 动态重算满分：有小题父题按小题之和计（兼容旧固化 total）。
            d["total"] = _paper_full(d)
            return d

    def save_paper(self, raw):
        """新建 / 更新试卷。题目字段在服务端洗一遍，不接受客户端塞奇怪结构。"""
        if not isinstance(raw, dict):
            return None
        qs = []
        for i, q in enumerate(raw.get("questions") or []):
            if not isinstance(q, dict):
                continue
            t = str(q.get("type") or "single")
            if t not in TYPES:
                t = "single"
            opts = []
            for o in (q.get("options") or []):
                if isinstance(o, dict):
                    one = {"key": str(o.get("key") or ""), "text": str(o.get("text") or "")}
                    # 选项图片（2.0.38+）：dataURL 或站点 URL，题干同理。
                    # 超长的一律丢掉，避免一份卷子把 quiz.json 撑到几十 MB。
                    if o.get("image") and len(str(o["image"])) <= MAX_IMAGE_CHARS:
                        one["image"] = str(o["image"])
                    opts.append(one)
                else:
                    opts.append({"key": str(o), "text": str(o)})
            pairs = []
            for p in (q.get("pairs") or []):
                if isinstance(p, dict):
                    pairs.append({"l": str(p.get("l") or ""), "r": str(p.get("r") or "")})
            # 网页设计题：模板 + 素材（文件实体在 quiz_files/web/，这里只存 URL 清单）
            web_template = q.get("web_template") if isinstance(q.get("web_template"), dict) else {}
            web_materials = q.get("web_materials") if isinstance(q.get("web_materials"), list) else []
            try:
                sc = float(q.get("score") or 0)
            except Exception:
                sc = 0.0
            if t == "desc":
                sc = 0.0
            one = {
                "id": str(q.get("id") or ("q%d" % (i + 1))),
                "qno": q.get("qno") if isinstance(q.get("qno"), int) else None,
                "section": str(q.get("section") or ""),
                "type": t, "title": str(q.get("title") or ""),
                "score": max(0.0, sc), "options": opts, "pairs": pairs,
                "answer": q.get("answer"), "accept": q.get("accept") or [],
                "blanks": [str(v) for v in (q.get("blanks") or []) if v is not None],
                "blank_alts": [str(v) for v in (q.get("blank_alts") or []) if v is not None],
                "hint": str(q.get("hint") or ""),
                # 答案解析：教师填写，学生只在「显示答案 + 开放解析」时看到
                "analysis": str(q.get("analysis") or ""),
            }
            if t == "web":
                one["web_template"] = {k: str(web_template.get(k) or "")
                                       for k in ("name", "url", "path") if web_template.get(k)}
                one["web_materials"] = [{
                    k: str(x.get(k) or "") for k in ("name", "url", "path", "type") if x.get(k)
                } for x in web_materials if isinstance(x, dict) and x.get("url")][:80]
            if q.get("title_image") and len(str(q["title_image"])) <= MAX_IMAGE_CHARS:
                one["title_image"] = str(q["title_image"])
            # 参考答案图片（教师上传的手写解答等）
            if q.get("answer_image") and len(str(q["answer_image"])) <= MAX_IMAGE_CHARS:
                one["answer_image"] = str(q["answer_image"])
            if t == "table":
                one["rows"] = [[str(c) for c in (r or [])]
                               for r in (q.get("rows") or []) if isinstance(r, list)]
                one["score"] = 0.0
            # 同一题内的小题（题干里的 (1)(2)(3)）
            subs = q.get("subQuestions") or []
            if isinstance(subs, list) and subs:
                # 父题分数 = 各小题分数之和（不重复累计父题自身 score）
                one["score"] = round(sum(float(x.get("score") or 0)
                                         for x in subs if isinstance(x, dict)), 2)
                one["subQuestions"] = [{
                    "no": int(x.get("no") or (k + 1)),
                    "type": str(x.get("type") or "single"),
                    "text": str(x.get("text") or ""),
                    "score": float(x.get("score") or 0),
                    "answer": str(x.get("answer") or ""),
                    "analysis": str(x.get("analysis") or ""),
                    "answer_image": str(x.get("answer_image") or "")[:200000],
                    "accept": [str(v) for v in (x.get("accept") or []) if str(v)],
                    "options": [{"key": str(o.get("key") or ""), "text": str(o.get("text") or "")}
                                for o in (x.get("options") or []) if isinstance(o, dict)],
                    "imgs": [int(v) for v in (x.get("imgs") or []) if str(v).isdigit()],
                    # 小题是否含 ①②③ 嵌套子项（导入时提示用）
                    "nested": bool(x.get("nested")),
                    "blanks": [str(v) for v in (x.get("blanks") or []) if v is not None],
                    "blank_alts": [str(v) for v in (x.get("blank_alts") or []) if v is not None],
                } for k, x in enumerate(subs) if isinstance(x, dict)]
            # 图片按原位置留在题干/选项文本里，images 是占位符对应的图片池
            imgs = q.get("images") or []
            if isinstance(imgs, list):
                one["images"] = [str(u) for u in imgs if str(u).startswith(("data:image/", "http"))][:40]
            qs.append(one)
        with self.lock:
            pid = str(raw.get("id") or "").strip()
            old = self.data["papers"].get(pid) if pid else None
            if not pid:
                pid = self._next("paper")
            p = {
                "id": pid,
                "title": str(raw.get("title") or "未命名试卷").strip() or "未命名试卷",
                "course": str(raw.get("course") or "").strip(),
                "desc": str(raw.get("desc") or "").strip(),
                "file_limit_mb": max(1, min(50, int(raw.get("file_limit_mb") or 50))),
                "no_mode": "source" if str(raw.get("no_mode") or "") == "source" else "section",
                "groups": [{"name": str(g.get("name") or "")}
                           for g in (raw.get("groups") or [])
                           if isinstance(g, dict) and str(g.get("name") or "").strip()],
                "questions": qs,
                "total": _paper_full({"questions": qs}),
                "created_at": (old or {}).get("created_at") or now_str(),
                "updated_at": now_str(),
            }
            self.data["papers"][pid] = p
            self._save()
            return dict(p)

    def delete_paper(self, pid):
        pid = str(pid)
        with self.lock:
            if pid not in self.data["papers"]:
                return False
            del self.data["papers"][pid]
            # 已发布的记录 / 已交的答卷保留（历史成绩不能因为删了试卷就消失）
            self._save()
            return True

    # ---------------------------------------------------------------- 试题库
    def bank_list(self):
        """试题库全部题目（教师端列表 / 组卷选择器用）。"""
        with self.lock:
            out = [dict(v) for v in (self.data.get("bank") or {}).values()]
        out.sort(key=lambda q: str(q.get("updated_at") or ""), reverse=True)
        return out

    def bank_add(self, questions):
        """把若干题目加入试题库。同 id 覆盖（重新导入同一份卷子不会刷出一堆重复），
        没有 id 的按内容生成稳定 id。返回 (新增, 覆盖)。"""
        if not isinstance(questions, list):
            return 0, 0
        added = updated = 0
        with self.lock:
            bank = self.data.setdefault("bank", {})
            for i, raw in enumerate(questions):
                if not isinstance(raw, dict):
                    continue
                q = json.loads(json.dumps(raw, ensure_ascii=False))
                qid = str(q.get("id") or "").strip()
                if not qid:
                    qid = "b" + hashlib.sha1(
                        json.dumps(q, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    ).hexdigest()[:12]
                q["id"] = "bk_" + qid.replace("bk_", "")
                q.setdefault("type", "single")
                if q["type"] not in TYPES:
                    q["type"] = "single"
                try:
                    q["score"] = max(0.0, float(q.get("score") or 0))
                except Exception:
                    q["score"] = 0.0
                q.setdefault("title", "")
                q.setdefault("options", [])
                q.setdefault("pairs", [])
                q.setdefault("accept", [])
                q.setdefault("answer", "")
                q["updated_at"] = now_str()
                if q["id"] in bank:
                    updated += 1
                else:
                    added += 1
                bank[q["id"]] = q
            self._save()
        return added, updated

    def bank_delete(self, qid):
        qid = str(qid)
        with self.lock:
            bank = self.data.setdefault("bank", {})
            if qid not in bank:
                return False
            del bank[qid]
            self._save()
            return True

    def bank_pick(self, ids):
        """按 id 取题目用于组卷；顺序按传入 ids 保持，缺的自动跳过。"""
        with self.lock:
            bank = self.data.get("bank") or {}
            out = []
            for i, qid in enumerate(ids or []):
                q = bank.get(str(qid))
                if not q:
                    continue
                d = json.loads(json.dumps(q, ensure_ascii=False))
                d["id"] = "q%d_%d" % (i + 1, int(time.time() * 1000) % 100000)
                d.pop("updated_at", None)
                out.append(d)
            return out

    # ---------------------------------------------------------------- 发布
    def publishes(self):
        with self.lock:
            return [dict(v) for v in self.data["publishes"].values()]

    def publish(self, pid):
        with self.lock:
            p = self.data["publishes"].get(str(pid))
            return dict(p) if p else None

    @staticmethod
    def _clean_publish(raw, old=None):
        old = old or {}
        def _flag(k, default=False):
            v = raw.get(k, old.get(k, default))
            return bool(v) if not isinstance(v, str) else v.strip().lower() in ("1", "true", "yes", "on")
        try:
            mx = int(raw.get("max_attempts", old.get("max_attempts", 1)) or 1)
        except Exception:
            mx = 1
        mx = max(1, min(20, mx))
        classes = []
        for c in (raw.get("class_ids") or old.get("class_ids") or []):
            try:
                classes.append(int(c))
            except Exception:
                pass
        return {
            "paper_id": str(raw.get("paper_id") or old.get("paper_id") or ""),
            "title": str(raw.get("title") or old.get("title") or "未命名测验").strip(),
            "course": str(raw.get("course") or old.get("course") or "").strip(),
            "class_ids": classes,
            "open_at": str(raw.get("open_at") or old.get("open_at") or "").strip(),
            "close_at": str(raw.get("close_at") or old.get("close_at") or "").strip(),
            "max_attempts": mx,
            "allow_multiple": _flag("allow_multiple", False),
            "show_answer": _flag("show_answer", False),
            "show_score": _flag("show_score", False),
            # 答案解析（2.0.38+）：只有同时开放「显示答案」才有意义，
            # 关闭时回执里连 analysis 字段都不下发。
            "show_analysis": _flag("show_analysis", False),
            # 提交后是否允许继续查看试卷（默认否：单次/多次达上限后锁定试卷）
            "allow_review": _flag("allow_review", False),
            # 学生试卷乱序（2.1.42+）：none=原顺序 / within_type=按题型内打乱 / all=全卷打乱。
            # 每位学生用自己的 seed，顺序彼此不同但同一份答卷内稳定。
            "shuffle": str(raw.get("shuffle", old.get("shuffle", "none")) or "none").strip(),
            "status": str(raw.get("status") or old.get("status") or "published"),
            # 大屏窗口名：一次发布固定绑一个窗口，SSE 只刷新这一个窗口，避免错配
            "window": str(raw.get("window") or old.get("window") or "").strip()
                      or ("测验：" + str(raw.get("title") or old.get("title") or "未命名测验")),
            # 2026-12-23：重新发布 / 停止提交 / 恢复发布复用 publish/save，
            # 以前 _clean_publish 只重建固定字段，把 grade_assign（批改任务、
            # 分工、缺考名单）整个抹掉，导致老师误以为「已批改成绩全丢了」。
            # 已有批改配置时一律原样保留，绝不允许配置表单覆盖（批改单独走
            # grade-assign/save，且仅在考试时间结束后开放）。
            "grade_assign": old.get("grade_assign") if isinstance(old.get("grade_assign"), dict) else {},
            # 2026-12-24：补考学生名单（大屏只显示这些人的提交状态），
            # 重新发布 / 停止提交 / 恢复发布复用 publish/save 时必须原样保留。
            "makeup": old.get("makeup") if isinstance(old.get("makeup"), dict) else {},
            "created_at": old.get("created_at") or now_str(),
            "updated_at": now_str(),
        }

    def save_publish(self, raw):
        if not isinstance(raw, dict):
            return None
        with self.lock:
            pid = str(raw.get("id") or "").strip()
            old = self.data["publishes"].get(pid) if pid else None
            if not pid:
                pid = self._next("pub")
            p = self._clean_publish(raw, old)
            p["id"] = pid
            self.data["publishes"][pid] = p
            self._save()
            return dict(p)

    def set_makeup(self, pid, students):
        """保存/清除补考名单（供大屏只显示这些学生的提交状态）。students 为空表示结束监控。"""
        with self.lock:
            p = self.data["publishes"].get(str(pid))
            if not p:
                return None
            lst = []
            for x in (students or []):
                if not isinstance(x, dict):
                    continue
                d = {k: str(x.get(k) or "").strip()
                     for k in ("id", "no", "student_no", "name", "class", "class_id")}
                if d["id"] or d["no"] or d["name"]:
                    lst.append(d)
            p["makeup"] = {"students": lst, "at": now_str()} if lst else {}
            self._save()
            return dict(p)

    @staticmethod
    def _sub_stu_key(r):
        """批改分配按学生跟踪：优先学号，其次内部 ID / 姓名。"""
        return str(r.get("student_no") or r.get("student_id") or r.get("name") or "").strip()

    @staticmethod
    def _makeup_keys(pub):
        """本次发布的补考名单匹配键（学号 / 内部 ID / 考号 / 姓名）。"""
        mk = ((pub or {}).get("makeup") or {}).get("students") or []
        keys = set()
        for x in mk:
            if not isinstance(x, dict):
                continue
            for k in ("student_no", "id", "no", "name"):
                v = str(x.get(k) or "").strip()
                if v:
                    keys.add(v)
        return keys

    @classmethod
    def _row_is_makeup(cls, pub, r):
        keys = cls._makeup_keys(pub)
        if not keys or not isinstance(r, dict):
            return False
        for k in ("student_no", "student_id", "name", "exam_no", "candidate_no"):
            v = str(r.get(k) or "").strip()
            if v and v in keys:
                return True
        return cls._sub_stu_key(r) in keys

    def _filter_task_classes(self, pub, task, rows):
        """按班级筛答卷；虚拟班 __makeup__ 匹配本次发布的补考名单。"""
        classes = [str(x) for x in (task.get("class_ids") or [])]
        if not classes:
            return rows
        normal = [c for c in classes if c != "__makeup__"]
        mk = "__makeup__" in classes
        out = []
        for r in rows:
            ok = (str(r.get("class_id")) in normal) if normal else False
            if mk and self._row_is_makeup(pub, r):
                ok = True
            if ok:
                out.append(r)
        return out

    def _task_student_keys(self, pid, task, rows=None):
        """取任务冻结的学生集合：显式 student_ids + 现存 row_ids 反查。

        传入 rows 时复用调用方已深拷贝的答卷列表，避免每个任务重复深拷贝全量答卷。
        """
        keys = set()
        sids = task.get("student_ids")
        if isinstance(sids, list):
            keys.update(str(x).strip() for x in sids if str(x).strip())
        rids = task.get("row_ids")
        if isinstance(rids, list) and rids:
            byid = {str(x.get("id")): x for x in (rows if rows is not None else self.submissions(pid))}
            for rid in rids:
                r = byid.get(str(rid))
                if r:
                    k = self._sub_stu_key(r)
                    if k:
                        keys.add(k)
        return keys

    def delete_student_submissions(self, pid, student_ids):
        """2026-12-23 补考：删除指定学生在某次发布下的全部提交与批改记录。

        返回被删记录列表（供调用方同步清草稿 / 归档 / 大屏副本）。
        用 student_id 或 student_no 双重匹配，兼容历史记录里 id 字段不一致。
        """
        pid = str(pid or "")
        keys = set()
        for x in (student_ids or []):
            k = str(x or "").strip()
            if k:
                keys.add(k)
        if not keys or not pid:
            return []
        removed = []
        with self.lock:
            keep, drop = [], []
            for r in self.data.get("submissions") or []:
                if str(r.get("publish_id") or "") != pid:
                    keep.append(r); continue
                sid = str(r.get("student_id") or "").strip()
                sno = str(r.get("student_no") or "").strip()
                if sid in keys or sno in keys:
                    drop.append(r)
                else:
                    keep.append(r)
            if not drop:
                return []
            self.data["submissions"] = keep
            # 批改任务按「学生」保留分配：剔除旧 row_ids，但保留/补写 student_ids，
            # 这样补考（或教师删除后重交）的新答卷一落库就能自动回到原批改任务。
            pub = self.data.get("publishes", {}).get(pid)
            if isinstance(pub, dict) and isinstance(pub.get("grade_assign"), dict):
                drop_keys = {self._sub_stu_key(d) for d in drop}
                drop_keys.discard("")
                drop_ids = {str(d.get("id")) for d in drop}
                for t in (pub["grade_assign"].get("tasks") or []):
                    if not isinstance(t, dict):
                        continue
                    old_keys = t.get("student_ids")
                    keys = set(str(x).strip() for x in old_keys if str(x).strip()) if isinstance(old_keys, list) else set()
                    # 只补回确实分给该任务的学生（老任务没有 student_ids 时按 row_ids 反查补建）
                    if not isinstance(old_keys, list):
                        keys |= (self._task_student_keys(pid, t) - drop_keys)
                    belonged = (bool(drop_ids.intersection(set(str(x) for x in (t.get("row_ids") or []))))
                                or bool(keys & drop_keys))
                    if isinstance(t.get("row_ids"), list):
                        t["row_ids"] = [str(x) for x in t["row_ids"] if str(x) not in drop_ids]
                    if belonged:
                        keys |= drop_keys
                    t["student_ids"] = sorted(keys)
            self._save()
            return drop

    def delete_publish(self, pid):
        pid = str(pid)
        with self.lock:
            if pid not in self.data["publishes"]:
                return False
            del self.data["publishes"][pid]
            self.data["submissions"] = [s for s in self.data["submissions"]
                                        if str(s.get("publish_id")) != pid]
            self._save()
            return True

    # ---------------------------------------------------------------- 状态
    @staticmethod
    def state(pub, now=None):
        """返回 (是否开放, 状态文案)。服务端时间为准，学生端不自己算。"""
        if str(pub.get("status") or "") == "draft":
            return False, "draft"
        if str(pub.get("status") or "") == "closed":
            return False, "closed"
        stamp = now or time.strftime("%Y-%m-%d %H:%M")
        op = str(pub.get("open_at") or "").strip()
        cl = str(pub.get("close_at") or "").strip()
        if op and stamp < op[:16]:
            return False, "before"
        if cl and stamp > cl[:16]:
            return False, "expired"
        return True, "open"

    def visible_publishes(self, class_id, now=None):
        """学生端可见：只给本班、非草稿、有试卷的发布。答案一律不在这里出现。"""
        out = []
        with self.lock:
            for p in self.data["publishes"].values():
                if int(class_id) not in [int(x) for x in (p.get("class_ids") or [])]:
                    continue
                ok, st = self.state(p, now)
                if st == "draft":
                    continue
                if not self.data["papers"].get(str(p.get("paper_id"))):
                    continue
                d = dict(p)
                d["state"] = st
                d["open"] = ok
                out.append(d)
        return out

    def paper_for_student(self, pid):
        """下发给学生的试卷：剥掉 answer / accept / score 判定细节。"""
        p = self.paper(pid)
        if not p:
            return None
        qs = []
        for q in (p.get("questions") or []):
            d = {k: q.get(k) for k in ("id", "type", "title", "options", "hint",
                                       "qno", "section", "title_image", "images",
                                       "subQuestions", "score",
                                       "web_template", "web_materials")}
            # 题干 / 选项图片不是答案，照常下发给学生端
            if q.get("title_image"):
                d["title_image"] = q["title_image"]
            # 判断题 / 连线题要给选项，但不给哪个是正确项。
            # 连线题尤其不能直接下发 pairs（那就是答案表）：
            # 只给打乱后的右项候选 + 左项列表，配对关系留在服务端判分。
            if str(q.get("type")) == "match":
                pairs = _match_pairs(q)
                d["lefts"] = [l for l, _ in pairs]
                d["choices"] = sorted(set(r for _, r in pairs))
            qs.append(d)
        for q in qs:
            if isinstance(q.get("subQuestions"), list):
                q["subQuestions"] = [{
                    k: v for k, v in sq.items() if k not in ("answer", "analysis")
                } for sq in q["subQuestions"] if isinstance(sq, dict)]
        return {"id": p["id"], "title": p["title"], "course": p.get("course", ""),
                "desc": p.get("desc", ""), "questions": qs, "total": p.get("total", 0),
                "file_limit_mb": p.get("file_limit_mb", 50),
                "no_mode": p.get("no_mode", "section"), "groups": p.get("groups", [])}

    # ---------------------------------------------------------------- 提交
    def attempt_count(self, pid, sid):
        with self.lock:
            return sum(1 for s in self.data["submissions"]
                       if str(s.get("publish_id")) == str(pid)
                       and str(s.get("student_id")) == str(sid))

    def add_submission(self, pub, paper, who, answers, now=None):
        """服务端判分后落库。返回 (记录, 错误文案)。"""
        pid = str(pub.get("id") or "")
        sid = str(who.get("student_id") or "")
        with self.lock:
            ok, st = self.state(pub, now)
            if not ok:
                return None, {"before": "测验还没到开放时间",
                              "expired": "测验已截止", "closed": "测验已关闭",
                              "draft": "测验尚未发布"}.get(st, "当前不可提交")
            n = self.attempt_count(pid, sid)
            limit = int(pub.get("max_attempts") or 1)
            allow = bool(pub.get("allow_multiple"))
            if not allow and n >= 1:
                return None, "本测验只允许提交一次"
            if n >= limit:
                return None, "已达到提交次数上限（%d 次）" % limit
            score, full_auto, detail, needs = grade_paper(paper, answers)
            full = _paper_full(paper)
            rec = {
                "id": self._next("sub"),
                "publish_id": pid, "paper_id": str(paper.get("id") or ""),
                "window": str(pub.get("window") or ""),
                "student_id": sid,
                "student_no": str(who.get("student_no") or ""),
                "name": str(who.get("name") or ""),
                "class_id": who.get("class_id"),
                "class_name": str(who.get("class_name") or ""),
                "answers": answers if isinstance(answers, dict) else {},
                "detail": detail,
                "score": score, "auto_full": full_auto, "full": full,
                "needs_grade": needs, "graded": not needs,
                "attempt": n + 1,
                "submitted_at": now_str(),
            }
            self.data["submissions"].append(rec)
            # 2026-12-23：学生重交 / 补考后换新 sub_id，把批改任务里该生名下的
            # row_ids 指向最新答卷，避免「批改页不显示刚才提交的学生文件」。
            pub_live = self.data.get("publishes", {}).get(pid)
            if isinstance(pub_live, dict) and isinstance(pub_live.get("grade_assign"), dict):
                skey = self._sub_stu_key(rec)
                byid = {str(x.get("id")): x for x in self.data.get("submissions") or []}
                touched = False
                for t in (pub_live["grade_assign"].get("tasks") or []):
                    if not isinstance(t, dict) or not isinstance(t.get("row_ids"), list):
                        continue
                    keys = self._task_student_keys(pid, t)
                    if skey not in keys:
                        continue
                    old_ids = [str(x) for x in t["row_ids"] if skey != self._sub_stu_key(byid.get(str(x), {}))]
                    t["row_ids"] = old_ids + [str(rec.get("id"))]
                    sids = t.get("student_ids")
                    sids = set(str(x).strip() for x in sids if str(x).strip()) if isinstance(sids, list) else keys
                    if skey:
                        sids.add(skey)
                    t["student_ids"] = sorted(sids)
                    touched = True
                if touched:
                    pub_live["grade_assign"]["enabled"] = True
            self._save()
            return dict(rec), None

    def update_submission(self, sub_id, **kw):
        """提交后补写附件清单（文件题落盘时要先拿到服务端生成的提交号）。"""
        with self.lock:
            for rec in self.data["submissions"]:
                if str(rec.get("id")) == str(sub_id):
                    rec.update(kw or {})
                    self._save()
                    return dict(rec)
        return None

    def delete_submission(self, sub_id):
        """删除一条学生提交（教师后台删除后学生可重新提交）。返回被删记录副本或 None。"""
        with self.lock:
            for i, rec in enumerate(self.data["submissions"]):
                if str(rec.get("id")) == str(sub_id):
                    out = dict(rec)
                    self.data["submissions"].pop(i)
                    self._save()
                    return out
        return None

    def submissions(self, pid=None, class_id=None):
        with self.lock:
            out = []
            for s in self.data["submissions"]:
                if pid and str(s.get("publish_id")) != str(pid):
                    continue
                if class_id is not None and str(s.get("class_id")) != str(class_id):
                    continue
                row = copy.deepcopy(s)
                _canonicalize_submission_urls(row)
                out.append(row)
            return out

    def latest_per_person(self, rows):
        """统一口径：同一次发布同一名学生只留最后一次提交。"""
        idx = {}
        for s in rows:
            key = str(s.get("student_no") or s.get("student_id") or s.get("name") or "")
            old = idx.get(key)
            if not old or str(s.get("submitted_at") or "") >= str(old.get("submitted_at") or ""):
                idx[key] = s
        return list(idx.values())

    def board(self, act_submissions=None):
        """大屏实时看板：按窗口分组的「谁交了」。

        act_submissions 是学习单的提交（按钮名 → 窗口），与测验提交**同一份口径**
        （同一窗口 + 同一学号只留最新一条），所以大屏、测验页、成绩页不会各算各的。
        返回 {windows:{窗口:[{name,no,at,from}]}, total, quiz_total}。
        """
        wins, quiz_total = {}, 0
        with self.lock:
            for s in self.data["submissions"]:
                w = str(s.get("window") or "测验")
                # 2026-12-18：把这条答卷里的文件（含网页题渲染图 / HTML）整理出来，
                # 大屏作品墙据此显示真实渲染图，点开直接看作品，而不是通用文档图标。
                qfiles = []
                for v in (s.get("answers") or {}).values():
                    if not isinstance(v, dict):
                        continue
                    web = str(v.get("type")) == "web_files"
                    for f in (v.get("files") or []):
                        if not isinstance(f, dict) or not f.get("url"):
                            continue
                        if f in qfiles:
                            continue
                        # 网页题素材随答卷保存，只用于点网页时映射相对路径；
                        # 大屏作品墙不把它们当独立作品显示（隐藏标记）。
                        # 2026-12-21 23:30：服务端最后一道闸门。网页题只把
                        # 真正的作品（HTML/预览图）给大屏；题目素材一律隐藏，
                        # 即使老前端没强刷、即使 source 标记丢失也不再「2 变一堆」。
                        nm = str(f.get("name") or "").split("/")[-1] or "文件"
                        src = str(f.get("source") or "")
                        hidden = bool(src == "material" or f.get("hidden"))
                        if web:
                            if hidden or src == "material":
                                continue
                            _stem, _ext = os.path.splitext(nm)
                            if _stem.isdigit() and _ext:
                                continue
                            # 2026-12-23：网页题只把真正的作品（网页作品.html + 网页预览.png）
                            # 给大屏；历史答卷里未标 source=material 的下发素材（附件3.png…）
                            # 也一并隐藏，避免作品墙被同一学生的 10 张素材刷屏。
                            _real = bool(f.get("preview")) or nm.lower() in (
                                "网页作品.html", "网页预览.png", "网页源码.html")
                            # 2026-12-23 21:10：历史素材不能整条丢弃——学生 HTML 里
                            # 引用 6.png，而答卷存的是「附件6.png」，预览时必须能查到它。
                            # 这里保留 hidden=True 供前端映射，作品墙/明细表/归档仍按
                            # hidden 过滤，不会把素材刷成独立作品卡片。
                            if not _real or not (f.get("preview") or nm.lower().endswith(('.html', '.htm', '.png'))):
                                hidden = True
                        qfiles.append({"url": f.get("url"),
                                       "name": nm,
                                       "preview": bool(f.get("preview")),
                                       "hidden": hidden})
                    if v.get("url"):
                        # 顶层 url 通常就是预览图，files 里已有一份；别再推一张
                        # 名字叫「文件」的重复卡，老前端不会去重时会多出来一个。
                        if not any(str(x.get("url") or "") == str(v.get("url") or "")
                                   for x in qfiles):
                            qfiles.append({"url": v["url"],
                                           "name": str(v.get("name") or "").split("/")[-1] or "文件"})
                wins.setdefault(w, []).append({
                    "name": s.get("name") or "", "no": str(s.get("student_no") or ""),
                    "at": s.get("submitted_at") or "", "from": "quiz", "task": "",
                    # 大屏单条删除：精确定位这条测验提交 + 它所属的发布
                    "sub_id": str(s.get("id") or ""),
                    "pub_id": str(s.get("publish_id") or ""),
                    # 图片上传题落盘后答案里带 url；窗口「含文件」统计用它
                    "has_file": bool(qfiles),
                    "files": qfiles,
                })
                quiz_total += 1
        for s in (act_submissions or []):
            if not isinstance(s, dict):
                continue
            w = str(s.get("按钮") or s.get("button") or "").strip()
            w = " ".join(w.split())
            if not w or w == "整页提交":
                continue
            d = s.get("data") if isinstance(s.get("data"), dict) else s
            wins.setdefault(w, []).append({
                "name": str(d.get("姓名") or d.get("name") or ""),
                "no": str(d.get("学号") or d.get("student_no") or d.get("sid") or ""),
                "at": str(s.get("submitted_at") or d.get("submitted_at") or ""),
                "from": "sheet",
                # 模拟/测试提交：大屏单独成窗、按 🧪 标记展示，不被按班过滤掉
                # （学号 TEST 开头也算，兼容没有 _test 标记的老数据）
                "test": bool(s.get("test") or d.get("_test") or w == "测试提交"
                             or str(d.get("学号") or d.get("student_no") or "")
                             .strip().upper().startswith("TEST")),
                # 来源任务号：大屏「清空」要按窗口反查该清哪个 act_task，
                # 否则只清当前任务、别的任务同名窗口的数据会一直留着。
                "task": str(s.get("task") or ""),
                "has_file": bool(s.get("has_file") or d.get("attachment")
                                 or d.get("_files") or d.get("file")),
                "files": s.get("files") or [],
            })
        out = {}
        for w, rows in wins.items():
            idx = {}
            for r in rows:
                k = r.get("no") or r.get("name")
                if not k:
                    continue
                old = idx.get(k)
                if not old or str(r.get("at") or "") >= str(old.get("at") or ""):
                    idx[k] = r
            out[w] = sorted(idx.values(), key=lambda x: str(x.get("at") or ""))
        return {"windows": out, "total": sum(len(v) for v in out.values()),
                "quiz_total": quiz_total}

    def stats(self, pid, class_id=None, roster=None):
        """一次测验的统计（测验页 / 成绩页导入 / 大屏计数共用这一个口径）。

        roster = {class_id: 应考人数}，由 API 层从 STORE 传入。
        分数取每人最后一次提交的客观题得分；含人工批阅题时标 needs_grade。
        """
        roster = roster or {}
        pub = self.publish(pid)
        paper = self.paper((pub or {}).get("paper_id"))
        rows = self.latest_per_person(self.submissions(pid, class_id))
        mk_list = ((pub or {}).get("makeup") or {}).get("students") or []
        mk_keys = self._makeup_keys(pub)
        for s in rows:
            s["makeup"] = bool(mk_keys and self._row_is_makeup(pub, s))
        by_cls = {}
        for s in rows:
            cid = str(s.get("class_id") or "")
            b = by_cls.setdefault(cid, {"class_id": s.get("class_id"),
                                        "class_name": s.get("class_name") or "未分班",
                                        "submitted": 0, "scores": [], "attempts": 0,
                                        "needs_grade": 0})
            b["submitted"] += 1
            if s.get("score") is not None:
                b["scores"].append(float(s.get("score") or 0))
            if s.get("needs_grade"):
                b["needs_grade"] += 1
        # 没交过的班也要出现在表里（0 人 / 0 分），否则按班对比会漏班
        for cid in [str(x) for x in (pub or {}).get("class_ids", [])]:
            if class_id is not None and str(class_id) != cid:
                continue
            by_cls.setdefault(cid, {"class_id": cid, "class_name": "",
                                    "submitted": 0, "scores": [], "attempts": 0,
                                    "needs_grade": 0})
        classes = []
        for cid, b in by_cls.items():
            sc = b["scores"]
            full = float((paper or {}).get("total") or 0)
            b["roster"] = int(roster.get(cid, 0) or 0)
            b["avg"] = round(sum(sc) / len(sc), 2) if sc else 0
            b["max"] = round(max(sc), 2) if sc else 0
            b["min"] = round(min(sc), 2) if sc else 0
            b["pass"] = round(100.0 * sum(1 for x in sc if full > 0 and x >= full * 0.6) / len(sc), 1) if sc else 0
            b["rate"] = round(100.0 * b["submitted"] / b["roster"], 1) if b["roster"] else 0
            b["full"] = full
            classes.append(b)
        classes.sort(key=lambda x: str(x.get("class_name") or x.get("class_id") or ""))
        all_sc = [x for b in classes for x in b["scores"]]
        # 2026-12-24：补考班作为独立虚拟班列在班级汇总里，方便只盯补考成绩并单独导出；
        # 不并入全量平均/最高/最低，避免和原班重复计算。
        if mk_list and class_id in (None, "__makeup__"):
            mk_rows = [s for s in rows if s.get("makeup")]
            mk_sc = [float(s.get("score") or 0) for s in mk_rows if s.get("score") is not None]
            full = float((paper or {}).get("total") or 0)
            classes.append({"class_id": "__makeup__", "class_name": "补考班",
                            "roster": len(mk_list), "submitted": len(mk_rows),
                            "rate": round(100.0 * len(mk_rows) / len(mk_list), 1) if mk_list else 0,
                            "avg": round(sum(mk_sc) / len(mk_sc), 2) if mk_sc else 0,
                            "max": round(max(mk_sc), 2) if mk_sc else 0,
                            "min": round(min(mk_sc), 2) if mk_sc else 0,
                            "pass": round(100.0 * sum(1 for x in mk_sc if full > 0 and x >= full * 0.6) / len(mk_sc), 1) if mk_sc else 0,
                            "needs_grade": sum(1 for s in mk_rows if s.get("needs_grade")),
                            "full": full, "scores": mk_sc, "attempts": 0})
        # 逐题正确率：同一份 detail，不另算
        qstat = {}
        qs = (paper or {}).get("questions") or []
        for q in qs:
            # 题目说明 / 表格块不计分、不作答，不进逐题分析
            if str(q.get("type") or "") in ("desc", "table"):
                continue
            qid = str(q.get("id") or "")
            qtype = str(q.get("type") or "")
            qsubs = q.get("subQuestions") or []
            qscore = _question_score(q)
            details = [((s.get("detail") or {}).get(qid) or {}) for s in rows
                       if isinstance(s.get("detail"), dict)]
            vals = [d.get("correct") for d in details]
            vals = [v for v in vals if v is not None]
            # 2026-12-18：逐题作答示例必须逐条可读；含小题的父题改由 subQuestions 逐题展示。
            ans_vals = [((s.get("detail") or {}).get(qid) or {}).get("answer")
                        for s in rows if isinstance(s.get("detail"), dict)]
            ans_vals = [v for v in ans_vals if v is not None and v != ""]
            if qsubs:
                ans_vals = []
            # 逐题选项分布（问卷星式分析）：按学生原始答案归到选项标签
            opts = _question_options(q)
            opt_counts = []
            for label, text in opts:
                aliases = _option_aliases(label, text)
                n = 0
                for a in ans_vals:
                    given = _as_set(a) if str(q.get("type") or "") == "multiple" else {_answer_option(qtype, a)}
                    if given & aliases:
                        n += 1
                opt_counts.append({"label": label, "text": text, "count": n,
                                   "pct": round(100.0 * n / len(ans_vals), 1) if ans_vals else 0})
            # 正确答案（用于前端标「(答案)」）
            correct_labels = []
            ca = q.get("answer")
            ca_set = _as_set(ca) if qtype != "judge" else {_answer_option("judge", ca)}
            for label, text in opts:
                if _option_aliases(label, text) & ca_set:
                    correct_labels.append(label)
            # 文件题：把学生提交的文件名补进作答示例，便于在成绩分析里核对
            if qtype in ("file", "web"):
                for s in rows:
                    a = (s.get("answers") or {}).get(qid) or {}
                    fs = []
                    if isinstance(a, dict):
                        if isinstance(a.get("files"), list):
                            fs.extend(a["files"])
                        for sv in (a.get("_subs") or {}).values() if isinstance(a.get("_subs"), dict) else []:
                            if isinstance(sv, dict) and isinstance(sv.get("files"), list):
                                fs.extend(sv["files"])
                    for f in fs:
                        nm = f.get("name") if isinstance(f, dict) else str(f)
                        if nm:
                            ans_vals.append(nm)
            # 主观题（简答/图片/文件）：按人工给分统计，不再误报正确率 0%
            manual_stats = {}
            if qtype in ("essay", "image", "file", "web"):
                graded_list = [d for d in details if d.get("manual")]
                avg_got = round(sum(float(d.get("got") or 0) for d in graded_list) / len(graded_list), 2) if graded_list else 0.0
                manual_stats = {"manual": True, "graded": len(graded_list),
                                "submitted": len(details), "avg_got": avg_got,
                                "full": qscore,
                                "score_rate": round(100.0 * avg_got / qscore, 1) if qscore and graded_list else 0.0}
            correct_rate = round(100.0 * sum(1 for v in vals if v) / len(vals), 1) if vals else 0
            qstat[qid] = {"type": q.get("type"), "title": q.get("title"),
                          "score": qscore,
                          "right": sum(1 for v in vals if v), "answered": len(vals),
                          "rate": manual_stats.get("score_rate", correct_rate),
                          "options": opt_counts, "correct": correct_labels,
                          "answer_samples": [_sample_text(v) for v in ans_vals[:8]],
                          **manual_stats}
            if isinstance(qsubs, list) and qsubs:
                substat = []
                for sb in qsubs:
                    if not isinstance(sb, dict):
                        continue
                    no = str(sb.get("no") or "")
                    stype = str(sb.get("type") or "")
                    sfull = float(sb.get("score") or 0)
                    per = []
                    for s in rows:
                        d = s.get("detail") if isinstance(s.get("detail"), dict) else {}
                        for x in (d.get(qid, {}) or {}).get("subs") or []:
                            if str(x.get("no")) == no:
                                per.append(x); break
                    rights = sum(1 for x in per if x.get("correct") is True)
                    answered = sum(1 for x in per if x.get("correct") is not None)
                    graded_list = [x for x in per if x.get("manual") or x.get("manual_got") is not None]
                    avg_got = round(sum(float(x.get("manual_got")) for x in graded_list) / len(graded_list), 2) if graded_list else 0.0
                    # 小题也按普通题那样逐题展示选项分布 / 正确答案 / 作答示例
                    sopts = _question_options(sb)
                    svals = [x.get("answer") for x in per if x.get("answer") not in (None, "")]
                    sopt_counts = []
                    for label, text in sopts:
                        aliases = _option_aliases(label, text)
                        n = 0
                        for a in svals:
                            given = _as_set(a) if stype == "multiple" else {_answer_option(stype, a)}
                            if given & aliases:
                                n += 1
                        sopt_counts.append({"label": label, "text": text, "count": n,
                                            "pct": round(100.0 * n / len(svals), 1) if svals else 0})
                    s_answer = sb.get("answer")
                    if s_answer in (None, ""):
                        s_answer = next((x.get("right_answer") for x in per
                                         if x.get("right_answer") not in (None, "")), "")
                    s_correct_set = (_as_set(s_answer) if stype != "judge"
                                     else {_answer_option("judge", s_answer)})
                    scorrect = [label for label, text in sopts
                                if _option_aliases(label, text) & s_correct_set]
                    ssamples = [_sample_text(x.get("answer")) for x in per[:8]
                                if x.get("answer") not in (None, "")]
                    # 文件小题：detail.subs 只留文件计数，真实文件名在 answers._subs 里，补出来
                    if stype == "file":
                        for s in rows:
                            a = (s.get("answers") or {}).get(qid)
                            one = (a.get("_subs") or {}).get(no) if isinstance(a, dict) else None
                            if isinstance(one, dict) and isinstance(one.get("files"), list):
                                for f in one["files"]:
                                    nm = f.get("name") if isinstance(f, dict) else str(f)
                                    if nm:
                                        ssamples.append(str(nm)[:120])
                                    if len(ssamples) >= 8:
                                        break
                            if len(ssamples) >= 8:
                                break
                    substat.append({"no": no, "text": sb.get("text"), "title": sb.get("title"),
                                    "type": stype, "score": sb.get("score"),
                                    "right": rights, "answered": answered,
                                    "rate": round(100.0 * rights / answered, 1) if answered else 0,
                                    "graded": len(graded_list), "submitted": len(per),
                                    "avg_got": avg_got, "full": sfull,
                                    "score_rate": round(100.0 * avg_got / sfull, 1) if sfull and graded_list else 0,
                                    "options": sopt_counts, "correct": scorrect,
                                    "answer_samples": ssamples[:8]})
                qstat[qid]["subQuestions"] = substat
        return {
            "publish": pub, "paper": {"id": (paper or {}).get("id"),
                                      "title": (paper or {}).get("title"),
                                      "total": (paper or {}).get("total", 0),
                                      "no_mode": (paper or {}).get("no_mode", "section"),
                                      "questions": [
                                          {"id": str(q.get("id")), "type": q.get("type"),
                                           "title": q.get("title"), "qno": q.get("qno"),
                                           "section": q.get("section"),
                                           "score": _question_score(q),
                                           "subQuestions": [
                                               {"no": str(sb.get("no") or ""),
                                                "title": sb.get("title"), "text": sb.get("text"),
                                                "type": sb.get("type"), "score": sb.get("score")}
                                               for sb in (q.get("subQuestions") or [])
                                               if isinstance(sb, dict)]}
                                          for q in qs
                                          if str(q.get("type") or "") not in ("desc", "table")
                                      ]},
            "classes": classes,
            "makeup": {"class_id": "__makeup__", "class_name": "补考班",
                       "students": mk_list},
            "submitted": len(rows),
            "avg": round(sum(all_sc) / len(all_sc), 2) if all_sc else 0,
            "max": round(max(all_sc), 2) if all_sc else 0,
            "min": round(min(all_sc), 2) if all_sc else 0,
            "full": float((paper or {}).get("total") or 0),
            "needs_grade": sum(1 for s in rows if s.get("needs_grade")),
            "question_stats": qstat,
            "rows": rows,
        }

    def grade_submission(self, sub_id, marks, save=True):
        """人工批阅简答 / 图片上传题，marks = {qid: 得分}，服务端按题目分值封顶。"""
        sub_id = str(sub_id)
        marks = marks if isinstance(marks, dict) else {}
        with self.lock:
            rec = next((x for x in self.data["submissions"]
                        if str(x.get("id")) == sub_id), None)
            if not rec:
                return 0
            paper = self.data["papers"].get(str(rec.get("paper_id"))) or {}
            qmap = {str(q.get("id")): q for q in (paper.get("questions") or [])}
            detail = dict(rec.get("detail") or {})
            n = 0
            # 先处理顶层主观题
            for key, val in marks.items():
                key = str(key)
                if "|" in key:      # 小题批分：qid|no，留到下面按父题聚合
                    continue
                q = qmap.get(key)
                if not q or str(q.get("type")) not in ("essay", "image", "file", "web"):
                    continue
                try:
                    got = float(val)
                except Exception:
                    got = 0.0
                cap = float(q.get("score") or 0)
                detail[key] = {"correct": None, "got": max(0.0, min(got, cap)),
                               "manual": True}
                n += 1
            # 再处理主观小题 qid|no
            sub_marks = {}
            for key, val in marks.items():
                key = str(key)
                if "|" not in key:
                    continue
                qid, no = key.split("|", 1)
                sub_marks.setdefault(str(qid), {})[no] = val
            for qid, smap in sub_marks.items():
                q = qmap.get(str(qid))
                d = detail.get(str(qid)) or {}
                if not q or not isinstance(d.get("subs"), list):
                    continue
                touched = False
                for one in d["subs"]:
                    no = str(one.get("no"))
                    if no not in smap:
                        continue
                    sb = next((x for x in (q.get("subQuestions") or [])
                               if isinstance(x, dict) and str(x.get("no")) == no), None)
                    if not sb or str(sb.get("type")) not in ("essay", "image", "file", "web"):
                        continue
                    try:
                        g = float(smap[no])
                    except Exception:
                        g = 0.0
                    cap = float(sb.get("score") or 0)
                    one["manual"] = True
                    one["manual_got"] = max(0.0, min(g, cap))
                    touched = True; n += 1
                if touched:
                    _recalc_sub_parent(q, d)
                    detail[str(qid)] = d
            if not n:
                return 0
            rec["detail"] = detail
            rec["score"] = round(sum(float(d.get("got") or 0) for d in detail.values()), 2)
            # 还有没批的主观题(含主观小题)就继续标 needs_grade
            pending = False
            for q in (paper.get("questions") or []):
                qid = str(q.get("id"))
                if str(q.get("type")) in ("essay", "image", "file", "web"):
                    if not (detail.get(qid, {}) or {}).get("manual"):
                        pending = True
                for sb in (q.get("subQuestions") or []):
                    if isinstance(sb, dict) and str(sb.get("type")) in ("essay", "image", "file", "web"):
                        subs = (detail.get(qid, {}) or {}).get("subs") or []
                        one = next((x for x in subs if str(x.get("no")) == str(sb.get("no"))), None)
                        if not one or not one.get("manual"):
                            pending = True
            rec["needs_grade"] = bool(pending)
            rec["graded"] = not pending
            if save:
                self._save()
            return n

    # -------------------------------------------------------------- 批改分工
    def set_grade_assign(self, pid, cfg):
        """发布者设置批改分工（配置仍存在发布者自己的 quiz.json 里）。"""
        with self.lock:
            pubs = self.data.get("publishes") or {}
            # publishes 是按 id 索引的 dict（见 _load），不是 list —— 不能直接遍历，
            # 否则拿到的是 key 字符串，p.get() 会抛 AttributeError。
            pub = pubs.get(str(pid)) if isinstance(pubs, dict) else next(
                (p for p in pubs if isinstance(p, dict) and str(p.get("id")) == str(pid)), None)
            if not pub:
                return None
            cfg = cfg if isinstance(cfg, dict) else {}
            # 批阅方式：single=一份答卷只给一位老师；multi=可给多位老师，最后按各项分数取平均。
            mode = str(cfg.get("review_mode") or "single")
            cfg["review_mode"] = mode
            cfg["show_student"] = bool(cfg.get("show_student", True))
            # 固化每个任务当前分到的答卷 id，进度分母不随批改进度漂移。
            rows = self.latest_per_person(self.submissions(str(pub.get("id") or "")))
            rows = [r for r in rows if r.get("needs_grade")]
            old_cfg = pub.get("grade_assign") or {}
            old_tasks = {str(t.get("id")): t for t in
                         (old_cfg.get("tasks") or []) if isinstance(t, dict)}
            old_mode = str(old_cfg.get("review_mode") or "single")
            # 规则内容变了（编辑）或批阅方式变了 → 必须重算 row_ids，
            # 否则老答卷还冻结在旧规则上，单人模式下已分给别人的答卷会重复分配。
            def rule_key(task):
                return json.dumps({
                    "mode": task.get("mode"), "types": task.get("types") or [],
                    "class_ids": task.get("class_ids") or [],
                    "no_from": task.get("no_from") or "", "no_to": task.get("no_to") or "",
                    "offset": task.get("offset") or 0, "limit": task.get("limit") or 0
                }, sort_keys=True, ensure_ascii=False)
            used = set()
            task_list = [t for t in (cfg.get("tasks") or []) if isinstance(t, dict)]
            # 先固定「规则没变」的任务答卷，再给改动过的新任务分配，避免顺序影响互斥。
            fixed_ids = {}
            for t in task_list:
                old = old_tasks.get(str(t.get("id"))) or {}
                ids = old.get("row_ids")
                if (isinstance(ids, list) and old.get("rule_key") == rule_key(t)
                        and old_mode == mode):
                    ids = [str(x) for x in ids]
                    fixed_ids[str(t.get("id"))] = ids
                    used.update(ids)
            byid = {str(r.get("id")): r for r in self.submissions(str(pub.get("id") or ""))}
            for t in task_list:
                key = str(t.get("id"))
                if key in fixed_ids:
                    t["row_ids"] = fixed_ids[key]
                else:
                    ids = [str(r.get("id")) for r in self._task_rows(pub, t, rows)]
                    if mode == "single":
                        ids = [str(x) for x in ids if str(x) not in used]
                    t["row_ids"] = ids
                    used.update(ids)
                t["student_ids"] = sorted({self._sub_stu_key(byid[str(x)]) for x in t["row_ids"]
                                           if str(x) in byid and self._sub_stu_key(byid[str(x)])})
                t["rule_key"] = rule_key(t)
            pub["grade_assign"] = cfg
            self._save()
            return dict(pub)

    def _task_rows(self, pub, task, rows):
        """按分配规则从给定答卷集合里筛出该任务的答卷（不切片 by needs_grade）。"""
        paper = self.paper(pub.get("paper_id")) or {}
        types = [str(x) for x in (task.get("types") or [])]
        if types:
            qids = {str(q.get("id")) for q in (paper.get("questions") or [])
                    if str(q.get("type")) in types}
            rows = [r for r in rows
                    if any(str(k) in qids for k in (r.get("detail") or {}))]
        rows = self._filter_task_classes(pub, task, rows)
        lo = str(task.get("no_from") or "").strip()
        hi = str(task.get("no_to") or "").strip()
        if lo or hi:
            rows = [r for r in rows if (not lo or str(r.get("student_no") or "") >= lo)
                    and (not hi or str(r.get("student_no") or "") <= hi)]
        off = max(0, int(task.get("offset") or 0))
        limit = int(task.get("limit") or 0)
        if off or limit:
            rows = rows[off:(off + limit if limit > 0 else None)]
        return rows

    def assign_progress(self, pid):
        """发布者查看批改进度：每个任务的答卷总数/已批数/批改人分布。"""
        pub = self.publish(pid)
        if not pub:
            return []
        cfg = pub.get("grade_assign") or {}
        pid = str(pub.get("id") or "")
        latest = self.latest_per_person(self.submissions(pid))
        byid = {str(s.get("id")): s for s in latest}
        out = []
        for t in (cfg.get("tasks") or []):
            if not isinstance(t, dict):
                continue
            ids = t.get("row_ids")
            if isinstance(ids, list):
                keys = self._task_student_keys(pid, t, latest)
                if keys:
                    candidates = [s for s in latest if self._sub_stu_key(s) in keys]
                else:
                    candidates = [byid[str(x)] for x in ids if str(x) in byid]
            else:
                candidates = [r for r in self._task_rows(pub, t, [s for s in latest if s.get("needs_grade")])]
            total = len(candidates)
            done = 0
            by = {}
            tid = str(t.get("id") or "")
            for s in candidates:
                # 每份答卷按「当前任务 id」记批改人，避免多人平均分时被前一个批改人抢走进度。
                reviews = s.get("grade_reviews") or {}
                rv = reviews.get(tid) if isinstance(reviews, dict) else None
                if rv:
                    done += 1
                    who = str((rv or {}).get("teacher") or t.get("teacher") or "—")
                    by[who] = by.get(who, 0) + 1
                elif s.get("graded_by") and str(s.get("graded_by")) == str(t.get("teacher")):
                    done += 1
                    by[str(s["graded_by"])] = by.get(str(s["graded_by"]), 0) + 1
            out.append({"task_id": tid, "account": str(t.get("account") or ""),
                        "teacher": str(t.get("teacher") or ""), "mode": str(t.get("mode") or ""),
                        "total": total, "done": done, "by": by})
        return out

    def grade_tasks(self, account=None):
        """列出分给某位老师的批改任务；account=None 表示全部。

        2026-12-23：每个发布只算一次 assign_progress 并按 task_id 建索引，
        避免 N 个任务重复深拷贝全量答卷导致「批改分工 / 我的批改任务」卡几十秒。
        """
        out = []
        progs_by_pub = {}
        for pub in self.publishes():
            cfg = pub.get("grade_assign") or {}
            if not cfg.get("enabled"):
                continue
            pid = str(pub.get("id") or "")
            for t in (cfg.get("tasks") or []):
                if not isinstance(t, dict):
                    continue
                if account is not None and str(t.get("account")) != str(account):
                    continue
                if pid not in progs_by_pub:
                    progs_by_pub[pid] = {str(x.get("task_id")): x
                                         for x in self.assign_progress(pid)}
                prog = progs_by_pub[pid].get(str(t.get("id") or ""), {})
                out.append({"pub": pid, "title": pub.get("title") or "",
                            "task": t, "owner": str(cfg.get("owner") or ""),
                            "owner_name": cfg.get("owner_name") or "",
                            "progress": {"done": int(prog.get("done") or 0),
                                         "total": int(prog.get("total") or 0)}})
        return out

    def assigned_rows(self, pid, tid):
        """取某个分工任务名下的答卷 + 裁剪过的试卷（给协作老师批阅用）。"""
        pub = self.publish(pid)
        if not pub:
            return None
        cfg = pub.get("grade_assign") or {}
        task = next((t for t in (cfg.get("tasks") or [])
                     if str(t.get("id")) == str(tid)), None)
        if not task:
            return None
        paper = self.paper(pub.get("paper_id")) or {}
        rows = self.latest_per_person(self.submissions(pid))
        # 已冻结到任务的答卷即使已被别人批过也要给当前老师看（多人取平均分）；
        # 没冻结的老任务仍按当前待批 + 规则筛。
        ids = task.get("row_ids")
        if isinstance(ids, list):
            keys = self._task_student_keys(pid, task, rows)
            if keys:
                rows = [r for r in rows if self._sub_stu_key(r) in keys]
            else:
                want = {str(x) for x in ids}
                rows = [r for r in rows if str(r.get("id")) in want]
        else:
            rows = [r for r in rows if r.get("needs_grade")]
        types = [str(x) for x in (task.get("types") or [])]
        if types:
            qids = {str(q.get("id")) for q in (paper.get("questions") or [])
                    if str(q.get("type")) in types}
            rows = [r for r in rows
                    if any(str(k) in qids for k in (r.get("detail") or {}))]
        rows = self._filter_task_classes(pub, task, rows)
        lo = str(task.get("no_from") or "").strip()
        hi = str(task.get("no_to") or "").strip()
        if lo or hi:
            rows = [r for r in rows if (not lo or str(r.get("student_no") or "") >= lo)
                    and (not hi or str(r.get("student_no") or "") <= hi)]
        # 2026-12-22：批改顺序按学号升序固定下来，打开列表与点「下一份」
        # 走同一份已排序数组，绝不因提交先后 / 重交而跳序。
        rows = sorted(rows, key=lambda r: (str(r.get("student_no") or ""),
                                           str(r.get("class_id") or ""),
                                           str(r.get("id") or "")))
        off = max(0, int(task.get("offset") or 0))
        limit = int(task.get("limit") or 0)
        if off or limit:
            rows = rows[off:(off + limit if limit > 0 else None)]
        return {"publish": pub, "paper": paper, "task": task, "rows": rows,
                "review_mode": str(cfg.get("review_mode") or "single"),
                "show_student": bool(cfg.get("show_student", True))}

    def grade_assigned(self, sub_id, marks, teacher_name="", task_id="", save=True):
        """协作老师给分：写回发布者账号的数据，按任务记录批改人。

        多人模式不在这里直接取平均：先把每位老师每项分数留痕，汇总后由
        _finalize_reviews 计算最终分，避免后批改的人覆盖前一个人的分数。
        """
        n = self.grade_submission(sub_id, marks, save=False)
        if not n:
            return 0
        with self.lock:
            for rec in self.data.get("submissions", []):
                if str(rec.get("id")) == str(sub_id):
                    rec["graded_by"] = str(teacher_name or "")
                    if task_id:
                        rev = rec.setdefault("grade_reviews", {})
                        if not isinstance(rev, dict):
                            rev = {}
                            rec["grade_reviews"] = rev
                        rev[str(task_id)] = {"teacher": str(teacher_name or ""),
                                             "marks": dict(marks or {}),
                                             "at": time.strftime("%Y-%m-%d %H:%M:%S")}
                        self._finalize_reviews(rec, save=False)
                    for qid, val in (marks or {}).items():
                        d = (rec.get("detail") or {}).get(str(qid))
                        if isinstance(d, dict):
                            d["by"] = str(teacher_name or "")
                    if save:
                        self._save()
                    break
        return n

    def _finalize_reviews(self, rec, save=True):
        """按任务里留痕的多份批改算每道题/小题平均分，写回 detail 与总分。"""
        reviews = rec.get("grade_reviews") or {}
        if not isinstance(reviews, dict) or len(reviews) < 2:
            return
        agg = {}
        for rv in reviews.values():
            for key, val in ((rv or {}).get("marks") or {}).items():
                try:
                    f = float(val)
                except Exception:
                    continue
                agg.setdefault(str(key), []).append(f)
        if not agg:
            return
        avg = {k: round(sum(v) / len(v), 2) for k, v in agg.items()}
        # 复用正式判分链路重新落 detail / 总分 / needs_grade（含父题汇总）。
        self.grade_submission(str(rec.get("id") or ""), avg, save=False)
        rec["graded_by"] = "、".join(sorted({str((rv or {}).get("teacher") or "")
                                              for rv in reviews.values()
                                              if (rv or {}).get("teacher")}))

    def grade_assigned_batch(self, items, teacher_name="", task_id=""):
        """协作批改批量保存：一次加锁、只全量写盘一次，避免逐份序列化 quiz.json。"""
        if not isinstance(items, list):
            items = []
        total = 0
        with self.lock:
            for one in items:
                if not isinstance(one, dict):
                    continue
                total += int(self.grade_assigned(one.get("sub"), one.get("marks") or {},
                                                 teacher_name, task_id, save=False) or 0)
            if total:
                self._save()
        return total

    def score_rows(self, pid, class_id):
        """成绩页导入用：返回可直接写进 exam_scores 的 [{student_id, student_no, name, score}]。"""
        out = []
        for s in self.latest_per_person(self.submissions(pid, class_id)):
            out.append({"student_id": s.get("student_id"), "student_no": s.get("student_no"),
                        "name": s.get("name"), "score": float(s.get("score") or 0),
                        "full": float(s.get("full") or 0), "attempt": s.get("attempt"),
                        "submitted_at": s.get("submitted_at")})
        return out
