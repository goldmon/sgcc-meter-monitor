# dianfei — 家充电费监控（国网独立电表 · 山东潍坊）

手动触发的**完整闭环**：桌面双击图标 → 自动拉起浏览器 → 二维码页等扫码（只读轮询监测登录态，绝不碰网页）→ 登录 OK 抓取三户数据入库 → **抓完自动关闭浏览器**。

数据来自**网上国网 95598 网页版**的独立电表户号（充电桩 + 我家 + 父母家），产出「每日真实充电度数 + 每日电费」，并配套网页查看器与邮件告警。部署在树莓派（Debian ARM64 + labwc/Wayland + WayVNC）。

> 金额口径：充电桩为**余额差值实扣**；居民户为**阶梯电价估算**（与国网实扣交叉验证）。权威数字以国网账单为准。

## 闭环流程

```
双击桌面图标（电费监控-刷新数据.desktop）
  │
  ├─ 浏览器没在跑？→ 自动拉起 run_daemon.sh + headed Chromium（CDP :9222）
  ├─ 未登录 → 二维码页；标签已在登录页＝用户可能正扫着 → 原地等待，零操作
  ├─ 只读轮询登录态（每 5s 看 URL / 页面文字，不点击不跳转不刷新）
  ├─ 检测到扫码登录 → 抓取三户：余额 + 近30天日电量 + 月度/年度累计
  ├─ 计算入库 SQLite（daily / monthly / yearly 三表，幂等 upsert）
  └─ finally：关闭浏览器（循环+daemon+Chromium 全停，防 5 秒复活）
```

等待扫码期间**脚本对网页零操作**；会话失效/抓取失败自动发邮件告警（局域网 :85 服务，回退 QQ SMTP）。

## 为什么必须浏览器驱动（实测结论）

| 尝试路径 | 结果 |
|---|---|
| 网上国网 App 通道 API（SM2/3/4 加密信封） | 登录被 RK008 风控拦，要求官方 App 交互式验证 → 放弃 |
| 网页版 API 离线调用 | 响应 SM 加密 + 短期 JWT(~18min)，解密密钥在浏览器 Vuex 内 → 放弃 |
| headless Chromium | 触发 WAF 滑块验证码 → 放弃 |
| **headed Chromium 常驻 + CDP 连入读渲染页** | ✅ 唯一可行 |

会话活在浏览器内存里、不跨重启保留 → 浏览器生命周期跟运行绑定（闭环设计），登录 = VNC 扫屏幕上的二维码。

## 核心算法

- **日电费（充电桩·峰谷分时）**：余额差值法 `昨日余额 − 今日余额`，自动充值 50 元自动修正；国网实扣为准，不自算费率
- **日电费（居民户·阶梯）**：山东居民阶梯 一档 ≤2520 度 0.5469 / 二档 2520–4800 度 0.5969 / 三档 >4800 度 0.8469；**边际分段计费**（跨档时拆分到各档单价）；档位判定 = 已结算年累计 + 目标日前未结算日电量（避免跨线日判错档）
- **T+1 数据**：95598 网页日电量表 ~14:00 更新昨日数据；跑早了不丢数据——每次拉近 30 天全部日行 upsert，下次运行自动补齐

## 目录结构

