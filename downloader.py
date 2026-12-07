# -*- coding: utf-8 -*-
"""视频下载内核：解析、多产物下载（视频/音频/封面/弹幕/字幕/音乐）、后台任务。

设计要点
- 一个任务可产出多个文件，前端按类型分别提供下载
- 8K / HDR / 杜比视界 / Hi-Res 无损：不靠格式字符串猜，直接遍历 formats 打分挑选
- 弹幕走 B站公开接口（raw deflate，需自行解压），可转 ASS
- 任务只存在内存里，但服务不关就在后台继续跑；关掉网页不影响下载
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor

import imageio_ffmpeg
import yt_dlp

# 打包成 exe 后，代码跑在临时解包目录里（只读且每次启动都变），
# 下载记录和视频必须落在 exe 自己所在的目录，否则一关就没。
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
DATA_DIR = os.path.join(BASE_DIR, "data")
HISTORY_PATH = os.path.join(DATA_DIR, "history.json")
ERROR_LOG = os.path.join(DATA_DIR, "errors.log")


def _ffmpeg_exe() -> str:
    """优先用随包的 ffmpeg.exe，独立运行时不必依赖 imageio_ffmpeg 的解包目录。

    打包后资源可能落在 exe 同级，也可能落在 _internal（PyInstaller 6 的布局），
    两处都找一遍。
    """
    if getattr(sys, "frozen", False):
        dirs = [BASE_DIR, getattr(sys, "_MEIPASS", "")]
        for d in dirs:
            if not d:
                continue
            for name in ("ffmpeg.exe", "ffmpeg"):
                p = os.path.join(d, name)
                if os.path.exists(p):
                    return p
    return imageio_ffmpeg.get_ffmpeg_exe()


FFMPEG = _ffmpeg_exe()

MAX_WORKERS = 2
JOB_TTL = 12 * 3600
MAX_JOBS = 200
HISTORY_MAX = 1000        # 记录条数上限，超出丢弃最旧的

_jobs = {}
_order = []
_lock = threading.Lock()

_history = []             # 最新的在前，持久化到 data/history.json
_history_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="dl")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

_BROWSER_PATHS = {
    "chrome": [
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data\Default"),
        "~/Library/Application Support/Google/Chrome/Default",
        "~/.config/google-chrome/Default",
    ],
    "edge": [
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\User Data\Default"),
        "~/Library/Application Support/Microsoft Edge/Default",
        "~/.config/microsoft-edge/Default",
    ],
    "firefox": [
        os.path.expandvars(r"%APPDATA%\Mozilla\Firefox\Profiles"),
        "~/Library/Application Support/Firefox/Profiles",
        "~/.mozilla/firefox",
    ],
}
_BROWSER_LABEL = {"chrome": "Chrome", "edge": "Edge", "firefox": "Firefox"}

VIDEO_EXT = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".ts", ".m4v", ".avi"}
AUDIO_EXT = {".m4a", ".mp3", ".flac", ".opus", ".ogg", ".aac", ".wav", ".mka"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
LOSSLESS_EXT = {".flac", ".alac", ".wav", ".aiff"}

ERR_MAP = [
    (r"Unsupported URL", "这个链接暂不支持，换一个视频页面试试"),
    (r"is not a valid URL", "链接格式不对，请粘贴完整的视频地址"),
    (r"[Pp]rivate video", "该视频是私密的，无法下载"),
    (r"members[- ]only|Join this channel|大会员|充电专属", "该内容仅会员 / 付费可见"),
    (r"[Ss]ign in to confirm|not a bot|requires authentication|login required|未登录",
     "平台要求登录验证，打开「借用浏览器登录态」再试"),
    (r"Video unavailable|This video is unavailable|has been removed|不存在|已删除",
     "视频不存在、已删除或在当前地区不可见"),
    (r"geo|not available in your country", "该视频有地区限制"),
    (r"HTTP Error 403", "平台拒绝了请求（403），可能需要登录态或稍后再试"),
    (r"HTTP Error 404", "页面不存在（404），检查链接是否完整"),
    (r"HTTP Error 5\d\d", "对方服务器出错，稍后重试"),
    (r"ffmpeg|ffprobe", "ffmpeg 处理失败，可能是编码不支持"),
    (r"timed out|Timeout|Connection reset|getaddrinfo|Failed to resolve",
     "网络超时或被墙，检查网络 / 代理"),
    (r"Unable to download webpage", "打不开这个网页，可能需要代理或登录"),
    (r"Requested format is not available", "该清晰度需要登录或会员，换低一档试试"),
]


def friendly_error(err: Exception) -> str:
    msg = str(err)
    for pat, tip in ERR_MAP:
        if re.search(pat, msg):
            return tip
    line = next((l for l in msg.splitlines() if l.strip()), "未知错误")
    return re.sub(r"^ERROR:\s*", "", line.strip())[:180]


def available_browsers() -> list:
    found = []
    for name, paths in _BROWSER_PATHS.items():
        if any(os.path.isdir(os.path.expanduser(p)) for p in paths):
            found.append({"value": name, "label": _BROWSER_LABEL[name]})
    return found


# ---------------------------------------------------------------- 流挑选
def _hdr_rank(f: dict) -> int:
    """杜比视界 > HDR10+ > HDR10 > SDR。"""
    dr = (f.get("dynamic_range") or "").upper()
    if "DV" in dr or "DOLBY" in dr:
        return 4
    if "HDR10+" in dr:
        return 3
    if "HDR" in dr:
        return 2
    return 1


def _is_lossless_audio(f: dict) -> bool:
    ext = (f.get("ext") or "").lower()
    codec = (f.get("acodec") or "").lower()
    return ext in ("flac", "alac", "wav") or codec.startswith(("flac", "alac"))


def _streams(info: dict):
    vids, auds = [], []
    for f in info.get("formats") or []:
        if not f.get("format_id"):
            continue
        v, a = f.get("vcodec"), f.get("acodec")
        if v not in (None, "none") and f.get("height"):
            vids.append(f)
        elif a not in (None, "none") and v in (None, "none"):
            auds.append(f)
    return vids, auds


def _pick(info: dict, want_video: bool, want_audio: bool, cap: int | None):
    vids, auds = _streams(info)
    best_v = best_a = None
    if vids:
        pool = [f for f in vids if not cap or (f.get("height") or 0) <= cap] or vids
        best_v = max(pool, key=lambda f: (
            f.get("height") or 0,
            _hdr_rank(f),
            f.get("fps") or 0,
            f.get("tbr") or 0,
        ))
    if auds:
        best_a = max(auds, key=lambda f: (
            1 if _is_lossless_audio(f) else 0,
            f.get("asr") or 0,
            f.get("abr") or 0,
            f.get("tbr") or 0,
        ))
    return best_v, best_a


def _fmt_selection(info: dict, opts: dict):
    """返回 (format_selector, meta)。meta 用于告诉用户实际拿到了什么。"""
    want_v = bool(opts.get("video"))
    want_a = bool(opts.get("audio") or opts.get("music"))
    cap = opts.get("quality_height") or None

    v, a = _pick(info, want_v, want_a, cap)
    meta = {"height": 0, "hdr": "", "vcodec": "", "acodec": "", "abr": 0,
            "lossless": False, "container": "mp4"}

    if want_v and want_a and v and a:
        sel = "%s+%s" % (v["format_id"], a["format_id"])
    elif want_v and v:
        sel = v["format_id"]
    elif not want_v and a:
        sel = a["format_id"]
    else:
        sel = ("bestvideo*+bestaudio/best" if want_v else "bestaudio/best") if not cap \
            else ("bestvideo[height<=%d]+bestaudio/best[height<=%d]/best" % (cap, cap))

    if v:
        meta.update(height=v.get("height") or 0, hdr=(v.get("dynamic_range") or "SDR"),
                    vcodec=(v.get("vcodec") or "").split(".")[0])
    if a:
        meta.update(acodec=(a.get("acodec") or "").split(".")[0], abr=a.get("abr") or 0,
                    lossless=_is_lossless_audio(a), audio_ext=a.get("ext") or "m4a")

    # DV / HDR / 无损音频都塞不进标准 MP4，用 MKV 才能原样保留
    if meta["lossless"] or _hdr_rank(v or {}) >= 3 or "DV" in meta["hdr"].upper():
        meta["container"] = "mkv"
    return sel, meta


# ---------------------------------------------------------------- 解析
def _base_opts() -> dict:
    opts = {
        "ffmpeg_location": FFMPEG,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 6,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 15,
        "http_headers": {"User-Agent": UA},
        "windowsfilenames": True,
        "trim_file_name": 100,
    }
    if os.environ.get("VD_TRACE"):
        opts.update({"verbose": True, "logger": _TraceLogger()})
    return opts


def _patch_ffmpeg_retry():
    """yt-dlp 调 ffmpeg 失败且没有任何输出时重试。

    Windows 上偶发 ffmpeg 进程启动即返回非零（DLL 初始化失败、被安全软件占锁），
    一行输出都没有。yt-dlp 在 `real_run_ffmpeg` 里直接取
    `stderr.strip().splitlines()[-1]`，空字符串就抛 IndexError，任务白白失败。
    这里包一层：空输出的失败重试几次，仍然不行再给出说得清的错误。
    """
    try:
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    except Exception:
        return False
    if getattr(FFmpegPostProcessor, "_vd_retry", False):
        return True
    orig = FFmpegPostProcessor.real_run_ffmpeg

    def wrapped(self, input_path_opts, output_path_opts, **kw):
        last = None
        for i in range(3):
            try:
                return orig(self, input_path_opts, output_path_opts, **kw)
            except IndexError as e:      # 非零退出 + stderr 为空
                last = e
                time.sleep(0.6 * (i + 1))
        raise yt_dlp.utils.PostProcessingError(
            "ffmpeg 启动失败，没有任何输出（已重试 3 次）") from last

    FFmpegPostProcessor.real_run_ffmpeg = wrapped
    FFmpegPostProcessor._vd_retry = True
    return True


class _TraceLogger:
    """VD_TRACE=1 时把 yt-dlp 的全部输出写到 data/trace.log，排查用。"""

    def debug(self, msg):
        self._w(msg)

    def info(self, msg):
        self._w(msg)

    def warning(self, msg):
        self._w("[warn] %s" % msg)

    def error(self, msg):
        self._w("[err] %s" % msg)

    def _w(self, msg):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(os.path.join(DATA_DIR, "trace.log"), "a", encoding="utf-8") as fp:
                fp.write("%s\n" % msg)
        except Exception:
            pass


def probe(url: str, cookies: str = "") -> dict:
    opts = dict(_base_opts())
    opts.update({"skip_download": True, "extract_flat": False})
    if cookies:
        opts["cookiesfrombrowser"] = (cookies,)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise RuntimeError("这个链接里没有可下载的视频")
        info = entries[0]

    vids, auds = _streams(info)
    heights = sorted({int(f["height"]) for f in vids if f.get("height")}, reverse=True)
    sizes = {}
    for f in vids:
        h = int(f.get("height") or 0)
        s = f.get("filesize") or f.get("filesize_approx")
        if h and s and (h not in sizes or s > sizes[h]):
            sizes[h] = int(s)

    best_v = max(vids, key=lambda f: (f.get("height") or 0, _hdr_rank(f), f.get("fps") or 0,
                                      f.get("tbr") or 0), default=None)
    best_a = max(auds, key=lambda f: (1 if _is_lossless_audio(f) else 0, f.get("asr") or 0,
                                      f.get("abr") or 0), default=None)

    subs = info.get("subtitles") or {}
    hdr = (best_v or {}).get("dynamic_range") or "SDR"
    is_bili = "bili" in (info.get("extractor_key") or "").lower() or "bilibili" in url

    return {
        "title": info.get("title") or "未命名视频",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": int(info.get("duration") or 0),
        "thumbnail": info.get("thumbnail") or "",
        "webpage_url": info.get("webpage_url") or url,
        "extractor": info.get("extractor_key") or "",
        "max_height": int((best_v or {}).get("height") or 0),
        "heights": heights[:9],
        "sizes": {str(k): v for k, v in sorted(sizes.items(), reverse=True)[:9]},
        "hdr": hdr if hdr != "SDR" else "",
        "hdr_kind": _hdr_rank(best_v or {}),
        "audio_label": ("Hi-Res 无损" if best_a and _is_lossless_audio(best_a)
                        else ("Dolby" if best_a and "ec-3" in (best_a.get("acodec") or "")
                              else ("AAC %d kbps" % best_a.get("abr", 0) if best_a and best_a.get("abr") else ""))),
        "audio_ext": (best_a or {}).get("ext") or "",
        "audio_lossless": bool(best_a and _is_lossless_audio(best_a)),
        "subtitle_langs": list(subs.keys())[:20],
        "has_danmaku": bool(is_bili),
        "is_live": bool(info.get("is_live")),
        "format_count": len(vids) + len(auds),
    }


# ---------------------------------------------------------------- 弹幕
def _fetch_danmaku(info: dict, url: str):
    """B站弹幕：view 接口拿 cid，comment.bilibili.com 取 XML（raw deflate）。"""
    import json
    import urllib.request

    bvid = info.get("id") or ""
    if not bvid.startswith("BV"):
        m = re.search(r"(BV[0-9A-Za-z]{10})", url)
        bvid = m.group(1) if m else ""
    if not bvid:
        return None
    hdr = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
    try:
        req = urllib.request.Request(
            "https://api.bilibili.com/x/web-interface/view?bvid=%s" % bvid, headers=hdr)
        d = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))
        cid = (d.get("data") or {}).get("cid")
        if not cid:
            return None
        req = urllib.request.Request("https://comment.bilibili.com/%d.xml" % cid, headers=hdr)
        raw = urllib.request.urlopen(req, timeout=25).read()
        if raw[:5] != b"<?xml":
            for wbits in (-15, 15, 47):
                try:
                    raw = zlib.decompress(raw, wbits)
                    break
                except zlib.error:
                    continue
        return raw.decode("utf-8", "ignore")
    except Exception:
        return None


def _danmaku_to_ass(xml_text: str) -> str:
    """把 B站弹幕 XML 转成 ASS：滚动 8 秒、顶/底 4 秒，顶底各 4 条轨道避免全叠在一起。"""
    head = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Danmaku,Microsoft YaHei,48,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    W, H = 1920, 1080

    def ts(t: float) -> str:
        return "%d:%02d:%05.2f" % (int(t // 3600), int(t % 3600 // 60), t % 60)

    items = []
    for m in re.finditer(r'<d p="([^"]*)"[^>]*>(.*?)</d>', xml_text, re.S):
        params, text = m.group(1).split(","), m.group(2)
        if len(params) < 4:
            continue
        try:
            t0, mode, size, color = float(params[0]), int(params[1]), int(params[2]), int(params[3])
        except ValueError:
            continue
        text = (text.replace("\\", "\\\\").replace("{", "(").replace("}", ")")
                .replace("\r", "").replace("\n", " ")).strip()
        if text:
            items.append((t0, mode, size, color, text))
    items.sort(key=lambda x: x[0])

    top = bottom = 0
    out = []
    for t0, mode, size, color, text in items:
        bgr = "&H%02X%02X%02X&" % (color & 0xFF, (color >> 8) & 0xFF, (color >> 16) & 0xFF)
        fs = max(26, min(64, int(size * 1.6)))
        tags = "\\c%s\\fs%d" % (bgr, fs)
        if mode == 5:                                   # 顶部：4 条轨道轮流
            y = 60 + (top % 4) * 58
            top += 1
            out.append("Dialogue: 0,%s,%s,Danmaku,,0,0,0,,{\\an8\\pos(%d,%d)%s}%s"
                       % (ts(t0), ts(t0 + 4), W // 2, y, tags, text))
        elif mode == 4:                                 # 底部
            y = H - 80 - (bottom % 4) * 58
            bottom += 1
            out.append("Dialogue: 0,%s,%s,Danmaku,,0,0,0,,{\\an2\\pos(%d,%d)%s}%s"
                       % (ts(t0), ts(t0 + 4), W // 2, y, tags, text))
        else:                                           # 滚动：6 条轨道
            y = 40 + (hash(text) % 6) * 62
            out.append("Dialogue: 0,%s,%s,Danmaku,,0,0,0,,{\\move(%d,%d,%d,%d)%s}%s"
                       % (ts(t0), ts(t0 + 8), W, y, -600, y, tags, text))
    return head + "\n".join(out) + "\n"


# ---------------------------------------------------------------- 音乐文件
def _safe(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name).strip(" .")
    return (name[:80] or "video")


def _make_music(src: str, out_dir: str, title: str, artist: str, cover: str | None,
                lossless: bool) -> str | None:
    ext = "flac" if lossless else "mp3"
    dst = os.path.join(out_dir, "%s_音乐.%s" % (_safe(title), ext))
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", src]
    if cover and os.path.exists(cover):
        cmd += ["-i", cover]
    cmd += ["-map", "0:a:0"]
    if cover and os.path.exists(cover):
        cmd += ["-map", "1:v:0", "-disposition:v:0", "attached_pic"]
    cmd += ["-metadata", "title=%s" % title, "-metadata", "artist=%s" % (artist or "")]
    if lossless:
        cmd += ["-c:a", "flac"]
    else:
        cmd += ["-c:a", "libmp3lame", "-b:a", "320k", "-id3v2_version", "3"]
    if cover and os.path.exists(cover):
        cmd += ["-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
    cmd += [dst]
    try:
        subprocess.run(cmd, check=True, timeout=600,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return dst if os.path.exists(dst) and os.path.getsize(dst) > 1024 else None
    except Exception:
        return None


def _clean_sub_text(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s)                 # <c>、<00:00:01.000> 这类标记
    return s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").strip()


def _vtt_to_srt(vtt: str) -> str:
    """自己转 VTT：ffmpeg 输出的 SRT 时间轴用点号、还会带空的 0.001 秒 cue，播放器会报错。"""
    blocks, cur = [], []
    for line in vtt.replace("\r\n", "\n").split("\n"):
        if line.strip() == "":
            if cur:
                blocks.append(cur)
                cur = []
        else:
            cur.append(line)
    if cur:
        blocks.append(cur)

    out, n = [], 0
    for b in blocks:
        idx = next((i for i, l in enumerate(b) if "-->" in l), None)
        if idx is None:
            continue
        left, right = b[idx].split("-->", 1)
        start = left.strip().split(" ")[0].replace(".", ",")
        end = right.strip().split(" ")[0].replace(".", ",")
        if not start or not end or start == end:
            continue
        body = [_clean_sub_text(l) for l in b[idx + 1:]]
        body = [l for l in body if l]
        if not body:
            continue
        n += 1
        out += [str(n), "%s --> %s" % (start, end)] + body + [""]
    return "\n".join(out)


def _json_sub_to_srt(raw: str) -> str:
    """B站字幕是 JSON：{"body":[{"from":1.2,"to":3.4,"content":"..."}]}。"""
    import json

    try:
        data = json.loads(raw)
    except Exception:
        return ""
    body = data.get("body") if isinstance(data, dict) else data
    if not isinstance(body, list):
        return ""

    def ts(t: float) -> str:
        t = max(0.0, float(t))
        return "%02d:%02d:%02d,%03d" % (t // 3600, t % 3600 // 60, t % 60, round(t % 1 * 1000) % 1000)

    out = []
    for i, c in enumerate(body, 1):
        if not isinstance(c, dict):
            continue
        txt = _clean_sub_text(str(c.get("content") or ""))
        if not txt:
            continue
        out += [str(i), "%s --> %s" % (ts(c.get("from", 0)), ts(c.get("to", 0))), txt, ""]
    return "\n".join(out)


_STREAM_ID = re.compile(r"\.f(\d{2,8})$")


def _slog(job: dict, msg: str):
    """合并补救的诊断日志，定位完就可以删。"""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(os.path.join(DATA_DIR, "salvage.log"), "a", encoding="utf-8") as fp:
            fp.write("[%s] %s | %s\n" % (time.strftime("%H:%M:%S"),
                                         os.path.basename(job.get("dir") or "?"), msg))
    except Exception:
        pass


def _salvage_merge(job: dict, opts: dict) -> bool:
    """合并阶段崩了之后，自己把已经下好的流文件合上。

    yt-dlp 的 Merger 走 `real_run_ffmpeg`，失败时只看 stderr 最后一行；ffmpeg 偶发
    返回非零却一行 stderr 都没有，于是抛 `IndexError: list index out of range`。
    此时视频流和音频流其实都完整落在磁盘上（<标题>.f30032.mp4 / .f30280.m4a），
    由这里补救一次。成功返回 True，让上层继续走字幕/音轨/弹幕等后续步骤。
    """
    try:
        names = os.listdir(job["dir"])
    except OSError as e:
        _slog(job, "列目录失败 %r" % (e,))
        return False

    # 还有 .part 说明某一路没下完，这时候合出来的片子是残的，宁可报错
    if any(n.lower().endswith(".part") for n in names):
        _slog(job, "存在 .part，放弃补救")
        return False

    vids, auds = [], []
    for n in names:
        stem, ext = os.path.splitext(n)
        ext = ext.lower()
        if ext not in VIDEO_EXT and ext not in AUDIO_EXT:
            continue
        if not _STREAM_ID.search(stem):
            continue
        p = os.path.join(job["dir"], n)
        try:
            if os.path.getsize(p) <= 0:
                continue
        except OSError:
            continue
        (vids if ext in VIDEO_EXT else auds).append(p)

    if not vids and not auds:
        _slog(job, "没找到流文件: %s" % (names,))
        return False

    container = (job.get("meta") or {}).get("container") or "mp4"
    out = os.path.join(job["dir"], _safe(job["title"]) + (".mkv" if container == "mkv" else ".mp4"))

    # 只有一路流（例如纯音频、或选了「仅视频」），改名即是成品
    if not vids or not auds:
        try:
            os.replace((vids or auds)[0], out)
            return os.path.getsize(out) > 0
        except OSError:
            return False

    v = max(vids, key=os.path.getsize)
    a = max(auds, key=os.path.getsize)
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
           "-i", v, "-i", a, "-c", "copy", "-map", "0:v:0", "-map", "1:a:0"]
    if out.lower().endswith(".mp4"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(out)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=1800)
    except Exception as e:
        _slog(job, "调 ffmpeg 抛错 %r" % (e,))
        return False
    if r.returncode != 0:
        _slog(job, "ffmpeg rc=%s stderr=%r" % (r.returncode, (r.stderr or b"")[-600:]))
        return False
    try:
        if os.path.getsize(out) <= 0:
            return False
    except OSError:
        return False

    for p in set(vids) | set(auds):
        try:
            os.remove(p)
        except OSError:
            pass
    return True


def _extract_audio(src: str, out_dir: str, title: str, acodec: str) -> str | None:
    """从成品里把音轨原样拷出来（不重编码），供「视频 + 音频」同时勾选时单独留存。"""
    codec = (acodec or "").lower()
    if codec.startswith(("mp4a", "aac")):
        ext, extra = "m4a", []
    elif "flac" in codec:
        ext, extra = "flac", []
    elif "opus" in codec:
        ext, extra, = "ogg", ["-f", "ogg"]
    elif "mp3" in codec:
        ext, extra = "mp3", []
    else:
        ext, extra = "mka", []
    dst = os.path.join(out_dir, "%s_音频.%s" % (_safe(title), ext))
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", src,
           "-vn", "-c:a", "copy"] + extra + [dst]
    try:
        subprocess.run(cmd, check=True, timeout=600,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return dst if os.path.exists(dst) and os.path.getsize(dst) > 1024 else None
    except Exception:
        return None


# ---------------------------------------------------------------- 任务
def _new_job(url: str, opts: dict, title: str = "", thumb: str = "") -> dict:
    jid = uuid.uuid4().hex[:12]
    job = {
        "id": jid, "url": url, "options": opts,
        "status": "queued", "stage": "排队中",
        "percent": 0.0, "speed": 0, "eta": None, "downloaded": 0, "total": 0,
        "title": title, "thumb": thumb, "outputs": [], "meta": {},
        "error": "", "cookies": opts.get("cookies", ""),
        "created": time.time(), "dir": os.path.join(DOWNLOAD_DIR, jid),
        "cancel": False, "last_progress": time.time(),
    }
    os.makedirs(job["dir"], exist_ok=True)
    with _lock:
        _jobs[jid] = job
        _order.append(jid)
        while len(_order) > MAX_JOBS:
            old = _order.pop(0)
            j = _jobs.get(old)
            if j and j["status"] in ("done", "error", "canceled"):
                _jobs.pop(old, None)
            else:
                _order.append(old)
                break
    return job


def _snapshot(job: dict) -> dict:
    return {
        "id": job["id"], "status": job["status"], "stage": job["stage"],
        "percent": round(job["percent"], 1), "speed": job["speed"], "eta": job["eta"],
        "downloaded": job["downloaded"], "total": job["total"],
        "title": job["title"], "thumb": job["thumb"], "error": job["error"],
        "options": job["options"], "meta": job["meta"],
        "outputs": [{"index": i, "kind": o["kind"], "name": o["name"], "size": o["size"]}
                    for i, o in enumerate(job["outputs"])],
        "created": job["created"],
    }


def get_job(jid: str):
    with _lock:
        job = _jobs.get(jid)
    return _snapshot(job) if job else None


def list_jobs(limit: int = 30) -> list:
    with _lock:
        ids = list(_order)[-limit:][::-1]
        jobs = [_jobs[i] for i in ids if i in _jobs]
    return [_snapshot(j) for j in jobs]


def submit(url: str, opts: dict, title: str = "", thumb: str = "") -> dict:
    job = _new_job(url, opts, title, thumb)
    _pool.submit(_run, job["id"])
    return _snapshot(job)


def _run(jid: str, _attempt: int = 1):
    job = _jobs[jid]
    opts_user = job["options"]
    job["status"] = "downloading"
    job["stage"] = "正在解析"

    try:
        with yt_dlp.YoutubeDL(dict(_base_opts(), skip_download=True)) as ydl:
            info = ydl.extract_info(job["url"], download=False)
        if info.get("_type") == "playlist":
            info = (info.get("entries") or [{}])[0] or {}
        job["title"] = job["title"] or info.get("title") or "未命名视频"

        sel, meta = _fmt_selection(info, opts_user)
        job["meta"] = meta
        job["extra"] = {
            "uploader": info.get("uploader") or info.get("channel") or "",
            "extractor": info.get("extractor_key") or info.get("extractor") or "",
            "duration": info.get("duration") or 0,
        }
        files_total = 2 if "+" in sel else 1
        no_media = not (opts_user.get("video") or opts_user.get("audio")
                        or opts_user.get("music"))
        job["_done"] = set()
        job["_cur"] = ""
        job["_cur_pct"] = 0.0
        job["last_progress"] = time.time()

        def hook(d):
            if job["cancel"]:
                raise yt_dlp.utils.DownloadCancelled("用户取消")
            st = d.get("status")
            fname = d.get("filename") or d.get("_filename") or ""
            ext = os.path.splitext(fname)[1].lower()
            counted = ext in (VIDEO_EXT | AUDIO_EXT)
            if st == "downloading":
                # 分片下载时钩子会回调多次，进度只许前进，避免来回跳
                if fname != job["_cur"]:
                    job["_cur"], job["_cur_pct"] = fname, 0.0
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                pct = (done / total * 100) if total else 0.0
                job["_cur_pct"] = max(job["_cur_pct"], min(100.0, pct))
                if counted:
                    job["percent"] = min(99.0, (len(job["_done"]) + job["_cur_pct"] / 100)
                                         / files_total * 100)
                job["speed"] = d.get("speed") or 0
                job["eta"] = d.get("eta")
                job["downloaded"], job["total"] = done, total
                job["last_progress"] = time.time()
                if ext in (".vtt", ".srt", ".ass"):
                    job["stage"] = "下载字幕"
                elif ext in IMAGE_EXT:
                    job["stage"] = "下载封面"
                elif (d.get("info_dict") or {}).get("vcodec") == "none":
                    job["stage"] = "下载音频"
                else:
                    job["stage"] = "下载画面"
            elif st == "finished":
                if counted and fname:
                    job["_done"].add(fname)
                    job["percent"] = min(99.0, len(job["_done"]) / files_total * 100)
                job["_cur_pct"] = 0.0
                job["stage"] = "合并音视频" if files_total > 1 else "写入文件"
                job["last_progress"] = time.time()

        def pp_hook(d):
            if d.get("status") == "started" and d.get("postprocessor") == "Merger":
                job["stage"] = "合并音视频"

        job["files_done"] = 0
        opts = dict(_base_opts())
        opts.update({
            "format": sel,
            "outtmpl": os.path.join(job["dir"], "%(title).80B.%(ext)s"),
            "merge_output_format": meta["container"],
            "progress_hooks": [hook],
            "postprocessor_hooks": [pp_hook],
        })
        if job["cookies"]:
            opts["cookiesfrombrowser"] = (job["cookies"],)
        if no_media:
            # 只取封面 / 字幕 / 弹幕，不碰正片
            opts["skip_download"] = True
            job["percent"] = 20.0

        if opts_user.get("cover"):
            opts["writethumbnail"] = True
            opts["convertthumbnails"] = "jpg"

        if opts_user.get("subtitle"):
            subs = info.get("subtitles") or {}
            if subs:
                keys = list(subs.keys())
                pref = [k for k in ("zh-Hans", "zh-CN", "zh", "zh-Hant", "zh-TW",
                                    "en", "en-US") if k in subs]
                opts.update({
                    "writesubtitles": True,
                    "subtitleslangs": (pref or keys)[:3],
                    "subtitlesformat": "vtt/srt/best",
                })
            else:
                job["stage"] = "该视频没有字幕"

        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                ydl.extract_info(job["url"], download=True)
            except Exception as e:  # noqa: BLE001
                # 合并阶段的偶发崩溃：流文件已在本地，自己合一次就过
                _slog(job, "extract_info 抛错: %r" % (e,))
                if job["cancel"]:
                    raise
                if not _salvage_merge(job, opts):
                    _slog(job, "兜底合并失败，按原错误上报")
                    raise
                job["stage"] = "已自行合并"
                job["percent"] = 99.0
                job["last_progress"] = time.time()

        # ---- 字幕统一转成 SRT（ffmpeg 转出来的时间轴不合规，自己转）
        if opts_user.get("subtitle"):
            for f in list(os.listdir(job["dir"])):
                p = os.path.join(job["dir"], f)
                ext = os.path.splitext(f)[1].lower()
                if ext == ".vtt":
                    try:
                        srt = _vtt_to_srt(open(p, encoding="utf-8", errors="ignore").read())
                        if srt.strip():
                            open(p[:-4] + ".srt", "w", encoding="utf-8").write(srt)
                            os.remove(p)
                    except Exception:
                        pass
                elif ext == ".json" and ".danmaku." not in f.lower():
                    try:
                        srt = _json_sub_to_srt(open(p, encoding="utf-8", errors="ignore").read())
                        if srt.strip():
                            open(p[:-5] + ".srt", "w", encoding="utf-8").write(srt)
                            os.remove(p)
                    except Exception:
                        pass

        # ---- 视频与音频都勾选时，额外留一份独立音轨
        if opts_user.get("video") and opts_user.get("audio"):
            job["stage"] = "提取独立音轨"
            med = [os.path.join(job["dir"], f) for f in os.listdir(job["dir"])
                   if os.path.splitext(f)[1].lower() in VIDEO_EXT]
            if med:
                aud = _extract_audio(max(med, key=os.path.getsize), job["dir"],
                                     job["title"], meta.get("acodec") or "")
                if aud:
                    job["outputs"].append({"kind": "audio", "name": os.path.basename(aud),
                                           "size": os.path.getsize(aud), "path": aud})

        # ---- 弹幕
        if opts_user.get("danmaku"):
            job["stage"] = "获取弹幕"
            xml = _fetch_danmaku(info, job["url"])
            if xml:
                base = os.path.join(job["dir"], _safe(job["title"]))
                with open(base + ".danmaku.xml", "w", encoding="utf-8") as fp:
                    fp.write(xml)
                try:
                    with open(base + ".danmaku.ass", "w", encoding="utf-8") as fp:
                        fp.write(_danmaku_to_ass(xml))
                except Exception:
                    pass

        # ---- 音乐
        if opts_user.get("music"):
            job["stage"] = "生成音乐文件"
            allfiles = [os.path.join(job["dir"], f) for f in os.listdir(job["dir"])]
            allfiles = [f for f in allfiles if os.path.isfile(f)]
            covers = [f for f in allfiles if os.path.splitext(f)[1].lower() in IMAGE_EXT]
            srcs = [f for f in allfiles
                    if os.path.splitext(f)[1].lower() in (AUDIO_EXT | VIDEO_EXT)]
            if srcs:
                # 优先用单独提取的音轨，体积小、不用从视频里再解一遍
                auds = [f for f in srcs if os.path.splitext(f)[1].lower() in AUDIO_EXT]
                src = max(auds or srcs, key=os.path.getsize)
                music = _make_music(src, job["dir"], job["title"],
                                    info.get("uploader") or "",
                                    covers[0] if covers else None,
                                    bool(meta.get("lossless")))
                if music:
                    job["outputs"].append({"kind": "music", "name": os.path.basename(music),
                                           "size": os.path.getsize(music), "path": music})
                    # 只要音乐文件时，中间那份原始音轨不必留下
                    if not opts_user.get("audio") and src != music:
                        stem = os.path.splitext(src)[1].lower()
                        if stem in AUDIO_EXT:
                            try:
                                os.remove(src)
                            except OSError:
                                pass

        # ---- 汇总产物
        for f in sorted(os.listdir(job["dir"])):
            p = os.path.join(job["dir"], f)
            if not os.path.isfile(p) or f.endswith((".part", ".ytdl", ".temp")):
                continue
            if any(o.get("path") == p for o in job["outputs"]):
                continue
            low = f.lower()
            ext = os.path.splitext(low)[1]
            if ".danmaku." in low:
                kind = "danmaku"
            elif ext in IMAGE_EXT:
                kind = "cover"
            elif ext in (".srt", ".vtt", ".ass"):
                kind = "subtitle"
            elif ext in VIDEO_EXT:
                kind = "video"
            elif ext in AUDIO_EXT:
                kind = "audio"
            else:
                continue
            job["outputs"].append({"kind": kind, "name": f,
                                   "size": os.path.getsize(p), "path": p})

        job["outputs"] = [o for o in job["outputs"] if o.get("path") and o.get("name")]
        for o in job["outputs"]:
            o["name"] = os.path.basename(o["path"])
            o["size"] = os.path.getsize(o["path"]) if os.path.exists(o["path"]) else 0
        if not job["outputs"]:
            raise RuntimeError("下载结束但没有找到文件")
        job["outputs"].sort(key=lambda o: {"video": 0, "audio": 1, "music": 2,
                                          "subtitle": 3, "danmaku": 4, "cover": 5}.get(o["kind"], 9))
        job["percent"] = 100.0
        job["status"] = "done"
        job["stage"] = "已完成"
    except Exception as e:  # noqa: BLE001
        canceled = job["cancel"] or "cancel" in str(e).lower()
        # ffmpeg 合并偶发失败（返回非零却没有一行 stderr），重来一次基本就过
        if not canceled and _attempt < 2:
            _log_error(job, e)
            job["stage"] = "重试中"
            job["percent"] = 0.0
            job["outputs"] = []
            job["meta"] = {}
            job["extra"] = {}
            job["_done"] = set()
            job["_cur"], job["_cur_pct"] = "", 0.0
            job["speed"], job["eta"], job["error"] = 0, None, ""
            _rmtree_retry(job["dir"])
            os.makedirs(job["dir"], exist_ok=True)
            job["last_progress"] = time.time()
            time.sleep(1.5)
            if not job["cancel"]:
                _run(jid, _attempt + 1)
            return
        job["status"] = "canceled" if canceled else "error"
        job["stage"] = "已取消" if canceled else "失败"
        job["error"] = "" if canceled else friendly_error(e)
        if canceled:
            _rmtree_retry(job["dir"])
        else:
            _log_error(job, e)
    finally:
        if _attempt == 1:            # 只记录最终结果，重试过程不落记录
            _record_history(job)


def cancel(jid: str) -> bool:
    job = _jobs.get(jid)
    if not job or job["status"] in ("done", "error", "canceled"):
        return False
    job["cancel"] = True
    job["stage"] = "正在停止"
    return True


def file_at(jid: str, index: int = 0):
    with _lock:
        job = _jobs.get(jid)
    if not job or job["status"] != "done" or not job["outputs"]:
        return None, None
    outs = job["outputs"]
    o = outs[index] if 0 <= index < len(outs) else outs[0]
    p = o.get("path")
    return (p, o["name"]) if p and os.path.exists(p) else (None, None)


STALL_LIMIT = 150      # 150 秒没有新数据就判为卡死


# ---------------------------------------------------------------- 下载记录
# 记录只存元数据（标题/地址/产物清单），不复存文件本身。
# 文件仍在 downloads/<id>/ 下时可直接取回；被 TTL 清掉后记录照样保留，可据此重新下载。
def _save_history():
    """原子写：先落临时文件再替换，避免中途崩溃留下半个 JSON。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = HISTORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(_history, fp, ensure_ascii=False, indent=1)
    os.replace(tmp, HISTORY_PATH)


