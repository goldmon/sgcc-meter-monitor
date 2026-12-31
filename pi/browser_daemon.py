#!/usr/bin/env python3
"""browser_daemon.py — Chromium 常驻（headed + Wayland + CDP:9222）。
保持浏览器不关闭，登录会话活在内存里；scraper 通过 CDP 连入。
崩溃由 run_daemon.sh 循环拉起。
"""
import json
import os
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(BASE, "config.json")))
os.environ.setdefault("WAYLAND_DISPLAY", CFG.get("wayland_display", "wayland-0"))
os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")

CDP_PORT = int(CFG.get("cdp_port", 9222))

from playwright.sync_api import sync_playwright  # noqa: E402


def main():
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=CFG["profile_dir"],
            executable_path=CFG["chromium_path"],
            headless=False,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--ozone-platform=wayland",
                f"--remote-debugging-port={CDP_PORT}",
            ],
            viewport={"width": 1360, "height": 900},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        # 浏览器只干取数一件事、只留一个标签：关掉重启/异常启动残留的多余页
        for extra in list(ctx.pages):
            if extra is not page:
                try:
                    extra.close()
                except Exception:
                    pass
        try:
            page.goto("https://www.95598.cn/osgweb/index", wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:
            print("goto warning:", e, flush=True)
        print(f"DAEMON READY — CDP port {CDP_PORT}", flush=True)
        # 保活 + 健康自检：Chromium 崩了 CDP 就无响应 → 连续 3 次(90s)探测失败
        # 则退出，交给 run_daemon.sh 循环重启（僵尸 daemon 不再抱死浏览器）
        dead = 0
        while True:
            time.sleep(30)
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=5)
                dead = 0
            except Exception:
                dead += 1
                if dead >= 3:
                    print("CDP unresponsive 90s — Chromium likely dead, "
                          "exiting for restart", flush=True)
                    sys.exit(1)


if __name__ == "__main__":
    main()
