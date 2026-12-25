#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""课堂活动数据仓（自研内嵌）

职责边界
--------
只做「活动 + 提交 + 附件」三件事，**不做登录**：
教师身份来自工作台的会话（wb_sid），学生身份来自服务端签发的票（wbT），
两者都在 server.py 里判定完再调用这里。数据模型认识「班级 / 学号」——
身份落成列（sid / name / cls），提交率、缺交名单、按班统计可以直接查。

对外契约（前端与自定义页面按此解析）
------------------------------------
  GET  /api/act/tasks            → {success, tasks:[{task_id,title,api}]}
  GET  /api/act/<task>           → 等同 /all
  GET  /api/act/<task>/all       → {submissions, total_submissions, task_id, task_title}
  GET  /api/act/<task>/count     → {total_submissions}
  POST /api/act/<task>           → 收提交（JSON / 表单 / multipart 文件）
附件 URL 用 `/static/uploads/<task>/<file>`，课件库归档、自定义大屏
（window.ACT_DATA）都按这个格式解析，所以格式不能改。

仅标准库：sqlite3 + email（解析 multipart）+ csv。
"""
import csv
import io
import json
import os
import random
import re
import sqlite3
import string
import threading
import time
import uuid

try:                                   # 文件名错码还原（2026-11-05）
    from core.textfix import fix_filename
except Exception:                      # 独立运行时（没有 app 在 sys.path）不阻断
    def fix_filename(name, max_len=0):
        return str(name or "")

# 单个文件与整份提交的上限：与 server.py 里的学生提交中转保持一致
MAX_FILE = 40 * 1024 * 1024
MAX_TOTAL = 40 * 1024 * 1024
# 允许直出的类型（其余一律按附件下载，避免在站点同源下执行脚本）
_INLINE_EXT = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "svg",
               "pdf", "mp4", "webm", "ogg", "mp3", "wav", "m4a", "txt"}
_SID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def gen_task_id(n=11):
    """11 位活动号（小写字母 + 数字，与历史活动号风格一致）。"""
    alpha = string.ascii_lowercase + string.digits
    return "".join(random.choice(alpha) for _ in range(n))


def _safe_ext(name):
    ext = os.path.splitext(str(name or ""))[1].lstrip(".").lower()
    if not ext or not re.match(r"^[a-z0-9]{1,8}$", ext):
        return ""
    return ext


def parse_multipart(raw, ctype):
    """解析 multipart/form-data → (fields, files)。

    Python 3.13 已删除 cgi 模块，这里用 email 包解析（它本来就实现 RFC 2046，
    中文文件名、RFC2231 编码都能认）。standard library only。
    """
    from email.parser import BytesParser
    from email.policy import default as _policy

    fields, files = {}, []
    if not raw:
        return fields, files
    head = ("Content-Type: %s\r\nMIME-Version: 1.0\r\n\r\n" % ctype).encode("utf-8", "replace")
    try:
        msg = BytesParser(policy=_policy).parsebytes(head + raw)
    except Exception:
        return fields, files
    if not msg.is_multipart():
        return fields, files
    for part in msg.iter_parts():
        cd = str(part.get("Content-Disposition") or "")
        if "form-data" not in cd.lower():
            continue
        name = part.get_param("name", header="content-disposition") or ""
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename:
            # 中文文件名走 HTTP 头，历史上有三种解码口径（latin-1 / ascii+
            # surrogateescape / 客户端 GBK），错一环名字就是乱码，而且会
            # 一路存进 act_file.orig、被归档原样复制进「资料」。这里在入库
            # 前统一还原（2026-11-05 牛哥反馈「归档文件名认不出是谁」）。
            filename = fix_filename(filename, max_len=200)
            files.append({"field": name, "name": filename,
                          "mime": part.get_content_type() or "application/octet-stream",
                          "data": payload})
            continue
        try:
            val = payload.decode("utf-8")
        except Exception:
            val = payload.decode("utf-8", "replace")
        if name in fields:                       # 同名多值（复选框）：收成列表
            cur = fields[name]
            fields[name] = (cur if isinstance(cur, list) else [cur]) + [val]
        else:
            fields[name] = val
    return fields, files


def parse_multipart_stream(rfile, ctype, max_total=None, chunk=64 * 1024, remaining=None):
    """流式解析 multipart：文件 part 边读边写临时文件，不整份入内存。
    返回 (fields, files, cleanup)；files 项为 {field,name,mime,path,size}。
    remaining 传 Content-Length，用于受限读取（SSL 尾部不足一块会阻塞）。"""
    import os, re, tempfile
    fields, files, tmps = {}, [], []

    def cleanup():
        for p in tmps:
            try:
                os.unlink(p)
            except Exception:
                pass

    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', ctype or "", re.I)
    if not m:
        return fields, files, cleanup
    boundary = ("--" + str(m.group(1) or m.group(2))).encode("ascii")
    delim = b"\r\n" + boundary
    total = [0]
    left = [int(remaining) if remaining is not None else -1]

    def rd(n):
        if left[0] == 0:
            return b""
        if left[0] > 0:
            n = min(n, left[0])
        c = rfile.read(n)
        if left[0] > 0:
            left[0] -= len(c)
        return c

    def read_headers(buf):
        k = buf.find(b"\r\n\r\n")
        if k < 0:
            return None, buf
        return bytes(buf[:k]), bytearray(buf[k + 4:])

    buf = bytearray()
    while boundary not in buf:
        c = rfile.readline(256)
        if not c or len(buf) > 8192:
            return fields, files, cleanup
        buf.extend(c)
        if left[0] > 0:
            left[0] -= len(c)
    k = buf.find(boundary)
    buf = buf[k + len(boundary):]

    while True:
        while bytes(buf[:2]) == b"\r\n":
            del buf[:2]
        if bytes(buf[:2]) == b"--":
            break
        hdr, buf = read_headers(buf)
        while hdr is None:
            c = rd(chunk)
            if not c:
                cleanup(); return fields, files, cleanup
            buf.extend(c)
            hdr, buf = read_headers(buf)
        head_txt = hdr.decode("utf-8", "replace")
        dm = re.search(r'name="([^"]*)"', head_txt)
        name = dm.group(1) if dm else ""
        fm = re.search(r'filename="([^"]*)"', head_txt)
        fname = fix_filename(fm.group(1), max_len=200) if fm else None
        mime_m = re.search(r'Content-Type:\s*([^\r\n]+)', head_txt, re.I)
        mime = mime_m.group(1).strip() if mime_m else "application/octet-stream"

        if fname is not None:
            fd, tmppath = tempfile.mkstemp(prefix="wbup_", dir=tempfile.gettempdir())
            tmps.append(tmppath)
            fh = os.fdopen(fd, "wb")
            written = 0
            while True:
                idx = buf.find(delim)
                if idx >= 0:
                    piece = bytes(buf[:idx])
                    if piece:
                        fh.write(piece); written += len(piece); total[0] += len(piece)
                    del buf[:idx + len(delim)]
                    break
                keep = len(delim) - 1
                if len(buf) > keep:
                    piece = bytes(buf[:len(buf) - keep])
                    fh.write(piece); written += len(piece); total[0] += len(piece)
                    del buf[:len(buf) - keep]
                    if max_total and total[0] > max_total:
                        fh.close(); break
                c = rd(chunk)
                if not c:
                    fh.close(); break
                buf.extend(c)
            fh.close()
            if max_total and total[0] > max_total:
                cleanup(); return {}, [], cleanup
            files.append({"field": name, "name": fname, "mime": mime,
                          "path": tmppath, "size": written})
        else:
            vbuf = bytearray()
            while True:
                idx = buf.find(delim)
                if idx >= 0:
                    vbuf.extend(buf[:idx]); del buf[:idx + len(delim)]; break
                keep = len(delim) - 1
                if len(buf) > keep:
                    vbuf.extend(buf[:len(buf) - keep]); del buf[:len(buf) - keep]
                c = rd(chunk)
                if not c:
                    break
                buf.extend(c)
            val = bytes(vbuf).decode("utf-8", "replace")
            # 与 parse_multipart 契约一致：字段值一律是列表
            if name in fields:
                cur = fields[name]
                fields[name] = (cur if isinstance(cur, list) else [cur]) + [val]
            else:
                fields[name] = [val]
    return fields, files, cleanup


class ActivityStore(object):
    """活动与提交的 SQLite 存储。与工作台共用同一个库文件（WAL）。"""

    def __init__(self, db_path, files_dir):
        self.path = db_path
        self.files_dir = files_dir
        self.lock = threading.RLock()
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        os.makedirs(files_dir, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15)
        self.conn.row_factory = sqlite3.Row
        self._init()

    # 静态加密（P3）：提交内容（姓名/学号/答案）不落明文；files 列只是 URL，保持原样。
    @staticmethod
    def _enc_payload(data):
        try:
            import enc_ctx as ENC
            if ENC.get_fek():
                return ENC.enc_text(data, domain="act")
        except Exception:
            pass
        return json.dumps(data, ensure_ascii=False)

    @staticmethod
    def _dec_payload(blob):
        try:
            import enc_ctx as ENC
            if ENC and isinstance(blob, str) and blob.startswith("WB64."):
                return ENC.dec_text(blob, domain="act")
        except Exception:
            pass
        return json.loads(blob or "{}")

    # ------------------------------------------------------------------
    # 表结构
    # ------------------------------------------------------------------
    def _init(self):
        with self.lock:
            c = self.conn
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA busy_timeout=8000")
            c.executescript("""
            CREATE TABLE IF NOT EXISTS act_task (
              id          INTEGER PRIMARY KEY AUTOINCREMENT,
              task_id     TEXT UNIQUE NOT NULL,
              title       TEXT NOT NULL,
              description TEXT DEFAULT '',
              class_id    INTEGER DEFAULT 0,
              course      TEXT DEFAULT '',
              archived    INTEGER DEFAULT 0,
              created_at  TEXT,
              updated_at  TEXT
            );
            CREATE TABLE IF NOT EXISTS act_submission (
              id           INTEGER PRIMARY KEY AUTOINCREMENT,
              task_key     TEXT NOT NULL,
              data         TEXT NOT NULL,
              sid          TEXT DEFAULT '',
              name         TEXT DEFAULT '',
              cls          TEXT DEFAULT '',
              ip           TEXT DEFAULT '',
              files        TEXT DEFAULT '[]',
              submitted_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_act_sub_task ON act_submission(task_key);
            CREATE INDEX IF NOT EXISTS idx_act_sub_sid ON act_submission(task_key, sid);
            CREATE TABLE IF NOT EXISTS act_file (
              id         INTEGER PRIMARY KEY AUTOINCREMENT,
              task_key   TEXT,
              sub_id     INTEGER DEFAULT 0,
              stored     TEXT,
              orig       TEXT,
              size       INTEGER DEFAULT 0,
              mime       TEXT DEFAULT '',
              created_at TEXT
            );
            """)
            c.commit()

    # ------------------------------------------------------------------
    # 活动 CRUD
    # ------------------------------------------------------------------
    def _task_row(self, r, counts=None):
        return {
            "task_id": r["task_id"],
            "title": r["title"],
            "description": r["description"] or "",
            "class_id": int(r["class_id"] or 0),
            "course": r["course"] or "",
            "archived": int(r["archived"] or 0),
            "created_at": r["created_at"] or "",
            "updated_at": r["updated_at"] or "",
            "count": int((counts or {}).get(r["task_id"], 0)),
        }

    def tasks(self, include_archived=False):
        with self.lock:
            q = "SELECT * FROM act_task"
            if not include_archived:
                q += " WHERE archived=0"
            q += " ORDER BY id DESC"
            rows = self.conn.execute(q).fetchall()
            cnt = {r["task_key"]: int(r["c"]) for r in self.conn.execute(
                "SELECT task_key, COUNT(*) AS c FROM act_submission GROUP BY task_key")}
        return [self._task_row(r, cnt) for r in rows]

    def get_task(self, task_key):
        with self.lock:
            r = self.conn.execute("SELECT * FROM act_task WHERE task_id=?",
                                  (str(task_key),)).fetchone()
            if not r:
                return None
            n = self.conn.execute("SELECT COUNT(*) AS c FROM act_submission WHERE task_key=?",
                                  (str(task_key),)).fetchone()
        return self._task_row(r, {r["task_id"]: int(n["c"] or 0)})

    def create_task(self, title, description="", class_id=0, course=""):
        title = str(title or "").strip()
        if not title:
            raise ValueError("活动标题不能为空")
        for _ in range(20):
            tid = gen_task_id()
            with self.lock:
                hit = self.conn.execute("SELECT 1 FROM act_task WHERE task_id=?", (tid,)).fetchone()
            if not hit:
                break
        else:
            tid = uuid.uuid4().hex[:11]
        ts = _now()
        with self.lock:
            self.conn.execute(
                "INSERT INTO act_task(task_id,title,description,class_id,course,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (tid, title[:200], str(description or "")[:4000], int(class_id or 0),
                 str(course or "")[:100], ts, ts))
            self.conn.commit()
        return self.get_task(tid)

    def update_task(self, task_key, **fields):
        allow = {"title", "description", "class_id", "course", "archived"}
        sets, vals = [], []
        for k, v in fields.items():
            if k not in allow:
                continue
            if k == "title":
                v = str(v or "").strip()[:200]
                if not v:
                    raise ValueError("活动标题不能为空")
            elif k == "description":
                v = str(v or "")[:4000]
            elif k == "class_id":
                v = int(v or 0)
            elif k == "course":
                v = str(v or "")[:100]
            elif k == "archived":
                v = 1 if v else 0
            sets.append("%s=?" % k)
            vals.append(v)
        if not sets:
            return self.get_task(task_key)
        sets.append("updated_at=?")
        vals.append(_now())
        vals.append(str(task_key))
        with self.lock:
            self.conn.execute("UPDATE act_task SET %s WHERE task_id=?" % ", ".join(sets), vals)
            self.conn.commit()
        return self.get_task(task_key)

    def delete_task(self, task_key):
        """删活动：连同提交记录与附件目录一起清掉（不可恢复，前端要二次确认）。"""
        task_key = str(task_key)
        with self.lock:
            self.conn.execute("DELETE FROM act_submission WHERE task_key=?", (task_key,))
            self.conn.execute("DELETE FROM act_file WHERE task_key=?", (task_key,))
            c = self.conn.execute("DELETE FROM act_task WHERE task_id=?", (task_key,))
            self.conn.commit()
        self._rm_tree(task_key)
        return c.rowcount > 0

    def _rm_tree(self, task_key):
        d = os.path.join(self.files_dir, str(task_key))
        if not SID_OK(task_key):
            return
        try:
            for name in os.listdir(d):
                try:
                    os.remove(os.path.join(d, name))
                except OSError:
                    pass
            os.rmdir(d)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 附件
    # ------------------------------------------------------------------
    def save_file(self, task_key, filename, blob, mime=""):
        """落盘一个附件，返回 (相对 URL, 文件信息)。

        静态加密（P2）：教师会话启用加密时 FEK 在线程上下文，落盘为 WBF1 密文；
        未启用 / 学生提交 / 后台线程无 FEK → 明文（向后兼容）。
        """
        if len(blob) > MAX_FILE:
            raise ValueError("文件 %s 超过 40MB 上限" % filename)
        ext = _safe_ext(filename)
        name = uuid.uuid4().hex[:12] + (("." + ext) if ext else "")
        d = os.path.join(self.files_dir, str(task_key))
        os.makedirs(d, exist_ok=True)
        try:
            import enc_ctx as _ENC
            has_fek = bool(_ENC.get_fek())
        except Exception:
            has_fek = False
        if has_fek:
            blob_on_disk = _ENC.enc_file(blob)   # WBF1 密文
        else:
            blob_on_disk = blob
        with open(os.path.join(d, name), "wb") as f:
            f.write(blob_on_disk)
        info = {"stored": name, "orig": fix_filename(filename or name, max_len=200),
                "size": len(blob), "mime": str(mime or "")[:100]}
        return "/static/uploads/%s/%s" % (task_key, name), info

    def file_path(self, url):
        """把附件地址还原成本机路径（严格校验，防穿越）。

        认两种前缀：
          /static/uploads/…        规范地址（服务端产出的就是它）
          /api/act/static/uploads/…前端 actAttUrl / 作品墙拼的是「接口前缀 + 地址」，
                                   不认的话大屏缩略图、作品预览全部 404（2026-11-04 修）
        """
        u = str(url or "").strip()
        for pre in ("/api/act/static/uploads/", "/static/uploads/"):
            if u.startswith(pre):
                u = u[len(pre):]
                break
        else:
            return None
        parts = [p for p in u.split("/") if p not in ("", ".")]
        if len(parts) != 2:
            return None
        task, name = parts
        if not SID_OK(task) or not _SID_RE.match(name) or ".." in name:
            return None
        p = os.path.join(self.files_dir, task, name)
        return p if os.path.isfile(p) else None

    # ------------------------------------------------------------------
    # 提交
    # ------------------------------------------------------------------
    @staticmethod
    def _replace_key(task_key, data, sid="", name=""):
        """重复提交的覆盖键：同一个学生 + 同一个提交按钮 = 同一条，只留最新。

        与前端 actSubId 口径保持一致：带「按钮」且不是整页/测试时按 学号#按钮
        分窗口；其余按 姓名（缺则学号）合并。测试提交 / 匿名提交返回空串——
        它们不参与覆盖，也不该被别人的提交覆盖掉。
        """
        no = str(sid or data.get("学号") or data.get("student_no") or "").strip()
        nm = str(name or data.get("姓名") or "").strip()
        btn = " ".join(str(data.get("按钮") or "").split())
        if data.get("_test") or btn == "测试提交":
            return ""
        per_q = bool(btn) and btn != "整页提交"
        base = (no or nm) if per_q else (nm or no)
        return (str(task_key) + "|" + base + ("#" + btn if per_q else "")) if base else ""

    def _drop_previous(self, task_key, data, sid="", name=""):
        """同学生同窗口的旧提交：删行 + 删附件元信息 + 删磁盘文件，返回 {key: [files]}。

        在写新文件之前调用，先算出旧记录占用了哪些磁盘路径；真正删除放在新记录
        落库之后（见 add_submission 末尾），避免新文件写失败时把旧作品先删了。
        """
        key = self._replace_key(task_key, data, sid, name)
        if not key:
            return {}, []
        with self.lock:
            rows = self.conn.execute(
                "SELECT id, data, files FROM act_submission WHERE task_key=?",
                (str(task_key),)).fetchall()
        hit, gone = [], []
        for r in rows:
            try:
                d = self._dec_payload(r["data"] or "{}")
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            # 旧行可能没写 sid/name 列，从解密后的 data 里再取一次
            if self._replace_key(task_key, d,
                                 d.get("学号") or d.get("student_no") or "",
                                 d.get("姓名") or "") != key:
                continue
            hit.append(int(r["id"]))
            try:
                gone.extend(json.loads(r["files"] or "[]"))
            except Exception:
                pass
        return {"ids": hit, "key": key}, gone

    def add_submission(self, task_key, data, files=None, ip="", sid="", name="", cls="",
                       kind=""):
        """收一条提交。files = [{name, data, mime}]，写盘后把 URL 挂进 data['attachment']。

        kind（2026-11-05）：任务类型 —— "file" 文件任务 / "data" 纯数据任务。
        只作为内部字段写进 data["_kind"]（下划线开头，导出与表格都不展示），
        用来区分「这条提交本来该不该有附件」；调用方负责在 data 任务里不传 files。

        2026-11-29（牛哥要求）：同一学生同一窗口再次提交时**覆盖**而不是追加 ——
        旧提交行、附件元信息和磁盘文件一并清掉，只保留最新这一份。提交次数不
        限制，但不会攒出一堆「学生110 × 7 份」的数据垃圾。旧文件在库落定后才删，
        中途写盘/入库失败不会破坏已有数据。
        """
        task_key = str(task_key)
        if not self.get_task(task_key):
            raise LookupError("活动不存在")
        data = dict(data or {})
        if kind in ("file", "data"):
            data["_kind"] = kind
        # 2026-11-17：模拟/测试提交的标记。前端在 ?test=1 的预览页提交时带 __test=1，
        # 这里统一收敛成下划线字段（与 _kind 一样内部用，导出与表格都不展示）。
        # 大屏据此把这条数据单独放进「🧪 测试提交」窗口，绝不动真实窗口；
        # 「清掉测试数据」也只删带这个标记的行。
        if str(data.pop("__test", "") or "").strip().lower() in ("1", "true", "yes"):
            data["_test"] = True
        # 双保险：纯数据任务哪怕被误传了 files，也不落盘、不产生 attachment
        if data.get("_kind") == "data":
            files = []
        # 身份以票为准，先补齐再算覆盖键（旧逻辑在写盘之后才补，这里提前）
        sid = str(sid or data.get("学号") or "").strip()
        name = str(name or data.get("姓名") or "").strip()
        if sid:
            data.setdefault("学号", sid)
        if name:
            data.setdefault("姓名", name)
        prev, old_files = self._drop_previous(task_key, data, sid, name)
        urls, infos, total = [], [], 0
        for f in (files or []):
            blob = f.get("data") or b""
            total += len(blob)
            if len(blob) > MAX_FILE or total > MAX_TOTAL:
                raise ValueError("附件超过大小上限（单文件 40MB / 合计 40MB）")
            url, info = self.save_file(task_key, f.get("name"), blob, f.get("mime"))
            urls.append(url)
            infos.append(info)
        if urls:
            data["attachment"] = urls[0] if len(urls) == 1 else urls
        # 身份：显式列 + JSON 里的中文字段都写，前端/导出/归档各处都认
        cls = str(cls or data.get("班级") or "").strip()
        if cls:
            data.setdefault("班级", cls)
        if ip:
            data.setdefault("_ip", ip)
        ts = _now()
        with self.lock:
            # 先删同键旧行，再插入新行；一次事务，外部看不到「两条并存」的中间态
            for oid in (prev.get("ids") or []):
                self.conn.execute("DELETE FROM act_submission WHERE id=?", (oid,))
                self.conn.execute("DELETE FROM act_file WHERE sub_id=?", (oid,))
            cur = self.conn.execute(
                "INSERT INTO act_submission(task_key,data,sid,name,cls,ip,files,submitted_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (task_key, self._enc_payload(data), sid, name, cls, ip,
                 json.dumps(urls, ensure_ascii=False), ts))
            sub_id = int(cur.lastrowid)
            for info, url in zip(infos, urls):
                self.conn.execute(
                    "INSERT INTO act_file(task_key,sub_id,stored,orig,size,mime,created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (task_key, sub_id, info["stored"], info["orig"], info["size"],
                     info["mime"], ts))
            self.conn.commit()
        # 新记录已落库，这时候才删旧附件文件；本次提交若重名复用了旧路径，跳过
        for u in old_files:
            if u in urls:
                continue
            p = self.file_path(u)
            if p and os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        return {"id": sub_id, "attachment": data.get("attachment"),
                # 本次真正落盘的文件（原文件名 / 大小 / MIME）：提交后要立刻
                # 自动归档到资料夹，调用方不必再查一次库（2026-11-05）。
                "files": [{"url": u, "name": i["orig"], "size": i["size"],
                           "mime": i["mime"]} for u, i in zip(urls, infos)],
                "submitted_at": ts,
                "replaced": len(prev.get("ids") or [])}

    def submissions(self, task_key):
        """全量提交（`/all` 的标准返回）。"""
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM act_submission WHERE task_key=? ORDER BY id ASC",
                (str(task_key),)).fetchall()
        out = []
        for r in rows:
            try:
                d = self._dec_payload(r["data"])
            except Exception:
                d = {"raw": r["data"]}
            if not isinstance(d, dict):
                d = {"data": d}
            d["submitted_at"] = r["submitted_at"] or ""
            d["_submission_id"] = int(r["id"])
            if r["sid"] and not d.get("学号"):
                d["学号"] = r["sid"]
            if r["name"] and not d.get("姓名"):
                d["姓名"] = r["name"]
            if r["cls"] and not d.get("班级"):
                d["班级"] = r["cls"]
            out.append(d)
        # 附件元信息（2026-11-05）：attachment 里存的是 /static/uploads/<活动>/<uuid>.pdf，
        # 界面上要给学生交的原文件名。act_file 里有 orig，一次查询按 sub_id 分组带出去，
        # 归档、作品墙、大屏「文件」列都用它；老数据没有对应行时 schema 不变（不写 _files）。
        fmap = {}
        with self.lock:
            frows = self.conn.execute(
                "SELECT sub_id, stored, orig, size, mime FROM act_file "
                "WHERE task_key=? AND sub_id>0 ORDER BY id ASC", (str(task_key),)).fetchall()
        for fr in frows:
            # 老记录里的 orig 可能是错码（见 core/textfix.py），读出来统一还原：
            # 大屏「文件」列、归档、作品墙都按这个 name 显示/落盘。
            fmap.setdefault(int(fr["sub_id"]), []).append({
                "url": "/static/uploads/%s/%s" % (task_key, fr["stored"]),
                "name": fix_filename(fr["orig"] or fr["stored"], max_len=200),
                "size": int(fr["size"] or 0),
                "mime": fr["mime"] or "",
            })
        for d in out:
            sid = d.get("_submission_id")
            fs = fmap.get(int(sid)) if sid is not None else None
            if fs:
                # 老数据（2.0.34 及以前）里有一份学习单整页存档，它不是学生交的作品，
                # 不能混进 _files；新数据已经没有 _sheet，这段只是兼容历史记录。
                fs = [f for f in fs if f.get("url") != d.get("_sheet")]
                if fs:
                    d["_files"] = fs
        return out

    def has_submission(self, task_key, sid="", name="", btn=""):
        """某学生在这个任务（可细到某个提交窗口）是不是已经交过。

        2026-11-29 牛哥要求：学生端默认学习单在重复提交前弹确认框，提示
        「已提交过、重新提交会覆盖旧文件」。这里只回答"有没有、几次、最近
        一次时间"，不把别人的答案 / 附件发回学生端（所以不能复用 submissions()）。

        身份优先用显式列 sid/name（票签发时就写死），老数据没列才回退解密
        后的 data。测试提交不算数，跟大屏的「🧪 测试提交」窗口口径一致。
        """
        sid = str(sid or "").strip()
        name = str(name or "").strip()
        btn = " ".join(str(btn or "").split())
        sql = "SELECT data, submitted_at FROM act_submission WHERE task_key=?"
        args = [str(task_key)]
        if sid or name:
            parts = []
            if sid:
                parts.append("sid=?")
                args.append(sid)
            if name:
                parts.append("name=?")
                args.append(name)
            sql += " AND (" + " OR ".join(parts) + ")"
        with self.lock:
            rows = self.conn.execute(sql, args).fetchall()
        count, last = 0, ""
        for r in rows:
            try:
                d = self._dec_payload(r["data"] or "{}")
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("_test") or " ".join(str(d.get("按钮") or "").split()) == "测试提交":
                continue
            if btn and " ".join(str(d.get("按钮") or "").split()) != btn:
                continue
            count += 1
            at = str(r["submitted_at"] or "")
            if at > last:
                last = at
        return {"submitted": count > 0, "count": count, "last_at": last}

    def count(self, task_key):
        with self.lock:
            r = self.conn.execute("SELECT COUNT(*) AS c FROM act_submission WHERE task_key=?",
                                  (str(task_key),)).fetchone()
        return int(r["c"] or 0)

    # ------------------------------------------------------------------
    # 活动本身的教学资料（sub_id=0 的附件行）
    # ------------------------------------------------------------------
    def add_attachment(self, task_key, filename, blob, mime=""):
        url, info = self.save_file(task_key, filename, blob, mime)
        with self.lock:
            self.conn.execute(
                "INSERT INTO act_file(task_key,sub_id,stored,orig,size,mime,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (str(task_key), 0, info["stored"], info["orig"], info["size"],
                 info["mime"], _now()))
            self.conn.commit()
        return {"url": url, "name": info["orig"], "size": info["size"]}

    def attachments(self, task_key):
        with self.lock:
            rows = self.conn.execute(
                "SELECT stored, orig, size, mime, created_at FROM act_file "
                "WHERE task_key=? AND sub_id=0 ORDER BY id ASC", (str(task_key),)).fetchall()
        return [{"url": "/static/uploads/%s/%s" % (task_key, r["stored"]),
                 "name": r["orig"], "size": int(r["size"] or 0),
                 "created_at": r["created_at"] or ""} for r in rows]

    def delete_attachment(self, task_key, url):
        p = self.file_path(url)
        name = os.path.basename(p) if p else ""
        if not name:
            return False
        with self.lock:
            c = self.conn.execute(
                "DELETE FROM act_file WHERE task_key=? AND sub_id=0 AND stored=?",
                (str(task_key), name))
            self.conn.commit()
        if p and os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
        return c.rowcount > 0

    def delete_submission(self, sub_id):
        with self.lock:
            r = self.conn.execute("SELECT task_key, files FROM act_submission WHERE id=?",
                                  (int(sub_id),)).fetchone()
            if not r:
                return False
            self.conn.execute("DELETE FROM act_submission WHERE id=?", (int(sub_id),))
            self.conn.execute("DELETE FROM act_file WHERE sub_id=?", (int(sub_id),))
            self.conn.commit()
        try:
            for url in json.loads(r["files"] or "[]"):
                p = self.file_path(url)
                if p and os.path.isfile(p):
                    os.remove(p)
        except Exception:
            pass
        return True

    def drop_submission_for_archive_file(self, task_key, no="", name="", archived_name=""):
        """资料页删掉学生归档作品后，联动移除大屏里的这条提交。

        归档文件名带「学号-姓名-」前缀（courseware._with_student_prefix），
        调用方已把前缀摘掉；这里再按学号 + 姓名 + 原文件名反查 act_file，
        只删对得上的那一条。查不到就返回 None，绝不动别的提交。

        重交时归档可能落成「名字 (2).xlsx」，宽松比对时认这个后缀。
        """
        if not task_key or not archived_name:
            return None

        def norm(s):
            return re.sub(r"\s+", "", fix_filename(str(s or ""))).strip().lower()

        def same(a, b):
            if a == b:
                return True
            astem, aext = os.path.splitext(a)
            bstem, bext = os.path.splitext(b)
            return bool(aext) and aext == bext and re.sub(r"\(\d+\)$", "", bstem).strip() == astem

        want = norm(archived_name)
        wno, wname = norm(no), norm(name)
        for s in self.submissions(str(task_key)):
            fs = s.get("_files") or []
            if not fs:
                continue
            sid = norm(s.get("学号") or s.get("sid"))
            sname = norm(s.get("姓名") or s.get("name"))
            if wno and sid and wno != sid:
                continue
            if wname and sname and wname != sname:
                continue
            hit = next((f for f in fs if same(norm(f.get("name")), want)), None)
            if not hit:
                continue
            sub_id = s.get("_submission_id")
            if sub_id is None:
                continue
            ok = self.delete_submission(int(sub_id))
            if ok:
                return {"ok": True, "sub_id": int(sub_id),
                        "student": str(s.get("姓名") or name or ""),
                        "sid": str(s.get("学号") or no or ""),
                        "file": hit.get("name") or archived_name}
        return None

    def delete_test_submissions(self, task_key):
        """只删「模拟 / 测试」提交，真实提交一条不碰（2026-11-17）。

        判据两条任一成立即算测试数据：data["_test"] 为真，或「按钮」就是「测试提交」。
        大屏「🧪 测试提交」窗口上的「清掉测试数据」按钮走这里 —— 老师课前验完
        链路可以一键清干净，不必冒险用「清空全部提交」。
        """
        hit = []
        with self.lock:
            rows = self.conn.execute(
                "SELECT id, data, files FROM act_submission WHERE task_key=?",
                (str(task_key),)).fetchall()
            for r in rows:
                try:
                    d = self._dec_payload(r["data"] or "{}")
                except Exception:
                    continue
                if not isinstance(d, dict):
                    continue
                if (d.get("_test") or str(d.get("按钮") or "").strip() == "测试提交"
                        or str(d.get("学号") or d.get("student_no") or "").strip()
                        .upper().startswith("TEST")):
                    hit.append((int(r["id"]), r["files"]))
            for sid, _f in hit:
                self.conn.execute("DELETE FROM act_submission WHERE id=?", (sid,))
                self.conn.execute("DELETE FROM act_file WHERE sub_id=?", (sid,))
            self.conn.commit()
        for _sid, files in hit:
            try:
                for url in json.loads(files or "[]"):
                    p = self.file_path(url)
                    if p and os.path.isfile(p):
                        os.remove(p)
            except Exception:
                pass
        return [sid for sid, _ in hit]

    def clear(self, task_key):
        with self.lock:
            ids = [int(x["id"]) for x in self.conn.execute(
                "SELECT id FROM act_submission WHERE task_key=?", (str(task_key),))]
            c = self.conn.execute("DELETE FROM act_submission WHERE task_key=?", (str(task_key),))
            self.conn.execute("DELETE FROM act_file WHERE task_key=?", (str(task_key),))
            self.conn.commit()
        self._rm_tree(task_key)
        return int(c.rowcount or 0), ids

    # ------------------------------------------------------------------
    # 导出
    # ------------------------------------------------------------------
    def export_rows(self, task_key):
        """扁平化成二维表：固定列 + 提交里出现过的所有字段。"""
        subs = self.submissions(task_key)
        fixed = ["序号", "提交时间", "学号", "姓名", "班级", "IP"]
        extra = []
        for s in subs:
            for k in s:
                if k in ("_submission_id", "_ip", "submitted_at", "_files", "_kind") or k in fixed:
                    continue
                if k not in extra:
                    extra.append(k)
        head = fixed + extra
        rows = []
        for i, s in enumerate(subs, 1):
            line = [i, s.get("submitted_at") or "", s.get("学号") or "",
                    s.get("姓名") or "", s.get("班级") or "", s.get("_ip") or ""]
            for k in extra:
                v = s.get(k, "")
                if isinstance(v, (list, dict)):
                    v = json.dumps(v, ensure_ascii=False)
                line.append("" if v is None else str(v))
            rows.append(line)
        return head, rows

    def export_csv(self, task_key):
        head, rows = self.export_rows(task_key)
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\r\n")
        w.writerow(head)
        for r in rows:
            w.writerow(r)
        # BOM：Excel 双击打开中文不乱码（老师最常用的动作）
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    # ------------------------------------------------------------------
    # 备份 / 迁移
    # ------------------------------------------------------------------
    def snapshot(self, file_cap=40 * 1024 * 1024, file_max=10 * 1024 * 1024):
        """全量快照：{tasks, submissions, files:{相对路径: base64}, meta}。

        体积口径与工作台既有附件备份一致（单文件 10MB / 合计 40MB），
        超限的点名跳过，不静默丢。
        """
        import base64
        with self.lock:
            tasks = [dict(r) for r in self.conn.execute(
                "SELECT * FROM act_task ORDER BY id ASC").fetchall()]
            subs = [dict(r) for r in self.conn.execute(
                "SELECT * FROM act_submission ORDER BY id ASC").fetchall()]
            files_tbl = [dict(r) for r in self.conn.execute(
                "SELECT * FROM act_file ORDER BY id ASC").fetchall()]
        blobs, skipped, total = {}, [], 0
        for f in files_tbl:
            rel = "%s/%s" % (f["task_key"], f["stored"])
            full = os.path.join(self.files_dir, f["task_key"], f["stored"])
            if not os.path.isfile(full):
                continue
            size = os.path.getsize(full)
            if size > file_max:
                skipped.append({"name": rel, "size": size, "why": "single"})
                continue
            if total + size > file_cap:
                skipped.append({"name": rel, "size": size, "why": "cap"})
                continue
            try:
                with open(full, "rb") as fh:
                    blobs[rel] = base64.b64encode(fh.read()).decode("ascii")
                total += size
            except OSError:
                skipped.append({"name": rel, "size": size, "why": "read"})
        return {"tasks": tasks, "submissions": subs, "files": blobs,
                "meta": {"files": len(blobs), "bytes": total, "skipped": skipped,
                         "cap": file_cap, "single_max": file_max}}

    def restore(self, snap, replace=True):
        """从快照恢复。replace=True 时先清空现有活动数据（与工作台备份语义一致）。"""
        import base64
        if not isinstance(snap, dict):
            return {"tasks": 0, "submissions": 0, "files": 0}
        tasks = snap.get("tasks") or []
        subs = snap.get("submissions") or []
        blobs = snap.get("files") or {}
        n_t = n_s = n_f = 0
        with self.lock:
            if replace:
                self.conn.execute("DELETE FROM act_task")
                self.conn.execute("DELETE FROM act_submission")
                self.conn.execute("DELETE FROM act_file")
            for t in tasks:
                if not isinstance(t, dict) or not t.get("task_id"):
                    continue
                self.conn.execute(
                    "INSERT INTO act_task(task_id,title,description,class_id,course,archived,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
                    "title=excluded.title, description=excluded.description, "
                    "class_id=excluded.class_id, course=excluded.course, "
                    "archived=excluded.archived, updated_at=excluded.updated_at",
                    (str(t.get("task_id")), str(t.get("title") or "未命名")[:200],
                     str(t.get("description") or "")[:4000], int(t.get("class_id") or 0),
                     str(t.get("course") or "")[:100], int(t.get("archived") or 0),
                     str(t.get("created_at") or _now()), str(t.get("updated_at") or _now())))
                n_t += 1
            for s in subs:
                if not isinstance(s, dict) or not s.get("task_key"):
                    continue
                self.conn.execute(
                    "INSERT INTO act_submission(task_key,data,sid,name,cls,ip,files,submitted_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (str(s.get("task_key")), str(s.get("data") or "{}"),
                     str(s.get("sid") or ""), str(s.get("name") or ""),
                     str(s.get("cls") or ""), str(s.get("ip") or ""),
                     str(s.get("files") or "[]"), str(s.get("submitted_at") or _now())))
                n_s += 1
            self.conn.commit()
        for rel, b64 in blobs.items():
            parts = [p for p in str(rel).replace("\\", "/").split("/") if p not in ("", ".")]
            if len(parts) != 2 or ".." in parts or not SID_OK(parts[0]):
                continue
            try:
                blob = base64.b64decode(b64)
            except Exception:
                continue
            d = os.path.join(self.files_dir, parts[0])
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, parts[1]), "wb") as fh:
                fh.write(blob)
            n_f += 1
        return {"tasks": n_t, "submissions": n_s, "files": n_f}

    def import_task(self, task_id, title, description="", created_at=None,
                    class_id=0, course="", archived=0):
        """迁移用：按原 task_id 写入（已存在则更新标题，不覆盖提交）。"""
        ts = str(created_at or _now())
        with self.lock:
            self.conn.execute(
                "INSERT INTO act_task(task_id,title,description,class_id,course,archived,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
                "title=excluded.title, description=excluded.description, updated_at=excluded.updated_at",
                (str(task_id), str(title or "未命名")[:200], str(description or "")[:4000],
                 int(class_id or 0), str(course or "")[:100], int(archived or 0), ts, ts))
            self.conn.commit()
        return self.get_task(task_id)

    def import_submission(self, task_key, data, submitted_at=None, sid="", name="", cls="", ip=""):
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO act_submission(task_key,data,sid,name,cls,ip,files,submitted_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (str(task_key), self._enc_payload(data), str(sid or ""),
                 str(name or ""), str(cls or ""), str(ip or ""), "[]",
                 str(submitted_at or _now())))
            self.conn.commit()
            return int(cur.lastrowid)


def SID_OK(v):
    """活动号只允许字母数字（拼路径前必须过这一关）。"""
    return bool(re.match(r"^[A-Za-z0-9._-]{1,64}$", str(v or "")))