def _load_history():
    if not os.path.exists(HISTORY_PATH):
        return
    try:
        with open(HISTORY_PATH, encoding="utf-8") as fp:
            rows = json.load(fp)
    except Exception:
        return          # 文件坏了就当没有，不能影响正常下载
    if not isinstance(rows, list):
        return
    with _history_lock:
        _history.extend(r for r in rows if isinstance(r, dict) and r.get("id"))


def _history_entry(job: dict) -> dict:
    extra = job.get("extra") or {}
    meta = job.get("meta") or {}
    outs = []
    for o in job.get("outputs") or []:
        name = os.path.basename(o.get("path") or o.get("name") or "")
        if not name:
            continue
        outs.append({"kind": o.get("kind") or "file", "name": name,
                     "size": o.get("size") or 0})
    return {
        "id": job["id"],
        "title": job.get("title") or "",
        "url": job.get("url") or "",
        "thumb": job.get("thumb") or "",
        "uploader": extra.get("uploader") or "",
        "extractor": extra.get("extractor") or "",
        "duration": extra.get("duration") or 0,
        "height": meta.get("height") or 0,
        "hdr": meta.get("hdr") or "",
        "quality": (job.get("options") or {}).get("quality") or "best",
        "status": job.get("status") or "done",
        "error": job.get("error") or "",
        "created": job.get("created") or time.time(),
        "finished": time.time(),
        "outputs": outs,
        "total_size": sum(o["size"] for o in outs),
    }


