# 币安 TG 跟单机器人 · Linux 实盘部署手册

> 适用：Ubuntu 20.04 / 22.04 / 24.04、Debian 11 / 12
> 场景：一台 VPS 同时跑两个 TG 频道（傲冠社区 + 砸鍋賣鐵），互不冲突
> 版本：2026-11-20

---

## 0. 上线前必改的 3 个开关 ★★★

**这是最容易翻车的地方。** 交付包里的 `config.yaml` 默认是测试状态，不改就永远不下单。

| 配置项 | 交付包默认 | 实盘必须改成 | 不改的后果 |
|---|---|---|---|
| `testnet` | `true` | **`false`** | 一直连测试网，主网账户没动静 |
| `dry_run` | `true` | **`false`** | 只打印日志，一单都不下 |
| `.env.bot` 的 `TG_PROXY` | `http://127.0.0.1:7897` | **清空**（海外 VPS） | 连本地不存在的代理，TG 一直连不上 |

四种组合的含义：

| testnet | dry_run | 实际行为 |
|---|---|---|
| true | true | 测试网 + 只打印（默认，最安全） |
| true | false | 测试网 + 真实下单（练手用） |
| false | true | 主网 + 只打印（验证配置） |
| **false** | **false** | **主网 + 真实资金** ← 实盘 |

**注意**：systemd 启动命令是 `python trader.py`，不带 `--live` / `--mainnet` 参数，所以**只能靠 config.yaml 生效**。改完必须重启服务。

---

## 1. 一页速查（TL;DR）

```bash
# ① 上传解压
sudo mkdir -p /home/botuser/bot_ch1 /home/botuser/bot_ch2
unzip ~/bot_update.zip           -d /home/botuser/bot_ch1
unzip ~/bot_update_telegram2.zip -d /home/botuser/bot_ch2
sudo chown -R botuser:botuser /home/botuser/bot_ch*

# ② 一键装环境（会停在填配置）
cd /home/botuser/bot_ch1 && sudo bash deploy/setup_full.sh
cd /home/botuser/bot_ch2 && sudo bash deploy/setup_full.sh

# ③ 填 .env.bot（两个频道用不同币安子账户 + 不同 TG_SESSION）
vi /home/botuser/bot_ch1/.env.bot
vi /home/botuser/bot_ch2/.env.bot

# ④ 再跑一次装完
cd /home/botuser/bot_ch1 && sudo bash deploy/setup_full.sh
cd /home/botuser/bot_ch2 && sudo bash deploy/setup_full.sh

# ⑤ TG 首次登录（没 session 时）
cd /home/botuser/bot_ch1 && sudo -u botuser ./venv/bin/python tg_login.py
cd /home/botuser/bot_ch2 && sudo -u botuser ./venv/bin/python tg_login.py

# ⑥ 测试网验证（两种模式都要过）
./venv/bin/python testnet_e2e.py --mode full  --symbol GRASSUSDT --side short --wait 8
./venv/bin/python testnet_e2e.py --mode split --symbol GRASSUSDT --side short --wait 8

# ⑦ 改实盘开关（第 0 节）后启动
vi config.yaml    # testnet: false / dry_run: false
sudo systemctl start tradebot tradebot2
sudo journalctl -u tradebot -f
```

---

## 2. 两个频道对照（别搞混）

| | 旧频道 ch1 | 新频道 ch2 |
|---|---|---|
| 频道名 | 傲冠社区 | 砸鍋賣鐵去炒幣 |
| 频道 ID | `-1001976446916` | `-1001766481463` |
| 源码包 | `bot_update.zip` | `bot_update_telegram2.zip` |
| 建议目录 | `/home/botuser/bot_ch1` | `/home/botuser/bot_ch2` |
| systemd 服务 | `tradebot` | `tradebot2` |
| 健康端口 | 8080 | 8081 |
| TG session | `telegram_monitor` | `telegram_monitor2` |
| 保证金 / 仓数 | 49% × 2 仓 | 49% × 2 仓 |
| 特殊规则 | 有仓未平不开新仓 | 有仓未平不开新仓 |
| 杠杆 | 3x | 3x |

