# -*- coding: utf-8 -*-
"""构建可分发的 Windows 压缩包。

用法：python build.py
产物：dist/白驹-win64.zip（解压得到一个「白驹」文件夹，双击 白驹.exe 即可用）
"""
import os
import shutil
import subprocess
import sys
import zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(BASE, "dist")
APP = os.path.join(DIST, "白驹")
ZIP = os.path.join(DIST, "白驹-win64.zip")


def fail(msg):
    print("构建失败：" + msg)
    sys.exit(1)


print("== 1/3 PyInstaller ==")


def clean_old(path):
    """先自己清干净：PyInstaller 内部的批量删除在受限环境里可能被拦。"""
    if not os.path.isdir(path):
        return
    try:
        shutil.rmtree(path)
        return
    except Exception:
        pass
    for root, dirs, files in os.walk(path, topdown=False):
        for f in files:
            try:
                os.remove(os.path.join(root, f))
            except OSError:
                pass
        for d in dirs:
            try:
                os.rmdir(os.path.join(root, d))
            except OSError:
                pass
    try:
        os.rmdir(path)
    except OSError:
        pass


clean_old(APP)

if subprocess.call([sys.executable, "-m", "PyInstaller", "baiju.spec",
                    "--noconfirm", "--clean"], cwd=BASE) != 0:
    fail("PyInstaller 返回非零")

print("\n== 2/3 整理产物 ==")
if not os.path.isdir(APP):
    fail("没找到 dist/白驹")

# 说明文件放到 exe 同级，用户解开就能看见
src_note = os.path.join(BASE, "使用说明.txt")
if os.path.exists(src_note):
    shutil.copy2(src_note, os.path.join(APP, "使用说明.txt"))
    print("已复制 使用说明.txt")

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
    print("  OK  %-34s %.1f MB" % (m, os.path.getsize(p) / 1048576))

print("\n== 3/3 打包 ==")
if os.path.exists(ZIP):
    os.remove(ZIP)
count = 0
with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as z:
    for root, _dirs, files in os.walk(APP):
        for f in files:
            p = os.path.join(root, f)
            z.write(p, os.path.relpath(p, DIST))
            count += 1

size = os.path.getsize(ZIP) / 1048576
print("  文件 %d 个，压缩包 %.1f MB" % (count, size))
print("  路径: %s" % ZIP)
