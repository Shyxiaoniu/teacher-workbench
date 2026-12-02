#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Office 保真预览：用本机 LibreOffice 把 pptx/docx/xlsx 转成 PDF。

为什么要转 PDF（2026-12-01）
----------------------------
浏览器读不了 Office 二进制；此前用纯 Python 解析 OOXML 再画成 HTML，
会丢 SmartArt、图表、艺术字、母版装饰等内容，且排版易错位。转 PDF 由
LibreOffice 完整排版，原文件什么样就显示什么样，是目前最保真的在线预览。

服务端 LibreOffice 的两个坑（实测）
-----------------------------------
1. 默认 VCL 后端在无显示器的服务器上报 ``X11 error: Can't open display``
   → 用 ``SAL_USE_VCLPLUGIN=svp`` + 清掉 DISPLAY + HOME=/tmp。
2. 每次必须用全新的 UserInstallation 目录；复用残留 profile 或与上次进程
   冲突会让 soffice.bin 崩在 Signal 6 / 死锁。转换前先清理残留进程，
   转换全程用进程锁串行化。

SmartArt 崩溃的绕过
-------------------
LibreOffice 7.3 解析 ``p:graphicFrame`` 里的 dgm 图示布局引擎会崩（Signal 6）。
PPTX 里其实带着 PowerPoint 算好的静态形状（ppt/diagrams/drawingN.xml，dsp:
命名空间），把它们转成普通 p:sp 插进幻灯片、移除 graphicFrame 引用即可，
外观与文字都保留。

