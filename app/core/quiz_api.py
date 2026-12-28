#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
班级工作台 2.0 · 测验/检测接口层（quiz_api.py，2.0.38）

抽出来单独放，是为了不让 270KB 的 server.py 里再塞几百行分支：
server.py 只在 GET / POST 分发开头各插一行，其余全在这里。

安全边界（重点）
--------------
· 教师接口一律 _is_teacher()；
· 学生接口一律按会话取 student_row，班级由**服务端**查出来，不信客户端传的 class_id；
· 下发的试卷是 quiz_store.paper_for_student() 裁剪过的，没有 answer / accept / 分值；
· 提交由服务端 grade_paper() 判分，answers 里客户端塞 score 也没用；
· 提交后是否给答案 / 给分数，按该次发布的 show_answer / show_score 在**出网前**裁掉，
  不是前端隐藏——前端隐藏等于把答案发到学生机器上了；
· 图片题落 <工作区>/quiz_files/，取图时教师可看全部、学生只能看自己的。
"""

import os
import re
import glob
import json
import base64
import time
import uuid
import urllib.parse

# SSE 事件版本：每次提交 / 发布变更 +1，server.py 的 _sse_loop 推 event: quiz。
# 数据不进 STORE.rev（试卷不参与同步），所以必须有独立的一条实时通道。
#
# 2.0.71 账号隔离：事件按教师账号分桶。原实现 EPOCH/LAST_EVENT 是模块级全局，
# 多个教师账号同时在线时，A 账号的提交事件（含班级 / 学号 / 窗口名）会被
# B 账号的 SSE 连接收到 —— 违反「除资料共享外数据全隔离」。这里改成
# {account: [epoch, payload]}，每个连接只取自己账号的那一份。
# 不直接 import accounts（会循环依赖），由 server.py 启动时注入取账号的回调。
_ACCOUNT_FN = [None]
# 测验文件按考生归档到「提交资料保存位置」的回调，由 server.py 注入 LEG.CW 能力。
# 签名 archive_fn(course, cls_name, student_no, stu_name, files) -> dict
_QUIZ_ARCHIVE_FN = [None]
# 历史孤儿网页文件自愈的节流时间戳（教师打开大屏时最多每分钟扫一次）。
_WEB_HEAL_AT = [0.0]
# 删除测验提交时同步清理「提交资料保存位置」里的归档副本，由 server.py 注入 LEG.CW 能力。
# 签名 unarchive_fn(rec) -> {ok, removed}
_QUIZ_UNARCHIVE_FN = [None]
# 网页设计题提交后推一条带预览图到大屏作品墙的回调（由 server.py 注入 ACT 能力）。
# 签名 board_fn(pub, who, title, png_raw, html_bytes, sub_id) -> None
_QUIZ_WEB_BOARD_FN = [None]
# 删除测验提交时同步清理 _quiz_web_board 推到大屏作品墙的副本，由 server.py 注入。
# 签名 board_del_fn(rec, pub) -> int removed
_QUIZ_WEB_BOARD_DEL_FN = [None]
_BUCKETS = {}          # account -> {"epoch": int, "event": dict}


def set_account_provider(fn):
    """由 server.py 注入 ACC.current_account；不注入时退化为单一 'default' 桶。"""
    _ACCOUNT_FN[0] = fn


def set_quiz_archive_provider(fn):
    """由 server.py 注入测验文件归档函数；不注入时不归档。"""
    _QUIZ_ARCHIVE_FN[0] = fn


def set_quiz_unarchive_provider(fn):
    """由 server.py 注入测验归档删除函数；不注入时只删提交记录。"""
    _QUIZ_UNARCHIVE_FN[0] = fn


def set_quiz_web_board_provider(fn):
    """由 server.py 注入网页题提交的大屏作品墙回调；不注入时只进测验看板。"""
    _QUIZ_WEB_BOARD_FN[0] = fn


def set_quiz_web_board_delete_provider(fn):
    """由 server.py 注入删除测验提交时同步清理作品墙副本的回调。"""
    _QUIZ_WEB_BOARD_DEL_FN[0] = fn


def _bucket():
    acc = "default"
    if _ACCOUNT_FN[0] is not None:
        try:
            acc = str(_ACCOUNT_FN[0]() or "default")
        except Exception:
            acc = "default"
    return _BUCKETS.setdefault(acc, {"epoch": 0, "event": {}})


# 兼容老代码/测试：EPOCH 仍可读，读的是 default 桶的版本号。
class _EpochProxy(object):
    def __getitem__(self, i):
        return _bucket()["epoch"]


EPOCH = _EpochProxy()


def bump(payload=None):
    b = _bucket()
    b["epoch"] += 1
    b["event"] = payload or {}
    return b["epoch"]


def last_event():
    b = _bucket()
    return {"epoch": b["epoch"], "data": b["event"]}


def student_class_ids(row):
    """学生所属全部班级 id（主班 class_id + 兼属班 class_ids），2.0.71 多班。"""
    out = []
    main = row.get("class_id") if isinstance(row, dict) else None
    try:
        if main not in (None, ""):
            out.append(int(main))
    except (TypeError, ValueError):
        pass
    for x in (row.get("class_ids") or []) if isinstance(row, dict) else []:
        try:
            v = int(x)
            if v not in out:
                out.append(v)
        except (TypeError, ValueError):
            pass
    return out


_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}
MAX_IMAGE = 2 * 1024 * 1024          # 单张 2MB（base64 解码后）
MAX_IMAGES = 6                        # 单次提交最多 6 张


def _shuffle_by_section(qs, mode, seed):
    """按大题分段打乱：段落说明（desc/table）原位不动，题目只在所属大题段内重排。
    within_type = 大题内按题型分组打乱；all = 大题内整体打乱。"""
    import random as _rnd
    rnd = _rnd.Random(str(seed))
    out = list(qs)
    n, i = len(qs), 0
    while i < n:
        if str(qs[i].get("type")) in ("desc", "table"):
            i += 1
            continue
        sec = str(qs[i].get("section") or "")
        j = i
        while (j < n and str(qs[j].get("type")) not in ("desc", "table")
               and str(qs[j].get("section") or "") == sec):
            j += 1
        seg = list(range(i, j))
        if len(seg) > 1:
            if mode == "within_type":
                groups = {}
                for idx in seg:
                    groups.setdefault(str(qs[idx].get("type") or "single"), []).append(idx)
                order = []
                for k in sorted(groups):
                    cp = groups[k][:]
                    rnd.shuffle(cp)
                    order.extend(cp)
            else:
                order = seg[:]
                rnd.shuffle(order)
            for slot, src in zip(seg, order):
                out[slot] = qs[src]
        i = j
    return out


class QuizAPI(object):
    def __init__(self, handler, quiz, store, act, files_dir,
                 student_row_fn, class_name_fn, notify_fn, cross_account=None):
        self.h = handler
        self.q = quiz
        self.store = store
        self.act = act
        self.files_dir = files_dir
        self.student_row = student_row_fn
        self.class_name = class_name_fn
        self.notify = notify_fn
        self.cross_account = cross_account

    # ------------------------------------------------------------------ 工具
    def ok(self, **kw):
        # 返回值是给 server.py 分发器的「我已处理」标记。
        # Handler._json() 本身返回 None，直接 return 它会被当成「未知接口」
        # 而在同一条 keep-alive 连接上再写一次 404 响应（HTTP 流被污染）。
        self.h._json(dict({"ok": True}, **kw))
        return True

    def err(self, msg, code=400):
        self.h._json({"ok": False, "msg": msg}, code)
        return True

    def _pub_needs_files(self, pub):
        """本测验是否含需要学生提交文件 / 网页作品的题目（web / file / image）。"""
        paper = self.q.paper((pub or {}).get("paper_id")) or {}
        for q in (paper.get("questions") or []):
            if not isinstance(q, dict):
                continue
            if str(q.get("type") or "") in ("web", "file", "image"):
                return True
            for sq in (q.get("subQuestions") or []):
                if isinstance(sq, dict) and str(sq.get("type") or "") in ("web", "file", "image"):
                    return True
        return False

    def _cw_root(self):
        """当前教师账号的资料库根（与 LEG.CW.root_dir() 同一落点）。"""
        env = os.environ.get("WB_COURSEWARE_DIR")
        if env and os.path.isdir(env):
            return env
        try:
            return os.path.join(os.path.dirname(os.path.abspath(self.q.path)), "courseware")
        except Exception:
            return ""

    def _cw_submitted_keys(self):
        """2026-12-25：以资料库学生文件夹里是否存在真实数据文件判定提交状态。

        设置补考时会同步删除该学生文件夹里的归档文件，所以「有空文件夹但无数据文件」
        一律算未提交。返回 (nos, pairs, names)：学号 / 学号|姓名 / 姓名。
        """
        nos, pairs, names = set(), set(), set()
        root = self._cw_root()
        if not root or not os.path.isdir(root):
            return nos, pairs, names
        skip = {"_活动数据"}
        ignore_files = {"thumbs.db", ".ds_store", ".write_probe"}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".") and d not in skip]
            base = os.path.basename(dirpath)
            if not base or base.startswith(".") or base in skip:
                continue
            data_files = [fn for fn in filenames
                          if not fn.startswith(".") and fn.lower() not in ignore_files]
            if not data_files:
                continue
            no, name = "", ""
            m = re.match(r"^(\d{4,})\s*[-_ ]\s*(.+)$", base)
            if m:
                no, name = m.group(1).strip(), m.group(2).strip()
            elif re.match(r"^\d{4,}$", base):
                no = base
            else:
                parts = re.split(r"[-_ ]+", base)
                if len(parts) >= 2 and re.match(r"^\d{4,}$", parts[-1]):
                    no, name = parts[-1], "-".join(parts[:-1])
                else:
                    name = base.strip()
            if no:
                nos.add(no)
            if name:
                names.add(name)
            if no and name:
                pairs.add(no + "|" + name)
        return nos, pairs, names


    def teacher(self):
        return self.h._is_teacher()

    def me(self):
        s = self.h._session()
        if not s or s.get("role") != "student":
            return None, None
        row = self.student_row(s.get("student_id"))
        if not row:
            return s, None
        return s, row

    def roster(self):
        """{class_id: 人数} 与班级名，全部从 STORE 实时取（改名/转班自动跟着变）。"""
        counts, names = {}, {}
        try:
            for c in self.store.table_rows("classes"):
                names[str(c.get("id"))] = str(c.get("name") or "")
            for s in self.store.table_rows("students"):
                # 2026-12-16：兼属班也计入应考人数，否则发布到兼属班时
                # 老师看到「3 人班只显示 2 人」。
                for cid in student_class_ids(s):
                    k = str(cid)
                    counts[k] = counts.get(k, 0) + 1
        except Exception:
            pass
        return counts, names

    def classes(self):
        out = []
        try:
            counts, _ = self.roster()
            rows = list(self.store.table_rows("classes"))
            def _so(v):
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return 10 ** 9
            rows.sort(key=lambda c: (_so(c.get("sort_order")), str(c.get("name") or "")))
            for c in rows:
                out.append({"id": c.get("id"), "name": str(c.get("name") or ""),
                            "n": int(counts.get(str(c.get("id")), 0))})
        except Exception:
            pass
        return out

    def now(self):
        return {"date": time.strftime("%Y-%m-%d"), "time": time.strftime("%H:%M:%S"),
                "stamp": time.strftime("%Y-%m-%d %H:%M"), "ts": time.time()}

    # ---------------------------------------------------------- 网页题素材
    @staticmethod
    def _web_rel(paper_id, qid, name):
        """网页题素材统一放 quiz_files/web/<卷>__<题>/<原名>，保留相对路径。"""
        def _seg(x, limit=80):
            x = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(x or "")).strip("._")
            return (x or "file")[:limit]
        ns = "%s__%s" % (_seg(paper_id, 40), _seg(qid, 40))
        parts = [_seg(x, 80) for x in str(name or "index.html").replace("\\", "/").split("/")]
        return "web/" + ns + "/" + "/".join(parts)

    def _web_path(self, rel):
        root = os.path.abspath(os.path.join(self.files_dir, "web"))
        p = os.path.abspath(os.path.join(root, str(rel or "")))
        if os.path.commonpath([root, p]) != root:
            return ""
        return p

    @staticmethod
    def _web_url(rel):
        """素材 → 可被 iframe / <a> / <img> 直接访问的只读 URL。"""
        return "/api/v2/quiz/web-material?f=" + urllib.parse.quote(str(rel or ""))

    def _web_material(self, qs):
        """读取教师上传的网页题素材：教师 / 登录学生都能取，按账号工作区隔离。

        2026-12-18 修复：_web_rel 返回的 rel 已含 "web/" 前缀，落盘时
        _web_path(rel) 直接拼在 files_dir/web 之下（即 files_dir/web/web/...）。
        旧代码这里多剥了一层 rel[4:]，永远指向 files_dir/web/<ns>/...，
        导致「素材不存在」。统一改成传完整 rel。
        """
        s = self.h._session()
        if not s:
            return self.err("未登录", 401)
        rel = str((qs.get("f") or [""])[0] or "")
        if not rel.startswith("web/"):
            return self.err("素材不存在", 404)
        p = self._web_path(rel)   # 传完整 rel，与落盘 / 删除保持一致
        if not p or not os.path.isfile(p):
            # 兼容旧数据：旧版落盘在 files_dir/web/<ns>/...（少一层 web）
            old = self._web_path(rel[4:])
            if old and os.path.isfile(old):
                p = old
            else:
                return self.err("素材不存在", 404)
        import mimetypes
        ext = os.path.splitext(p)[1].lower()
        # 2026-12-19：网页题素材扩到常见前端/媒体/文档类型。显式声明 MIME，
        # 避免浏览器把 .js/.css/.svg/.mp4/.pdf 等按下载或纯文本处理，导致预览/引用失败。
        more_mime = {
            ".htm": "text/html; charset=utf-8", ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
            ".mjs": "text/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
            ".xml": "application/xml; charset=utf-8", ".svg": "image/svg+xml",
            ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8",
            ".csv": "text/csv; charset=utf-8",
            ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
            ".ogg": "audio/ogg", ".oga": "audio/ogg",
            ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
            ".ogv": "video/ogg",
            ".pdf": "application/pdf",
            ".doc": "application/msword",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".xls": "application/vnd.ms-excel",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".ppt": "application/vnd.ms-powerpoint",
            ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            ".zip": "application/zip", ".rar": "application/vnd.rar",
            ".7z": "application/x-7z-compressed",
            ".woff": "font/woff", ".woff2": "font/woff2",
            ".ttf": "font/ttf", ".otf": "font/otf", ".eot": "application/vnd.ms-fontobject",
        }
        mime = more_mime.get(ext) or mimetypes.guess_type("x" + ext)[0] or "application/octet-stream"
        if ext in (".htm", ".html"):
            mime = "text/html; charset=utf-8"
        elif mime.startswith("text/") and "charset=" not in mime:
            mime += "; charset=utf-8"
        with open(p, "rb") as f:
            raw = f.read()
        try:
            import enc_ctx as _ENC
            raw = _ENC.dec_file(raw)
        except Exception:
            return self.err("素材解密失败，请重新登录", 500)
        self.h.send_response(200)
        self.h.send_header("Content-Type", mime)
        self.h.send_header("Content-Length", str(len(raw)))
        self.h.send_header("Cache-Control", "no-store")
        self.h.send_header("X-Content-Type-Options", "nosniff")
        self.h.send_header("Content-Disposition",
                           "inline; filename*=UTF-8''" + urllib.parse.quote(os.path.basename(p)))
        self.h.end_headers()
        self.h.wfile.write(raw)
        return True

    @staticmethod
    def _web_cfg(pub, paper=None):
        """网页题进入设计器时同步的配置：归档目录 / 大屏名 / 提交次数都取自测验发布。"""
        paper = paper or {}
        return {
            "enabled": True, "allow_submit": True,
            "course": str(pub.get("course") or "").strip(),
            "window": str(pub.get("window") or "").strip()
                      or ("测验：" + str(pub.get("title") or paper.get("title") or "网页设计题")),
            "max_submit": int(pub.get("max_attempts") or 1),
            "intro": "网页设计题：完成代码后点右侧「完成题目」，按本测验的次数限制提交；作品渲染图会一并提交，方便老师批改。",
            "synced_from": "quiz", "pub": str(pub.get("id") or ""),
            "synced": True,
        }

    def _web_task(self, qs):
        """学生从测验进入网页设计题：取模板、素材、次数与文件上限。

        配置（大屏名 / 归档目录 / 提交次数）直接由测验发布同步下发，
        设计器进入本题后一律用这份 cfg，不再读「其他·网页设计」里的独立设置，
        避免老师两处配置不一致。
        """
        s, row = self.me()
        if not s:
            return self.err("未登录", 401)
        if not row:
            return self.err("学生档案不存在", 404)
        pid = str((qs.get("pub") or [""])[0] or "")
        qid = str((qs.get("qid") or [""])[0] or "")
        pub = self.q.publish(pid)
        if not pub:
            return self.err("测验不存在", 404)
        ok, st = self.q.state(pub)
        if not ok:
            return self.err({"before": "测验还没到开放时间", "expired": "测验已截止",
                             "closed": "测验已关闭", "draft": "测验尚未发布"}.get(st, "当前不可作答"), 403)
        my_classes = student_class_ids(row)
        if not any(c in [int(x) for x in (pub.get("class_ids") or [])] for c in my_classes):
            return self.err("这份测验没有下发给你的班级", 403)
        paper = self.q.paper(pub.get("paper_id"))
        if not paper:
            return self.err("试卷不存在", 404)
        q = next((x for x in (paper.get("questions") or [])
                  if str(x.get("id")) == qid and str(x.get("type")) == "web"), None)
        if not q:
            return self.err("网页设计题不存在", 404)
        used = self.q.attempt_count(pid, row.get("id"))
        # 提交后只读查看：必须试卷开启了 allow_review，且本人确实交过这份卷。
        view = str((qs.get("view") or [""])[0] or "").lower() in ("1", "true", "yes")
        tpl = q.get("web_template") if isinstance(q.get("web_template"), dict) else {}
        mats = q.get("web_materials") if isinstance(q.get("web_materials"), list) else []
        submitted = None
        if view:
            if not pub.get("allow_review"):
                return self.err("老师没有开启提交后查看试卷", 403)
            if used <= 0:
                return self.err("还没有提交答卷，暂时不能查看", 403)
            mine = [x for x in self.q.submissions(pid)
                    if str(x.get("student_id")) == str(row.get("id"))]
            mine.sort(key=lambda x: str(x.get("submitted_at") or ""), reverse=True)
            for rec in mine:
                val = (rec.get("answers") or {}).get(qid)
                if not isinstance(val, dict) or str(val.get("type")) != "web_files":
                    continue
                html_f = next((z for z in (val.get("files") or [])
                               if z.get("url") and str(z.get("name") or "").lower()
                               .endswith((".html", ".htm"))), None)
                if not html_f:
                    continue
                submitted = {"name": str(html_f.get("name") or "网页作品.html"),
                             "url": str(html_f.get("url")),
                             "preview": str(val.get("preview") or "")}
                break
            if not submitted:
                return self.err("没有找到已提交的网页作品", 404)
        def _mk(x):
            x = x if isinstance(x, dict) else {}
            rel = str(x.get("path") or "")
            url = str(x.get("url") or "") or (self._web_url(rel) if rel else "")
            return {"name": str(x.get("name") or ""), "url": url,
                    "path": rel, "type": str(x.get("type") or ""),
                    "size": int(x.get("size") or 0)}
        return self.ok(
            pub={"id": pid, "title": pub.get("title") or paper.get("title") or "网页设计题",
                 "course": str(pub.get("course") or ""), "window": str(pub.get("window") or "")},
            question={"id": qid, "title": q.get("title") or "",
                      "score": q.get("score") or 0,
                      "web_template": _mk(tpl),
                      "web_materials": [_mk(m) for m in mats]},
            cfg=self._web_cfg(pub, paper),
            student={"name": row.get("name") or "", "no": row.get("student_no") or ""},
            used=used,
            allowed=self._web_allowed(pub, used),
            view=1 if view else 0,
            readonly=bool(view),
            submitted=submitted,
            file_limit_mb=int(paper.get("file_limit_mb") or 50),
            void_ts=self._void_ts(self.files_dir, pid, qid, row.get("id")))

    def _makeup(self, body):
        """按学生选择补考：一次删净选中学生的提交、草稿、归档、作废标记、作品墙副本。"""
        if not self.teacher():
            return self.err("未登录", 401)
        pid = str(body.get("pub") or "")
        pub = self.q.publish(pid)
        if not pub:
            return self.err("测验不存在", 404)
        raw_ids = body.get("students") or body.get("ids") or []
        keys = set()
        for x in (raw_ids if isinstance(raw_ids, list) else [raw_ids]):
            k = str(x or "").strip()
            if k:
                keys.add(k)
        if not keys:
            return self.err("请先选择需要补考的学生")
        dropped = self.q.delete_student_submissions(pid, keys)
        by_sid = {str(r.get("student_id") or "").strip(): r for r in dropped}
        by_no = {str(r.get("student_no") or "").strip(): r for r in dropped}
        removed_files, drafts_removed, void_cleared = 0, 0, 0
        for key in keys:
            rec = by_sid.get(key) or by_no.get(key) or {}
            sid = str(rec.get("student_id") or "").strip()
            sno = str(rec.get("student_no") or "").strip()
            # 草稿与作废标记
            paper = self.q.paper(pub.get("paper_id")) or {}
            qids = [str(q.get("id")) for q in (paper.get("questions") or [])
                    if str(q.get("type")) == "web"]
            for qid in qids:
                for cand_sid in {sid, sno, key}:
                    if not cand_sid:
                        continue
                    dp = self._draft_path(pid, qid, cand_sid)
                    if os.path.isfile(dp):
                        try:
                            os.unlink(dp); drafts_removed += 1
                        except Exception:
                            pass
                    vp = self._void_path(self.files_dir, pid, qid, cand_sid)
                    if os.path.isfile(vp):
                        try:
                            os.unlink(vp); void_cleared += 1
                        except Exception:
                            pass
            # 资料页归档副本
            if _QUIZ_UNARCHIVE_FN[0]:
                for r in (dropped or []):
                    if str(r.get("student_id") or "").strip() == sid or (sno and str(r.get("student_no") or "").strip() == sno):
                        try:
                            removed_files += int((_QUIZ_UNARCHIVE_FN[0](r) or {}).get("removed") or 0)
                        except Exception:
                            pass
            # 活动作品墙副本
            if _QUIZ_WEB_BOARD_DEL_FN[0] and rec:
                try:
                    removed_files += int(_QUIZ_WEB_BOARD_DEL_FN[0](rec, pub) or 0)
                except Exception:
                    pass
        # 2026-12-24：把补考名单记在本次发布上。大屏检测到后自动切到
        # 「补考提交状态」，只显示这批学生的已交 / 未交，方便老师盯补考进度。
        cname = {str(c.get("id")): str(c.get("name") or "")
                 for c in self.store.table_rows("classes")}
        mk = []
        try:
            for s in self.store.table_rows("students"):
                sid = str(s.get("id") or "").strip()
                sno = str(s.get("student_no") or "").strip()
                exam = ""
                for k in ("exam_no", "candidate_no", "考号"):
                    v = str(s.get(k) or "").strip()
                    if v:
                        exam = v
                        break
                if sid in keys or sno in keys or (exam and exam in keys):
                    mk.append({"id": sid, "no": exam or sno, "student_no": sno,
                               "name": str(s.get("name") or "").strip(),
                               "class": cname.get(str(s.get("class_id") or ""), ""),
                               "class_id": str(s.get("class_id") or "")})
        except Exception:
            pass
        got = set()
        for x in mk:
            for k in ("id", "no", "student_no"):
                if x.get(k):
                    got.add(x[k])
        for k in sorted(keys - got):
            rec = by_sid.get(k) or by_no.get(k) or {}
            mk.append({"id": k,
                       "no": str(rec.get("student_no") or k),
                       "student_no": str(rec.get("student_no") or ""),
                       "name": str(rec.get("name") or ""),
                       "class": str(rec.get("class_name") or ""),
                       "class_id": str(rec.get("class_id") or "")})
        try:
            self.q.set_makeup(pid, mk)
        except Exception:
            pass
        bump({"kind": "makeup", "pub": pid, "window": pub.get("window")})
        self.notify()
        return self.ok(deleted_subs=len(dropped), removed=removed_files,
                       drafts_removed=drafts_removed, void_cleared=void_cleared,
                       students=len(keys), makeup_students=len(mk),
                       msg="已为 %d 名学生清除提交、草稿与资料归档，可重新登录补考；大屏已切到补考提交状态" % len(keys))

    @staticmethod
    def _grade_gate(pub):
        """2026-12-23：考试时间结束后才能批改，避免补考期间重新发布把成绩冲掉。"""
        cl = str((pub or {}).get("close_at") or "").strip()
        if not cl:
            return "该测验没有设置结束时间，无法确定考试已结束，暂不能批改"
        now = time.strftime("%Y-%m-%d %H:%M")
        if now <= cl[:16]:
            return "考试尚未结束（结束时间 %s），考试结束后才能批改" % cl[:16]
        return ""

    @staticmethod
    def _web_allowed(pub, used):
        """还能不能提交：遵循测验的 allow_multiple / max_attempts。"""
        limit = int(pub.get("max_attempts") or 1)
        allow = bool(pub.get("allow_multiple"))
        if not allow and used >= 1:
            return False
        return used < limit

    def _web_material_upload(self, body):
        """教师上传网页题模板 / 素材（multipart）：落到 quiz_files/web/<卷>__<题>/。"""
        if not self.teacher():
            return self.err("未登录", 401)
        pid = str(body.get("paper") or "")
        qid = str(body.get("qid") or "")
        paper = self.q.paper(pid)
        if not paper:
            return self.err("请先保存试卷再上传素材", 404)
        files = body.get("_files") or []
        if not files:
            return self.err("没有选择文件")
        single = 50 * 1024 * 1024
        total_cap = 100 * 1024 * 1024
        total = 0
        out = []
        for f in files:
            path = str(f.get("path") or "")
            raw = f.get("data") or b""
            size = int(f.get("size") or 0) if path else len(raw)
            if not (path or raw):
                continue
            total += size
            if size > single or total > total_cap:
                continue
            name = str(f.get("name") or "文件").replace("\\", "/")
            # field 形如 tpl / mat，作为素材的一级目录，避免模板与素材重名
            field = str(f.get("field") or "mat")
            field = re.sub(r"[^A-Za-z0-9_\-]", "", field) or "mat"
            # 保留文件夹相对路径（如 site/images/a.png），避免同名文件互相覆盖；
            # 只读 URL 用 quote 编码整个 rel，浏览器能按目录层级取到。
            rel = self._web_rel(pid, qid, field + "/" + name.lstrip("/"))
            dst = self._web_path(rel)
            if not dst:
                continue
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                import enc_ctx as _ENC
                with open(dst, "wb") as out_f:
                    if path:
                        with open(path, "rb") as src:
                            _ENC.enc_file_stream(src, out_f)
                    else:
                        blob = _ENC.enc_file(raw) if _ENC.get_fek() else raw
                        out_f.write(blob)
                out.append({"name": name, "path": rel,
                            "url": self._web_url(rel), "size": size, "field": field})
            except Exception:
                continue
        if not out:
            return self.err("素材写入失败，请重试")
        return self.ok(files=out)

    def _web_material_delete(self, body):
        """教师删除网页题素材。"""
        if not self.teacher():
            return self.err("未登录", 401)
        rel = str(body.get("path") or "")
        if not rel.startswith("web/"):
            return self.err("素材路径不合法", 400)
        p = self._web_path(rel)
        if not p or not os.path.isfile(p):
            p = self._web_path(rel[4:])   # 兼容旧数据
        if not p or not os.path.isfile(p):
            return self.ok(deleted=True)   # 幂等
        try:
            os.unlink(p)
        except Exception:
            pass
        return self.ok(deleted=True)

    @staticmethod
    def _html_used_names(html):
        """2026-12-23：从学生网页代码里提取真实引用的资源文件名（小写、URL 解码）。

        只识别 src/href/data-src/poster 与 CSS url(...)，忽略 data:/http(s):/锚点。
        未引用任何素材时返回空集合，调用方据此跳过全部题目素材（避免 60MB/人）。
        """
        import html as _html
        txt = _html.unescape(str(html or ""))
        names = set()
        pat = r"""(?:src|href|data-src|poster)\s*=\s*["']([^"']+)["']|url\(\s*["']?([^)"']+)["']?\s*\)"""
        for m in re.finditer(pat, txt, re.I):
            u = (m.group(1) or m.group(2) or "").strip()
            if not u or re.match(r"^(data:|https?:|//|#|javascript:|mailto:|tel:)", u, re.I):
                continue
            u = u.split("?", 1)[0].split("#", 1)[0]
            try:
                u = urllib.parse.unquote(u)
            except Exception:
                pass
            nm = u.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
            if nm:
                names.add(nm)
        return names

    def _save_web_files(self, sub_id, qid, paper, body, archive_out):
        """网页题提交落盘：HTML + PNG 预览 + 题目素材，加密写 quiz_files。

        2026-12-21：题目下发的模板/图片/附件全部作为答卷文件一并落盘（files 里
        带 source='material'），归档到学生资料文件夹时与网页代码同级；大屏列表
        会隐藏这些素材，但点网页代码时仍可用它们把相对路径映射成真实 URL。
        返回 (answer_dict, png_raw, html_bytes)。answer 里只留只读 URL。
        """
        qindex = {str(q.get("id")): i + 1 for i, q in enumerate(paper.get("questions") or [])}
        label = "第%d题-网页设计" % qindex.get(qid, 0)
        pre = re.sub(r"[^A-Za-z0-9_-]", "", str(sub_id))
        qb = re.sub(r"[^A-Za-z0-9_-]", "", qid)
        import enc_ctx as _ENC

        def _write(n, base, blob):
            ext = os.path.splitext(base)[1].lower()
            if not re.match(r"^\.[a-z0-9]{1,8}$", ext):
                ext = ".bin"
            fn = "%s_%s_%d%s" % (pre, qb, n, ext)
            dst = os.path.join(self.files_dir, fn)
            try:
                with open(dst, "wb") as fh:
                    fh.write(_ENC.enc_file(blob) if _ENC.get_fek() else blob)
            except Exception:
                return None
            return {"name": base, "size": len(blob), "n": n,
                    "url": "/api/v2/quiz/file?sub=%s&q=%s&n=%d" % (
                        urllib.parse.quote(str(sub_id)), urllib.parse.quote(qid), n)}

        files, png_raw, html_bytes = [], b"", b""
        # 1) HTML（客户端拼好的完整文档）
        html = str(body.get("html") or "")
        if html.strip():
            html_bytes = html.encode("utf-8")
            one = _write(1, "网页作品.html", html_bytes)
            if one:
                files.append(one)
                archive_out.append({"label": label, "name": "网页作品.html",
                                    "src": os.path.join(self.files_dir, "%s_%s_1.html" % (pre, qb)),
                                    "flat": True})
        # 2) PNG 预览（dataURL）
        png = str(body.get("png") or "")
        m = re.match(r"^data:image/png;base64,([A-Za-z0-9+/=\s]+)$", png)
        if m:
            try:
                png_raw = base64.b64decode(m.group(1), validate=True)
            except Exception:
                png_raw = b""
        if png_raw:
            one = _write(2, "网页预览.png", png_raw)
            if one:
                one["preview"] = True
                files.append(one)
                archive_out.append({"label": label, "name": "网页预览.png",
                                    "src": os.path.join(self.files_dir, "%s_%s_2.png" % (pre, qb)),
                                    "flat": True})
        # 3) 客户端补传的图片 / 超链接网页文件（file_limit_mb 与文件题同一口径）
        limit_mb = int(paper.get("file_limit_mb") or 50)
        total = sum(int(x.get("size") or 0) for x in files)
        n = 3
        for f in (body.get("_files") or []):
            path = str(f.get("path") or "")
            raw = f.get("data") or b""
            size = int(f.get("size") or 0) if path else len(raw)
            if not (path or raw) or size > limit_mb * 1024 * 1024:
                continue
            total += size
            if total > 100 * 1024 * 1024:
                break
            name = str(f.get("name") or "素材").replace("\\", "/").rsplit("/", 1)[-1][:120]
            blob = open(path, "rb").read() if path else raw
            ext = os.path.splitext(name)[1].lower()
            if not re.match(r"^\.[a-z0-9]{1,8}$", ext):
                ext = ".bin"
            fn = "%s_%s_%d%s" % (pre, qb, n, ext)
            dst = os.path.join(self.files_dir, fn)
            try:
                with open(dst, "wb") as fh:
                    fh.write(_ENC.enc_file(blob) if _ENC.get_fek() else blob)
            except Exception:
                n += 1
                continue
            files.append({"name": name, "size": size, "n": n,
                          "url": "/api/v2/quiz/file?sub=%s&q=%s&n=%d" % (
                              urllib.parse.quote(str(sub_id)), urllib.parse.quote(qid), n)})
            archive_out.append({"label": label, "name": name, "src": dst, "flat": True})
            n += 1
        # 4) 题目下发的模板 / 图片 / 附件素材随答卷一起落盘并归档。
        #    文件列表里带 source='material'：大屏只显示渲染图和网页代码，
        #    但点网页代码时仍能用这些素材把相对路径映射成真实 URL。
        q = next((x for x in (paper.get("questions") or [])
                  if str(x.get("id")) == qid and str(x.get("type")) == "web"), {}) or {}
        mats = []
        tpl = q.get("web_template") if isinstance(q.get("web_template"), dict) else {}
        if isinstance(tpl, dict) and (tpl.get("path") or tpl.get("url")):
            # 模板 HTML 只是学生编辑器的初始代码，真正提交的是上面的 网页作品.html。
            # 打上标记后在素材循环里跳过 HTML 模板，避免资料夹出现两个网页文件。
            tm = dict(tpl)
            tm["_isTpl"] = True
            mats.append(tm)
        for m in (q.get("web_materials") or []):
            if isinstance(m, dict) and (m.get("path") or m.get("url")):
                mats.append(m)
        seen = set(str(x.get("name") or "").split("/")[-1].lower() for x in files)
        used_names = self._html_used_names(html)
        for m in mats:
            rel = str(m.get("path") or "")
            nm = str(m.get("name") or os.path.basename(rel) or "素材")
            nm = nm.replace("\\", "/").rsplit("/", 1)[-1].strip()[:120] or "素材"
            # 模板网页不再作为第二份网页文件归档；学生提交的作品已经是完整网页。
            if m.get("_isTpl") and re.search(r"\.(html?|htm)$", nm, re.I):
                continue
            if nm.lower() in seen:
                continue
            # 2026-12-23：只随答卷提交学生网页代码里真正用到的图片/素材，
            # 不再把整套下发素材（10 张 × 6~8MB ≈ 60MB/人）全部复制归档。
            if nm.lower() not in used_names:
                continue
            src = self._web_path(rel if rel.startswith("web/") else "web/" + rel) if rel else ""
            if not src or not os.path.isfile(src):
                src = self._web_path(rel[4:] if rel.startswith("web/") else rel) if rel else ""
            if not src or not os.path.isfile(src):
                continue
            try:
                with open(src, "rb") as fh:
                    dec = _ENC.dec_file(fh.read())
            except Exception:
                continue
            total += len(dec)
            if total > 100 * 1024 * 1024:
                break
            one = _write(n, nm, dec)
            if not one:
                n += 1
                continue
            one["source"] = "material"
            files.append(one)
            archive_out.append({"label": label, "name": nm, "src": src, "_dec": dec,
                                "flat": True})
            seen.add(nm.lower())
            n += 1
        preview_url = next((x.get("url") for x in files if x.get("preview")), "")
        ans = {"type": "web_files", "files": files, "title": str(body.get("title") or "")[:80],
               "url": preview_url, "preview": preview_url}
        return ans, png_raw, html_bytes

    def _web_submit(self, body):
        """学生提交网页设计题：复用测验的次数限制 / 文件题规则 / 归档 / 大屏。"""
        s, row = self.me()
        if not s:
            return self.err("未登录", 401)
        if not row:
            return self.err("学生档案不存在", 404)
        pid = str(body.get("pub") or "")
        qid = str(body.get("qid") or "")
        pub = self.q.publish(pid)
        if not pub:
            return self.err("测验不存在", 404)
        ok, st = self.q.state(pub)
        if not ok:
            return self.err({"before": "测验还没到开放时间", "expired": "测验已截止",
                             "closed": "测验已关闭", "draft": "测验尚未发布"}.get(st, "当前不可提交"), 403)
        my_classes = student_class_ids(row)
        hit = next((c for c in my_classes
                    if c in [int(x) for x in (pub.get("class_ids") or [])]), None)
        if hit is None:
            return self.err("这份测验没有下发给你的班级", 403)
        paper = self.q.paper(pub.get("paper_id"))
        if not paper:
            return self.err("试卷不存在", 404)
        q = next((x for x in (paper.get("questions") or [])
                  if str(x.get("id")) == qid and str(x.get("type")) == "web"), None)
        if not q:
            return self.err("网页设计题不存在", 404)
        html = str(body.get("html") or "")
        if not html.strip():
            return self.err("网页内容还是空的，先完成代码再提交")
        png = str(body.get("png") or "")
        if not png.startswith("data:image/png;base64,"):
            return self.err("预览图没有生成成功，请点「重新生成预览」后再提交")
        # 2026-12-21 23:30：服务端兜底防重交。老师删除后写 void 标记，
        # 学生旧页面仍拿旧 void_ts 提交时直接拒绝；重新进入会拿到新基准。
        cur_void = self._void_ts(self.files_dir, pid, qid, row.get("id"))
        sent_void = int(body.get("void_ts") or 0)
        if cur_void and sent_void < cur_void:
            return self.err("老师已删除本次提交，请刷新后重新进入测验", 409)
        used = self.q.attempt_count(pid, row.get("id"))
        if not self._web_allowed(pub, used):
            limit = int(pub.get("max_attempts") or 1)
            return self.err("老师设置了每人最多提交 %d 次，你已经交满了" % limit, 409)
        who = {"student_id": s.get("student_id"),
               "student_no": row.get("student_no") or "",
               "name": row.get("name") or "", "class_id": hit,
               "class_name": self.class_name(hit)}
        # 先建提交记录（次数闸门在 add_submission 里再校验一次，防止并发绕过）
        rec, err = self.q.add_submission(pub, paper, who, {},
                                         now=time.strftime("%Y-%m-%d %H:%M"))
        if err:
            return self.err(err, 403 if "次数" not in str(err) else 409)
        archive_items = []
        ans, png_raw, html_bytes = self._save_web_files(
            rec.get("id"), qid, paper, body, archive_items)
        rec = self.q.update_submission(rec.get("id"), answers={qid: ans}) or rec
        # 归档到测验设置的「提交资料保存位置」
        if archive_items and _QUIZ_ARCHIVE_FN[0] and pub.get("course"):
            try:
                _QUIZ_ARCHIVE_FN[0](pub.get("course"), who.get("class_name", ""),
                                    who.get("student_no", ""), who.get("name", ""),
                                    archive_items)
            except Exception:
                pass
        # 大屏作品墙：和像素画一样推一条带预览图的作品
        if png_raw and _QUIZ_WEB_BOARD_FN[0]:
            try:
                _QUIZ_WEB_BOARD_FN[0](pub, who, ans.get("title") or
                                      (q.get("title") or "网页设计作品"),
                                      png_raw, html_bytes, rec.get("id"))
            except Exception:
                pass
        bump({"kind": "submit", "pub": pid, "window": pub.get("window"),
              "class_id": hit, "student_no": who["student_no"], "from": "web"})
        self.notify()
        return self.ok(receipt=self._receipt(pub, s.get("student_id"), False),
                       submitted_at=rec.get("submitted_at"),
                       used=used + 1, max_submit=int(pub.get("max_attempts") or 1),
                       course=str(pub.get("course") or ""))

    # ------------------------------------------------------- 网页题草稿（完成题目时暂存）
    def _draft_path(self, pub, qid, sid):
        """草稿落点：files_dir/_draft_<sid>_<pub>_<qid>.json（加密）。"""
        def _s(x):
            return re.sub(r"[^A-Za-z0-9_-]", "", str(x or ""))[:40]
        return os.path.join(self.files_dir, "_draft_%s_%s_%s.json" % (
            _s(sid), _s(pub), _s(qid)))
    @staticmethod
    def _void_path(files_dir, pub, qid, sid):
        """防重交锁标记：删除提交后写 _void_<sid>_<pub>_<qid>.flag（明文时间戳）。"""
        def _s(x):
            return re.sub(r"[^A-Za-z0-9_-]", "", str(x or ""))[:40]
        return os.path.join(files_dir, "_void_%s_%s_%s.flag" % (
            _s(sid), _s(pub), _s(qid)))

    @staticmethod
    def _void_ts(files_dir, pub, qid, sid):
        """读取作废时间戳；无标记返回 0。"""
        p = QuizAPI._void_path(files_dir, pub, qid, sid)
        try:
            with open(p, "r", encoding="utf-8") as fh:
                return int(float(fh.read().strip() or 0))
        except Exception:
            return 0

    @staticmethod
    def _pub_void_ts(files_dir, pub, sid, paper):
        """该发布下所有网页题的作废基准（取最大值），用于答卷提交判废。"""
        best = 0
        for _q in ((paper or {}).get("questions") or []):
            if str(_q.get("type")) != "web":
                continue
            v = QuizAPI._void_ts(files_dir, pub, _q.get("id"), sid)
            if v > best:
                best = v
        return best

    def _web_draft(self, body):
        """学生在设计器点「完成题目」时暂存作品，不占提交次数、不归档、不推大屏。

        真正的提交发生在答卷页点「提交答卷」—— 那时 _submit 会把这些草稿
        转正为正式提交（HTML + 渲染图 + 素材，按文件题多文件流程归档）。
        """
        s, row = self.me()
        if not s:
            return self.err("未登录", 401)
        if not row:
            return self.err("学生档案不存在", 404)
        pid = str(body.get("pub") or "")
        qid = str(body.get("qid") or "")
        pub = self.q.publish(pid)
        if not pub:
            return self.err("测验不存在", 404)
        ok, st = self.q.state(pub)
        if not ok:
            return self.err({"before": "测验还没到开放时间", "expired": "测验已截止",
                             "closed": "测验已关闭", "draft": "测验尚未发布"}.get(st, "当前不可作答"), 403)
        paper = self.q.paper(pub.get("paper_id"))
        if not paper:
            return self.err("试卷不存在", 404)
        q = next((x for x in (paper.get("questions") or [])
                  if str(x.get("id")) == qid and str(x.get("type")) == "web"), None)
        if not q:
            return self.err("网页设计题不存在", 404)
        # 删除后旧页面自动保存的草稿一律不收；新进入的学生会带当前 void_ts。
        cur_void = self._void_ts(self.files_dir, pid, qid, row.get("id"))
        sent_void = int(body.get("void_ts") or 0)
        if cur_void and sent_void < cur_void:
            return self.err("老师已删除本次提交，请刷新后重新进入测验", 409)
        html = str(body.get("html") or "")
        if not html.strip():
            return self.err("网页内容还是空的，先完成代码")
        html_only = bool(body.get("html_only"))
        old = self._read_draft_raw(pid, qid, row.get("id")) if html_only else None
        png = str(body.get("png") or "") or str((old or {}).get("png") or "")
        if not png.startswith("data:image/png;base64,"):
            if html_only:
                png = ""     # 还没点过「完成题目」：先存代码，渲染图等正式暂存
            else:
                return self.err("预览图没有生成成功")
        draft = {"html": html[:8 * 1024 * 1024], "png": png,
                 "title": str(body.get("title") or (old or {}).get("title") or "")[:80],
                 "name": str(body.get("name") or (old or {}).get("name") or "")[:120],
                 "pub": pid, "qid": qid, "student_id": row.get("id"),
                 "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "void_ts": cur_void}
        try:
            os.makedirs(self.files_dir, exist_ok=True)
            dst = self._draft_path(pid, qid, row.get("id"))
            import enc_ctx as _ENC
            blob = json.dumps(draft, ensure_ascii=False).encode("utf-8")
            with open(dst, "wb") as fh:
                fh.write(_ENC.enc_file(blob) if _ENC.get_fek() else blob)
        except Exception as e:
            return self.err("暂存失败：" + str(e)[:80])
        return self.ok(draft=True, qid=qid, saved_at=draft["ts"])

    def _web_draft_get(self, qs):
        """重新进入设计器时回读暂存作品（只读，不删除、不占提交次数）。"""
        s, row = self.me()
        if not s:
            return self.err("未登录", 401)
        if not row:
            return self.err("学生档案不存在", 404)
        pid = str((qs.get("pub") or [""])[0] or "")
        qid = str((qs.get("qid") or [""])[0] or "")
        pub = self.q.publish(pid)
        if not pub:
            return self.err("测验不存在", 404)
        paper = self.q.paper(pub.get("paper_id"))
        if not paper:
            return self.err("试卷不存在", 404)
        q = next((x for x in (paper.get("questions") or [])
                  if str(x.get("id")) == qid and str(x.get("type")) == "web"), None)
        if not q:
            return self.err("网页设计题不存在", 404)
        d = self._read_draft_raw(pid, qid, row.get("id"))
        if not d:
            return self.ok(draft=None)
        # 2026-12-23：草稿文件必须属于当前学生，防止历史遗留/错号草稿串给新生
        if str(d.get("student_id") or "").strip() != str(row.get("id") or "").strip():
            return self.ok(draft=None)
        # 不把 base64 渲染图回传（体积大且编辑区用不到）
        return self.ok(draft={"html": str(d.get("html") or ""),
                              "title": str(d.get("title") or ""),
                              "name": str(d.get("name") or ""),
                              "ts": str(d.get("ts") or "")})

    def _read_draft_raw(self, pub, qid, sid):
        """读取本题草稿但不删除；无草稿 / 解密失败返回 None。"""
        dst = self._draft_path(pub, qid, sid)
        if not os.path.isfile(dst):
            return None
        try:
            import enc_ctx as _ENC
            with open(dst, "rb") as fh:
                raw = fh.read()
            try:
                raw = _ENC.dec_file(raw)
            except Exception:
                pass
            d = json.loads(raw.decode("utf-8"))
            return d if isinstance(d, dict) else None
        except Exception:
            return None

    def _take_draft(self, pub, qid, sid):
        """读取并删除本题草稿；无草稿返回 None。"""
        d = self._read_draft_raw(pub, qid, sid)
        dst = self._draft_path(pub, qid, sid)
        try:
            os.unlink(dst)
        except Exception:
            pass
        return d

    # ------------------------------------------------------------------ 图片
    def _save_images(self, sub_id, paper, answers):
        """把 dataURL 落到磁盘，answers 里只留只读 URL（quiz.json 不被撑爆）。"""
        qmap = {str(q.get("id")): q for q in (paper.get("questions") or [])}
        for qid, val in list((answers or {}).items()):
            q = qmap.get(str(qid)) or {}
            if str(q.get("type")) != "image" or not isinstance(val, dict):
                continue
            data = str(val.get("data") or "")
            m = re.match(r"^data:image/([a-zA-Z0-9+.-]+);base64,([A-Za-z0-9+/=\s]+)$", data)
            if not m:
                answers[qid] = {"name": str(val.get("name") or ""), "url": "", "size": 0}
                continue
            ext = "." + m.group(1).lower().replace("jpeg", "jpg")
            if ext not in _MIME:
                ext = ".png"
            try:
                raw = base64.b64decode(m.group(2), validate=True)
            except Exception:
                raw = b""
            if not raw or len(raw) > MAX_IMAGE:
                answers[qid] = {"name": str(val.get("name") or ""), "url": "", "size": 0}
                continue
            try:
                os.makedirs(self.files_dir, exist_ok=True)
                fn = "%s_%s%s" % (re.sub(r"[^A-Za-z0-9_-]", "", str(sub_id)),
                                  re.sub(r"[^A-Za-z0-9_-]", "", str(qid)), ext)
                try:
                    import enc_ctx as _ENC
                    raw_on_disk = _ENC.enc_file(raw) if _ENC.get_fek() else raw
                except Exception:
                    raw_on_disk = raw
                with open(os.path.join(self.files_dir, fn), "wb") as f:
                    f.write(raw_on_disk)
                answers[qid] = {"name": str(val.get("name") or "图片"), "size": len(raw),
                                "url": "/api/v2/quiz/file?sub=%s&q=%s" % (
                                    urllib.parse.quote(str(sub_id)), urllib.parse.quote(str(qid)))}
            except Exception:
                answers[qid] = {"name": str(val.get("name") or ""), "url": "", "size": 0}
        return answers

    def _save_files(self, sub_id, paper, answers, files, archive_out=None):
        """文件 / 文件夹题：multipart 附件逐份落盘，answers 里只留清单与 URL。

        支持普通题字段 file_<qid> 与小题字段 file_<qid>__s<no>。
        archive_out 为列表时，逐份追加归档信息 {label,name,src} 供按考生归档。
        """
        qmap = {str(q.get("id")): q for q in (paper.get("questions") or [])}
        qindex = {str(q.get("id")): i + 1 for i, q in enumerate(paper.get("questions") or [])}
        total = 0
        for f in (files or []):
            field = str(f.get("field") or "")
            if not field.startswith("file_"):
                continue
            raw_key = field[5:]
            sub_no = None
            if "__s" in raw_key:
                raw_key, sub_no = raw_key.split("__s", 1)
            qid = raw_key
            q = qmap.get(qid) or {}
            if sub_no is not None:
                # 小题文件题：确认该小题存在且类型为 file/image
                sb = next((x for x in (q.get("subQuestions") or [])
                           if str(x.get("no")) == str(sub_no)), None) or {}
                if str(sb.get("type")) not in ("file", "image"):
                    continue
                label = "第%d题-小题%s" % (qindex.get(qid, 0), sub_no)
            else:
                if str(q.get("type")) not in ("file", "image"):
                    continue
                label = "第%d题" % qindex.get(qid, 0)
            path = str(f.get("path") or "")
            raw = f.get("data") or b""
            fsize = int(f.get("size") or 0) if path else len(raw)
            if not (path or raw):
                continue
            total += fsize
            if fsize > 50 * 1024 * 1024 or total > 100 * 1024 * 1024:
                continue
            name = str(f.get("name") or "文件").replace("\\", "/")
            base = name.rsplit("/", 1)[-1][:120] or "文件"
            ext = os.path.splitext(base)[1].lower()
            if not re.match(r"^\.[a-z0-9]{1,8}$", ext):
                ext = ".bin"
            try:
                os.makedirs(self.files_dir, exist_ok=True)
                if sub_no is not None:
                    parent = answers.get(qid)
                    if not isinstance(parent, dict):
                        parent = {}
                    subs = parent.get("_subs")
                    if not isinstance(subs, dict):
                        subs = {}
                    cur = subs.get(str(sub_no))
                    if not isinstance(cur, dict) or cur.get("type") != "files":
                        cur = {"type": "files", "files": []}
                    n = len(cur["files"]) + 1
                    pre = re.sub(r"[^A-Za-z0-9_-]", "", str(sub_id))
                    qb = re.sub(r"[^A-Za-z0-9_-]", "", qid)
                    sbn = re.sub(r"[^A-Za-z0-9_-]", "", str(sub_no))
                    fn = "%s_%s_s%s_%d%s" % (pre, qb, sbn, n, ext)
                else:
                    cur = answers.get(qid)
                    if not isinstance(cur, dict) or cur.get("type") != "files":
                        cur = {"type": "files", "files": []}
                    n = len(cur["files"]) + 1
                    pre = re.sub(r"[^A-Za-z0-9_-]", "", str(sub_id))
                    qb = re.sub(r"[^A-Za-z0-9_-]", "", qid)
                    fn = "%s_%s_%d%s" % (pre, qb, n, ext)
                dst = os.path.join(self.files_dir, fn)
                if path:
                    import enc_ctx as _ENC
                    with open(path, "rb") as src, open(dst, "wb") as out:
                        _ENC.enc_file_stream(src, out)
                else:
                    try:
                        import enc_ctx as _ENC
                        blob = _ENC.enc_file(raw) if _ENC.get_fek() else raw
                    except Exception:
                        blob = raw
                    with open(dst, "wb") as fh:
                        fh.write(blob)
                if sub_no is not None:
                    file_url = "/api/v2/quiz/file?sub=%s&q=%s&n=%d&s=%s" % (
                        urllib.parse.quote(str(sub_id)), urllib.parse.quote(qid), n,
                        urllib.parse.quote(str(sub_no)))
                else:
                    file_url = "/api/v2/quiz/file?sub=%s&q=%s&n=%d" % (
                        urllib.parse.quote(str(sub_id)), urllib.parse.quote(qid), n)
                cur["files"].append({"name": name, "size": fsize, "n": n,
                                     "url": file_url})
                if sub_no is not None:
                    parent["_subs"] = subs
                    subs[str(sub_no)] = cur
                    answers[qid] = parent
                else:
                    answers[qid] = cur
                if archive_out is not None:
                    archive_out.append({"label": label, "name": base, "src": dst})
            except Exception:
                continue
        return answers
    def _thumb_bytes(self, src_path, body, qs):
        """作品墙缩略图：自动裁掉长图底部的纯色留白，再缩到小图并缓存。

        2026-12-23：网页预览.png 常见 2400×5000+ 全页长图，内容只占上部 1/3，
        下方全是页面背景色。卡片 object-fit:cover 居中裁切正好落在空白区，
        看起来像「图片不显示」；同时每张 5MB+，100 张要传几百 MB。
        这里按四边众数判背景色，取内容带按卡片比例裁切，输出 ~20KB JPEG。
        失败时原样返回，不影响取原图。
        """
        import io, os, time
        from collections import Counter
        try:
            from PIL import Image
        except Exception:
            return body
        try:
            tw = max(160, min(800, int((qs.get("w") or ["480"])[0])))
            th = max(100, min(500, int((qs.get("h") or ["230"])[0])))
        except Exception:
            tw, th = 480, 230
        cache_dir = os.path.join(self.files_dir, "_thumbs")
        try:
            st = os.stat(src_path)
            key = "%s_%d_%d_%d_%d.jpg" % (
                os.path.basename(src_path), int(st.st_mtime), st.st_size, tw, th)
        except Exception:
            key = "%s_%d_%d.jpg" % (os.path.basename(src_path), tw, th)
        cp = os.path.join(cache_dir, key)
        if os.path.isfile(cp):
            try:
                return open(cp, "rb").read()
            except Exception:
                pass
        try:
            im = Image.open(io.BytesIO(body))
            im.load()
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bgimg = Image.new("RGB", rgba.size, (255, 255, 255))
                bgimg.paste(rgba, mask=rgba.split()[-1])
                im = bgimg
            else:
                im = im.convert("RGB")
            small = im.copy()
            small.thumbnail((120, 400))
            sw, sh = small.size
            if sw < 2 or sh < 2:
                return body
            edge = ([small.getpixel((x, 0)) for x in range(sw)]
                    + [small.getpixel((x, sh - 1)) for x in range(sw)]
                    + [small.getpixel((0, y)) for y in range(sh)]
                    + [small.getpixel((sw - 1, y)) for y in range(sh)])
            bg = Counter(edge).most_common(1)[0][0]
            step = max(1, sh // 160)
            xstep = max(1, sw // 60)
            active = []
            for y in range(0, sh, step):
                hit = tot = 0
                for x in range(0, sw, xstep):
                    c = small.getpixel((x, y))
                    tot += 1
                    if abs(c[0] - bg[0]) + abs(c[1] - bg[1]) + abs(c[2] - bg[2]) > 36:
                        hit += 1
                if hit / max(1, tot) > 0.015:
                    active.append(y)
            scale = im.width / float(sw)
            if active:
                y0 = max(0, int(active[0] * scale) - 12)
                y1 = min(im.height, int(active[-1] * scale) + 12)
            else:
                y0, y1 = 0, im.height
            crop_h = min(im.height, max(1, int(im.width / (tw / float(th)))))
            if (y1 - y0) >= crop_h * 0.75:
                top = max(0, min(im.height - crop_h, (y0 + y1 - crop_h) // 2))
            else:
                top = max(0, y0 - int(crop_h * 0.04))
            crop = im.crop((0, top, im.width, min(im.height, top + crop_h)))
            if crop.height < crop_h:
                pad = Image.new("RGB", (crop.width, crop_h), bg)
                pad.paste(crop, (0, 0))
                crop = pad
            crop = crop.resize((tw, th), Image.LANCZOS)
            os.makedirs(cache_dir, exist_ok=True)
            tmp = cp + ".tmp%d" % os.getpid()
            crop.save(tmp, "JPEG", quality=82, optimize=True)
            os.replace(tmp, cp)
            return open(cp, "rb").read()
        except Exception:
            return body

    def _file(self, qs, thumb=False):
        s = self.h._session()
        if not s:
            return self.err("未登录", 401)
        sub = (qs.get("sub") or [""])[0]
        qid = (qs.get("q") or [""])[0]
        rows = [x for x in self.q.submissions() if str(x.get("id")) == sub]
        if not rows:
            return self.err("图片不存在", 404)
        rec = rows[0]
        if s.get("role") != "teacher" and str(s.get("student_id")) != str(rec.get("student_id")):
            return self.err("无权查看", 403)
        s_no = str((qs.get("s") or [""])[0] or "").strip()
        val = (rec.get("answers") or {}).get(qid) or {}
        if s_no and isinstance(val, dict):
            val = (val.get("_subs") or {}).get(s_no) or val
        n = str((qs.get("n") or [""])[0] or "").strip()
        if isinstance(val, dict) and val.get("type") == "files":
            # 文件 / 文件夹题：按序号取其中一份
            if not n.isdigit():
                return self.err("文件不存在", 404)
            url = "/api/v2/quiz/file"
        else:
            url = str(val.get("url") or "")
            # 2026-12-19：网页作品 web_files 的顶层 url 指向渲染图（带 &n=2），
            # 旧代码把 n 清空去找 sub_qid.ext（不存在）→ 批改端一直「图片不存在」。
            # 这里从 url 里把 n 解析出来，才能命中 sub_qid_2.png / _1.html 等真实文件。
            if url.startswith("/api/v2/quiz/file") and not n:
                try:
                    _u = urllib.parse.urlparse(url)
                    _qs = urllib.parse.parse_qs(_u.query)
                    n = str((_qs.get("n") or [""])[0] or "")
                except Exception:
                    n = ""
            # 2026-12-22：web_files 答卷若提交时预览图生成失败，顶层 url/preview 为空，
            # 但 HTML 与素材文件实际存在，且 assigned-file URL 已带 n。只要 n 合法就按序号取，
            # 否则批改端点网页文件会误报「图片不存在」、预览区裂图。
            if not url.startswith("/api/v2/quiz/file") and not (isinstance(val, dict) and val.get("type") == "web_files" and n.isdigit()):
                return self.err("图片不存在", 404)
        fn = "%s_%s%s%s" % (re.sub(r"[^A-Za-z0-9_-]", "", sub),
                            re.sub(r"[^A-Za-z0-9_-]", "", qid),
                            ("_s" + re.sub(r"[^A-Za-z0-9_-]", "", s_no)) if s_no else "",
                            ("_" + n) if n else "")
        found = None
        import mimetypes
        types = dict(_MIME)
        for ext in (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                    ".txt", ".zip", ".rar", ".7z", ".csv",
                    ".html", ".htm", ".css", ".js", ".json",
                    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
                    ".mp4", ".webm", ".mp3", ".wav"):
            types.setdefault(ext, mimetypes.guess_type("x" + ext)[0] or "application/octet-stream")
        for ext, mime in types.items():
            p = os.path.normpath(os.path.join(self.files_dir, fn + ext))
            if os.path.commonpath([os.path.abspath(self.files_dir), p]) != os.path.abspath(self.files_dir):
                continue
            if os.path.isfile(p):
                # 2026-12-19：UTF-8 网页必须显式声明 charset，否则浏览器按默认
                # 编码（GBK）解码，标题和正文都会乱码。
                if ext in (".html", ".htm"):
                    mime = "text/html; charset=utf-8"
                elif mime.startswith("text/") and "charset=" not in mime:
                    mime += "; charset=utf-8"
                found = (p, mime)
                break
        if not found:
            return self.err("图片不存在", 404)
        with open(found[0], "rb") as f:
            body = f.read()
        try:
            import enc_ctx as _ENC
            body = _ENC.dec_file(body)
        except Exception:
            return self.err("图片解密失败，请重新登录", 500)
        if thumb and found[1].startswith("image/") and found[1] != "image/svg+xml":
            body = self._thumb_bytes(found[0], body, qs)
            found = (found[0], "image/jpeg")
        self.h.send_response(200)
        self.h.send_header("Content-Type", found[1])
        self.h.send_header("Content-Length", str(len(body)))
        self.h.send_header("Cache-Control", "public, max-age=86400" if thumb else "no-store")
        self.h.send_header("X-Content-Type-Options", "nosniff")
        self.h.send_header("Content-Disposition",
                           "inline; filename*=UTF-8''" + urllib.parse.quote(os.path.basename(found[0])))
        self.h.end_headers()
        self.h.wfile.write(body)
        return True

    # ------------------------------------------------------------------ GET
    def get(self, path, qs):
        if path == "/api/v2/quiz/file":
            return self._file(qs)
        if path == "/api/v2/quiz/thumb":
            return self._file(qs, thumb=True)
        if path == "/api/v2/quiz/web-material":
            return self._web_material(qs)
        if path == "/api/v2/quiz/web-task":
            return self._web_task(qs)
        if path == "/api/v2/quiz/web-draft":
            return self._web_draft_get(qs)

        if path == "/api/v2/quiz/board":
            # 大屏实时看板只给教师：名单里有别班学号，学生端不该拿到
            if not self.teacher():
                return self.err("未登录", 401)
            return self._board(qs)

        if path == "/api/v2/quiz/teacher/overview":
            if not self.teacher():
                return self.err("未登录", 401)
            pubs = self.q.publishes()
            counts, names = self.roster()
            for p in pubs:
                ok, st = self.q.state(p, time.strftime("%Y-%m-%d %H:%M"))
                p["state"] = st
                p["open"] = ok
                p["paper_title"] = (self.q.paper(p.get("paper_id")) or {}).get("title", "（试卷已删除）")
                p["class_names"] = [names.get(str(c), str(c)) for c in (p.get("class_ids") or [])]
                p["submitted"] = len(self.q.latest_per_person(self.q.submissions(p.get("id"))))
                p["roster"] = sum(int(counts.get(str(c), 0)) for c in (p.get("class_ids") or []))
                p["grade_assign"] = p.get("grade_assign") or {}
            pubs.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
            # 2026-12-18：同卷同标题的重复发布（误点两次 / 恢复发布生成新号）
            # 在教师端也只列最新一条，否则成绩分析下拉里出现两个同名测验、
            # 发布列表里也看着像发了两遍。历史发布仍留在磁盘，不删数据。
            dedup, seen_key = [], set()
            for p in pubs:
                k = (str(p.get("paper_id") or ""), str(p.get("title") or ""),
                     tuple(sorted(str(x) for x in (p.get("class_ids") or []))))
                if k in seen_key:
                    continue
                seen_key.add(k)
                dedup.append(p)
            # 同组里若已有更「实」的一条，替换掉空壳：有提交 > 开放中 > 创建时间
            groups = {}
            for p in dedup:
                k = (str(p.get("paper_id") or ""), str(p.get("title") or ""),
                     tuple(sorted(str(x) for x in (p.get("class_ids") or []))))
                groups.setdefault(k, []).append(p)
            pubs = []
            for k, arr in groups.items():
                arr.sort(key=lambda x: (int(x.get("submitted") or 0) > 0,
                                        str(x.get("state") or "") == "open",
                                        str(x.get("created_at") or "")), reverse=True)
                pubs.extend(arr[:1])
            pubs.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
            papers = self.q.papers()
            papers.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
            return self.ok(papers=papers, publishes=pubs, classes=self.classes(),
                           now=self.now(), board=self._board_data(),
                           policy=self._policy_text())

        if path == "/api/v2/quiz/teacher/paper":
            if not self.teacher():
                return self.err("未登录", 401)
            p = self.q.paper((qs.get("id") or [""])[0])
            return self.ok(paper=p) if p else self.err("试卷不存在", 404)

        if path == "/api/v2/quiz/teacher/bank":
            if not self.teacher():
                return self.err("未登录", 401)
            return self.ok(bank=self.q.bank_list())

        if path == "/api/v2/quiz/teacher/sample":
            if not self.teacher():
                return self.err("未登录", 401)
            from quiz_import import SAMPLE
            return self.ok(sample=SAMPLE)

        if path == "/api/v2/quiz/teacher/stats":
            if not self.teacher():
                return self.err("未登录", 401)
            pid = (qs.get("pub") or [""])[0]
            if not self.q.publish(pid):
                return self.err("测验不存在", 404)
            cid = (qs.get("class") or [""])[0] or None
            counts, names = self.roster()
            st = self.q.stats(pid, cid, counts)
            # 导出成绩要在「序号」右边放考号：考号取学生档案的 exam_no/candidate_no/考号，
            # 没有考号就回退学号（与考号段分工同一口径）。rows 本身是提交记录，这里补一列。
            try:
                _stud = {}
                for _s in self.store.table_rows("students"):
                    _stud[str(_s.get("id"))] = _s
                for _r in st.get("rows") or []:
                    _sr = _stud.get(str(_r.get("student_id") or "")) or {}
                    _exam = ""
                    for _k in ("exam_no", "candidate_no", "考号"):
                        _v = str(_sr.get(_k) or "").strip()
                        if _v:
                            _exam = _v
                            break
                    _r["exam_no"] = _exam or str(_r.get("student_no") or "").strip()
            except Exception:
                pass
            for b in st["classes"]:
                b["class_name"] = names.get(str(b.get("class_id")), "") or b.get("class_name") or "未分班"
            # 班级列表按班级功能页的顺序(sort_order)与名称显示，不用统计里的字符串排序
            _cls = self.classes()
            _order = {str(c.get("id")): i for i, c in enumerate(_cls)}
            _name = {str(c.get("id")): str(c.get("name") or "") for c in _cls}
            for b in st["classes"]:
                _cid = str(b.get("class_id"))
                if _cid in _name and _name[_cid]:
                    b["class_name"] = _name[_cid]
            st["classes"].sort(key=lambda b: _order.get(str(b.get("class_id")), 10 ** 9))
            return self.ok(stats=st, classes=_cls, now=self.now())

        if path == "/api/v2/quiz/teacher/score-rows":
            # 成绩页「从测验导入」的数据源：只给行，真正的写库由前端走既有同步链路
            if not self.teacher():
                return self.err("未登录", 401)
            pid = (qs.get("pub") or [""])[0]
            cid = (qs.get("class") or [""])[0]
            pub = self.q.publish(pid)
            if not pub:
                return self.err("测验不存在", 404)
            rows = self.q.score_rows(pid, cid or None)
            paper = self.q.paper(pub.get("paper_id")) or {}
            _c, names = self.roster()
            return self.ok(rows=rows, publish=pub,
                           paper={"id": paper.get("id"), "title": paper.get("title"),
                                  "total": paper.get("total", 0)},
                           class_name=names.get(cid, ""), class_id=cid)

        if path == "/api/v2/quiz/teacher/assign-candidates":
            """批改分工的考生范围：只统计发布时段内已参加的考生（每人最后一次提交）。"""
            if not self.teacher():
                return self.err("未登录", 401)
            pid = (qs.get("pub") or [""])[0]
            pub = self.q.publish(pid)
            if not pub:
                return self.err("测验不存在", 404)
            lo = str(pub.get("open_at") or "").strip()
            hi = str(pub.get("close_at") or "").strip()
            # 2026-12-25：提交状态以资料库对应学生文件夹里的实际数据文件为准，
            # 不再按发布时段过滤 quiz.json 提交记录（重新发布改时段会误判）。
            # 设置补考会同步删除该学生归档文件，因此补考后自动变「未提交」。
            cw_nos, cw_pairs, cw_names = self._cw_submitted_keys()
            def _cw_hit(no, name):
                no = str(no or "").strip()
                name = str(name or "").strip()
                if no and no in cw_nos:
                    return True
                if no and name and (no + "|" + name) in cw_pairs:
                    return True
                return (not no) and bool(name) and name in cw_names
            # 有文件类题目的测验：以资料库学生文件夹为准；纯客观题测验：
            # 直接以本发布实际提交记录为准（不受重新发布的时段影响），补考删记录后自动未提交。
            use_cw = self._pub_needs_files(pub) and bool(cw_nos or cw_names)
            rows = self.q.latest_per_person(self.q.submissions(pid))
            taken = [r for r in rows if _cw_hit(
                r.get("student_no") or r.get("exam_no") or r.get("candidate_no"),
                r.get("name"))] if use_cw else rows
            # 考号优先取学生档案里的 exam_no / 考号，没有就退回学号（参与答卷里带的）。
            stud = {}
            try:
                for s in self.store.table_rows("students"):
                    stud[str(s.get("id"))] = s
            except Exception:
                pass

            def no_of(r):
                s = stud.get(str(r.get("student_id") or "")) or {}
                for k in ("exam_no", "candidate_no", "考号"):
                    v = str(s.get(k) or "").strip()
                    if v:
                        return v
                return str(r.get("student_no") or r.get("student_id") or "").strip()

            nos = [x for x in (no_of(r) for r in taken) if x]
            def nokey(s):
                try:
                    return (0, int(s), "")
                except Exception:
                    return (1, 0, s)
            nos.sort(key=nokey)
            # 按班级 / 题型给出份数，供分工列表逐行显示「这份范围有多少答卷」。
            by_class = {}
            try:
                for c in self.store.table_rows("classes"):
                    cid = str(c.get("id") or "")
                    if cid:
                        by_class[cid] = {"id": cid, "name": str(c.get("name") or ""), "count": 0}
            except Exception:
                pass
            for r in taken:
                cid = str(r.get("class_id") or "")
                e = by_class.setdefault(cid, {"id": cid,
                                              "name": str(r.get("class_name") or ""), "count": 0})
                e["count"] += 1
            # 2026-12-24：补考学生单列「补考班」虚拟班，批改分工可单独分配/批阅。
            # 同时把每个原班里的补考名单人数 / 已交人数带回去，方便数量旁核对。
            mk_list = ((pub.get("makeup") or {}).get("students") or [])
            if mk_list:
                name_to_cid = {str(v.get("name") or ""): k for k, v in by_class.items()
                               if not v.get("makeup") and v.get("name")}
                taken_mk = [r for r in taken if self.q._row_is_makeup(pub, r)]
                for x in mk_list:
                    cid = str(x.get("class_id") or "").strip()
                    if cid not in by_class:
                        cid = name_to_cid.get(str(x.get("class") or "").strip(), "")
                    if not cid:
                        continue
                    e = by_class.get(cid)
                    if not e or e.get("makeup"):
                        continue
                    e["makeup_count"] = int(e.get("makeup_count") or 0) + 1
                for r in taken_mk:
                    cid = str(r.get("class_id") or "").strip()
                    e = by_class.get(cid)
                    if e and not e.get("makeup"):
                        e["makeup_submitted"] = int(e.get("makeup_submitted") or 0) + 1
                by_class["__makeup__"] = {"id": "__makeup__", "name": "补考班",
                                          "count": len(taken_mk), "makeup": True,
                                          "makeup_count": len(mk_list),
                                          "makeup_submitted": len(taken_mk)}
            paper = self.q.paper(pub.get("paper_id")) or {}
            by_type = {k: 0 for k in ("file", "image", "essay")}
            qtypes = {}
            for q in (paper.get("questions") or []):
                if not isinstance(q, dict):
                    continue
                qt = str(q.get("type") or "")
                subtypes = {str(s.get("type") or "") for s in (q.get("subQuestions") or [])
                            if isinstance(s, dict)}
                qtypes[str(q.get("id"))] = qt if qt in by_type else next(
                    (t for t in subtypes if t in by_type), qt)
            for r in taken:
                seen = set()
                for k in (r.get("detail") or {}):
                    t = qtypes.get(str(k), "")
                    if t in by_type and t not in seen:
                        seen.add(t)
                        by_type[t] += 1
            # 2026-12-19：批改分工名单——本测验下发班级的全部考生（已提交 + 未提交），
            # 带考号 / 姓名 / 班级 / 是否提交，供前端按考号段搜索、排序、滚动核对。
            class_ids = [int(x) for x in (pub.get("class_ids") or []) if str(x).isdigit()]
            taken_ids = {str(r.get("student_id") or "") for r in taken}
            cname = {str(c.get("id")): str(c.get("name") or "")
                     for c in self.store.table_rows("classes")}
            people = []
            for s in self.store.table_rows("students"):
                cid = str(s.get("class_id") or "")
                if class_ids and (s.get("class_id") not in class_ids
                                  and str(s.get("class_id") or "") not in
                                  [str(x) for x in class_ids]):
                    continue
                exam = ""
                for k in ("exam_no", "candidate_no", "考号"):
                    v = str(s.get(k) or "").strip()
                    if v:
                        exam = v
                        break
                stu_no = exam or str(s.get("student_no") or "").strip()
                stu_name = str(s.get("name") or "").strip()
                people.append({"id": str(s.get("id") or ""),
                               "no": stu_no,
                               "name": stu_name,
                               "class": cname.get(cid, ""),
                               "submitted": _cw_hit(stu_no, stu_name) if use_cw
                                            else (str(s.get("id") or "") in taken_ids),
                               "makeup": self.q._row_is_makeup(pub, s)})
            people.sort(key=lambda p: nokey(p.get("no") or ""))
            # 2026-12-25：缺考名单与原因、补考名单明细一起带回，
            # 供「批改任务分配」点击缺考 / 补考人数直接查看具体学生信息。
            ga_cfg = pub.get("grade_assign") or {}
            abs_ids = [str(x) for x in (ga_cfg.get("absentees") or [])]
            abs_set = set(abs_ids)
            abs_reasons = ga_cfg.get("absent_reasons") if isinstance(ga_cfg.get("absent_reasons"), dict) else {}
            absent_students = [{"id": p["id"], "no": p["no"], "name": p["name"],
                                "class": p["class"],
                                "reason": str(abs_reasons.get(p["id"]) or "").strip()}
                               for p in people if p["id"] in abs_set]
            makeup_students = [{"id": p["id"], "no": p["no"], "name": p["name"],
                                "class": p["class"], "submitted": p["submitted"]}
                               for p in people if p["makeup"]]
            return self.ok(count=len(taken), total=len(taken),
                           no_from=nos[0] if nos else "", no_to=nos[-1] if nos else "",
                           open_at=lo, close_at=hi,
                           by_class=list(by_class.values()), by_type=by_type, nos=nos,
                           students=people,
                           absentees=abs_ids, absent_reasons=abs_reasons,
                           absent_students=absent_students, makeup_students=makeup_students)

        if path == "/api/v2/quiz/teacher/student-paper":
            """成绩明细表点姓名 → 先看列表再打开某位学生的完整答题试卷。教师专用。"""
            if not self.teacher():
                return self.err("未登录", 401)
            pid = (qs.get("pub") or [""])[0]
            sid = (qs.get("student") or [""])[0]
            pub = self.q.publish(pid)
            if not pub:
                return self.err("测验不存在", 404)
            rows = [x for x in self.q.submissions(pid)
                    if str(x.get("student_id")) == str(sid)]
            if not rows:
                return self.err("该学生没有提交记录", 404)
            rec = sorted(rows, key=lambda x: str(x.get("submitted_at") or ""))[-1]
            return self.ok(publish=pub, paper=self.q.paper(rec.get("paper_id")) or {},
                           submission=rec)

        if path == "/api/v2/quiz/student/list":
            s, row = self.me()
            if not s:
                return self.err("未登录", 401)
            if not row:
                return self.err("学生档案不存在", 404)
            cid = row.get("class_id")
            out, seen_pub = [], set()
            now_str = time.strftime("%Y-%m-%d %H:%M")
            # 2.0.71 多班：合并该生主班 + 兼属班下发的测验，按发布 id 去重。
            # 2026-12-18：同一份试卷 / 同一标题重复发布时（教师误点两次、恢复发布
            # 生成新发布号），学生端只显示最新的一条，避免「只发了一份却看到两份」。
            # 按 (paper_id, title) 取 created_at 最新的一条；不同试卷 / 不同标题仍分别显示。
            best = {}
            for c in student_class_ids(row):
                for p in self.q.visible_publishes(c, now_str):
                    # 2026-12-19：同一试卷 / 同一标题，即使分别发给不同班级（class_ids
                    # 不同）或重复发布，学生端也只显示最优的一条，避免「同名测验出现两次」。
                    key = (str(p.get("paper_id") or ""), str(p.get("title") or ""))
                    if not key[0] and not key[1]:
                        key = (str(p.get("id") or ""),)
                    old = best.get(key)
                    def rank(x):
                        # 有本人提交 > 开放中 > 更新时间新；避免留下一份「已关闭 0 次」的空壳
                        return (int(self.q.attempt_count(x.get("id"), s.get("student_id"))) > 0,
                                str(x.get("state") or "") == "open",
                                str(x.get("created_at") or ""))
                    if old is None or rank(p) > rank(old):
                        best[key] = p
            for key, p in best.items():
                    pid = str(p.get("id") or "")
                    if pid in seen_pub:
                        continue
                    seen_pub.add(pid)
                    d = dict(p)
                    # 显示策略由服务端在「提交回执」里执行，配置本身不下发给学生端
                    d.pop("show_answer", None)
                    d.pop("show_score", None)
                    d["paper_title"] = (self.q.paper(p.get("paper_id")) or {}).get("title", "")
                    d["attempts"] = self.q.attempt_count(p.get("id"), s.get("student_id"))
                    d["last"] = self._receipt(p, s.get("student_id"), False)
                    out.append(d)
            return self.ok(publishes=out, now=self.now(),
                           class_name=self.class_name(cid), class_id=cid)

        if path == "/api/v2/quiz/student/paper":
            import time as _t, traceback as _tb
            _t0 = _t.time()
            s, row = self.me()
            if not s:
                return self.err("未登录", 401)
            if not row:
                return self.err("学生档案不存在", 404)
            pid = (qs.get("pub") or [""])[0]
            pub = self.q.publish(pid)
            if not pub:
                return self.err("测验不存在", 404)
            my_classes = student_class_ids(row)
            if not set(my_classes) & set(int(x) for x in (pub.get("class_ids") or [])):
                return self.err("这份测验没有下发给你的班级", 403)
            ok, st = self.q.state(pub, time.strftime("%Y-%m-%d %H:%M"))
            if st == "draft":
                return self.err("测验尚未发布", 403)
            paper = self.q.paper_for_student(pub.get("paper_id"))
            if not paper:
                return self.err("试卷不存在", 404)
            # 试卷乱序（2026-12-28）：按「大题内部」打乱，说明块（desc/table）原位不动，
            # 不跨大题、不改动段落说明，避免情境材料与题目串位。同一学生 seed 稳定。
            mode = str(pub.get("shuffle") or "none")
            if mode in ("within_type", "all"):
                seed = str(s.get("student_id") or "") + "|" + str(pid)
                qs = list(paper.get("questions") or [])
                newqs = _shuffle_by_section(qs, mode, seed)
                paper = dict(paper); paper["questions"] = newqs
            safe = {k: pub.get(k) for k in ("id", "title", "course", "max_attempts",
                                            "allow_multiple", "open_at", "close_at",
                                            "allow_review")}
            safe["state"] = st
            safe["open"] = ok
            safe["attempts"] = self.q.attempt_count(pid, s.get("student_id"))
            try:
                self.store.audit("student", "paper-ok", "%s %s %.2fs q=%d" % (
                    pid, (s or {}).get("account") or "", _t.time() - _t0, len(paper.get("questions") or [])))
            except Exception:
                pass
            return self.ok(paper=paper, publish=safe, now=self.now(),
                           web_void=self._pub_void_ts(self.files_dir, pid, row.get("id"), paper),
                           class_name=self.class_name(row.get("class_id")),
                           student={"name": row.get("name"), "no": row.get("student_no")})

        if path == "/api/v2/quiz/web-void":
            s, row = self.me()
            if not s or not row:
                return self.err("未登录", 401)
            _vp = str((qs.get("pub") or [""])[0] or "")
            _vq = str((qs.get("qid") or [""])[0] or "")
            return self.ok(void_ts=self._void_ts(self.files_dir, _vp, _vq, row.get("id")))

        if path == "/api/v2/quiz/student/result":
            s, row = self.me()
            if not s:
                return self.err("未登录", 401)
            pid = (qs.get("pub") or [""])[0]
            pub = self.q.publish(pid)
            if not pub:
                return self.err("测验不存在", 404)
            return self.ok(receipt=self._receipt(pub, s.get("student_id"), True))

        return None      # 不是测验接口

    # ------------------------------------------------------------------ 回执
    def _receipt(self, pub, sid, with_detail):
        """按 show_answer / show_score 在出网前裁剪，绝不把答案发给不该看的人。"""
        rows = [x for x in self.q.submissions(pub.get("id"))
                if str(x.get("student_id")) == str(sid)]
        if not rows:
            return None
        rec = sorted(rows, key=lambda x: str(x.get("submitted_at") or ""))[-1]
        out = {"id": rec.get("id"), "attempt": rec.get("attempt"),
               "submitted_at": rec.get("submitted_at"), "needs_grade": bool(rec.get("needs_grade")),
               "show_answer": bool(pub.get("show_answer")),
               "show_score": bool(pub.get("show_score"))}
        if pub.get("show_score"):
            # 满分以当前试卷动态重算为准（兼容历史提交里固化的旧 total，
            # 例如父题按自身 score=6 而漏算文件小题 2+4+10=16 的旧数据）。
            _pp = self.q.paper(rec.get("paper_id")) or {}
            _dyn_full = _pp.get("total")
            if _dyn_full is None:
                _dyn_full = rec.get("full")
            out["score"] = rec.get("score")
            out["auto_full"] = _dyn_full
            out["full"] = _dyn_full
            # 2026-12-18：把客观题分与人工批阅分拆开下发，学生回执不再是一笔糊涂账。
            _detail = rec.get("detail") or {}
            _manual = 0.0
            for _d in _detail.values():
                if not isinstance(_d, dict):
                    continue
                if _d.get("manual"):
                    try:
                        _manual += float(_d.get("got") or 0)
                    except Exception:
                        pass
                for _s in (_d.get("subs") or []):
                    if isinstance(_s, dict) and _s.get("manual"):
                        try:
                            _manual += float(_s.get("manual_got") or 0)
                        except Exception:
                            pass
            _total = float(rec.get("score") or 0)
            out["manual_score"] = round(_manual, 2)
            out["auto_score"] = round(max(0.0, _total - _manual), 2)
        if pub.get("show_answer"):
            # 答案解析独立开关：只有「显示答案」+「开放解析」同时为真才下发，
            # 否则连字段都不带，避免学生从回执里翻到解析。
            with_analysis = bool(pub.get("show_analysis"))
            out["show_analysis"] = with_analysis
            paper = self.q.paper(rec.get("paper_id")) or {}
            ans = {}
            for q in (paper.get("questions") or []):
                qid = str(q.get("id") or "")
                ans[qid] = {"answer": q.get("answer"), "accept": q.get("accept") or [],
                            "pairs": q.get("pairs") or [],
                            "analysis": (str(q.get("analysis") or "") if with_analysis else "")}
                # 有小题父题：把各小题答案也放进回执，供「完整试卷 + 答案对照」展示。
                # 与学生取卷不同，回执已在 show_answer 出网裁剪层，仅老师允许时下发。
                subs = q.get("subQuestions") or []
                if isinstance(subs, list) and subs:
                    ans[qid]["subs"] = {str(sb.get("no") or ""): {
                        "answer": sb.get("answer"), "accept": sb.get("accept") or [],
                        "blanks": sb.get("blanks") or [],
                        "analysis": (str(sb.get("analysis") or "") if with_analysis else "")}
                        for sb in subs if isinstance(sb, dict)}
            out["answers"] = ans
            if with_detail:
                out["detail"] = rec.get("detail") or {}
                out["mine"] = rec.get("answers") or {}
        return out

    @staticmethod
    def _att_files(d):
        """学习单提交里的真实附件（带 URL / 名字），给大屏作品墙用。"""
        out, seen = [], set()
        fs = d.get("_files") if isinstance(d, dict) else None
        if isinstance(fs, list):
            for f in fs:
                if not isinstance(f, dict):
                    continue
                u = str(f.get("url") or "")
                if not u or u in seen:
                    continue
                seen.add(u)
                out.append({"url": u, "name": str(f.get("name") or "").split("/")[-1] or "文件"})
        if not out and isinstance(d, dict):
            a = d.get("attachment")
            for u in (a if isinstance(a, list) else ([a] if a else [])):
                u = str(u or "")
                if u and u not in seen:
                    seen.add(u)
                    out.append({"url": u, "name": u.split("?")[0].split("/")[-1] or "文件"})
        return out

    def _board_data(self):
        """同源合并：测验提交 + 学习单按钮提交 → 按窗口分组。"""
        act_subs = []
        try:
            for t in (self.act.tasks() or []):
                tid = t.get("task_id") or t.get("id")
                if not tid:
                    continue
                # ActivityStore.submissions() 返回的是已摊平的 data 字典本身
                # （按钮名在 data["按钮"]，时间/学号/姓名也都在这一层）。
                for d in (self.act.submissions(tid) or []):
                    if not isinstance(d, dict):
                        continue
                    _btn = " ".join(str(d.get("按钮") or d.get("button") or "").split())
                    # 2026-11-17：模拟提交（预览页 ?test=1）不再直接丢弃 ——
                    # 统一归到独立的「测试提交」窗口，老师课前能在大屏看到
                    # 链路是通的，又不会混进真实提交窗口。
                    # 学号以 TEST 开头也算（老数据没有 _test 标记时靠它认）。
                    _test = (bool(d.get("_test")) or _btn == "测试提交"
                             or str(d.get("学号") or d.get("student_no") or "")
                             .strip().upper().startswith("TEST"))
                    act_subs.append({"按钮": "测试提交" if _test else _btn,
                                     "test": _test,
                                     "data": d,
                                     # 来源任务号：大屏按窗口反查该清哪个 act_task
                                     "task": str(tid),
                                     "submitted_at": d.get("submitted_at") or "",
                                     "files": self._att_files(d),
                                     "has_file": bool(self._att_files(d) or d.get("file")
                                                      or d.get("作品链接"))})
        except Exception:
            pass
        return self.q.board(act_subs)

    def _heal_web_orphans(self):
        """修复历史脏数据：网页草稿已落盘、但提交记录没挂 web_files。

        2026-12-18 的 merged 未定义 bug 会让「只交网页题」的答卷先写记录、
        再在草稿转正时报错：quiz_files 里留下 <sub>_<qid>_1.html / _2.png，
        大屏却显示「含文件 0」、资料夹也没有作品。教师打开大屏时自动把这些
        孤儿文件补回答卷并归档，避免让学生重交。
        """
        import enc_ctx as _ENC
        healed = 0
        for rec in (self.q.submissions() or []):
            ans = dict(rec.get("answers") or {})
            pid = str(rec.get("publish_id") or "")
            pub = self.q.publish(pid)
            if not pub:
                continue
            paper = self.q.paper(pub.get("paper_id")) or {}
            questions = paper.get("questions") or []
            webqs = [(i + 1, str(q.get("id") or "")) for i, q in enumerate(questions)
                     if str(q.get("type")) == "web"]
            if not webqs:
                continue
            sid = re.sub(r"[^A-Za-z0-9_-]", "", str(rec.get("id") or ""))
            for idx, qid in webqs:
                cur = ans.get(qid)
                if isinstance(cur, dict) and str(cur.get("type")) == "web_files":
                    continue
                qb = re.sub(r"[^A-Za-z0-9_-]", "", qid)
                paths = sorted(glob.glob(os.path.join(
                    self.files_dir, sid + "_" + qb + "_*")))
                if not paths:
                    continue
                files, items, preview = [], [], ""
                html_bytes, png_bytes = b"", b""
                for p in paths:
                    m = re.search(r"_(\d+)\.([A-Za-z0-9]+)$", os.path.basename(p))
                    if not m:
                        continue
                    n, ext = int(m.group(1)), m.group(2).lower()
                    base = {1: "网页作品.html", 2: "网页预览.png"}.get(n) \
                        or ("附件%d.%s" % (n, ext))
                    try:
                        with open(p, "rb") as fh:
                            dec = fh.read()
                        if _ENC.get_fek():
                            try:
                                dec = _ENC.dec_file(dec)
                            except Exception:
                                pass
                    except Exception:
                        continue
                    one = {"name": base, "size": len(dec), "n": n,
                           "url": "/api/v2/quiz/file?sub=%s&q=%s&n=%d" % (
                               urllib.parse.quote(str(rec.get("id"))),
                               urllib.parse.quote(qid), n)}
                    if n == 1:
                        html_bytes = dec
                    if n == 2:
                        png_bytes = dec
                        one["preview"] = True
                        preview = one["url"]
                    files.append(one)
                    items.append({"label": "第%d题-网页设计" % idx,
                                  "name": base, "src": p, "_dec": dec})
                if not files:
                    continue
                ans[qid] = {"type": "web_files", "files": files,
                            "title": str(pub.get("title") or "网页设计作品")[:80],
                            "url": preview, "preview": preview}
                if self.q.update_submission(rec.get("id"), answers=ans):
                    healed += 1
                if items and _QUIZ_ARCHIVE_FN[0] and pub.get("course"):
                    try:
                        _QUIZ_ARCHIVE_FN[0](pub.get("course"),
                                            str(rec.get("class_name") or ""),
                                            str(rec.get("student_no") or ""),
                                            str(rec.get("name") or ""), items)
                    except Exception:
                        pass
                # 大屏作品墙：补推一次渲染图，历史提交也能看到网页作品
                if png_bytes and _QUIZ_WEB_BOARD_FN[0]:
                    try:
                        who = {"student_id": rec.get("student_id"),
                               "student_no": rec.get("student_no") or "",
                               "name": rec.get("name") or "",
                               "class_id": rec.get("class_id"),
                               "class_name": rec.get("class_name") or ""}
                        _QUIZ_WEB_BOARD_FN[0](pub, who,
                            ans[qid].get("title") or "网页设计作品",
                            png_bytes, html_bytes, str(rec.get("id") or ""))
                    except Exception:
                        pass
        return healed

    def _board(self, qs):
        # 教师打开大屏时顺手自愈历史孤儿网页文件（节流 60 秒）
        if time.time() - _WEB_HEAL_AT[0] > 60:
            _WEB_HEAL_AT[0] = time.time()
            try:
                self._heal_web_orphans()
            except Exception:
                pass
        task = (qs.get("task") or [""])[0]
        b = self._board_data()
        b["now"] = self.now()
        b["task"] = task
        return self.ok(board=b)

    @staticmethod
    def _policy_text():
        return {
            "screen": "大屏（上课页）：实时收件看板，只统计「谁交了 / 交到哪个窗口」，不显示答案与分数。",
            "quiz": "测验/检测页：唯一的逐题、分数、按班提交与成绩分析入口。",
            "scores": "成绩页：把某次测验某班成绩导入成一场考试，之后走既有成绩分析。",
            "rule": "三处读同一份提交；同一次发布同一名学生只算最后一次提交，不重复计数。",
        }

    # ------------------------------------------------------------------ POST
    def post(self, path, body):
        if not path.startswith("/api/v2/quiz/"):
            return None
        # 跨账号操作（如试卷分享）由 server 层注入的回调处理
        if self.cross_account:
            r = self.cross_account(self.h, path, body)
            if r is not None:
                return r
        if not self.teacher():
            # 学生提交 / 网页题提交单独走下面的学生分支
            if path not in ("/api/v2/quiz/student/submit", "/api/v2/quiz/web-submit",
                            "/api/v2/quiz/web-draft"):
                return self.err("未登录", 401)
        body = body if isinstance(body, dict) else {}

        if path == "/api/v2/quiz/teacher/paper/save":
            p = self.q.save_paper(body.get("paper") or body)
            if not p:
                return self.err("试卷内容不对")
            return self.ok(paper=p)

        # ---- 整份试卷导入（严格按标准试卷格式解析，支持先预览再载入） ----
        if path == "/api/v2/quiz/teacher/import":
            from quiz_import import parse_paper_text
            text = str(body.get("text") or "")
            res = parse_paper_text(text, str(body.get("title") or "导入试卷"))
            if not res.get("ok"):
                return self.err("；".join(res.get("errors") or ["解析失败"]))
            if body.get("preview"):
                return self.ok(preview=res["paper"], warnings=res.get("warnings") or [])
            p = self.q.save_paper(res["paper"])
            added = updated = 0
            if body.get("add_to_bank"):
                added, updated = self.q.bank_add(res["paper"].get("questions") or [])
            return self.ok(paper=p, warnings=res.get("warnings") or [],
                           bank_added=added, bank_updated=updated)

        # ---- Word / Excel 试卷导入（.docx / .xlsx 完整解析，.doc 文本兜底） ----
        if path == "/api/v2/quiz/teacher/import-file":
            from quiz_import import parse_office_blob
            fn = str(body.get("filename") or "")
            raw = str(body.get("data") or "")
            if raw.startswith("data:") and "," in raw:
                raw = raw.split(",", 1)[1]
            try:
                blob = base64.b64decode(raw, validate=False)
            except Exception:
                return self.err("文件内容读取失败，请重新选择文件")
            if not blob:
                return self.err("文件是空的")
            if len(blob) > 8 * 1024 * 1024:
                return self.err("文件超过 8MB，请精简后再导入")
            res = parse_office_blob(fn, blob, str(body.get("title") or "导入试卷"))
            if not res.get("ok"):
                return self.err("；".join(res.get("errors") or ["解析失败"]))
            if body.get("preview"):
                return self.ok(preview=res["paper"], warnings=res.get("warnings") or [],
                               kind=res.get("kind"), degraded=bool(res.get("degraded")))
            p = self.q.save_paper(res["paper"])
            if not p:
                return self.err("试卷内容不完整，未保存")
            added = updated = 0
            if body.get("add_to_bank"):
                added, updated = self.q.bank_add(res["paper"].get("questions") or [])
            return self.ok(paper=p, warnings=res.get("warnings") or [],
                           kind=res.get("kind"), degraded=bool(res.get("degraded")),
                           bank_added=added, bank_updated=updated)

        # ---- 答案文件导入：按题号一一匹配，先预览再写回 ----
        if path in ("/api/v2/quiz/teacher/answers/preview",
                    "/api/v2/quiz/teacher/answers/apply"):
            from wb_answer_import import parse_answer_text, match_answers, apply_answers, doc_blob_to_text
            pid = str(body.get("paper_id") or "")
            paper = self.q.paper(pid)
            if not paper:
                return self.err("请先选择要导入答案的试卷", 404)
            raw = str(body.get("text") or "")
            if body.get("filename"):
                fn = str(body.get("filename") or "")
                data = str(body.get("data") or "")
                if data.startswith("data:") and "," in data:
                    data = data.split(",", 1)[1]
                try:
                    blob = base64.b64decode(data, validate=False)
                except Exception:
                    return self.err("答案文件读取失败")
                if not blob:
                    return self.err("答案文件是空的")
                if len(blob) > 4 * 1024 * 1024:
                    return self.err("答案文件超过 4MB")
                if fn.lower().endswith(".doc"):
                    # 老式 .doc 是二进制 OLE，不能当 UTF-8 解；用 LibreOffice 转 docx 再读
                    doc_text = doc_blob_to_text(blob)
                    if not doc_text:
                        return self.err("无法读取 .doc 答案文件：请把答案另存为 .docx 或 .txt 后再导入")
                    raw = doc_text
                elif fn.lower().endswith((".docx", ".xlsx")):
                    from office_import import read_office
                    r = read_office(fn, blob)
                    if not r.get("ok"):
                        return self.err(r.get("msg") or "答案文件打不开")
                    lines = []
                    if r.get("kind") == "docx":
                        lines = [x for x in (r.get("paragraphs") or []) if x]
                    else:
                        lines = [" | ".join(str(c or "") for c in row)
                                 for row in (r.get("rows") or [])]
                    raw = "\n".join(lines)
                else:
                    raw = blob.decode("utf-8", "replace")
            if not raw.strip():
                return self.err("请先粘贴答案内容或选择答案文件")
            entries = parse_answer_text(raw)
            if not entries:
                return self.err("没读到答案：请按「1. A」「2. B 解析：…」每行一题写")
            matches, report = match_answers(paper, entries)
            if path.endswith("/preview"):
                return self.ok(report=report, matches=matches, paper_id=pid,
                               title=paper.get("title"))
            if not matches:
                return self.err("没有能匹配上的答案，未做任何修改")
            updated, applied = apply_answers(paper, matches)
            saved = self.q.save_paper(updated)
            if not saved:
                return self.err("写回试卷失败")
            return self.ok(paper=saved, applied=applied, report=report)

        # ---- 试题库 ----
        if path == "/api/v2/quiz/teacher/bank/add":
            pid = str(body.get("paper_id") or "")
            qs = body.get("questions")
            if not isinstance(qs, list):
                p = self.q.paper(pid)
                if not p:
                    return self.err("试卷不存在", 404)
                qs = p.get("questions") or []
            a, u = self.q.bank_add(qs)
            return self.ok(added=a, updated=u, total=len(self.q.bank_list()))

        if path == "/api/v2/quiz/teacher/bank/delete":
            return self.ok(deleted=self.q.bank_delete(body.get("id")))

        if path == "/api/v2/quiz/teacher/paper/from-bank":
            ids = body.get("ids") if isinstance(body.get("ids"), list) else []
            picked = self.q.bank_pick(ids)
            if not picked:
                return self.err("题库里没有选中的题目")
            p = self.q.save_paper({"title": str(body.get("title") or "题库组卷"),
                                   "course": str(body.get("course") or ""),
                                   "desc": "从试题库选择组成", "questions": picked})
            return self.ok(paper=p, count=len(picked))

        if path == "/api/v2/quiz/teacher/paper/append-bank":
            """把题库里选中的题追加到一份已有试卷（2026-11-07）。

            以前题库全选只有「新建试卷」一条路，想把几道好题补进已有卷子，
            只能手动重录。这里保留原题顺序，把选中题接在末尾。
            """
            ids = body.get("ids") if isinstance(body.get("ids"), list) else []
            pid = str(body.get("paper_id") or "").strip()
            p = self.q.paper(pid)
            if not p:
                return self.err("试卷不存在", 404)
            picked = self.q.bank_pick(ids)
            if not picked:
                return self.err("题库里没有选中的题目")
            qs = (p.get("questions") or []) + picked
            p2 = self.q.save_paper({"id": pid, "title": p.get("title"),
                                    "course": p.get("course"), "desc": p.get("desc"),
                                    "questions": qs})
            return self.ok(paper=p2, added=len(picked), total=len(qs))

        if path == "/api/v2/quiz/teacher/paper/delete":
            pid = str(body.get("id") or "")
            try:
                # 已发布的试卷不能删：发布记录会指向不存在的试卷
                used = [p for p in (self.q.publishes() or [])
                        if str(p.get("paper_id") or "") == pid]
                if used:
                    return self.err("这份试卷已被发布使用，请先删除对应测验", 403)
                ok = self.q.delete_paper(pid)
                return self.ok(deleted=ok) if ok else self.err("试卷不存在", 404)
            except Exception as e:
                import traceback as _tb
                try:
                    self.store.audit("teacher", "paper-delete-err",
                                     "%s %s" % (pid, _tb.format_exc()[-600:]))
                except Exception:
                    pass
                # 2026-12-28：内存里已删、落盘后后置异常时，核实确实已不在就回成功
                try:
                    if pid not in (self.q.data.get("papers") or {}):
                        return self.ok(deleted=True)
                except Exception:
                    pass
                return self.err("删除失败：" + str(e)[:80], 500)

        if path == "/api/v2/quiz/teacher/publish/save":
            raw = body.get("publish") or body
            pid = str(raw.get("paper_id") or "")
            if not self.q.paper(pid):
                return self.err("请先选择一份试卷")
            if not (raw.get("class_ids") or []):
                return self.err("请至少选择一个班级")
            # 发放必须填时间（2.0.41）：没时间窗的测验没法自动收口，
            # 以前靠「手动结束」按钮补救，现在从源头要求填清楚。
            # 草稿（draft）可以先空着，正式发布才卡。
            if str(raw.get("status") or "published") != "draft":
                if not str(raw.get("open_at") or "").strip():
                    return self.err("请填写开始时间（不填就没法控制什么时候能作答）")
                if not str(raw.get("close_at") or "").strip():
                    return self.err("请填写结束时间（到点自动收卷，不用老师盯着）")
                if str(raw.get("close_at")).strip() <= str(raw.get("open_at")).strip():
                    return self.err("结束时间要晚于开始时间")
            # 2026-12-23：已有批改成绩时禁止切换试卷，避免成绩与新卷错配；
            # 时间/状态调整会保留 grade_assign（见 _clean_publish），批改成绩不丢。
            old_pub = self.q.publish(str(raw.get("id") or "")) if raw.get("id") else None
            if old_pub and str(old_pub.get("paper_id") or "") != str(raw.get("paper_id") or ""):
                graded_n = sum(1 for x in self.q.submissions(str(old_pub.get("id")))
                               if x.get("graded") or (x.get("grade_reviews")))
                if graded_n:
                    return self.err("该测验已有 %d 份批改成绩，不能更换试卷；请先处理成绩或新建发布" % graded_n, 409)
            p = self.q.save_publish(raw)
            bump({"kind": "publish", "pub": p.get("id"), "window": p.get("window")})
            self.notify()
            return self.ok(publish=p)

        if path == "/api/v2/quiz/teacher/publish/close":
            # 手动结束（2.0.41）：只对「没设开始/结束时间」的测验开放。
            # 有时间窗的测验由时间自动收口，多一个按钮反而容易误关。
            pid = str(body.get("id") or "")
            pub = next((p for p in (self.q.publishes() or [])
                        if str(p.get("id")) == pid), None)
            if not pub:
                return self.err("测验不存在", 404)
            if str(pub.get("open_at") or "").strip() or str(pub.get("close_at") or "").strip():
                return self.err("这个测验设了时间，会按时间自动结束，不用手动关", 403)
            pub = dict(pub)
            pub["status"] = "closed"
            p = self.q.save_publish(pub)
            bump({"kind": "publish", "pub": p.get("id"), "window": p.get("window")})
            self.notify()
            return self.ok(publish=p, closed=True,
                           msg="测验已结束，学生端立刻不能作答")

        if path == "/api/v2/quiz/teacher/publish/delete":
            ok = self.q.delete_publish(body.get("id"))
            if not ok:
                return self.err("测验不存在", 404)
            bump({"kind": "publish-delete"})
            self.notify()
            return self.ok(deleted=True)

        if path == "/api/v2/quiz/teacher/sub-delete":
            # 教师后台删除学生提交：记录删除后 attempt_count 自然减少，学生可重新提交。
            if not self.teacher():
                return self.err("未登录", 401)
            sid = str(body.get("sub") or "")
            name_q = str(body.get("name") or "").strip()
            no_q = str(body.get("no") or "").strip()
            rec = self.q.delete_submission(sid) if sid else None
            # 2026-12-21 23:00：sub_id 来自看板快照，学生重交后会变，第一次删常拿到
            # 失效号 → 404 → 老师要点第二次。这里按姓名/学号兜底：只要认得人，
            # 就能一次删净，彻底不依赖 sub_id 新旧。
            if not rec and (name_q or no_q):
                for cand in list(self.q.submissions() or []):
                    cno = str(cand.get("student_no") or "").strip()
                    cnm = str(cand.get("name") or "").strip()
                    if ((no_q and cno == no_q) or (name_q and cnm == name_q)):
                        rec = self.q.delete_submission(str(cand.get("id")))
                        if rec:
                            sid = str(rec.get("id"))
                            break
            if not rec:
                return self.err("提交记录不存在", 404)
            removed = 0
            if _QUIZ_UNARCHIVE_FN[0]:
                try:
                    rr = _QUIZ_UNARCHIVE_FN[0](rec) or {}
                    removed = int(rr.get("removed") or 0)
                except Exception:
                    pass
            # 2026-12-21 20:40：同一学生在同一发布下若因反复重交留下多条历史提交，
            # 看板 latest_per_person 只显示最新一条；只删最新那条后旧的那条又会
            # 浮现出来，老师要连点两三次删除。这里一次把该生该发布的所有提交
            # 连同各自归档副本一起删净，一次点击就彻底删除。
            pid = str(rec.get("publish_id") or "")
            sid_who = str(rec.get("student_id") or "").strip()
            no_who = str(rec.get("student_no") or "").strip()
            extra = 0
            try:
                for other in list(self.q.submissions(pid) or []):
                    if str(other.get("id")) == str(sid):
                        continue
                    o_sid = str(other.get("student_id") or "").strip()
                    o_no = str(other.get("student_no") or "").strip()
                    same = ((sid_who and o_sid and o_sid == sid_who)
                            or (no_who and o_no and o_no == no_who))
                    if not same:
                        continue
                    if self.q.delete_submission(str(other.get("id"))):
                        extra += 1
                        if _QUIZ_UNARCHIVE_FN[0]:
                            try:
                                rr2 = _QUIZ_UNARCHIVE_FN[0](other) or {}
                                removed += int(rr2.get("removed") or 0)
                            except Exception:
                                pass
            except Exception:
                pass
            # 2026-12-23：作废标记只在「旧页面仍开着」时用于拒绝回写；
            # 删除成功后学生重新进入应拿到干净的 void_ts=0，避免「提交失败」。
            # 旧页面若自动保存，会因 void_ts 不匹配被 _web_draft 正常拒绝。
            try:
                _vp = self._void_path(self.files_dir, pid2, qids2[0] if qids2 else "", sid2)
                if os.path.isfile(_vp):
                    os.unlink(_vp)
            except Exception:
                pass
            # 2026-12-21 22:50：删除提交时同步清掉该学生该题的网页草稿，
            # 否则草稿仍在服务器，学生重新进入设计器回读「已恢复上次暂存」，
            # 不改代码再点提交答卷 → 草稿再次转正 → 大屏「删了又冒出新文件」。
            drafts_removed = 0
            try:
                pid2 = str(rec.get("publish_id") or "")
                sid2 = str(rec.get("student_id") or "").strip()
                pub2 = self.q.publish(pid2) if pid2 else None
                paper2 = self.q.paper(pub2.get("paper_id")) if pub2 else None
                qids2 = [str(q.get("id")) for q in (paper2.get("questions") or [])
                         if str(q.get("type")) == "web"] if paper2 else []
                # ① 按档案 id 精确删：草稿文件名就是 _draft_<档案id>_<pub>_<qid>.json
                for qid2 in qids2:
                    cand = self._draft_path(pid2, qid2, sid2)
                    if os.path.isfile(cand):
                        try:
                            os.unlink(cand); drafts_removed += 1
                        except Exception:
                            pass
                # ② 兜底：扫描草稿，按内容里的 pub + student_id 匹配再删
                #    （兼容草稿 student_id 与提交记录不一致的历史遗留）
                seen = set()
                for df in list(glob.glob(os.path.join(self.files_dir, "_draft_*")) or []):
                    if df in seen:
                        continue
                    seen.add(df)
                    try:
                        import enc_ctx as _ENC
                        raw = open(df, "rb").read()
                        try:
                            raw = _ENC.dec_file(raw)
                        except Exception:
                            pass
                        obj = json.loads(raw.decode("utf-8"))
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if str(obj.get("pub") or "") != pid2:
                        continue
                    if sid2 and str(obj.get("student_id") or "").strip() == sid2:
                        try:
                            os.unlink(df); drafts_removed += 1
                        except Exception:
                            pass
            except Exception:
                pass
            # 2026-12-22 00:12：同步删掉 _quiz_web_board 推到活动作品墙的副本
            # （网页作品.png + 网页源码.html），否则老师删完测验提交后大屏仍留着
            # 那两个文件，看起来「删一次没删掉」，还得点第二次。
            if _QUIZ_WEB_BOARD_DEL_FN[0]:
                try:
                    removed += int(_QUIZ_WEB_BOARD_DEL_FN[0](rec, pub2) or 0)
                except Exception:
                    pass
            # 2026-12-21 23:15：防重交锁——写作废时间戳。学生端页面若还开着，
            # 每 15s 自动保存草稿前会比对这个时间戳，发现被老师作废就停止保存、
            # 回到模板，杜绝「删了又自动重交」。
            # 2026-12-23：不再写永久作废标记，改为只清草稿 + 会话黑名单；
            # 否则即使老师删了记录、设置了多次提交，学生重进仍可能撞上旧 void_ts。
            _void_keep = False
            bump({"kind": "submit-delete", "pub": rec.get("publish_id"),
                  "window": rec.get("window")})
            self.notify()
            return self.ok(deleted=True, removed=removed, extra=extra,
                           drafts_removed=drafts_removed,
                           msg="提交记录已删除，草稿已清空，学生可以重新提交")

        if path == "/api/v2/quiz/teacher/grade-assign/save":
            _ga_pub = self.q.publish(body.get("pub"))
            if not _ga_pub:
                return self.err("测验不存在", 404)
            _why = self._grade_gate(_ga_pub)
            if _why:
                return self.err(_why, 403)
            cfg = body.get("config") if isinstance(body.get("config"), dict) else {}
            pub = self.q.set_grade_assign(body.get("pub"), cfg)
            if not pub:
                return self.err("测验不存在", 404)
            return self.ok(publish=pub)

        if path == "/api/v2/quiz/teacher/grade":
            # 人工批阅简答 / 图片上传题（按题目给分，服务端复核上限）
            sid = str(body.get("sub") or "")
            marks = body.get("marks") if isinstance(body.get("marks"), dict) else {}
            rec = next((x for x in self.q.submissions() if str(x.get("id")) == sid), None)
            if not rec:
                return self.err("提交不存在", 404)
            _g_pub = self.q.publish(rec.get("publish_id"))
            _why = self._grade_gate(_g_pub)
            if _why:
                return self.err(_why, 403)
            n = self.q.grade_submission(sid, marks) if hasattr(self.q, "grade_submission") else 0
            return self.ok(graded=n)

        if path == "/api/v2/quiz/teacher/makeup":
            # 2026-12-23：补考——按勾选学生一次删净提交 / 草稿 / 归档 / 作废标记 / 作品墙副本
            return self._makeup(body)

        if path == "/api/v2/quiz/teacher/makeup-clear":
            # 2026-12-24：结束补考监控，大屏恢复完整视图（不动任何提交与成绩）
            pid = str(body.get("pub") or "")
            if pid:
                self.q.set_makeup(pid, [])
            else:
                for p in self.q.publishes():
                    self.q.set_makeup(p.get("id"), [])
            bump({"kind": "makeup", "pub": pid})
            self.notify()
            return self.ok(msg="已结束补考监控，大屏恢复正常视图")

        if path == "/api/v2/quiz/student/submit":
            return self._submit(body)

        # ---- 网页设计题：教师上传 / 删除素材，学生提交 ----
        if path == "/api/v2/quiz/web-material":
            return self._web_material_upload(body)
        if path == "/api/v2/quiz/web-material-delete":
            return self._web_material_delete(body)
        if path == "/api/v2/quiz/web-submit":
            return self._web_submit(body)
        if path == "/api/v2/quiz/web-void":
            s, row = self.me()
            if not s or not row:
                return self.err("未登录", 401)
            _vp = str((qs.get("pub") or [""])[0] or "")
            _vq = str((qs.get("qid") or [""])[0] or "")
            return self.ok(void_ts=self._void_ts(self.files_dir, _vp, _vq, row.get("id")))

        if path == "/api/v2/quiz/web-draft":
            return self._web_draft(body)

        return None

    # ------------------------------------------------------------------ 提交
    def _submit(self, body):
        s, row = self.me()
        if not s:
            return self.err("未登录", 401)
        if not row:
            return self.err("学生档案不存在", 404)
        pid = str(body.get("pub") or "")
        pub = self.q.publish(pid)
        if not pub:
            return self.err("测验不存在", 404)
        cid = row.get("class_id")
        my_classes = student_class_ids(row)
        hit = next((c for c in my_classes
                    if c in [int(x) for x in (pub.get("class_ids") or [])]), None)
        if hit is None:
            return self.err("这份测验没有下发给你的班级", 403)
        # 兼属班学生提交时，用真正命中测验的那个班做归属（成绩按班分析才对）。
        cid = hit
        paper = self.q.paper(pub.get("paper_id"))
        if not paper:
            return self.err("试卷不存在", 404)
        answers = body.get("answers") if isinstance(body.get("answers"), dict) else {}
        # 图片先落盘（判分前做，答卷里只留 URL）
        answers = self._save_images("tmp%s" % int(time.time() * 1000), paper, answers)
        # 合并后的答案：普通文件题与网页草稿都要往这里写。
        # 2026-12-18 修复：以前只在 body 带 _files 时才定义 merged，
        # 只交网页题（没有普通附件）时草稿转正会 UnboundLocalError ——
        # 提交记录已经写入，但网页文件/渲染图没挂上、也没归档。
        merged = dict(answers)
        # 2026-12-21 23:40：老师删除后，旧答卷页若仍点「提交答卷」，必须先判废。
        # 原来只会在草稿转正时跳过旧草稿，但空记录已经建好，大屏又冒出一条，
        # 老师就得点第二次删除。这里在任何记录落库前直接拒绝旧草稿。
        for _q in (paper.get("questions") or []):
            if str(_q.get("type")) != "web":
                continue
            _qid = str(_q.get("id") or "")
            _cur_void = self._void_ts(self.files_dir, pid, _qid, row.get("id"))
            _d = self._read_draft_raw(pid, _qid, row.get("id"))
            if _cur_void and _d and int(_d.get("void_ts") or 0) < _cur_void:
                try:
                    os.unlink(self._draft_path(pid, _qid, row.get("id")))
                except Exception:
                    pass
                return self.err("老师已删除本次提交，请刷新后重新进入测验", 409)
        # 2026-12-21 23:52：老师删除时草稿也已清空，旧答卷页若再点「提交答卷」，
        # 仅靠上面的草稿判废会漏掉，从而凭空建出一条空记录（老师要点第二次删除）。
        # 这里用 student/paper 下发的作废基准在任何记录落库前直接拦住旧页面。
        _pub_void = self._pub_void_ts(self.files_dir, pid, row.get("id"), paper)
        if _pub_void and int(body.get("void_ts") or 0) < _pub_void:
            return self.err("老师已删除本次提交，请刷新后重新进入测验", 409)
        who = {
            "student_id": s.get("student_id"),
            "student_no": row.get("student_no") or "",
            "name": row.get("name") or "",
            "class_id": cid,
            "class_name": self.class_name(cid),
        }
        # 2026-12-23：双击/多标签重复提交时，第二次常常拿不到已转正的网页草稿，
        # 会凭空建出一条「空答卷」，覆盖大屏最近提交明细里的文件图标。
        # 若 120 秒内该生已有提交，且本次没有任何答案/附件/网页草稿，直接拒绝。
        _has_web_draft = False
        for _q in (paper.get("questions") or []):
            if str(_q.get("type")) != "web":
                continue
            _d = self._read_draft_raw(pid, str(_q.get("id") or ""), row.get("id"))
            if _d and str(_d.get("html") or "").strip():
                _has_web_draft = True
                break
        if (answers or body.get("_files") or _has_web_draft):
            pass
        else:
            _since = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - 120))
            _recent = [r for r in self.q.submissions(pid)
                       if str(r.get("student_id") or "") == str(row.get("id") or "")
                       and str(r.get("submitted_at") or "") >= _since]
            if _recent:
                return self.err("刚刚已提交成功，请勿重复点击提交；如需再次提交请先完成题目内容", 409)
        rec, err = self.q.add_submission(pub, paper, who, answers,
                                         now=time.strftime("%Y-%m-%d %H:%M"))
        if err:
            return self.err(err, 403)
        # 图片文件名带的是临时前缀，落库后按 sub_id 重命名一次
        self._rename_images(rec, paper)
        # 文件 / 文件夹题：拿到服务端提交号后再落盘，回执里只留附件清单
        archive_items = []
        if body.get("_files"):
            # 2026-12-18：文件答案只覆盖文件字段，绝不能把同一次提交里的
            # 填空 / 选择 / 判断小题答案整包替换掉（以前这里会用 fa 覆盖 answers，
            # 造成学生明明填了两个空、回执却显示「未作答」）。
            fa = self._save_files(rec.get("id"), paper, {}, body.get("_files"), archive_items)
            for qid, val in (fa or {}).items():
                if isinstance(val, dict) and val.get("type") == "files":
                    merged[qid] = val
                elif isinstance(val, dict) and isinstance(val.get("_subs"), dict):
                    cur = dict(merged.get(qid) or {})
                    subs = dict(cur.get("_subs") or {})
                    for no, sv in (val.get("_subs") or {}).items():
                        if isinstance(sv, dict) and sv.get("type") == "files":
                            subs[str(no)] = sv
                    cur["_subs"] = subs
                    merged[qid] = cur
            rec = self.q.update_submission(rec.get("id"), answers=merged) or rec
        # 网页设计题草稿转正：答卷提交时把设计器暂存的作品落成正式文件。
        # 网页作品与素材按文件题同一套多文件流程落盘、归档时自动建子文件夹。
        web_drafts = self._promote_web_drafts(pid, paper, rec.get("id"), row, archive_items)
        if web_drafts:
            for qid, ans, png_bytes, html_bytes in web_drafts:
                merged[qid] = ans
                # 大屏作品墙：和像素画一样推一条带预览图的作品
                if png_bytes and _QUIZ_WEB_BOARD_FN[0]:
                    try:
                        _QUIZ_WEB_BOARD_FN[0](pub, who, ans.get("title") or "网页设计作品",
                                              png_bytes, html_bytes, rec.get("id"))
                    except Exception:
                        pass
            rec = self.q.update_submission(rec.get("id"), answers=merged) or rec
        # 按考生归档到「提交资料保存位置」（course 为空则跳过）
        if archive_items and _QUIZ_ARCHIVE_FN[0] and pub.get("course"):
            try:
                _QUIZ_ARCHIVE_FN[0](pub.get("course"), who.get("class_name", ""),
                                    who.get("student_no", ""), who.get("name", ""),
                                    archive_items)
            except Exception:
                pass
        bump({"kind": "submit", "pub": pid, "window": pub.get("window"),
              "class_id": cid, "student_no": who["student_no"]})
        self.notify()
        return self.ok(receipt=self._receipt(pub, s.get("student_id"), True),
                       submitted_at=rec.get("submitted_at"))

    def _promote_web_drafts(self, pid, paper, sub_id, row, archive_items):
        """答卷提交时，把该生本题的网页草稿转正为正式文件答案。

        HTML + 渲染图 + 题目素材一起落盘并追加归档项；归档项带 flat=True，
        直接写进默认的学生姓名文件夹，不再额外建「第N题-网页设计」子目录
        （见 _quiz_archive_files）。返回 [(qid, ans, png_bytes, html_bytes), ...]。
        """
        out = []
        sid = row.get("id") if isinstance(row, dict) else None
        pid = str(pid or "")
        for q in (paper.get("questions") or []):
            if str(q.get("type")) != "web":
                continue
            qid = str(q.get("id") or "")
            draft = self._take_draft(pid, qid, sid)
            if not draft or not str(draft.get("html") or "").strip():
                continue
            # 删除前存下的草稿不能再被「提交答卷」转正。
            cur_void = self._void_ts(self.files_dir, pid, qid, sid)
            if cur_void and int(draft.get("void_ts") or 0) < cur_void:
                continue
            body = {"html": draft.get("html") or "", "png": draft.get("png") or "",
                    "title": draft.get("title") or ""}
            ans, png_bytes, html_bytes = self._save_web_files(
                sub_id, qid, paper, body, archive_items)
            out.append((qid, ans, png_bytes, html_bytes))
        return out

    def _rename_images(self, rec, paper):
        """把临时名换成 <sub_id>_<qid>，同时把答卷里的 url 指到正式记录。"""
        sub = str(rec.get("id") or "")
        qids = {str(q.get("id")) for q in (paper.get("questions") or [])
                if str(q.get("type")) == "image"}
        changed = False
        with self.q.lock:
            for x in self.q.data["submissions"]:
                if str(x.get("id")) != sub:
                    continue
                for qid in qids:
                    val = (x.get("answers") or {}).get(qid)
                    if not isinstance(val, dict) or not val.get("url"):
                        continue
                    for ext in _MIME:
                        tmp = val["url"].split("sub=", 1)[-1].split("&", 1)[0]
                        old = os.path.join(self.files_dir,
                                           "%s_%s%s" % (re.sub(r"[^A-Za-z0-9_-]", "", tmp),
                                                        re.sub(r"[^A-Za-z0-9_-]", "", qid), ext))
                        if not os.path.isfile(old):
                            continue
                        new = os.path.join(self.files_dir, "%s_%s%s" % (sub, qid, ext))
                        try:
                            os.replace(old, new)
                        except Exception:
                            pass
                        val["url"] = "/api/v2/quiz/file?sub=%s&q=%s" % (
                            urllib.parse.quote(sub), urllib.parse.quote(qid))
                        changed = True
                        break
                break
            if changed:
                self.q._save()