def _log_error(job: dict, err: Exception):
    """界面只给一句人话，排查得靠完整堆栈，落到 data/errors.log。"""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        block = "\n[%s] job=%s\n  url: %s\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), job.get("id"), job.get("url"))
        # yt-dlp 用 `ffmpeg -bsfs` 探测可用性并把结果缓存在类级字典里：
        # 首次探测失败，整个进程之后就都认为"ffmpeg 没装"。这里同步探一次，留证据。
        try:
            from yt_dlp.utils import _get_exe_version_output
            probe = _get_exe_version_output(FFMPEG, ["-bsfs"])
            block += "  yt-dlp 探测 -bsfs: %s\n" % (
                "失败（返回空）" if not probe else "正常，%d 字节" % len(probe))
        except Exception as e2:
            block += "  yt-dlp 探测异常: %r\n" % e2
        block += traceback.format_exc() + "\n"
        with open(ERROR_LOG, "a", encoding="utf-8") as fp:
            fp.write(block)
        if os.path.getsize(ERROR_LOG) > 512 * 1024:      # 只留最近一段，别无限长
            with open(ERROR_LOG, encoding="utf-8") as fp:
                tail = fp.read()[-256 * 1024:]
            with open(ERROR_LOG, "w", encoding="utf-8") as fp:
                fp.write(tail)
    except Exception:
        pass


