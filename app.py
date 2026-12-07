# -*- coding: utf-8 -*-
"""视频下载器 Web 服务：解析 → 勾选内容 → 后台下载 → 多文件取回。

启动：python app.py   默认 http://127.0.0.1:8765
"""
import os
import sys
import urllib.parse

# 宿主平台会往环境里注入 HTTP(S)_PROXY 指向本地代理，那是给 agent 自己用的。
# 下载器要像普通程序一样走系统网络（系统代理未开启即直连），否则会被那个代理拒绝。
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

import downloader

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = FastAPI(title="视频下载器", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")

ALLOWED_BROWSERS = ("chrome", "edge", "firefox", "brave")
ALLOWED_QUALITY = {"best", "4320", "2160", "1440", "1080", "720", "480", "360", "240"}


class LinkIn(BaseModel):
    url: str
    cookies: str = ""

    @field_validator("url")
    @classmethod
    def _clean(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("请先粘贴视频地址")
        if not v.lower().startswith(("http://", "https://")):
            v = "https://" + v
        if len(v) > 2000:
            raise ValueError("链接过长")
        return v

    @field_validator("cookies")
    @classmethod
    def _browser(cls, v: str) -> str:
        v = (v or "").strip().lower()
        return v if v in ALLOWED_BROWSERS else ""


class DownloadIn(LinkIn):
    quality: str = "best"
    video: bool = True
    audio: bool = True
    cover: bool = False
    danmaku: bool = False
    subtitle: bool = False
    music: bool = False
    title: str = ""
    thumb: str = ""

    @field_validator("quality")
    @classmethod
    def _q(cls, v: str) -> str:
        v = (v or "best").strip()
        return v if v in ALLOWED_QUALITY else "best"


@app.get("/")
def index():
    return FileResponse(os.path.join(BASE_DIR, "static", "index.html"))


@app.get("/api/health")
def health():
    return {"ok": True, "yt_dlp": __import__("yt_dlp").version.__version__}


@app.get("/api/browsers")
def api_browsers():
    return {"browsers": downloader.available_browsers()}


@app.post("/api/probe")
def api_probe(body: LinkIn):
    try:
        return downloader.probe(body.url, body.cookies)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=400,
                            content={"error": downloader.friendly_error(e)})


@app.post("/api/download")
def api_download(body: DownloadIn):
    opts = {
        "video": body.video, "audio": body.audio, "cover": body.cover,
        "danmaku": body.danmaku, "subtitle": body.subtitle, "music": body.music,
        "quality_height": None if body.quality == "best" else int(body.quality),
        "quality": body.quality, "cookies": body.cookies,
    }
    # 六个都没勾时，默认给一份完整视频
    if not any((opts["video"], opts["audio"], opts["music"],
                opts["subtitle"], opts["cover"], opts["danmaku"])):
        opts["video"] = opts["audio"] = True
    return downloader.submit(body.url, opts, body.title, body.thumb)


@app.get("/api/jobs")
def api_jobs(limit: int = 30):
    return {"jobs": downloader.list_jobs(limit)}


@app.get("/api/job/{jid}")
def api_job(jid: str):
    job = downloader.get_job(jid)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return job


@app.post("/api/cancel/{jid}")
def api_cancel(jid: str):
    return {"ok": downloader.cancel(jid)}


def _file_response(path: str, name: str):
    ascii_name = name.encode("ascii", "ignore").decode() or "file"
    quoted = urllib.parse.quote(name)
    return FileResponse(
        path, media_type="application/octet-stream",
        headers={"Content-Disposition":
                 "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_name, quoted)})


@app.get("/api/file/{jid}")
def api_file(jid: str):
    path, name = downloader.file_at(jid, 0)
    if not path:
        raise HTTPException(status_code=404, detail="文件不存在或已过期")
    return _file_response(path, name)


@app.get("/api/file/{jid}/{index}")
def api_file_at(jid: str, index: int):
    path, name = downloader.file_at(jid, index)
    if not path:
        raise HTTPException(status_code=404, detail="文件不存在或已过期")
    return _file_response(path, name)


# ---------------------------------------------------------------- 下载记录
@app.get("/api/history")
def api_history(q: str = "", limit: int = 120, offset: int = 0):
    return downloader.list_history(q, limit, offset)


@app.delete("/api/history/{hid}")
def api_history_delete(hid: str, files: bool = True):
    ok = downloader.delete_history(hid)
    removed = downloader.remove_files(hid) if files else False
    return {"ok": ok, "files_removed": removed}


@app.delete("/api/history")
def api_history_clear(files: bool = False):
    return {"removed": downloader.clear_history(drop_files=files)}


@app.get("/api/history-file/{hid}/{index}")
def api_history_file(hid: str, index: int):
    path, name = downloader.history_file(hid, index)
    if not path:
        raise HTTPException(status_code=404, detail="文件已清理，可在记录里重新下载")
    return _file_response(path, name)


@app.post("/api/reveal/{hid}")
def api_reveal(hid: str):
    if not downloader.reveal(hid):
        raise HTTPException(status_code=404, detail="文件已被清理，没有可打开的文件夹")
    return {"ok": True}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    if sys.stdout:      # pythonw 无控制台时 stdout 是 None，避免 print 崩掉
        print("\n  视频下载器已启动 →  http://127.0.0.1:%d\n" % port)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