**两样东西绝不能共用**：

1. **TG session**：同一个 auth key 在两处使用 → `AuthKeyDuplicated`，Telegram 永久作废该 key，两个 bot 一起掉线。ch2 的 session 必须**重新登录**生成，不能从 ch1 拷贝。
2. **币安账户**：同一账户跑两个进程会互相抢仓位槽，一边的离场信号平掉另一边的仓。用两个**子账户**，各填各的 API key。

---

## 3. VPS 与网络要求

| 项 | 建议 |
|---|---|
| 配置 | 2 核 2G 起（两个 bot 各占约 150MB 内存） |
| 系统 | Ubuntu 22.04 LTS（最省心） |
| 地区 | **避开美国**（币安限制美国 IP），新加坡/日本/香港可用 |
| 磁盘 | 20G 够用（日志轮转 14 天） |
| 网络 | 需能直连 `fapi.binance.com` 和 Telegram |

**时间必须准**：币安签名偏差 >5 秒会报 `-1021`。`setup_full.sh` 已自动装 chrony 并设时区 `Asia/Shanghai`，装完自己确认一下：

```bash
timedatectl status     # 要看到 System clock synchronized: yes
```

**网络自检**：

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://fapi.binance.com/fapi/v1/ping   # 200
curl -s -o /dev/null -w "%{http_code}\n" https://api.telegram.org                     # 200/404 都算通
```

---

## 4. 币安 API 准备

### 4.1 建子账户（两个频道各一个）

币安 App / 网页 → 合约账户 → 子账户管理 → 创建子账户（邮箱注册）。
主账户给子账户划转 USDT（每个子账户独立余额）。

### 4.2 创建 API Key

在**子账户**下创建 API：

| 权限 | 设置 |
|---|---|
| 读取 | ✅ 勾选 |
| 合约交易 | ✅ 勾选（必须） |
| 划转 / 提现 | ❌ **绝对不要勾** |
| IP 白名单 | ✅ 填 VPS 公网 IP（强烈建议） |

拿到 `API Key` + `Secret Key`（Secret 只显示一次，立刻保存）。

### 4.3 填进 .env.bot

```ini
BINANCE_MAINNET_API_KEY=你的key
BINANCE_MAINNET_API_SECRET=你的secret
```

> 主网用 `MAINNET` 那对；测试网用 `BINANCE_API_KEY` / `BINANCE_API_SECRET`。代码按 `testnet` 开关自动选。

---

## 5. 上传与解压

### 5.1 建用户

```bash
sudo adduser botuser
sudo usermod -aG sudo botuser
```

### 5.2 传文件

Windows 侧（PowerShell）：

```powershell
scp C:\Users\hongji\Downloads\bot_update.zip           botuser@VPS_IP:~/
scp C:\Users\hongji\Downloads\bot_update_telegram2.zip botuser@VPS_IP:~/
```

### 5.3 解压到纯英文路径

```bash
sudo apt install -y unzip
sudo mkdir -p /home/botuser/bot_ch1 /home/botuser/bot_ch2
unzip ~/bot_update.zip           -d /home/botuser/bot_ch1
unzip ~/bot_update_telegram2.zip -d /home/botuser/bot_ch2
sudo chown -R botuser:botuser /home/botuser/bot_ch1 /home/botuser/bot_ch2
```

> **别用中文路径**。systemd 的 `WorkingDirectory` 遇到非 ASCII 可能报错，排查起来很费劲。

### 5.4 传 session（可选）

有现成 session 就传，省得重新登录：

```powershell
scp "...\telegram下单3X\telegram_monitor.session" botuser@VPS_IP:~/
```

```bash
sudo cp ~/telegram_monitor.session /home/botuser/bot_ch1/
sudo chown botuser:botuser /home/botuser/bot_ch1/telegram_monitor.session
```

ch2 的 session 必须自己登录生成（见第 9 节）。

---

## 6. 一键安装

```bash
cd /home/botuser/bot_ch1 && sudo bash deploy/setup_full.sh
cd /home/botuser/bot_ch2 && sudo bash deploy/setup_full.sh
```

脚本依次做：

1. 装系统依赖（python3 / venv / build-essential / chrony / cron / logrotate）
2. **Python 低于 3.9 自动装 3.10**（Ubuntu 20.04/22.04 走 deadsnakes PPA）
3. 设时区 `Asia/Shanghai` + 启用 chrony
4. 建 venv，装 `requirements.txt`
5. 从模板生成 `.env.bot`（**已存在则不改**，权限 600）
6. 生成 systemd 服务（服务名/端口从 config.yaml 读）
7. 配日志轮转（14 天）
8. 配防火墙（放行 22 + 本频道健康端口）
9. 装定时任务：每天 09:00 检查进程，挂了自动拉起

第一次运行会在第 5 步停下，让你去填配置——正常。

---

## 7. 配置详解

### 7.1 .env.bot（密钥，不进 git）

```ini
# ---- 币安主网 ----
BINANCE_MAINNET_API_KEY=xxx
BINANCE_MAINNET_API_SECRET=xxx
# ---- 币安测试网（跑 testnet_e2e.py 用）----
BINANCE_API_KEY=xxx
BINANCE_API_SECRET=xxx

