#!/bin/sh
# run_daemon.sh — 拉起并保持 browser_daemon.py 存活（崩溃自动重启）
cd /home/pi/dianfei || exit 1
while true; do
    ./venv/bin/python -u browser_daemon.py >> daemon.log 2>&1
    echo "[run_daemon] daemon exited code=$? at $(date), restart in 5s" >> daemon.log
    sleep 5
done
