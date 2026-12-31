#!/bin/sh
# 21:00 条件补跑：若 20:45 主跑已成功（存在 .done_<昨日> 标记）则跳过，否则重跑 scraper。
cd /home/pi/dianfei || exit 1
target=$(date -d yesterday +%F)
if [ -f "data/.done_$target" ]; then
    echo "[retry $(date '+%H:%M')] target=$target already fetched today, skip" >> cron_scraper.log
    exit 0
fi
echo "[retry $(date '+%H:%M')] no done marker for $target, re-running scraper" >> cron_scraper.log
exec ./venv/bin/python -u scraper.py >> cron_scraper.log 2>&1