# ---- Telegram ----
TG_API_ID=1234567                    # https://my.telegram.org/apps
TG_API_HASH=xxxxxxxxxxxxxxxx
TG_PHONE=+8613800138000              # 首次登录要验证码
TG_CHANNEL=-1001976446916            # ch2 填 -1001766481463
TG_SESSION=telegram_monitor          # ch2 填 telegram_monitor2
TG_PROXY=                            # 海外 VPS 留空！大陆 VPS 填 http://127.0.0.1:7897

# ---- 邮件告警（可选）----
SMTP_SERVER=smtp.qq.com
SMTP_PORT=465
SMTP_USER=xxx@qq.com
SMTP_PASSWORD=授权码
SMTP_TO=xxx@qq.com

# ---- 其他 ----
POS_CHECK_INTERVAL=10800              # 巡检持仓间隔（秒，3小时）
```

### 7.2 config.yaml（策略参数，进 git）

| 参数 | ch1 | ch2 | 含义 |
|---|---|---|---|
| `testnet` | false | false | 主网 |
| `dry_run` | false | false | 真实下单 |
| `leverage` | 3 | 3 | 杠杆 |
| `margin_pct` | 0.49 | 0.49 | 单仓保证金占权益比例 |
| `max_open_positions` | 2 | 2 | 最多同时持仓数 |
| `max_total_margin_pct` | 0.98 | 0.98 | 总保证金上限 |
| `provisional_sl_pct` | 5.0 | 5.0 | 开仓先挂的兜底止损 % |
| `provisional_tp_pct` | 7.0 | 7.0 | 开仓先挂的兜底止盈 % |
| `skip_limit_orders` | true | true | 挂单信号不下单 |
| `skip_new_if_position_open` | **true** | **true** | 有仓未平不开新仓（两频道一致） |
| `daily_loss_limit_pct` | 0.20 | 0.20 | 当日亏 20% 停开新仓 |
| `max_consecutive_losses` | 3 | 3 | 连亏 3 笔熔断 |
| `max_signal_age_sec` | 600 | 600 | 信号超过 10 分钟不追 |
| `service_name` | tradebot | tradebot2 | systemd 服务名 |
| `health_port` | 8080 | 8081 | 健康检查端口 |

> **为什么是 49% 不是 50%（两频道一致）**：executor 有 1% 安全垫 `avail=(equity-used)×0.99`。
> 50% 时第一仓占 500U，第二仓可用只剩 495U < 目标 500U → 会被下调成 49.5%，两仓不等额；
> 49% 时第二仓可用 504.9U > 490U → 两仓都足额 49%，合计 98%。实测过。
>
> ⚠️ 注意：开了 `skip_new_if_position_open` 之后，只要账户还有任何一个仓位，
> 新开仓信号一律跳过 —— 实际效果是「一次一仓、平了再开」，第 2 个仓槽永远用不到。
> 2 仓配置只作为「平仓后可以再开」的上限，不是同时持有 2 仓。

### 7.3 止盈止损策略（两个频道一致）

频道喊单带 TP1/TP2/TP3 时：

1. **开仓默认挂 TP3**（最远那档），同时记住全部档位；
2. **到 TP1**：止损移到 TP1 下方 0.5%（多单 ×0.995，空单 ×1.005），止盈仍挂 TP3；
3. **到 TP2（倒数第二档）**：止损移到 TP2 下方 0.5%，
   **止盈抬到 TP3 上方 1%**（多单 TP3×1.01，空单 TP3×0.99）。
   这一步是关键：如果 TP2 时止盈还挂 TP3，价格走到 TP3 时止盈单就直接成交平仓，
   后面「末档再上移」根本执行不到；
4. **到 TP3（末档）**：止损移到 TP3 下方 0.5%，
   **止盈在当前挂单价基础上再上移 1%**，可重复触发持续追踪，避免大行情过早下车。

> 止损始终用频道给的**原始档位价**计算，`tp_all` 从不被改写——
> 否则末档上移后下次止损也会跟着抬高，越抬越高。

只有 **1 个 TP** 时按 TP3 处理：到点后止损下移 0.5% + 止盈上移 1%。

开仓瞬间若频道还没给价位，先挂 **7% 止盈 / 5% 止损**兜底，收到价位后 amend 替换。

回归验证：

```bash
./venv/bin/python verify_tp_trailing.py     # 11/11 通过
```

改完 config.yaml 记得 `git commit`，否则自动更新会一直跳过（见第 12 节）。

---

## 8. 测试网验证（实盘前必做）

```bash
cd /home/botuser/bot_ch1

