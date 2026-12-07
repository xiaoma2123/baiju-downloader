# -*- coding: utf-8 -*-
"""构建可分发的 Windows 压缩包。

用法：python build.py
产物：dist/白驹-win64.zip（解压得到一个「白驹」文件夹，双击 白驹.exe 即可用）

为什么把中间产物放在临时目录：每次构建都要重写上千个文件，若先删旧的，
在某些受限环境里会撞上批量删除保护而中断。改成每次用一个新的时间戳目录，
全程只覆盖一个 zip 文件，构建就不会被卡住。
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

# CI（以及某些中文 Windows 控制台）默认不是 UTF-8，print 中文会直接崩。
# 输出统一成 UTF-8 并允许替换字符，宁可显示问号也不要中断构建。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(BASE, "dist")
# 包名用 ASCII：GitHub Releases 上传时会吃掉文件名里的中文，变成 "-win64.zip"
ZIP = os.path.join(DIST, "Baiju-win64.zip")
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = os.path.join(tempfile.gettempdir(), "baiju_build", STAMP)
OUT_DIST = os.path.join(RUN, "dist")
OUT_BUILD = os.path.join(RUN, "build")
APP = os.path.join(OUT_DIST, "白驹")


def fail(msg):
    print("构建失败：" + msg)
    sys.exit(1)


os.makedirs(OUT_DIST, exist_ok=True)
os.makedirs(OUT_BUILD, exist_ok=True)
os.makedirs(DIST, exist_ok=True)

print("== 1/3 PyInstaller ==")
print("   中间目录：%s" % RUN)
rc = subprocess.call([
    sys.executable, "-m", "PyInstaller", "baiju.spec",
    "--noconfirm", "--clean",
    "--distpath", OUT_DIST,
    "--workpath", OUT_BUILD,
], cwd=BASE)
if rc != 0:
    fail("PyInstaller 返回 %d" % rc)

print("\n== 2/3 整理产物 ==")
if not os.path.isdir(APP):
    fail("没找到产出目录 %s" % APP)

src_note = os.path.join(BASE, "使用说明.txt")
if os.path.exists(src_note):
    shutil.copy2(src_note, os.path.join(APP, "使用说明.txt"))
    print("   已复制 使用说明.txt")

must = [
    "白驹.exe",
    os.path.join("_internal", "ffmpeg.exe"),
    os.path.join("_internal", "static", "index.html"),
]
missing = [m for m in must if not os.path.exists(os.path.join(APP, m))]
if missing:
    fail("缺少关键文件: %s" % missing)
for m in must:
    p = os.path.join(APP, m)
    print("   OK  %-32s %.1f MB" % (m, os.path.getsize(p) / 1048576))

print("\n== 3/3 打包 ==")
count = 0
tmp_zip = ZIP + ".tmp"
with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as z:
    for root, _dirs, files in os.walk(APP):
        for f in files:
            p = os.path.join(root, f)
            z.write(p, os.path.relpath(p, OUT_DIST))
            count += 1
os.replace(tmp_zip, ZIP)

print("   文件 %d 个，压缩包 %.1f MB" % (count, os.path.getsize(ZIP) / 1048576))
print("   输出: %s" % ZIP)
print("   可直接试跑的目录: %s" % APP)