```
DianFei/
├── pi/                      # 树莓派生产脚本（scp 部署到 ~/dianfei/）
│   ├── config.json          # 生产配置（含 SMTP 授权码，gitignore）；模板 config.example.json
│   ├── scraper.py           # 抓取库：CDP 连入 → 切户读余额 → 日/月/年电量电费
│   ├── update_now.py        # 闭环入口：锁 → 自愈拉起浏览器 → 等扫码 → 抓取 → 关浏览器
│   ├── update_now.sh        # 桌面入口包装（终端窗口 + 日志 tee）
│   ├── browser_daemon.py    # headed Chromium 常驻（CDP :9222，30s 自检僵尸自杀，单标签守卫）
│   ├── run_daemon.sh        # 浏览器保活循环
│   ├── viewer.py            # 网页查看器 :8090（户号筛选/年累计/最新用电量金额/阶梯提示）
│   ├── notifier.py          # 邮件告警（:85 优先，QQ SMTP 回退）
│   ├── webportal_server.py  # 轻量门户 :80（汇总 Pi 各服务入口）
│   └── 电费监控-刷新数据.desktop
├── dianfei/                 # 初版离线包（Mock 数据源 + 成本引擎，零第三方依赖，可独立集成）
├── tests/                   # 离线单测 + 端到端流水线测试
├── run_demo.py / run_daily.py / list_accounts.py
└── AGENTS.md                # 项目上下文（续作记忆）
```

## 部署（树莓派）

> `<PI_IP>` = 你的树莓派局域网 IP。仓库内不含任何真实户号/户名/授权码，示例配置见 `config.example.json`。

```bash
# 1. 环境：Debian ARM64 + labwc(Wayland) + WayVNC + /usr/bin/chromium
# 2. 代码与依赖
scp -r pi/ pi@<PI_IP>:~/dianfei/
ssh pi@<PI_IP> 'cd ~/dianfei && python3 -m venv venv && ./venv/bin/pip install playwright -i https://pypi.tuna.tsinghua.edu.cn/simple && ./venv/bin/playwright install chromium'
# 3. 配置（含 SMTP 授权码，不入库；模板见 config.example.json）
scp config.json pi@<PI_IP>:~/dianfei/
# 4. 桌面入口 + cron（仅 viewer/portal 常驻；浏览器生命周期跟运行绑定，无抓数 cron）
#    crontab: @reboot viewer.py / webportal + portal 看门狗
```

## 使用

1. VNC 连树莓派桌面（:5900），**双击「电费监控-刷新数据」图标**
2. 二维码若过期，自己点一下刷新（脚本绝不代劳）；用网上国网 App 扫码
3. 扫完不用管：脚本检测到登录 → 自动抓取入库 → 自动关浏览器
4. 看数据：http://<PI_IP>:8090/ （`?days=30/90/365`，异常行标红）；门户 http://<PI_IP>/
5. 过程日志：`~/Desktop/电费监控-刷新日志.log`；每次页面跳转都有带时间戳的 NAV 记录可复盘

## 离线部分（无需国网账号）

```bash
python run_demo.py                # Mock 模拟运行
python tests/test_cost_engine.py  # 成本引擎单测
python tests/test_pipeline.py     # 端到端流水线测试
```

`dianfei/` 包（config/models/cost_engine/storage/datasource+Mock/runner）零第三方依赖，可直接拷进其他项目集成。

## 已知坑（务必记住）

1. **headless 会被 WAF 弹滑块** → 必须 headed（Pi 桌面常开）
2. **95598 会话不跨浏览器重启保留** → 关浏览器=重新扫码（闭环设计接受这一点）
3. **户号切换两套互不通用**：my95598「切换用户」只对本页生效；electricityCharge 自带 el-select 下拉（读日电量必须用它）
4. **pkill -f 自匹配**：同一命令里既有 pkill 又含目标纯字符串会杀掉自己 shell → 用括号技巧 `[x]xx` 且分开调用
5. **JWT 过期后 SPA 静默失败**（余额显示"--元"，不弹滑块）→ 恢复 = 重新扫码
6. 我家（住宅户）偶发 12–14 度/天 = RTX 3090 跑本地大模型，**不是异常**，勿告警

## 后续计划

- 合并进 `byd-telemetry-hub`：daily 表 ↔ charge_logs 对接；用国网真实日度数校准充电效率系数（宋L≈0.85）、交叉核对分时电价估算
- 观察会话失效频率 / WAF 滑块频率

## 免责

个人记账与学习用途；电费权威数字以国网结算账单为准。逆向/页面结构可能随国网改版失效，需实测调整。