def _record_history(job: dict):
    try:
        rec = _history_entry(job)
        with _history_lock:
            _history[:] = [r for r in _history if r.get("id") != rec["id"]]
            _history.insert(0, rec)
            del _history[HISTORY_MAX:]
            _save_history()
    except Exception:
        pass            # 写记录失败不影响下载结果


def _when_text(ts) -> str:
    """由服务端格式化时间：浏览器时区不一定和本机一致，别让记录时间飘。"""
    try:
        d = time.localtime(ts)
    except Exception:
        return ""
    now = time.localtime()
    hm = time.strftime("%H:%M", d)
    if (d.tm_year, d.tm_yday) == (now.tm_year, now.tm_yday):
        return "今天 " + hm
    y = time.localtime(time.time() - 86400)
    if (d.tm_year, d.tm_yday) == (y.tm_year, y.tm_yday):
        return "昨天 " + hm
    return time.strftime("%m-%d ", d) + hm


def _decorate(rec: dict) -> dict:
    """补上每个产物当前是否还在磁盘上（目录可能已被 TTL 清掉）。"""
    out = dict(rec)
    files = []
    for i, o in enumerate(rec.get("outputs") or []):
        p = os.path.join(DOWNLOAD_DIR, rec["id"], o.get("name") or "")
        files.append({"index": i, "kind": o.get("kind") or "file",
                      "name": o.get("name") or "", "size": o.get("size") or 0,
                      "available": bool(o.get("name")) and os.path.exists(p)})
    out["outputs"] = files
    out["available"] = any(f["available"] for f in files)
    out["when"] = _when_text(rec.get("finished") or rec.get("created"))
    return out


