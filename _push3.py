# -*- coding: utf-8 -*-
"""提交 后台启动.vbs 的改动并推送，推完清凭据。token 只走内存。"""
import json
import os
import re
import subprocess
import sys
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)

TOKEN = os.environ.get("GH_TOKEN", "").strip()
OWNER, NAME = "xiaoma2123", "baiju-downloader"
BASE = r"F:\workbuddy\实用工具\video-downloader"


def mask(s):
    if not s:
        return ""
    s = s.replace(TOKEN, "***") if TOKEN else s
    return re.sub(r"(gh[ps]_[A-Za-z0-9]{6})[A-Za-z0-9]+", r"\1***", s)


def run(args, **kw):
    r = subprocess.run(args, cwd=BASE, capture_output=True, text=True,
                       errors="replace", **kw)
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


rc, out = run(["git", "add", "-A"])
rc, out = run(["git", "commit", "-m",
               "Check dependencies in the background autostart script",
               "-m",
               "Without this, opening it from shell:startup before dependencies "
               "exist fails silently with no window and no error."])
print("commit:", out.splitlines()[0] if out else "(无改动)")

url = "https://x-access-token:%s@github.com/%s/%s.git" % (TOKEN, OWNER, NAME)
rc, out = run(["git", "-c", "credential.helper=", "push", url, "main:main"],
              timeout=300)
print("push:", "成功" if rc == 0 else "失败")
print(mask(out[-300:]))

run(["git", "remote", "set-url", "origin",
     "git@github.com:%s/%s.git" % (OWNER, NAME)])

req = urllib.request.Request(
    "https://api.github.com/repos/%s/%s/commits/main" % (OWNER, NAME),
    headers={"Authorization": "Bearer " + TOKEN,
             "Accept": "application/vnd.github+json",
             "User-Agent": "baiju"})
with urllib.request.urlopen(req, timeout=40) as r:
    c = json.loads(r.read().decode())
print("远程最新提交:", c["commit"]["message"].splitlines()[0])
print("提交时间:", c["commit"]["committer"]["date"])

cfg = open(os.path.join(BASE, ".git", "config"), encoding="utf-8").read()
print("remote:", re.findall(r"url = (\S+)", cfg))
print("config 含 token:", TOKEN in cfg)
print("工作区:", run(["git", "status", "-sb"])[1])