# 模式 A：信号自带多档止盈止损
./venv/bin/python testnet_e2e.py --mode full --symbol GRASSUSDT --side short --wait 8

# 模式 B：先开仓挂兜底，止盈止损分两条发（频道最常见形态）
./venv/bin/python testnet_e2e.py --mode split --symbol GRASSUSDT --side short --wait 8
```

两个都出现 `✅ 全链路通过` 才算 OK。覆盖的链路：

- 开仓（自带价位 / 兜底价位）
- TPSL 改单（撤旧挂新）
- TP1 到达移动止损
- 离场平仓
- 无币种 TPSL 归属

被 418 限频时加代理：

```bash
BINANCE_PROXY=http://127.0.0.1:7897 ./venv/bin/python testnet_e2e.py ...
```

---

## 9. TG 首次登录

systemd 里不能交互，必须手动登录一次：

```bash
cd /home/botuser/bot_ch1
sudo -u botuser ./venv/bin/python tg_login.py
```

按提示输入手机号和 Telegram 验证码，成功生成 `telegram_monitor.session`。

ch2 **必须重新登录**（不能拷贝 ch1 的 session）：

```bash
cd /home/botuser/bot_ch2
sudo -u botuser ./venv/bin/python tg_login.py
```

看到「监听已启动」后 `Ctrl+C`。

---

## 10. 切实盘

```bash
cd /home/botuser/bot_ch1
vi config.yaml     # testnet: false / dry_run: false
vi .env.bot        # TG_PROXY 清空