def list_history(q: str = "", limit: int = 120, offset: int = 0) -> dict:
    with _history_lock:
        rows = list(_history)
    q = (q or "").strip().lower()
    if q:
        rows = [r for r in rows
                if q in (r.get("title") or "").lower()
                or q in (r.get("url") or "").lower()
                or q in (r.get("uploader") or "").lower()]
    total = len(rows)
    limit = max(1, min(int(limit or 120), 500))
    page = rows[max(0, int(offset or 0)):max(0, int(offset or 0)) + limit]
    return {"total": total, "items": [_decorate(r) for r in page]}


def _find_history(hid: str):
    with _history_lock:
        return next((r for r in _history if r.get("id") == hid), None)


def delete_history(hid: str) -> bool:
    with _history_lock:
        before = len(_history)
        _history[:] = [r for r in _history if r.get("id") != hid]
        if len(_history) == before:
            return False
        _save_history()
    return True


def clear_history(drop_files: bool = False) -> int:
    with _history_lock:
        ids = [r.get("id") for r in _history if r.get("id")]
        n = len(ids)
        _history.clear()
        _save_history()
    if drop_files:
        for i in ids:
            _rmtree_retry(os.path.join(DOWNLOAD_DIR, i))
    return n


def history_file(hid: str, index: int = 0):
    rec = _find_history(hid)
    if not rec:
        return None, None
    outs = rec.get("outputs") or []
    o = outs[index] if 0 <= index < len(outs) else (outs[0] if outs else None)
    if not o or not o.get("name"):
        return None, None
    p = os.path.join(DOWNLOAD_DIR, hid, o["name"])
    return (p, o["name"]) if os.path.exists(p) else (None, None)


