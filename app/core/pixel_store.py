#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
班级工作台 2.0 · 像素画草稿（pixel_store.py）

设计要点
--------
  · 与 design_store.py 同一套路：独立 JSON（DATA_DIR/pixel.json），不进 29 表
    同步体系。像素画是过程文件，改一格就存一次，独立通道最省事。
  · 原子落盘（临时文件 + os.replace），一把锁。
  · 只存草稿，不存提交记录：提交走 ActivityStore（大屏 / 作品墙 / 归档都读
    那一份），这里再存一遍就出现两套口径。
  · 草稿按 student_id 存，学生换设备登录同一个人就能接着画。
  · 2026-12-30：每人最多 3 个草稿槽（slots），兼容旧的单草稿 drafts 结构；
    带保存频率限制 + 全局槽位上限，防止连点保存打爆服务或占满磁盘。

数据形状
--------
{
  "drafts": { "<student_id>": { ...当前激活草稿，兼容旧读法... } },
  "slots":  { "<student_id>": [ { "id":"s..", "w":32, "h":32, "px":"...", ... } ] },
  "active": { "<student_id>": "s..." },
  "updated": 1730...
}

为什么用单字符而不是 [[r,g,b],...]：32×32 只有 1024 个字符（约 1KB），
64×64 也才 4096；逐格存对象会膨胀几十倍，来回传输还慢。
索引取 base36（0-9a-v）刚好够 32 色。
"""
import json
import os
import re
import threading
import time

# 画布档位：16 适合入门、32 是主力、64/128/256/512 给细节控（2.1.7 扩到 512）。
# 不允许任意尺寸 —— 前端按档位给按钮，服务端也按档位校验，两边一套口径。
SIZES = (16, 24, 32, 48, 64, 128, 256, 512)

# 调色板最多 32 色：索引字符正好用完 base36 的 0-9a-v
MAX_PAL = 32
PAL_CHARS = "0123456789abcdefghijklmnopqrstuv"
EMPTY = "."

# 草稿限制：每人最多 3 个、全局最多 1200 个、同一账号保存间隔 >= 0.6 秒
MAX_DRAFTS = 3
MAX_TOTAL_SLOTS = 1200
MIN_SAVE_GAP = 0.6

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
DEFAULT_PAL = ["#2f2a26", "#ffffff", "#b45b33", "#e0a458", "#7d9a6a",
               "#5f8fa8", "#8d6e9e", "#d46a6a"]


def _safe_size(v):
    try:
        n = int(v or 0)
    except Exception:
        return 0
    return n if n in SIZES else 0


def _norm_pal(pal):
    out = []
    for c in (pal or []):
        c = str(c or "").strip().lower()
        if _HEX.match(c) and c not in out:
            out.append(c)
        if len(out) >= MAX_PAL:
            break
    return out


def _norm_px(px, w, h):
    """把像素串规整到正好 w*h 个合法字符。

    不合法字符（超范围下标、乱码）一律按空处理 —— 宁可少画几格，
    也不能让一个脏字符把整张画读崩。
    """
    n = w * h
    s = str(px or "")
    if len(s) > n:
        s = s[:n]
    elif len(s) < n:
        s += EMPTY * (n - len(s))
    return "".join(c if (c == EMPTY or c in PAL_CHARS) else EMPTY for c in s)


DEFAULT_DRAFT = {"w": 0, "h": 0, "px": "", "pal": [], "title": "", "grid": 1, "updated": 0}


def _slot_view(s, active_id=None):
    out = dict(DEFAULT_DRAFT)
    out.update({k: s.get(k) for k in DEFAULT_DRAFT if k in s})
    out["pal"] = list(out.get("pal") or [])
    out["id"] = str(s.get("id") or "")
    if active_id is not None:
        out["active"] = (out["id"] == str(active_id))
    return out


class PixelStore(object):
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()  # save_draft 内会调 slots()/activate_slot()，需可重入
        self.data = {"drafts": {}, "slots": {}, "active": {}, "updated": 0}
        self._last_save = {}
        self._load()

    # ---------------- 底层 ----------------
    def _load(self):
        self._locked = False
        try:
            import enc_ctx as ENC
            d = ENC.read_json_file(self.path, domain="json")
            if isinstance(d, dict) and isinstance(d.get("drafts"), dict):
                self.data = d
                self.data.setdefault("slots", {})
                self.data.setdefault("active", {})
        except Exception:
            try:
                self._locked = bool(ENC.is_encrypted_path(self.path))
            except Exception:
                self._locked = False

    def _save(self):
        import enc_ctx as ENC
        if getattr(self, "_locked", False):
            if not ENC.get_fek():
                raise ENC.NoFekError("数据密钥不可用（请重新登录后再保存）")
            self._load()
            self._locked = False
        ENC.write_json_file(self.path, self.data, domain="json")

    def _slots_of(self, uid):
        sl = self.data.setdefault("slots", {})
        lst = sl.get(str(uid))
        if not isinstance(lst, list):
            lst = []
            sl[str(uid)] = lst
        return lst

    def _active_id(self, uid):
        return str(self.data.setdefault("active", {}).get(str(uid)) or "")

    def _sync_legacy(self, uid):
        """把当前激活草稿同步回 drafts[uid]，保证只读旧字段的地方照常工作。"""
        uid = str(uid)
        lst = self._slots_of(uid)
        aid = self._active_id(uid)
        hit = next((s for s in lst if isinstance(s, dict) and str(s.get("id")) == aid), None)
        if hit is None and lst:
            hit = lst[-1]
            self.data["active"][uid] = str(hit.get("id") or "")
        if hit is None:
            self.data.setdefault("drafts", {}).pop(uid, None)
        else:
            self.data.setdefault("drafts", {})[uid] = {
                k: hit.get(k) for k in DEFAULT_DRAFT
            }

    def _total_slots(self):
        return sum(len(v) for v in (self.data.get("slots") or {}).values()
                   if isinstance(v, list))

    # ---------------- 草稿 ----------------
    def draft(self, uid):
        """返回某学生的当前草稿（没有就给空模板，绝不返回 None）。
        空模板 w/h 为 0，前端看到 0 就用默认 32×32 开一张新画布。
        """
        with self.lock:
            d = self.data.get("drafts", {}).get(str(uid))
            if not isinstance(d, dict):
                return dict(DEFAULT_DRAFT)
            out = dict(DEFAULT_DRAFT)
            out.update({k: d.get(k) for k in DEFAULT_DRAFT if k in d})
            out["pal"] = list(out.get("pal") or [])
            out["id"] = self._active_id(uid)
            return out

    def slots(self, uid):
        """返回某学生全部草稿（按更新时间倒序），含 active 标记与 id。"""
        with self.lock:
            uid = str(uid)
            lst = self._slots_of(uid)
            aid = self._active_id(uid)
            out = [_slot_view(s, aid) for s in lst if isinstance(s, dict)]
            out.sort(key=lambda x: int(x.get("updated") or 0), reverse=True)
            return out

    def save_draft(self, uid, w, h, px, pal=None, title="", grid=1,
                   slot_id=None, new_slot=False):
        uid = str(uid or "")
        if not uid:
            return {"ok": False, "msg": "缺少身份"}
        w = _safe_size(w) or 32
        h = _safe_size(h) or w
        p = _norm_pal(pal) or list(DEFAULT_PAL)
        s = _norm_px(px, w, h)
        now = time.time()
        with self.lock:
            # 防连点/恶意刷保存：普通覆盖 0.6 秒节流；新建草稿槽 0.25 秒
            # （每人最多 3 个槽，且新建一旦满 3 个会被挡住，不会刷爆磁盘）
            gap = 0.25 if (new_slot or not slot_id) else MIN_SAVE_GAP
            if now - self._last_save.get(uid, 0) < gap:
                return {"ok": False, "msg": "保存太频繁，请稍等一下再点", "throttled": True}
            self._last_save[uid] = now
            lst = self._slots_of(uid)
            sid = str(slot_id or "")
            slot = None
            if sid and not new_slot:
                slot = next((x for x in lst if isinstance(x, dict)
                             and str(x.get("id")) == sid), None)
            if slot is None and not new_slot:
                aid = self._active_id(uid)
                slot = next((x for x in lst if isinstance(x, dict)
                             and str(x.get("id")) == aid), None)
            creating = slot is None
            if creating:
                if len(lst) >= MAX_DRAFTS:
                    return {"ok": False, "code": "draft_limit",
                            "msg": "草稿最多保存 %d 个，请先删除一个旧草稿再新建" % MAX_DRAFTS}
                if self._total_slots() >= MAX_TOTAL_SLOTS:
                    return {"ok": False, "code": "draft_limit",
                            "msg": "服务器草稿空间已满，请联系老师清理"}
                sid = "%s_%d" % (uid, int(now * 1000))
                slot = {"id": sid}
                lst.append(slot)
            slot.update({
                "w": w, "h": h, "px": s, "pal": p,
                "title": str(title or "")[:60],
                "grid": 1 if grid else 0,
                "updated": int(now),
            })
            self.data["active"][uid] = str(slot["id"])
            self._sync_legacy(uid)
            self.data["updated"] = int(now)
            try:
                self._save()
            except Exception as e:
                return {"ok": False, "msg": "草稿保存失败：%s" % e}
            return {"ok": True, "updated": slot["updated"], "slot_id": slot["id"],
                    "count": len(lst), "draft": {k: slot.get(k) for k in DEFAULT_DRAFT},
                    "slots": self.slots(uid)}

    def delete_slot(self, uid, slot_id):
        uid = str(uid or "")
        sid = str(slot_id or "")
        with self.lock:
            lst = self._slots_of(uid)
            before = len(lst)
            lst[:] = [x for x in lst if not (isinstance(x, dict)
                      and str(x.get("id")) == sid)]
            if len(lst) == before:
                return {"ok": False, "msg": "草稿不存在或已被删除"}
            if self._active_id(uid) == sid:
                self.data["active"][uid] = ""
            self._sync_legacy(uid)
            self.data["updated"] = int(time.time())
            try:
                self._save()
            except Exception as e:
                return {"ok": False, "msg": "删除失败：%s" % e}
            return {"ok": True, "count": len(lst), "slots": self.slots(uid)}

    def activate_slot(self, uid, slot_id):
        uid = str(uid or "")
        sid = str(slot_id or "")
        with self.lock:
            lst = self._slots_of(uid)
            hit = next((x for x in lst if isinstance(x, dict)
                        and str(x.get("id")) == sid), None)
            if not hit:
                return {"ok": False, "msg": "草稿不存在或已被删除"}
            self.data["active"][uid] = sid
            self._sync_legacy(uid)
            self.data["updated"] = int(time.time())
            try:
                self._save()
            except Exception as e:
                return {"ok": False, "msg": "打开草稿失败：%s" % e}
            return {"ok": True, "draft": {k: hit.get(k) for k in DEFAULT_DRAFT},
                    "slot_id": sid, "slots": self.slots(uid)}

    def clear_draft(self, uid):
        """清掉当前激活草稿（不影响另外两个草稿槽）。"""
        uid = str(uid or "")
        with self.lock:
            sid = self._active_id(uid)
            lst = self._slots_of(uid)
            if sid:
                lst[:] = [x for x in lst if not (isinstance(x, dict)
                          and str(x.get("id")) == sid)]
                self.data["active"][uid] = ""
            self.data.get("drafts", {}).pop(uid, None)
            self._sync_legacy(uid)
            self.data["updated"] = int(time.time())
            try:
                self._save()
            except Exception:
                pass
        return {"ok": True}

    def count(self):
        with self.lock:
            return len([1 for d in self.data["drafts"].values()
                        if isinstance(d, dict) and d.get("px")])

    # ---------------- 备份 ----------------
    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data, ensure_ascii=False))

    def restore(self, data):
        if not isinstance(data, dict) or not isinstance(data.get("drafts"), dict):
            return 0
        with self.lock:
            self.data = {"drafts": {}, "slots": {}, "active": {},
                         "updated": int(time.time())}
            for uid, d in (data.get("drafts") or {}).items():
                if not isinstance(d, dict):
                    continue
                w = _safe_size(d.get("w")) or 32
                h = _safe_size(d.get("h")) or w
                sid = "%s_restore" % uid
                self.data["slots"].setdefault(str(uid), []).append({
                    "id": sid, "w": w, "h": h,
                    "px": _norm_px(d.get("px"), w, h),
                    "pal": _norm_pal(d.get("pal")) or list(DEFAULT_PAL),
                    "title": str(d.get("title") or "")[:60],
                    "grid": 1 if d.get("grid") else 0,
                    "updated": int(d.get("updated") or 0),
                })
                self.data["active"][str(uid)] = sid
                self._sync_legacy(uid)
            # 新版多槽备份
            for uid, lst in (data.get("slots") or {}).items():
                if not isinstance(lst, list):
                    continue
                slots = []
                for s in lst[:MAX_DRAFTS]:
                    if not isinstance(s, dict):
                        continue
                    w = _safe_size(s.get("w")) or 32
                    h = _safe_size(s.get("h")) or w
                    slots.append({
                        "id": str(s.get("id") or ("%s_%d" % (uid, len(slots)))),
                        "w": w, "h": h,
                        "px": _norm_px(s.get("px"), w, h),
                        "pal": _norm_pal(s.get("pal")) or list(DEFAULT_PAL),
                        "title": str(s.get("title") or "")[:60],
                        "grid": 1 if s.get("grid") else 0,
                        "updated": int(s.get("updated") or 0),
                    })
                self.data["slots"][str(uid)] = slots
                if str(uid) not in self.data["active"] and slots:
                    self.data["active"][str(uid)] = slots[-1]["id"]
                self._sync_legacy(uid)
            try:
                self._save()
            except Exception:
                pass
            return self.count()
