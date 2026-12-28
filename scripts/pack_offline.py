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
import glob as _glob
_zips = sorted(_glob.glob(os.path.join(ROOT, "dist", "*.zip")),
               key=os.path.getmtime, reverse=True)
BASELINE_ZIP = _zips[0] if _zips else ""   # runtime 基线（取 dist 中最新发行包，三平台齐全）

cfg = json.load(open(os.path.join(ROOT, "version.json"), encoding="utf-8"))
ver = cfg["version"]
date = cfg.get("date", "")[2:].replace("-", "")  # 2026-12-03 -> 261203
# 2026-12-27 起版本号自带时间戳（V2.0-2612272004），包目录/文件名直接用
# 「班级工作台V2.0-2612272004」，不再重复拼 -YYMMDD；老版本保持原命名。
top = ("班级工作台%s" % ver) if re.search(r"-\d{10}$", ver) else ("班级工作台%s-%s" % (ver, date))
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
            # 保留基线包内 runtime 的可执行权限（否则 macOS/Linux 启动器 -x 判断失败）
            _m = (z.getinfo(n).external_attr >> 16) & 0o777
            # 基线包内 runtime 执行位可能丢失，python3 / python.exe 及 bin/* 一律补 755
            if ("/bin/" in ("/" + rel.replace(os.sep, "/")) or os.path.basename(rel) == "python.exe"):
                _m = _m | 0o111
            if _m:
                try:
                    os.chmod(dst, _m)
                except Exception:
                    pass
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
# 顶层白名单：只打"发行包该有的东西"。打包走 os.walk、不看 .gitignore，
# 开发机上的杂物目录（公众号推文/演示数据/deploy 等）和数据目录若不显式排除，
# 就会连同几百 MB 真实数据一起发出去（2026-12-05 实测踩过）。
ALLOW_TOP = {".dockerignore", ".env.example", ".gitattributes", ".gitignore",
             "CHANGELOG.md", "Dockerfile", "LICENSE", "README.md",
             "app", "beian.json.example", "docker", "docker-compose.yml",
             "runtime", "version.json",
             "启动工作台.bat", "启动工作台.command", "启动工作台.sh"}
skip = {".git", ".playwright-cli", "__pycache__", ".pytest_cache",
        "node_modules", ".workbuddy", "dist", "scripts", "docs"}
# 运行期数据精确排除（app/data 可能有几百 MB 真实班级数据）
DATA_DIRS = {os.path.normcase(os.path.join(ROOT, "app", "data")),
             os.path.normcase(os.path.join(ROOT, "app", "submission-system", "data"))}
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for root, dirs, files in os.walk(ROOT):
        rel = os.path.relpath(root, ROOT)
        top_name = rel.split(os.sep)[0] if rel != "." else ""
        # 顶层不在白名单 → 整个目录树跳过
        if top_name and top_name not in ALLOW_TOP:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs
                   if d not in skip and
                   os.path.normcase(os.path.join(root, d)) not in DATA_DIRS]
        for f in files:
            if f.endswith(".pyc") or f == ".DS_Store":
                continue
            # 旧内置证书/私钥绝不随离线包分发（每套数据目录首次启动自动生成独立证书）
            if os.path.normcase(os.path.join(root, f)).startswith(
                    os.path.normcase(os.path.join(ROOT, "app", "certs"))):
                continue
            # 根目录层的文件也要过白名单（push-*.bat、*.genie 等本地脚本不能进包）
            if not top_name and f not in ALLOW_TOP:
                continue
            fp = os.path.join(root, f)
            arc = top + "/" + os.path.relpath(fp, ROOT).replace(os.sep, "/")
            _mode = os.stat(fp).st_mode & 0o777
            _relu = os.path.relpath(fp, ROOT).replace(os.sep, "/")
            if _relu.startswith("runtime/") and ("/bin/" in ("/" + _relu)
                                                 or os.path.basename(_relu) == "python.exe"):
                _mode = _mode | 0o755
            if _mode & 0o111:
                zi = zipfile.ZipInfo(arc)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = (_mode & 0o777) << 16
                with open(fp, "rb") as _f:
                    z.writestr(zi, _f.read())
            else:
                z.write(fp, arc)
    # docker-entrypoint.sh 是 Dockerfile 单独 COPY 成 /app/docker-entrypoint.sh 的，
    # 不在 app/ 源码里。应用内更新只从包内 app/ 子目录装回，若 app/ 里没有它，
    # 换装就会把容器入口脚本永久删掉（2026-12-05 Ubuntu 裸机事故）。
    # 这里额外写一份到包内 app/ 并显式给 755，让更新器装回且可直接执行。
    ep_src = os.path.join(ROOT, "docker", "entrypoint.sh")
    ep_arc = top + "/app/docker-entrypoint.sh"
    zi = zipfile.ZipInfo(ep_arc)
    zi.external_attr = 0o755 << 16
    with open(ep_src, "rb") as f:
        z.writestr(zi, f.read())

# 4) 出包校验
with zipfile.ZipFile(out) as z:
    names = z.namelist()
    must = [top + "/启动工作台.bat", top + "/app/start.bat", top + "/启动工作台.command",
            top + "/启动工作台.sh", top + "/runtime/win-x64/python/python.exe",
            top + "/runtime/mac-arm64/python/bin/python3",
            top + "/runtime/linux-x64/bin/python3",
            top + "/app/docker-entrypoint.sh"]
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
    zi = z.getinfo(top + "/app/docker-entrypoint.sh")
    if not (zi.external_attr >> 16) & 0o111:
        sys.exit("出包校验失败：包内 app/docker-entrypoint.sh 丢失执行权限")
    # 真实数据绝不能进包（含教师密码哈希/学生信息/上传文件）
    leaked = [n for n in names
              if n.startswith(top + "/app/data/") or
              n.startswith(top + "/app/submission-system/data/")]
    if leaked:
        sys.exit("出包校验失败：包内混入运行期数据 %d 项（如 %s）" % (len(leaked), leaked[0]))
    outsiders = {n.split("/")[1] for n in names
                 if "/" in n and n.split("/")[1] not in ALLOW_TOP}
    if outsiders:
        sys.exit("出包校验失败：包内混入非发行目录 %s" % sorted(outsiders))

print("打包完成:", out, os.path.getsize(out), "bytes")
print("校验通过: runtime + 三个启动器 + 版本一致 + 容器入口脚本可执行 + 无运行期数据")