def reveal(hid: str) -> bool:
    """在资源管理器里打开该任务的文件夹。"""
    rec = _find_history(hid)
    if not rec:
        return False
    d = os.path.join(DOWNLOAD_DIR, hid)
    if not os.path.isdir(d):
        return False
    try:
        os.startfile(os.path.normpath(d))       # noqa: S606  仅本机 Shell 打开
        return True
    except Exception:
        return False


def _rmtree_retry(path: str, tries: int = 4) -> bool:
    """Windows 上文件可能被杀软/索引/未释放的句柄短暂占用，删一次失败很常见。"""
    for i in range(tries):
        if not os.path.exists(path):
            return True
        try:
            shutil.rmtree(path)
            return True
        except Exception:
            time.sleep(0.25 * (i + 1))
    return not os.path.exists(path)


def remove_files(hid: str) -> bool:
    """删记录时一并清掉残留文件，避免磁盘越攒越多。"""
    d = os.path.join(DOWNLOAD_DIR, hid)
    if not os.path.isdir(d):
        return False
    return _rmtree_retry(d)


def _sweep_orphans(min_age: int = 3600):
    """清掉既不在任务表、也不在记录里的目录（删记录失败、进程崩溃留下的）。"""
    if not os.path.isdir(DOWNLOAD_DIR):
        return
    with _lock:
        live = set(_jobs.keys())
    with _history_lock:
        kept = {r.get("id") for r in _history}
    now = time.time()
    for name in os.listdir(DOWNLOAD_DIR):
        p = os.path.join(DOWNLOAD_DIR, name)
        if name in live or name in kept or not os.path.isdir(p):
            continue
        try:
            if now - os.path.getmtime(p) > min_age:
                _rmtree_retry(p)
        except OSError:
            pass


_load_history()


def _cleaner():
    tick = 0
    while True:
        time.sleep(20)
        tick += 1
        now = time.time()
        if tick % 30 == 0:            # 约每 10 分钟扫一次无主目录
            _sweep_orphans()
        with _lock:
            ids = list(_jobs.keys())
        for jid in ids:
            job = _jobs.get(jid)
            if not job:
                continue
            # 卡死看门狗：网络断了 / 对方一直不吐数据，任务会永远挂着
            if (job["status"] == "downloading" and not job["cancel"]
                    and now - job.get("last_progress", job["created"]) > STALL_LIMIT):
                job["cancel"] = True
                job["status"] = "error"
                job["stage"] = "已中止"
                job["error"] = "超过 4 分钟没有任何数据，已中止"
            if job["status"] in ("done", "error", "canceled") and now - job["created"] > JOB_TTL:
                _rmtree_retry(job["dir"])
                with _lock:
                    _jobs.pop(jid, None)
                    if jid in _order:
                        _order.remove(jid)


threading.Thread(target=_cleaner, daemon=True).start()
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
_patch_ffmpeg_retry()