cd /home/botuser/bot_ch2
vi config.yaml     # 同上
vi .env.bot        # 同上
```

**先验证再启动**（这一步会真实查账户，但不下单）：

```bash
cd /home/botuser/bot_ch1 && ./venv/bin/python main.py check
```

看到 `模式: DRY-RUN` 和 `账户余额` 正常，再启动服务：

```bash
sudo systemctl start tradebot tradebot2
sudo journalctl -u tradebot -f
```

启动日志里必须看到：

```
🤖 交易机器人已启动
环境: 主网 | 模式: LIVE
```

如果还是 `环境: TESTNET` 或 `模式: DRY-RUN`，说明 config.yaml 没改对。

---

## 11. 启动与日常运维

### 11.1 服务管理

```bash
sudo systemctl start   tradebot tradebot2
sudo systemctl stop    tradebot tradebot2
sudo systemctl restart tradebot tradebot2
sudo systemctl status  tradebot
sudo systemctl is-enabled tradebot tradebot2      # 开机自启
```

### 11.2 日志

```bash
sudo journalctl -u tradebot -f                    # 实时
sudo journalctl -u tradebot --since "1 hour ago"
sudo journalctl -u tradebot -n 100 --no-pager     # 最近 100 行
```

### 11.3 健康检查

```bash
curl -s localhost:8080/health | python3 -m json.tool
curl -s localhost:8081/health | python3 -m json.tool
```

返回 `"status": "ok"` 正常；`"stale"` 说明主循环卡住（超过 120 秒没心跳）。

### 11.4 CLI 工具

```bash
cd /home/botuser/bot_ch1

./venv/bin/python main.py check        # 配置 + 连通性 + 余额 + 持仓
./venv/bin/python main.py balance      # 查余额
./venv/bin/python main.py positions    # 查持仓
./venv/bin/python main.py pending      # 看还在等真实止盈止损的仓位
./venv/bin/python main.py open --symbol BTCUSDT --side long --margin-pct 0.5
./venv/bin/python main.py amend --symbol BTCUSDT --tp 70000 --sl 65000
./venv/bin/python main.py close --symbol BTCUSDT
```

### 11.5 日常检查清单

```bash
# 每天花 30 秒看这几个
sudo systemctl is-active tradebot tradebot2
curl -s localhost:8080/health; curl -s localhost:8081/health
sudo journalctl -u tradebot -u tradebot2 --since "24 hours ago" | grep -iE "error|critical|拒绝|失败" | tail -20
```

---

## 12. 每天凌晨自动从 GitHub 更新

目标：Windows 改完代码 `git push`，Linux 第二天凌晨自动拉下来重启，**不碰 session**。

### 12.1 为什么 session 不会被覆盖

`.gitignore` 排除了这些，`git pull` 永远不会碰：

| 文件/目录 | 原因 |
|---|---|
| `*.session` | Telegram 登录态 |
| `.env.bot` | 币安 key / SMTP |
| `state/` | 持仓跟踪、熔断计数（覆盖会重复开仓） |
| `logs/` `venv/` | 日志 / 虚拟环境 |

已用真实 git 仓库实测：pull 后代码更新，session 与 state 原封不动。

### 12.2 Windows 端：建仓库并推送

```bat
cd /d "C:\Users\hongji\Downloads\Documents\新建文件夹 (2)\telegram下单3X"

copy deploy\gitignore.template .gitignore
copy deploy\gitattributes.template .gitattributes

git init
git add -A
git status --short | findstr /I "session .env.bot state venv"
REM ↑ 应该为空。有输出就先 git rm --cached 再继续

git commit -m "init ch1"
git branch -M main
git remote add origin git@github.com:你的账号/bot-ch1.git
git push -u origin main
```

ch2 推到另一个仓库 `bot-ch2`。

### 12.3 Linux 端：把现有目录变成仓库

```bash
cd /home/botuser/bot_ch1
cp config.yaml config.yaml.local.bak          # 先备份调参

git init
git remote add origin git@github.com:你的账号/bot-ch1.git
git fetch origin main
git reset --hard origin/main
git branch --set-upstream-to=origin/main main

