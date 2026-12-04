#!/usr/bin/env python3
"""离线包打包（2026-12-04 固化，防止再漏 runtime）。

用法: python3 scripts/pack_offline.py
输出: /tmp/班级工作台<版本>-<日期>.zip

关键校验（缺一不可，失败即 exit 1）:
  - runtime/win-x64/python/python.exe 存在（Windows 解压即用的命脉）
  - 根目录三个启动器 bat/command/sh 齐全且 command/sh 可执行
  - 包内 server.py 的 VERSION 与 version.json 一致
  - 输出包在 /tmp，不在源目录（防 zip 自读滚雪球）
"""
import os, sys, json, zipfile, shutil, re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.path.dirname(ROOT)
BASELINE_ZIP = os.path.join(ROOT, "dist", "班级工作台2.1.38-261202.zip")  # runtime 基线

cfg = json.load(open(os.path.join(ROOT, "version.json"), encoding="utf-8"))
ver = cfg["version"]
date = cfg.get("date", "")[2:].replace("-", "")  # 2026-12-03 -> 261203
top = "班级工作台%s-%s" % (ver, date)
out = "/tmp/%s.zip" % top

# 1) runtime 兜底：源工作区没有（.gitignore 忽略）就从基线包提取
rt_py = os.path.join(ROOT, "runtime", "win-x64", "python", "python.exe")
if not os.path.isfile(rt_py):
    if not os.path.isfile(BASELINE_ZIP):
        sys.exit("缺少 runtime，且找不到基线包 %s" % BASELINE_ZIP)
    with zipfile.ZipFile(BASELINE_ZIP) as z:
        for n in z.namelist():
            if "/runtime/" not in n:
                continue
            rel = n.split("/runtime/", 1)[1]
            dst = os.path.join(ROOT, "runtime", rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(z.read(n))
    print("已从基线包提取 runtime")

# 2) 预检
for rel in ["启动工作台.bat", "启动工作台.command", "启动工作台.sh", "app/start.bat",
            "runtime/win-x64/python/python.exe",
            "runtime/mac-arm64/python/bin/python3",
            "runtime/linux-x64/bin/python3",
            "app/server.py", "app/launch.py"]:
    p = os.path.join(ROOT, rel.replace("/", os.sep))
    if not os.path.isfile(p):
        sys.exit("打包预检失败：缺少 " + rel)
for rel in ["启动工作台.command", "启动工作台.sh"]:
    p = os.path.join(ROOT, rel)
    if not (os.stat(p).st_mode & 0o111):
        sys.exit("打包预检失败：%s 没有执行权限" % rel)

# 3) 打包
skip = {".git", ".playwright-cli", "__pycache__", ".pytest_cache",
        "node_modules", ".workbuddy", "dist", "scripts", "docs"}  # docs=开发截图，用户不需要
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for root, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in skip]
        for f in files:
            if f.endswith(".pyc") or f == ".DS_Store":
                continue
            fp = os.path.join(root, f)
            z.write(fp, top + "/" + os.path.relpath(fp, ROOT).replace(os.sep, "/"))

# 4) 出包校验
with zipfile.ZipFile(out) as z:
    names = z.namelist()
    must = [top + "/启动工作台.bat", top + "/app/start.bat", top + "/启动工作台.command",
            top + "/启动工作台.sh", top + "/runtime/win-x64/python/python.exe",
            top + "/runtime/mac-arm64/python/bin/python3",
            top + "/runtime/linux-x64/bin/python3"]
    for m in must:
        if m not in names:
            sys.exit("出包校验失败：缺 " + m)
    srv = z.read(top + "/app/server.py").decode("utf-8")
    m = re.search(r'VERSION\s*=\s*"([^"]+)"', srv)
    if not m or m.group(1) != ver:
        sys.exit("出包校验失败：server.py VERSION 与 version.json 不一致")
    zi = z.getinfo(top + "/启动工作台.command")
    if not (zi.external_attr >> 16) & 0o111:
        sys.exit("出包校验失败：包内 .command 丢失执行权限")

print("打包完成:", out, os.path.getsize(out), "bytes")
print("校验通过: runtime + 三个启动器 + 版本一致")