缓存与安全
----------
PDF 是解密后的明文，按账号 data 目录隔离；键用「文件大小+修改时间+路径哈希」，
换文件自动重转。转换失败返回 None，调用方回退到原 HTML 解析预览。
"""
import os
import re
import sys
import time
import posixpath
import shutil
import hashlib
import tempfile
import subprocess
import threading
import signal
import zipfile

_CONVERT_LOCK = threading.Lock()          # soffice 全程串行，避免多进程互踩
_TIMEOUT = 60                            # 单份文件转换超时（秒）
_LO_PROF = None                           # 每次转换新建的 profile 根

_OFFICE_EXTS = ("pptx", "docx", "xlsx")


def _data_dir():
    """账号隔离的 data 目录（复用 courseware 的 PATH_FN 注入）。"""
    try:
        import courseware as CW
        return CW._paths()["data"]
    except Exception:
        return os.environ.get("WB_DATA_DIR") or tempfile.gettempdir()


def _cache_dir():
    d = os.path.join(_data_dir(), "pdf_preview")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _cache_key(full):
    """内容指纹：路径 + 大小 + 修改时间，文件变了自动重转。"""
    try:
        st = os.stat(full)
        raw = "%s|%d|%d" % (os.path.abspath(full), st.st_size, int(st.st_mtime))
    except Exception:
        raw = os.path.abspath(full)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _read_plain(full):
    """读文件明文：WBF1 密文先按会话 FEK 解密，明文直接返回 bytes。"""
    with open(full, "rb") as f:
        head = f.read(4)
    if head != b"WBF1":
        with open(full, "rb") as f:
            return f.read()
    try:
        import enc_ctx as ENC
        with open(full, "rb") as f:
            return ENC.dec_file(f.read())
    except Exception:
        return None


def _preprocess_smartart(src, dst):
    """把 SmartArt 换成 PowerPoint 已算好的静态形状，避免 LibreOffice 崩溃。

    返回是否改动过。只对含 p:graphicFrame + dgm:relIds 的 pptx 生效。
    """
    changed = False
    try:
        with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
            names = zin.namelist()
            for n in names:
                data = zin.read(n)
                if re.match(r"ppt/slides/slide\d+\.xml$", n):
                    x = data.decode("utf-8", "replace")
                    if "<p:graphicFrame" not in x or "dgm:relIds" not in x:
                        zout.writestr(n, data)
                        continue
                    # 收集本页引用的 diagram drawing 部件
                    rel_name = "ppt/slides/_rels/" + n.rsplit("/", 1)[-1] + ".rels"
                    rels = ""
                    try:
                        rels = zin.read(rel_name).decode("utf-8", "replace")
                    except Exception:
                        pass
                    draw_targets = re.findall(
                        r'Type="[^"]*/diagramDrawing"[^>]*Target="([^"]+)"', rels)
                    # 也兼容属性顺序颠倒的写法
                    if not draw_targets:
                        for m in re.finditer(r"<Relationship\b[^>]*/>", rels):
                            tag = m.group(0)
                            if "diagramDrawing" in tag:
                                t = re.search(r'Target="([^"]+)"', tag)
                                if t:
                                    draw_targets.append(t.group(1))
                    inner_all = ""
                    for tgt in draw_targets:
                        part = _resolve_part(n, tgt)
                        try:
                            dg = zin.read(part).decode("utf-8", "replace")
                        except Exception:
                            continue
                        m = re.search(r"<dsp:spTree>(.*)</dsp:spTree>", dg, re.S)
                        if not m:
                            continue
                        inner = m.group(1)
                        inner = inner.replace("<dsp:", "<p:").replace("</dsp:", "</p:")
                        inner = re.sub(r'\s+modelId="[^"]*"', "", inner)
                        inner = re.sub(r"<p:txXfrm>.*?</p:txXfrm>", "", inner, flags=re.S)
                        inner_all += inner
                    if inner_all:
                        # 移除所有 SmartArt graphicFrame（含 diagram 引用）
                        x2 = re.sub(r"<p:graphicFrame>.*?</p:graphicFrame>", "", x, flags=re.S)
                        x2 = x2.replace("</p:spTree>", inner_all + "</p:spTree>")
                        if len(x2) != len(x):
                            changed = True
                            data = x2.encode("utf-8")
                zout.writestr(n, data)
        return changed
    except Exception:
        # 预处理失败不能影响转换，回退到原文件
        try:
            if dst != src:
                shutil.copyfile(src, dst)
        except Exception:
            pass
        return False


def _resolve_part(part, target):
    """按 OOXML 相对路径规则解析部件名。"""
    if target.startswith("/"):
        return target.lstrip("/")
    d = posixpath.dirname(part)
    return posixpath.normpath(posixpath.join(d, target))


def _convert(src_path, ext):
    """用 LibreOffice 把明文文件转成 PDF，返回 PDF 字节或 None。"""
    global _LO_PROF
    if not shutil.which("libreoffice"):
        return None
    td = tempfile.mkdtemp(prefix="wb2pdf-")
    try:
        # 每次全新 profile，避免残留状态导致崩溃/死锁
        _LO_PROF = os.path.join(td, "lo-profile")
        env = dict(os.environ)
        env.pop("DISPLAY", None)
        env["HOME"] = "/tmp"
        env["SAL_USE_VCLPLUGIN"] = "svp"
        src = os.path.join(td, "src." + ext)
        shutil.copyfile(src_path, src)
        cmd = ["libreoffice", "-env:UserInstallation=file://" + _LO_PROF,
               "--headless", "--norestore", "--nodefault", "--nolockcheck",
               "--convert-to", "pdf", "--outdir", td, src]
        # 独立进程组：LibreOffice 会派生 soffice.bin 孙进程，普通 timeout 只杀
        # 直接子进程，孙进程残留会占住 profile、累积到把整个服务拖垮（12-02
        # 工作台假死即此因）。超时后 killpg 一次清空整组。
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, env=env,
                                    start_new_session=True)
            proc.wait(timeout=_TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            return None
        except Exception:
            if proc is not None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass
            return None
        pdf = os.path.join(td, "src.pdf")
        if not os.path.isfile(pdf):
            return None
        with open(pdf, "rb") as f:
            return f.read()
    finally:
        shutil.rmtree(td, ignore_errors=True)
        _LO_PROF = None


def ensure_pdf(full, ext=None):
    """保证 PDF 存在，返回其绝对路径；不支持/失败返回 None。

    线程安全：转换全程持锁串行；缓存命中直接返回。
    """
    ext = (ext or os.path.splitext(full)[1].lstrip(".")).lower()
    if ext not in _OFFICE_EXTS:
        return None
    cache = _cache_dir()
    if not cache:
        return None
    key = _cache_key(full)
    out = os.path.join(cache, key + ".pdf")
    if os.path.isfile(out) and os.path.getsize(out) > 0:
        return out
    with _CONVERT_LOCK:
        # 双重检查：等锁期间别的线程可能已转好
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            return out
        td = tempfile.mkdtemp(prefix="wboffice-")
        try:
            plain = _read_plain(full)
            if not plain:
                return None
            plain_path = os.path.join(td, "plain." + ext)
            with open(plain_path, "wb") as f:
                f.write(plain)
            # PPTX 预处理 SmartArt（docx/xlsx 不需要）
            conv_path = plain_path
            if ext == "pptx":
                fixed = os.path.join(td, "fixed.pptx")
                _preprocess_smartart(plain_path, fixed)
                conv_path = fixed
            data = _convert(conv_path, ext)
            if not data:
                return None
            tmp = out + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, out)
            return out
        finally:
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    # 自检：python office_pdf.py <file.pptx|docx|xlsx> [out.pdf]
    if len(sys.argv) < 2:
        print("用法: python office_pdf.py <office文件> [输出.pdf]")
        raise SystemExit(2)
    p = ensure_pdf(sys.argv[1])
    if not p:
        print("转换失败")
        raise SystemExit(1)
    print("PDF", p, os.path.getsize(p))
    if len(sys.argv) > 2:
        shutil.copyfile(p, sys.argv[2])