diff config.yaml.local.bak config.yaml         # 把改过的参数合回来
```

### 12.4 SSH deploy key

```bash
sudo -u botuser ssh-keygen -t ed25519 -C "bot-ch1" -f /home/botuser/.ssh/id_ed25519 -N ""
sudo -u botuser cat /home/botuser/.ssh/id_ed25519.pub
# GitHub 仓库 → Settings → Deploy keys → Add（只勾 Read）
sudo -u botuser ssh -T git@github.com          # 验证
```

### 12.5 装定时任务

```bash
cd /home/botuser/bot_ch1
sudo bash deploy/install_autoupdate.sh                 # 默认每天 03:00
sudo bash deploy/install_autoupdate.sh --time 04:30    # 自定义
sudo bash deploy/install_autoupdate.sh --uninstall     # 卸载
```

```bash
systemctl list-timers tradebot2-autoupdate.timer
sudo systemctl start tradebot2-autoupdate.service       # 手动跑一次
tail -f /home/botuser/bot_ch1/logs/autoupdate.log
```

### 12.6 四道保险

| 检查 | 不过就 |
|---|---|
| 有持仓吗 | **跳过**，等下一个凌晨（持仓中重启有风险） |
| 工作区干净吗 | 跳过，**不覆盖本地调参** |
| 新代码能编译吗 | `git reset --hard` 回滚 |
| 重启后健康吗 | 45 秒 `/health` 不通 → 回滚 + 重启旧版 |

### 12.7 CRLF 陷阱

Windows 提交、Linux 运行，换行符必须是 LF。`.gitattributes` 已强制 `*.sh`/`*.py` 为 LF、`*.bat` 为 CRLF。

如果 Linux 上跑脚本报 `bash: $'\r': command not found`，说明换行符错了：

```bash
sed -i 's/\r$//' deploy/*.sh
```

---

## 13. 100u 滚仓周报（可选）

周报脚本在 Windows 分析工作区，不属于 bot 包。要搬到 Linux：

```bash
mkdir -p /home/botuser/report
scp weekly_report.py roll_ledger.json botuser@VPS_IP:~/report/
scp -r inbox botuser@VPS_IP:~/report/
```

```bash
sudo -u botuser crontab -e
# 加一行（每周日 20:00）
0 20 * * 0 cd /home/botuser/report && /home/botuser/bot_ch1/venv/bin/python weekly_report.py --send >> /home/botuser/report/report.log 2>&1
```

口径：从 2026-11-15 起算、本金 100u，历史回测不计入。不提利，满 30 天或利润较上次提利增加 ≥2000u 才发提醒。

---

## 14. 故障排查

### 14.1 币安错误码

| 错误码 | 含义 | 处理 |
|---|---|---|
| `-1021` | 时间戳偏差 | `timedatectl set-ntp true`，确认时区 |
| `-2019` | 保证金不足 | 检查是否多进程共用账户；已有 1% 安全垫 |
| `-4131` | 下单数量精度错 | 检查 `min_order_notional` 和币种精度 |
| `-418` / `429` | 限频 | 加 `BINANCE_PROXY`；巡检已限制每轮最多 3 个 amend |
| `-1003` | 请求太频繁 | 同上 |
| `-4046` | 无持仓可平 | 仓位已被交易所止盈/止损单平掉，正常 |

### 14.2 Telegram 问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `AuthKeyDuplicated` | 两个进程用同一 session | 删掉 ch2 的 session，重新 `tg_login.py`，**绝不能拷贝** |
| 一直「连接 Telegram...」 | 代理配置错 | 海外 VPS 清空 `TG_PROXY`；大陆 VPS 确认代理进程在跑 |
| `session 未授权` | session 过期或被踢 | 重新 `tg_login.py` |
| 收不到消息 | 频道 ID 错 / 账号没进频道 | 用 `-100` 开头的 ID；确认账号在频道里 |

### 14.3 运行问题

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动日志是 `DRY-RUN` | config.yaml 没改 | 改 `dry_run: false` 并重启 |
| 启动日志是 `TESTNET` | `testnet` 还是 true | 改 `testnet: false` 并重启 |
| 一单都不下 | 信号被过滤 / 风控拒 | `journalctl` 看「跳过」「失败」原因 |
| 日志一直「有仓未平」 | ch2 规则：有仓不开新仓 | 正常，等平仓 |
| 止盈止损没改上 | 价位校验拒了（频道写错） | 手动 `main.py amend --symbol X --tp A --sl B` |
| 服务反复重启 | session 失效 / 配置缺失 | `journalctl -u tradebot -n 100` |
| 两个 bot 一起掉线 | session 冲突 | 见 14.2 第一行 |

---

## 15. 安全清单（上线前逐项打勾）

- [ ] 两个频道用**不同币安子账户**的 API key
- [ ] API 权限只有「读取 + 合约交易」，**没勾提现**
- [ ] API 配了 IP 白名单
- [ ] 两个 TG session 是**分别登录**生成的
- [ ] `testnet: false`、`dry_run: false` 已改（第 0 节）
- [ ] `.env.bot` 里 `TG_PROXY` 已按网络环境处理
- [ ] `.env.bot` 权限 600
- [ ] 服务名 / 端口 / 频道 ID 都不同（第 2 节）
- [ ] 测试网 `full` 和 `split` 两种模式都通过
- [ ] `timedatectl status` 显示 synchronized
- [ ] 防火墙只放行 22 + 8080/8081
- [ ] `state/*.json` 是空的（回放幽灵持仓必须清掉）
- [ ] 启动日志确认 `环境: 主网 | 模式: LIVE`
- [ ] `main.py check` 余额和持仓正常

---

## 16. 附录

### 16.1 目录结构

```
/home/botuser/bot_ch1/
├── trader.py               # 主程序（systemd 启动这个）
├── main.py                 # CLI 工具
├── executor.py             # 下单/改单/平仓
├── risk.py                 # 风控（仓位数/保证金/熔断）
├── signal_parser.py        # TG 消息解析
├── binance_futures.py      # 币安 API 封装
├── config.py / config.yaml # 配置
├── health.py               # 健康检查 HTTP
├── tg_listener.py          # TG 监听
├── tg_login.py             # 首次登录
├── testnet_e2e.py          # 端到端测试
├── .env.bot                # 密钥（不进 git，600）
├── telegram_monitor.session # 登录态（不进 git）
├── deploy/
│   ├── setup_full.sh       # 一键部署
│   ├── auto_update.sh      # 自动更新
│   ├── install_autoupdate.sh
│   ├── has_positions.py
│   ├── gitignore.template
│   ├── gitattributes.template
│   └── LINUX部署手册.md
├── state/                  # 运行状态（不进 git）
├── logs/                   # 日志（不进 git）
└── venv/                   # 虚拟环境（不进 git）
```

### 16.2 命令速查

```bash
# 状态
sudo systemctl status tradebot
sudo journalctl -u tradebot -f
curl -s localhost:8080/health

# 账户
./venv/bin/python main.py check
./venv/bin/python main.py positions
./venv/bin/python main.py pending

# 手动操作
./venv/bin/python main.py close --symbol BTCUSDT
./venv/bin/python main.py amend --symbol BTCUSDT --tp 70000 --sl 65000

# 更新
sudo systemctl start tradebot2-autoupdate.service
tail -f logs/autoupdate.log
git log --oneline -5

# 回滚
sudo systemctl stop tradebot
git reset --hard <commit>
sudo systemctl start tradebot
```

### 16.3 双频道共存要点

| 项 | ch1 | ch2 | 冲突后果 |
|---|---|---|---|
| 目录 | bot_ch1 | bot_ch2 | 覆盖文件 |
| 服务名 | tradebot | tradebot2 | 一个覆盖另一个 |
| 端口 | 8080 | 8081 | 端口占用，起不来 |
| TG session | telegram_monitor | telegram_monitor2 | **两个 bot 一起掉线** |
| 币安账户 | 子账户 A | 子账户 B | **抢仓位槽、互相平仓** |
| 频道 ID | -1001976446916 | -1001766481463 | 收错信号 |

---

_本手册对应交付包：`bot_update.zip`（ch1）、`bot_update_telegram2.zip`（ch2），各 34 文件。_
