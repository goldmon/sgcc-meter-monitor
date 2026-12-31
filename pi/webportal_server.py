#!/usr/bin/env python3
"""Pi 服务门户 — 极轻量静态服务器（端口 80），只伺服本目录。纯标准库，无依赖。"""
import http.server
import os
import sys

DIR = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORTAL_PORT", "80"))


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIR, **kwargs)

    def log_message(self, fmt, *args):  # 精简日志到 stderr（进 portal.log）
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))


if __name__ == "__main__":
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"portal serving {DIR} on :{PORT}", flush=True)
    srv.serve_forever()
