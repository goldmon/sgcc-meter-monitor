#!/usr/bin/env python3
"""login.py — 95598 VNC 扫码登录（headed + 持久 profile）。

用法：在 Pi 上连好 VNC，运行
    ~/dianfei/venv/bin/python ~/dianfei/login.py
脚本打开 95598 登录页后等待用户在 VNC 里扫实时二维码；
检测到登录后会话自动存入 ~/dianfei/profile（持久 profile），
之后 scraper.py headless 复用即可免扫码。

退出码：0=已登录/本次登录成功，1=超时未登录（截图 login_timeout.png）。
"""
import json
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
CFG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
PROFILE = Path(CFG.get("profile_dir", str(BASE / "profile")))
CHROMIUM = CFG.get("chromium_path", "/usr/bin/chromium")
LOGIN_URL = CFG.get("login_url", "https://www.95598.cn/osgweb")
WAIT_MIN = int(CFG.get("login_wait_minutes", 15))

# 登录成功判定：URL 离开 login + 页面出现已登录区特征文本（任一命中）
LOGGED_IN_KEYWORDS = ("账户余额", "请选择", "日用电量", "月度电费")


# 注意：不能靠 URL 判（SPA 登录后可能仍停在 /login?status=...），只看页面内容
def looks_logged_in(page) -> bool:
    try:
        text = page.inner_text("body")[:4000]
        return any(kw in text for kw in LOGGED_IN_KEYWORDS)
    except Exception:
        return False


def main() -> int:
    from playwright.sync_api import sync_playwright

    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        # Pi 桌面 = labwc(Wayland) + WayVNC：必须走 wayland 后端，窗口才会出现在 VNC
        os.environ.setdefault("WAYLAND_DISPLAY", CFG.get("wayland_display", "wayland-0"))
        os.environ.setdefault(
            "XDG_RUNTIME_DIR",
            f"/run/user/{os.getuid()}",
        )
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),
            executable_path=CHROMIUM,
            headless=False,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--ozone-platform=wayland",
            ],
            viewport={"width": 1280, "height": 900},
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            print("打开登录页:", LOGIN_URL)
            try:
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
            except Exception as e:  # goto 超时/跳转异常不致命，继续探测
                print("goto warning:", e)

            time.sleep(3)
            if looks_logged_in(page):
                print("ALREADY LOGGED IN — profile 会话仍有效")
                return 0

            print("=" * 62)
            print(f"请在 VNC 中扫码登录 95598（最多等 {WAIT_MIN} 分钟）...")
            print("=" * 62)
            deadline = time.time() + WAIT_MIN * 60
            while time.time() < deadline:
                if looks_logged_in(page):
                    try:
                        page.wait_for_load_state("networkidle", timeout=15_000)
                    except Exception:
                        pass
                    time.sleep(3)  # 等会话 cookie 落盘
                    print("LOGIN OK — 会话已存入 profile")
                    return 0
                time.sleep(4)

            try:
                page.screenshot(path=str(BASE / "login_timeout.png"))
                print(f"TIMEOUT — {WAIT_MIN} 分钟内未检测到登录，截图 login_timeout.png")
            except Exception as e:
                print("TIMEOUT（截图失败）:", e)
            return 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
