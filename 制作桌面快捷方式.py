# -*- coding: utf-8 -*-
"""在桌面创建「视频下载器」快捷方式。

不依赖 pywin32 / COM 直调：把建 .lnk 的活交给 Windows Script Host，
本脚本只负责准备入口脚本编码、生成临时 WSH 脚本、执行并回读校验。

用法：python 制作桌面快捷方式.py
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
ENTRY = os.path.join(ROOT, "打开.vbs")
ICON = os.path.join(ROOT, "icon.ico")
NAME = "视频下载器.lnk"
DESC = "视频下载器 · 8K / 杜比视界 / 无损音频"

WSH_TEMPLATE = r'''
Option Explicit
Dim fso, ws, p, lnk
Set fso = CreateObject("Scripting.FileSystemObject")
Set ws = CreateObject("WScript.Shell")
p = fso.BuildPath(ws.SpecialFolders("Desktop"), "@@NAME@@")
Set lnk = ws.CreateShortcut(p)
lnk.TargetPath = ws.ExpandEnvironmentStrings("%SystemRoot%") & "\System32\wscript.exe"
lnk.Arguments = """" & "@@ENTRY@@" & """"
lnk.WorkingDirectory = "@@ROOT@@"
lnk.IconLocation = "@@ICON@@,0"
lnk.Description = "@@DESC@@"
lnk.WindowStyle = 1
lnk.Save()
WScript.Echo "PATH=" & p
WScript.Echo "EXIST=" & fso.FileExists(p)
WScript.Echo "TARGET=" & lnk.TargetPath
WScript.Echo "ARGS=" & lnk.Arguments
WScript.Echo "WORKDIR=" & lnk.WorkingDirectory
WScript.Echo "ICON=" & lnk.IconLocation
'''


def _read_text(path):
    """入口脚本可能被不同工具存成 UTF-8、GBK、UTF-16LE。逐个识别。"""
    with open(path, "rb") as fh:
        raw = fh.read()
    if not raw:
        raise SystemExit("%s 是空文件" % path)
    if raw.startswith(b"\xff\xfe"):
        return raw.decode("utf-16")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8")
    head = raw[:400]
    if head.count(0) > len(head) * 0.2:     # 无 BOM 的 UTF-16LE：ASCII 间夹 0x00
        return raw.decode("utf-16-le")
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise SystemExit("无法识别 %s 的编码" % path)


def ensure_unicode(path):
    """WSH 只认 ANSI 或 UTF-16LE（带 BOM）。
    UTF-8 BOM 会被当成 ANSI 解析，首字节变成"无效字符"，脚本直接跑不起来。
    """
    with open(path, "rb") as fh:
        raw = fh.read()
    if raw.startswith(b"\xff\xfe"):
        return False
    text = _read_text(path)                 # 必须先读完再截断，否则读到空文件
    with open(path, "wb") as fh:
        fh.write(text.encode("utf-16"))     # 带 BOM 的 UTF-16LE
    return True


def main():
    for need in (ENTRY, ICON):
        if not os.path.exists(need):
            sys.exit("缺少文件：%s" % need)

    # 两个 WSH 脚本都必须是 UTF-16LE，否则中文乱码或被当 ANSI 解析报"无效字符"
    for vbs in (ENTRY, os.path.join(ROOT, "后台启动.vbs")):
        if os.path.exists(vbs) and ensure_unicode(vbs):
            print("已转码 %s -> UTF-16LE" % os.path.basename(vbs))

    script = (WSH_TEMPLATE
              .replace("@@NAME@@", NAME)
              .replace("@@ENTRY@@", ENTRY)
              .replace("@@ROOT@@", ROOT)
              .replace("@@ICON@@", ICON)
              .replace("@@DESC@@", DESC))

    tmp = os.path.join(os.environ.get("TEMP", ROOT), "wb_make_lnk.vbs")
    with open(tmp, "w", encoding="utf-16") as fh:
        fh.write(script)

    try:
        out = subprocess.run(["cscript", "//nologo", tmp],
                             capture_output=True, timeout=30)
        text = (out.stdout or b"").decode("gbk", "ignore").strip()
        if out.returncode != 0:
            err = (out.stderr or b"").decode("gbk", "ignore").strip()
            sys.exit("创建失败：%s %s" % (text, err))
        print(text)
        if "EXIST=True" not in text:
            sys.exit("快捷方式没有生成成功")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


if __name__ == "__main__":
    main()
