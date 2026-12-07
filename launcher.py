# -*- coding: utf-8 -*-
"""白驹 · 桌面入口（打包成 exe 后的主程序）。

双击        -> 起服务，浏览器自动打开
已在运行    -> 只打开浏览器，不重复起进程
--lan       -> 手机也能访问（同一 WiFi）
--no-browser-> 只起服务，不开浏览器
"""
import os
import sys
import threading
import time
import urllib.request
import webbrowser


def _base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _log(msg: str) -> None:
    """打包后没有控制台，出错只能进日志文件。"""
    try:
        d = os.path.join(_base_dir(), "data")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "start.log"), "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _alive(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url + "/api/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _open_when_ready(url: str, limit: int = 60) -> None:
    for _ in range(limit * 4):
        if _alive(url, 1):
            try:
                webbrowser.open(url)
            except Exception:
                pass
            return
        time.sleep(0.25)


def _fatal(msg: str) -> None:
    _log("FATAL " + msg)
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, "白驹", 0x10)
    except Exception:
        pass


def main() -> int:
    args = [a.lower() for a in sys.argv[1:]]
    if "--lan" in args or "-lan" in args:
        os.environ["VD_LAN"] = "1"
    if "--port" in args:
        try:
            os.environ["PORT"] = str(int(args[args.index("--port") + 1]))
        except Exception:
            pass
    no_browser = "--no-browser" in args

    try:
        import app as web          # 环境变量必须在 import 之前设好
    except Exception as e:         # noqa: BLE001
        _fatal("程序启动失败：\n\n%s\n\n请把 data\\start.log 一起发出来。" % e)
        return 1

    url = "http://127.0.0.1:%d" % web.PORT

    # 已经在跑：只把页面打开，别起第二个进程抢端口
    if _alive(url):
        if not no_browser:
            webbrowser.open(url)
        return 0

    if not no_browser:
        threading.Thread(target=_open_when_ready, args=(url,), daemon=True).start()

    _log("启动服务 %s（LAN=%s）" % (url, web.LAN))
    try:
        web.uvicorn.run(web.app, host="0.0.0.0" if web.LAN else "127.0.0.1",
                        port=web.PORT, log_level="warning")
    except Exception as e:         # noqa: BLE001
        _fatal("服务没能启动：\n\n%s" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
