# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：产出一个不依赖 Python 环境的 onedir 目录。"""
import os
import shutil

import imageio_ffmpeg
from PyInstaller.utils.hooks import collect_all, collect_submodules

BASE = SPECPATH
DEPS = os.path.join(BASE, "build_deps")
os.makedirs(DEPS, exist_ok=True)

# ffmpeg 必须随包带走：合并音视频、抽音轨、导封面都靠它
FF = imageio_ffmpeg.get_ffmpeg_exe()
FF_LOCAL = os.path.join(DEPS, "ffmpeg.exe")
if not os.path.exists(FF_LOCAL) or os.path.getsize(FF_LOCAL) != os.path.getsize(FF):
    shutil.copy2(FF, FF_LOCAL)

# yt-dlp 的解析器是运行时动态导入的，必须整包收进来
yt_datas, yt_bins, yt_hidden = collect_all("yt_dlp")

a = Analysis(
    ["launcher.py"],
    pathex=[BASE],
    binaries=[(FF_LOCAL, ".")] + yt_bins,
    datas=[
        ("static", "static"),
        ("icon.ico", "."),
        ("使用说明.txt", "."),
    ] + yt_datas,
    hiddenimports=yt_hidden + collect_submodules("uvicorn"),
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "tkinter", "numpy", "PIL", "matplotlib", "scipy", "pandas",
        "pytest", "setuptools", "pip",
    ],
    noarchive=False,
)

# imageio_ffmpeg 自带一份 100MB 的 ffmpeg，我们已经单独放了，别重复打
a.binaries = [b for b in a.binaries if "imageio_ffmpeg" not in b[0].lower()]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="白驹",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=os.path.join(BASE, "icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="白驹",
)
