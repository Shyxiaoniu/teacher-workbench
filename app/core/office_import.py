#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
班级工作台 2.0 · Office 素材读取（.docx / .xlsx，纯标准库）

为什么自己写而不是加 python-docx / openpyxl：
  这套工作台是「解压即用 + Docker 无外网」的，运行环境只保证 Python 标准库。
  .docx / .xlsx 本质都是 ZIP + XML，标准库 zipfile + ElementTree 足够读出
  段落、表格、内嵌图片和单元格，不必引入第三方依赖。

能力边界（界面上要如实告诉老师）：
  · .docx —— 读段落、表格、表格单元格里的内嵌图片（转 dataURL）；
  · .xlsx —— 读第一个工作表，共享字符串 / 行内字符串 / 数字 / 布尔；
             单元格内嵌图片（drawing）不取，图片请写在单元格里当链接；
  · .doc / .xls —— 老版二进制（OLE / BIFF），纯标准库无法可靠还原表格，
             只做「纯文本兜底提取」，并在结果里标记 degraded=True，
             由前端提示「建议另存为 .docx / .xlsx 后重新导入」。
"""

import base64
import io
import re
import zipfile
import xml.etree.ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
         "gif": "image/gif", "bmp": "image/bmp", "webp": "image/webp",
         "svg": "image/svg+xml", "emf": "image/emf", "wmf": "image/wmf"}


def _mime_of(path):
    ext = str(path or "").rsplit(".", 1)[-1].lower()
    return _MIME.get(ext, "image/png")


def _rels(z, name):
    """读 <x>_rels/<y>.rels → {rId: target}。缺文件就当没有关系。"""
    try:
        root = ET.fromstring(z.read(name))
    except Exception:
        return {}
    out = {}
    for rel in root:
        rid, tgt = rel.get("Id"), rel.get("Target")
        if rid and tgt:
            out[rid] = tgt
    return out


def _docx_image(z, target):
    """内嵌图片 → dataURL；找不到就返回空串（不抛异常）。"""
    path = str(target or "").lstrip("/")
    if not path:
        return ""
    for cand in (path, "word/" + path, "word/media/" + path.rsplit("/", 1)[-1]):
        try:
            blob = z.read(cand)
        except Exception:
            continue
        if not blob:
            continue
        return "data:%s;base64,%s" % (_mime_of(cand),
                                      base64.b64encode(blob).decode("ascii"))
    return ""


ANS_MARK = "[[ANS]]"
ANS_END = "[[/ANS]]"


def _answer_color(color_node):
    """判断 w:color / w:highlight 是否是「老师用别的颜色标答案」。

    默认黑/自动/白不算；正文主题色（text1/background1）也不算，否则 Word
    只要显式写了默认字体颜色，整段题干都会被当成答案。
    """
    if color_node is None:
        return False
    val = str(color_node.get(W + "val") or color_node.get(W + "themeColor") or "").strip().lower()
    theme = str(color_node.get(W + "themeColor") or "").strip().lower()
    if not val or val in ("auto", "000000", "ffffff", "none", "default"):
        return False
    if theme in ("text1", "background1", "dark1", "light1", "none", "default"):
        return False
    # highlight 只有 none/default 是没标；yellow / green 等都算标记
    if color_node.tag == W + "highlight" and val not in ("none", "default"):
        return True
    return color_node.tag == W + "color"


def _mark_answer_run(txt):
    """把一个「被标色」的文字片段包上答案标记，但不能破坏试卷结构。

    真实试卷里老师常用红字标 *正确选项*，而那个 run 往往连选项字母一起
    标了色，比如「C.移动互联网」「A.设备的虚拟身份」。如果把 [[ANS]] 直接
    套在字母前面（[[ANS]]C.移动互联网[[/ANS]]），导入器的选项正则就认不出
    「C.」是一个选项，选项会串到上一题/下一题，整份卷子解析全乱。

    同理，分节标题（一、单项选择题（共15题…））也常被整段标色，套上标记后
    分节正则失效，题型/分值识别跟着错。

    所以这里做两件事：
      1. 看起来是分节标题的 run，不标记（它本来也不是答案）；
      2. 以「字母+标点」开头的 run，只标记字母后面的答案正文，字母留在标记外。
    """
    s = str(txt or "").strip()
    # 分节标题：一、单选题（共15题…）/ 单项选择题 / 二、判断题 等
    # 注意「单项选择」「多项选择」里「单选/多选」并不连续，用更宽松的字样匹配
    if s and len(s) <= 60 \
            and re.match(r"^\s*(?:[一二三四五六七八九十]+[、.．]|[（(][一二三四五六七八九十]+[)）])?", s) \
            and re.search(r"(选择|判断|填空|简答|综合|图片|连线|单选|多选)", s) \
            and re.search(r"(题|共\s*\d+|\d+\s*分)", s):
        return txt
    # 选项 run：把标记挪到「A.」之后，字母与标点保持裸奔供结构解析识别
    m = re.match(r"^(\s*[A-Ha-h]\s*[.、．)）:：])(.*)$", txt, re.S)
    if m:
        return m.group(1) + ANS_MARK + m.group(2) + ANS_END
    return ANS_MARK + txt + ANS_END


def _para_runs(p, z, rels, mark=False):
    """段落 → (文本, 图片列表)。

    mark=True 时，把「非默认颜色 / 高亮」的文字包上 [[ANS]]…[[/ANS]]，
    供试卷导入器识别「用颜色标出来的答案」。按 w:r 边界处理，保证颜色
    只包住真正被标色的那几个字，不会把整道题都染成答案。
    """
    plain, marked, imgs = [], [], []
    for run in p.iter(W + "r"):
        chunks = []
        for node in run.iter():
            if node.tag == W + "t":
                chunks.append(node.text or "")
            elif node.tag == W + "tab":
                chunks.append("\t")
            elif node.tag == W + "br":
                chunks.append("\n")
            elif node.tag == A + "blip":
                rid = node.get(R + "embed")
                url = _docx_image(z, rels.get(rid) or "") if rid else ""
                if url:
                    imgs.append(url)
        txt = "".join(chunks)
        if not txt:
            continue
        plain.append(txt)
        colored = False
        rpr = run.find(W + "rPr")
        if rpr is not None:
            colored = _answer_color(rpr.find(W + "color")) or \
                      _answer_color(rpr.find(W + "highlight"))
        marked.append(_mark_answer_run(txt) if (mark and colored) else txt)
    return ("".join(marked) if mark else "".join(plain)), imgs


def _para_text(p, z, rels):
    """段落 → (纯文本, [图片 dataURL])。图片按出现顺序单独收集。"""
    return _para_runs(p, z, rels, mark=False)


def read_docx(blob):
    """解析 .docx → {ok, paragraphs, tables, text, degraded, images}"""
    try:
        z = zipfile.ZipFile(io.BytesIO(blob))
    except Exception as e:
        return {"ok": False, "msg": "不是有效的 .docx 文件（%s）" % e}
    try:
        xml = z.read("word/document.xml")
    except Exception:
        return {"ok": False, "msg": "这个 .docx 里没有正文（word/document.xml）"}
    rels = _rels(z, "word/_rels/document.xml.rels")
    try:
        root = ET.fromstring(xml)
    except Exception as e:
        return {"ok": False, "msg": "Word 正文解析失败（%s）" % e}
    body = root.find(W + "body")
    if body is None:
        return {"ok": False, "msg": "Word 正文为空"}

    paragraphs, marked_paragraphs, tables, marked_tables = [], [], [], []

    def cell_text(tc, mark=False):
        chunks = []
        for p in tc.findall(W + "p"):
            t, imgs = _para_runs(p, z, rels, mark=mark)
            s = t.strip()
            for u in imgs:
                s = (s + "\n" if s else "") + "![图](%s)" % u
            if s:
                chunks.append(s)
        # 单元格里可能还有嵌套表格：按行拼成文本
        for sub in tc.findall(W + "tbl"):
            for tr in sub.findall(W + "tr"):
                cells = [cell_text(tc2, mark) for tc2 in tr.findall(W + "tc")]
                if any(c.strip() for c in cells):
                    chunks.append(" | ".join(cells))
        return "\n".join(chunks)

    def walk(container):
        """按文档顺序收段落与表格；Word 常用 sdt（内容控件）包一层，也要进去。"""
        for child in list(container):
            if child.tag == W + "p":
                t, imgs = _para_text(child, z, rels)
                tm, _ = _para_runs(child, z, rels, mark=True)
                s = t.strip()
                sm = tm.strip()
                for u in imgs:
                    tail = "\n![图](%s)" % u
                    s += tail
                    sm += tail
                paragraphs.append(s)
                marked_paragraphs.append(sm)
            elif child.tag == W + "tbl":
                rows, mrows = [], []
                for tr in child.findall(W + "tr"):
                    rows.append([cell_text(tc) for tc in tr.findall(W + "tc")])
                    mrows.append([cell_text(tc, True) for tc in tr.findall(W + "tc")])
                if rows:
                    tables.append(rows)
                    marked_tables.append(mrows)
            elif child.tag == W + "sdt":
                sc = child.find(W + "sdtContent")
                if sc is not None:
                    walk(sc)

    walk(body)

    text = "\n".join(p for p in marked_paragraphs if p)
    return {"ok": True, "paragraphs": paragraphs, "tables": tables,
            "marked_paragraphs": marked_paragraphs, "marked_tables": marked_tables,
            "text": text, "degraded": False}


def _col_index(ref):
    """A1 → 0；AA12 → 26。"""
    m = re.match(r"^([A-Z]+)(\d+)$", str(ref or "").upper())
    if not m:
        return None, None
    col = 0
    for ch in m.group(1):
        col = col * 26 + (ord(ch) - 64)
    return int(m.group(2)), col - 1


def _xlsx_answer_color(color_node):
    """xlsx 字体色是否为答案标记。Excel 的 rgb 常带 FF alpha，如 FFFF0000。"""
    if color_node is None:
        return False
    rgb = str(color_node.get("rgb") or "").strip()
    if rgb:
        v = rgb[-6:].lower()
        return v not in ("000000", "ffffff", "ffffff00")
    theme = str(color_node.get("theme") or "").strip()
    if theme and theme not in ("0", "1"):
        return True
    indexed = str(color_node.get("indexed") or "").strip()
    if indexed and indexed not in ("8", "9", "0", "1"):
        return True
    return False


def _xlsx_style_flags(z):
    """cell style 序号 → 是否用非默认字体色标记答案。"""
    try:
        root = ET.fromstring(z.read("xl/styles.xml"))
    except Exception:
        return []
    fonts = []
    ff = root.find(S + "fonts")
    if ff is not None:
        for font in ff.findall(S + "font"):
            fonts.append(_xlsx_answer_color(font.find(S + "color")))
    out = []
    xf = root.find(S + "cellXfs")
    if xf is not None:
        for cell in xf.findall(S + "xf"):
            try:
                fid = int(cell.get("fontId") or 0)
            except (TypeError, ValueError):
                fid = 0
            out.append(bool(fonts[fid]) if fid < len(fonts) else False)
    return out


def read_xlsx(blob):
    """解析 .xlsx 第一个工作表 → {ok, rows, marked_rows, degraded}"""
    try:
        z = zipfile.ZipFile(io.BytesIO(blob))
    except Exception as e:
        return {"ok": False, "msg": "不是有效的 .xlsx 文件（%s）" % e}
    names = set(z.namelist())
    if "xl/workbook.xml" not in names:
        return {"ok": False, "msg": "这个 .xlsx 里没有工作簿（xl/workbook.xml）"}

    shared = []
    if "xl/sharedStrings.xml" in names:
        try:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall(S + "si"):
                shared.append("".join(t.text or "" for t in si.iter(S + "t")))
        except Exception:
            shared = []

    # 第一个工作表
    try:
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        sheets = wb.find(S + "sheets")
        first = sheets.findall(S + "sheet")[0] if sheets is not None else None
        rid = first.get(R + "id") if first is not None else ""
        sheet_name = (first.get("name") if first is not None else "") or "Sheet1"
    except Exception as e:
        return {"ok": False, "msg": "工作簿结构解析失败（%s）" % e}
    rels = _rels(z, "xl/_rels/workbook.xml.rels")
    target = rels.get(rid or "") or "worksheets/sheet1.xml"
    path = target.lstrip("/")
    if not path.startswith("xl/"):
        path = "xl/" + path
    try:
        sheet = ET.fromstring(z.read(path))
    except Exception:
        # 兜底：直接拿第一个 worksheet-*.xml
        cands = sorted(n for n in names if n.startswith("xl/worksheets/sheet"))
        if not cands:
            return {"ok": False, "msg": "找不到工作表数据"}
        try:
            sheet = ET.fromstring(z.read(cands[0]))
        except Exception as e:
            return {"ok": False, "msg": "工作表解析失败（%s）" % e}

    grid, color_grid = {}, {}
    max_r = max_c = -1
    styles = _xlsx_style_flags(z)
    for c in sheet.iter(S + "c"):
        r, ci = _col_index(c.get("r"))
        if r is None:
            continue
        t = c.get("t")
        val = ""
        v = c.find(S + "v")
        if t == "s" and v is not None:
            try:
                val = shared[int(v.text)]
            except Exception:
                val = ""
        elif t == "inlineStr":
            val = "".join(x.text or "" for x in c.iter(S + "t"))
        elif v is not None:
            val = v.text or ""
        elif c.find(S + "is") is not None:
            val = "".join(x.text or "" for x in c.iter(S + "t"))
        grid[(r, ci)] = val
        try:
            si = int(c.get("s") or 0)
        except (TypeError, ValueError):
            si = 0
        color_grid[(r, ci)] = bool(styles[si]) if si < len(styles) else False
        max_r, max_c = max(max_r, r), max(max_c, ci)

    # 合并单元格：把左上角的值铺到整个区域（老师常把"题干"跨列合并）
    for mc in sheet.iter(S + "mergeCell"):
        ref = mc.get("ref") or ""
        if ":" not in ref:
            continue
        a, b = ref.split(":", 1)
        r1, c1 = _col_index(a)
        r2, c2 = _col_index(b)
        if None in (r1, c1, r2, c2):
            continue
        val = grid.get((r1, c1), "")
        flag = color_grid.get((r1, c1), False)
        for rr in range(r1, r2 + 1):
            for cc in range(c1, c2 + 1):
                grid.setdefault((rr, cc), val)
                color_grid.setdefault((rr, cc), flag)

    rows, marked_rows = [], []
    for r in range(1, max_r + 1):
        row = [grid.get((r, c), "") for c in range(0, max_c + 1)]
        mrow = []
        for c in range(0, max_c + 1):
            v = str(grid.get((r, c), "") or "").strip()
            if v and color_grid.get((r, c), False):
                v = ANS_MARK + v + ANS_END
            mrow.append(v)
        if any(str(x).strip() for x in row):
            rows.append([str(x).strip() for x in row])
            marked_rows.append(mrow)
    if not rows:
        return {"ok": False, "msg": "第一个工作表是空的"}
    return {"ok": True, "rows": rows, "marked_rows": marked_rows,
            "sheet": sheet_name, "degraded": False, "header_hint": rows[0]}


def extract_doc_text(blob):
    """.doc（OLE 二进制）纯文本兜底：扫 UTF-16LE 里的可读段。

    不保证顺序与排版，只把明显的中英文正文捞出来；解析结果会标记 degraded，
    前端据此提示「老格式建议另存为 .docx」。
    """
    try:
        txt = blob.decode("utf-16-le", errors="ignore")
    except Exception:
        return {"ok": False, "msg": ".doc 读取失败"}
    chunks = re.findall(r"[\u4e00-\u9fa5\u3000-\u303f\uff00-\uffef"
                        r"A-Za-z0-9，。、；：？！（）【】《》%．.,:;!?()\[\]/\\+\-=\s]{6,}", txt)
    # 去掉 Word 的样式名 / 域代码残渣
    bad = re.compile(r"(Normal|Heading|Default|Times New Roman|Arial|Calibri|"
                     r"Microsoft|YH|SimSun|MS Gothic|Table|Char|AutoFormat)", re.I)
    keep = []
    for c in chunks:
        s = " ".join(c.split())
        if len(s) < 6 or bad.search(s):
            continue
        keep.append(s)
    text = "\n".join(keep)
    return {"ok": bool(text), "text": text, "degraded": True,
            "msg": "" if text else ".doc 里没提取到可读文本，请另存为 .docx 后重试"}


def read_office(filename, blob):
    """按扩展名分发。返回统一结构：

    {ok, kind: docx|xlsx|doc|xls, text?, rows?, tables?, paragraphs?,
     degraded, msg?}
    """
    name = str(filename or "").lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    if ext == "docx":
        r = read_docx(blob)
        r["kind"] = "docx"
        return r
    if ext == "xlsx":
        r = read_xlsx(blob)
        r["kind"] = "xlsx"
        return r
    if ext == "doc":
        r = extract_doc_text(blob)
        r["kind"] = "doc"
        return r
    if ext == "xls":
        # BIFF8：自己按 OLE2 + 记录流读（core/xls_import.py），纯标准库
        from xls_import import parse_xls
        r = parse_xls(blob)
        r["kind"] = "xls"
        return r
    return {"ok": False, "kind": ext, "msg": "不支持的格式：.%s" % ext}
