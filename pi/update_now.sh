#!/usr/bin/env bash
# 家充电费监控 — 桌面双击入口
# 打开 95598 常驻浏览器 → 需要扫码就扫码 → 自动抓取数据入库
# 日志：~/Desktop/电费监控-刷新日志.log
set -u
LOG="$HOME/Desktop/电费监控-刷新日志.log"
cd "$HOME/dianfei" || exit 1

echo "============================================" | tee -a "$LOG"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] 启动 电费监控-刷新数据" | tee -a "$LOG"

# 1) 确保常驻浏览器在跑
if ! pgrep -f "browser_daemon.py" >/dev/null; then
    echo "[$(date '+%H:%M:%S')] browser_daemon 未运行，正在启动..." | tee -a "$LOG"
    (setsid nohup ./run_daemon.sh >/dev/null 2>&1 < /dev/null &)
    sleep 20
fi

# 2) 运行更新（终端窗口保持打开，扫码期间可看进度）
./venv/bin/python -u update_now.py 2>&1 | tee -a "$LOG"

echo "[$(date '+%H:%M:%S')] 结束。数据可在 http://$(hostname -I 2>/dev/null | cut -d' ' -f1):8090/ 查看" | tee -a "$LOG"
echo "（本窗口可关闭）"
read -n 1 -s -r -p "按任意键关闭窗口..."
