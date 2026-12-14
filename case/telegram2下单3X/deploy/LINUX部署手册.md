# 币安 TG 跟单机器人 · Linux 实盘部署手册

> 适用：Ubuntu 20.04 / 22.04 / 24.04、Debian 11 / 12
> 场景：一台 VPS 同时跑两个 TG 频道（傲冠社区 + 砸鍋賣鐵），互不冲突
> 版本：2026-12-14.8

---

## 0. 上线前 Checklist（照着勾）★★★

**周日部署按顺序做，每项勾完再进下一项。** 交付包里 `config.yaml`
默认是测试状态，不改就永远不下单。

- [ ] **① 查 VPS 公网 IP**：`curl -s https://ifconfig.me; echo`（国外机器直连）
- [ ] **①.5 停掉 Windows 上的旧 bot**（任务管理器结束 python，或关掉黑窗口）。
      **两边同时跑同一个 session 会 `AuthKeyDuplicated`，Telegram 永久作废该
      auth key，两个一起掉线**；若 Windows 端也切了主网，还会对同一账户重复下单。
      停完在 Windows 上确认 `tasklist | findstr python` 没有残留。
- [ ] **② 币安 IP 白名单**：两个子账户的 API key 都填这个 IP（见 4.2.1）
- [ ] **③ 填 `.env.bot`**：从 `.env.bot.example` 复制；两个频道用不同
      币安子账户 + 不同 `TG_SESSION`（`telegram_monitor` / `telegram_monitor2`）；
      国外直连 `TG_PROXY` **留空**（模板已默认空）
- [ ] **④ 改实盘开关**：两个 `config.yaml` 都把 `testnet: true` → `false`、
      `dry_run: true` → `false`（systemd 不带参数，只认配置文件）。
      `config.yaml` 是机器本地文件、**不用 git commit**，改完直接有效
- [ ] **⑤ 验证连通**：`./venv/bin/python main.py check --mail`
      - 能读到余额
      - `信号源:` 是 ✅（`TG_CHANNEL` 漏填会在这里报出来）
      - `session:` 是 ✅（没登录会提示先跑 `tg_login.py`）
      - `--mail` 会真发一封测试邮件。**别跳过**：主网开仓/平仓只有邮件通知，
        机房封 465 端口很常见，配置看着对但根本发不出去
- [ ] **⑥ TG 登录**：两个目录各跑一次 `tg_login.py`（两个 session 各自登录，
      同一个 auth key 在两处用会 `AuthKeyDuplicated`、两个 bot 一起掉线）
- [ ] **⑦ 启动**：`sudo systemctl start tradebot tradebot2`
- [ ] **⑧ 看日志**：`sudo journalctl -u tradebot -f`，确认不是 TESTNET/DRY-RUN

### 0.1 两个开关的四种组合

| 配置项 | 交付包默认 | 实盘必须改成 | 不改的后果 |
|---|---|---|---|
| `testnet` | `true` | **`false`** | 一直连测试网，主网账户没动静 |
| `dry_run` | `true` | **`false`** | 只打印日志，一单都不下 |

四种组合的含义：

| testnet | dry_run | 实际行为 |
|---|---|---|
| true | true | 测试网 + 只打印（默认，最安全） |
| true | false | 测试网 + 真实下单（练手用） |
| false | true | 主网 + 只打印（验证配置） |
| **false** | **false** | **主网 + 真实资金** ← 实盘 |

**注意**：systemd 启动命令是 `python trader.py`，不带 `--live` / `--mainnet` 参数，所以**以 config.yaml 为准**。改完必须重启服务。

> ⚠️ 有一个例外：`.env.bot` 里如果写了 `TESTNET` / `DRY_RUN` / `LEVERAGE` /
> `MARGIN_PCT` 这类环境变量，会**覆盖 config.yaml**。模板里没有这些键，
> 正常照抄不会中招；但如果你从旧版本抄 `.env.bot`，先
> `grep -E '^(TESTNET|DRY_RUN)=' .env.bot` 确认没有残留，
> 否则改 config.yaml 改不动、bot 一直在测试网空转。
> 启动横幅第一屏就会打印 `环境:` 和 `模式:`，以那里为准。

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
| 保证金 / 仓数 | 49% × 2 仓 | 49% × 2 仓（两频道一致） |
| 特殊规则 | — | —（两频道规则完全一致，`skip_new_if_position_open=false`） |

### 2.1 子账户必须专用（别在里面手动开仓）★★★

每个频道配一个**独立的币安子账户**，而且这个子账户**只给 bot 用**。原因不是洁癖，是三条会真出事的逻辑：

1. **手动仓会被当成 bot 自己的仓**。bot 判断「有没有持仓」用的是账户全量
   `positionRisk`，不区分谁开的。你手动开一个 BTC，它就认为已经占了一个仓位槽，
   `max_open_positions: 2` 直接少一个，后面频道的信号会被「已满仓」拒掉。
2. **手动仓可能被一条离场信号平掉**。频道发「离场/出局」但没带币种时，
   如果账户里**恰好只有一个持仓**，bot 会把它当成自己的仓去平——哪怕那是你手动开的。
3. **每次重启都会报「裸仓」告警**。对账时「交易所有持仓、本地无 pending」
   会被判定为崩溃遗留，每轮巡检都发一封告警邮件。

要手动交易请用**另一个子账户**，或者至少用主账户，别碰 bot 那个。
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

### 4.2.1 固定 IP 白名单（国外 VPS 强烈建议，2026-12-11 补充）

国外机器直连币安、有固定公网 IP，**一定要开 IP 白名单**——即使
API Key/Secret 泄露，别人从别的 IP 也用不了，这是最重要的一道锁。

操作步骤：

```bash
# ① 在 VPS 上查本机出口公网 IP（两个 bot 同一台机器 → 同一个 IP）
curl -s https://ifconfig.me ; echo
# 或：curl -s https://api.ipify.org ; echo
```

```text
② 币安 → API Management → 该子账户的 API Key → 编辑 → IP 白名单
   填入上一步查到的公网 IP（单个 IP 直接填，如 1.2.3.4）
   两个子账户各自的那把 key，都填【同一个 VPS 公网 IP】
③ 保存。验证：跑 ./venv/bin/python main.py check，能读到余额就通了
```

注意事项：

- **必须先查 IP 再建 key**：如果建 key 时没填白名单，事后补填也行，
  但补填前这段空窗期 key 是"任意 IP 可用"的，尽快补上。
- **不要用代理**：机器走代理时，币安看到的是代理出口 IP，白名单要填
  代理的 IP 而不是 VPS 自己的——本项目国外直连，`TG_PROXY` 留空即可
  （模板已默认留空）。
- **IP 变了要同步改**：VPS 换机房/重新分配 IP 后，务必先改币安白名单，
  否则 bot 会报 `-2015 Invalid API-key, IP, or permissions` 连不上。
- **两个频道同一 IP 不冲突**：白名单是按 key 配的，两把 key 填同一个 IP
  完全没问题。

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

### 7.2 config.yaml（策略参数，机器本地文件，不进 git）

| 参数 | ch1 | ch2 | 含义 |
|---|---|---|---|
| `testnet` | false | false | 主网 |
| `dry_run` | false | false | 真实下单 |
| `leverage` | 3 | 3 | 杠杆 |
| `margin_pct` | 0.49 | 0.49 | 单仓保证金占权益比例（2026-12-11 两频道统一） |
| `max_open_positions` | 2 | 2 | 最多同时持仓数 |
| `max_total_margin_pct` | 0.98 | 0.98 | 总保证金上限（2026-12-11 两频道统一） |
| `provisional_sl_pct` | 5.0 | 5.0 | 开仓先挂的兜底止损 % |
| `provisional_tp_pct` | 7.0 | 7.0 | 开仓先挂的兜底止盈 % |
| `skip_limit_orders` | true | true | 挂单信号不下单 |
| `skip_new_if_position_open` | false | false | 有仓未平不开新仓（2026-12-11 两频道都关，靠资金不足提醒） |
| `daily_loss_limit_pct` | 0.20 | 0.20 | 当日亏 20% 停开新仓 |
| `max_consecutive_losses` | 3 | 3 | 连亏 3 笔熔断 |
| `max_signal_age_sec` | 600 | 600 | 信号超过 10 分钟不追 |
| `service_name` | tradebot | tradebot2 | systemd 服务名 |
| `health_port` | 8080 | 8081 | 健康检查端口 |

> **为什么是 49% 不是 50%**：executor 有 1% 安全垫 `avail=(equity-used)×0.99`。
> 50% 时第一仓占 500U，第二仓可用只剩 495U < 目标 500U → 会被下调；
> 49% 时第二仓可用 504.9U > 490U → 两仓都足额。实测过。

### 7.3 止盈止损策略（两个频道一致）

频道喊单带 TP1/TP2/TP3 时：

1. **开仓默认挂 TP3**（最远那档），同时记住全部档位；
2. **到 TP1**：止损移到 TP1 下方 0.3%（多单 ×0.997，空单 ×1.003），止盈仍挂 TP3；
3. **到 TP2（倒数第二档）**：止损移到 TP2 下方 0.3%，
   **止盈抬到 TP3 上方 1%**（多单 TP3×1.01，空单 TP3×0.99）。
   这一步是关键：如果 TP2 时止盈还挂 TP3，价格走到 TP3 时止盈单就直接成交平仓，
   后面「末档再上移」根本执行不到；
4. **到 TP3（末档）**：止损移到 TP3 下方 0.3%，
   **止盈在当前挂单价基础上再上移 1%**，可重复触发持续追踪，避免大行情过早下车。

> 止损始终用频道给的**原始档位价**计算，`tp_all` 从不被改写——
> 否则末档上移后下次止损也会跟着抬高，越抬越高。

只有 **1 个 TP** 时按 TP3 处理：到点后止损下移 0.3% + 止盈上移 1%。

开仓瞬间若频道还没给价位，先挂 **7% 止盈 / 5% 止损**兜底，收到价位后 amend 替换。

回归验证：

```bash
./venv/bin/python verify_tp_trailing.py     # 288/288 通过
```

config.yaml 已排除出 git（2026-12-14 起），改完直接重启服务即可，无需 commit。仓库里只有 config.example.yaml 模板。见第 12 节。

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

> ⚠️ **必须在 `testnet: true` 时跑**。这个脚本会真实下单（开仓→改单→移损→平仓），
> 2026-12-14 起加了硬护栏：检测到 `testnet: false` 直接拒绝执行。
> 确实要在主网验证才加 `--allow-mainnet`（动用真实资金）。
>
> 跑之前先 `sudo systemctl stop tradebot`。脚本和常驻进程共用 `state/`，
> 同时跑会互相覆盖 `pending.json`，常驻进程可能拿到测试仓的记录去改真单。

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
| `config.yaml` | 策略参数/实盘开关（2026-12-14 起本地化，仓库只留 `config.example.yaml` 模板） |
| `state/` | 持仓跟踪、熔断计数（覆盖会重复开仓） |
| `state_replay/` | 回放残留的 dry 持仓 / 统计（2026-12-13 补） |
| `.binance_weight_book.json` + `.d/` + `*.lock` | 权重账本 / 文件锁，每台机器独立（2026-12-13 补） |
| `telegram_history*.txt` | 从频道拉的历史消息（1~2MB，不入仓库）（2026-12-13 补） |
| `logs/` `venv/` | 日志 / 虚拟环境 |

已用真实 git 仓库实测：pull 后代码更新，session 与 state 原封不动。

> **一句话记住**：密钥（`.env.bot`）、登录态（`*.session`）、运行数据
> （`state/` `state_replay/`、权重账本、锁）、日志（`logs/`）、策略配置
> （`config.yaml`）**全部不进仓库，git pull 永远不碰**。每天凌晨只更新
> `.py` / `requirements.txt` / `deploy/` 这些代码文件。

> **P0 警告 · 已追踪文件例外**：`.gitignore` **不会 untrack 已跟踪文件**。
> 如果仓库历史上 commit 过 `config.yaml`（旧手册说"进 git"），仅加
> gitignore 无效——Linux 改 false 后 git 仍判 dirty（更新静默跳过），
> `reset --hard` 还会把配置覆盖回 true（测试网空转且不报错）。
> **必须在 Windows 端 `git rm --cached config.yaml` 并 commit/push**，
> 在 Linux 端也执行一次，两端都确认 `git ls-files config.yaml` 为空。

### 12.2 Windows 端：建仓库并推送

```bat
cd /d "C:\Users\hongji\Downloads\Documents\新建文件夹 (2)\telegram下单3X"

copy deploy\gitignore.template .gitignore
copy deploy\gitattributes.template .gitattributes

git init
git add -A

REM ★★★ 必须做：把已跟踪的 config.yaml 从索引移除（2026-12-14 P0）
REM .gitignore 不会 untrack 已跟踪文件！不执行这步 → config.yaml
REM 仍在仓库里 → Linux 改 false 后 git dirty → 更新静默跳过 +
REM reset --hard 会把主网配置覆盖回 true → bot 在测试网空转还不报错。
git rm --cached config.yaml
REM 若提示 pathspec 不存在（本来就未追踪），忽略即可

git status --short | findstr /I "session .env.bot state venv config.yaml"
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

# ⚠️ 先确认没有误追踪的运行态文件（2026-12-13 补）
# 若输出了 .env.bot / *.session / state/ / 权重账本 → 逐个 git rm --cached
git init
git add -A
git status --short | grep -Ei 'env.bot|session|state|weight_book|\.lock|telegram_history|config.yaml'
# ↑ 应该为空。有输出就先：git rm --cached <文件> 再继续

git remote add origin git@github.com:你的账号/bot-ch1.git
git fetch origin main
git reset --hard origin/main
git branch --set-upstream-to=origin/main main

# ★★★ P0 修复（2026-12-14）：远端【历史】里 config.yaml 仍被追踪，
# reset --hard 会把它覆盖回仓库版本（testnet:true）！必须在这里重建。
# 先把你改好的实盘参数存下来（如果 reset 已经覆盖，就照第 0 节重改）
cp config.example.yaml config.yaml
vi config.yaml                                # 改 testnet:false / dry_run:false
sudo -u botuser git -c safe.directory="$PWD" -C "$PWD" rm --cached config.yaml
sudo -u botuser git -c safe.directory="$PWD" -C "$PWD" commit -m "untrack local config"
# 验证：下面两条都必须为空/false
git ls-files config.yaml                      # 必须【无输出】
grep -E '^(testnet|dry_run):' config.yaml     # 必须都是 false
sudo systemctl restart tradebot
```

> **P0 血泪提醒**：`git reset --hard` 会把**远端历史里被追踪的 config.yaml**
> 覆盖回来，即使你加了 gitignore！实测确认。只改 gitignore 不改历史 =
> bot 静默在测试网空转、永远不下单。auto_update.sh 现在会检测到这种情况
> 并在日志里写 `❌ P0：config.yaml 仍被 git 追踪`，然后暂停更新（安全侧）。
>
> **根治办法（推荐，主网部署前做一次）**：Windows 端**重建仓库**——
> 新建空目录，只放代码 + `config.example.yaml` + `.gitignore`，
> `git init && git add -A && git commit`，push 到新仓库 `bot-ch1-clean`
> （ch2 同理）。Linux 端 remote 改指向新仓库，重新 `fetch + reset`。
> 这样历史里从未有 config.yaml，一劳永逸。
>
> **临时办法**（不想重建）：Windows 和 Linux 两端都执行
> `git rm --cached config.yaml && git commit`，Windows 端 push。
> 注意两端 commit 不同步可能造成后续 merge 分叉，需手动处理一次。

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
systemctl list-timers tradebot-autoupdate.timer
sudo systemctl start tradebot-autoupdate.service       # 手动跑一次
tail -f /home/botuser/bot_ch1/logs/autoupdate.log
```

#### config.yaml 不进 git（2026-12-14 定稿）

仓库里只有 `config.example.yaml`（安全默认值 true/true）作模板；
每台机器自己的 `config.yaml` 是本地文件，**改它不会让工作区 dirty**，
自动更新永不卡。代价：以后策略参数变了（比如 0.49→0.3）要手动同步到
两台机器——参数改动很少，且本来就该人工确认。

**已在跑的机器只需做一次**（不影响运行、不用重启）：

```bash
cd /home/botuser/bot_ch1
sudo -u botuser git -c safe.directory="$PWD" -C "$PWD" rm --cached config.yaml
sudo -u botuser git -c safe.directory="$PWD" -C "$PWD" commit -m "config.yaml local"
sudo -u botuser git -c safe.directory="$PWD" -C "$PWD" status --short
# ↑ 必须为空
```

ch2 同样做一遍。做完后你可以随便改 config.yaml，git 完全无感。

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
| `⏳ Telegram FloodWait` | TG 限频（登录/进频道太频繁） | **不要手动反复重启**，程序会等够时长自己退、systemd 再拉起；频繁出现查是否同 session 多处登录 |
| 服务 `failed` 起不来 | 上面某项导致反复重启，打满 `StartLimitBurst` | `sudo systemctl reset-failed tradebot && sudo systemctl start tradebot` |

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
sudo systemctl start tradebot-autoupdate.service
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
| 币安 IP 白名单 | VPS 公网 IP | **同一个** VPS 公网 IP | 不冲突（按 key 配） |
| systemd 服务 | tradebot | tradebot2 | 覆盖 |

### 16.4 本版（2026-12-11）相对旧手册的变化

上线前必知，别按老记忆操作：

1. **两频道参数已统一**：都是 `margin_pct=0.49`、`max_total_margin_pct=0.98`、
   `max_open_positions=2`、`skip_new_if_position_open=false`。
   旧表里"ch1 50% / ch2 49%"和"ch2 有仓不开新仓"已作废。
2. **移损档位 0.5% → 0.3%**：TP 到达、盈利移损、成本损保本的首档
   都改成 0.3%（退档仍 1% / 1.5%）。开仓兜底仍是 7% 止盈 / 5% 止损。
3. **成本损不计连亏**：频道发过「成本损/保本损」信号的仓位平仓时，
   盈亏照记但不增加连亏计数（避免误触发 3 笔连亏熔断）。
4. **引用消息优先归属**：频道回复引用开仓消息发的止盈止损，bot 会
   优先用引用确定币种；没有引用或引用对不上才回退原有的价位猜测。
5. **邮件只有开仓 / 平仓**：移损不发邮件，但所有仓位变动都有详细日志
   （`🎯 尝试移损` → `✅ 移损成功确认` / `🧹 撤保护单` / `🗂️ pending清理`）。
   判断移损是否真的成功看 `✅` 行，不要只看 `🎯`（那是尝试）。
6. **必须设币安 IP 白名单**：见 4.2.1，国外 VPS 固定公网 IP 填进
   两个子账户的 API key，这是 key 泄露时的最后一道锁。

### 16.5 2026-12-14.6（主网前最后一轮修复）

上线前必看，这几条都直接影响真钱：

1. **修掉一处时区回退（P0）**：12-14.3 把 `created_at`（本机时区 naive）
   当成 UTC 比较，而部署脚本把 VPS 时区设成 `Asia/Shanghai` → 仓位年龄
   恒为 **-28800 秒** → 「已了结仓位」的判定永远不成立。
   后果：止盈止损单平掉的仓位 **永不清理 pending、永不补记盈亏**，
   连亏/日亏熔断完全不生效。现在改成 naive 按本机时区解释。
   判断是否已修：日志里出现 `仓位已了结（开仓 N 秒后查无持仓）`。
2. **成本损标记改为立即落盘**：旧版只改内存，进程重启后标记丢失 →
   保本平仓被计入连亏 → 连亏 3 笔熔断误触发、bot 突然停止跟单。
3. **`testnet_e2e.py` 加主网护栏**：`testnet: false` 时直接拒绝执行，
   必须显式 `--allow-mainnet`。以前切了主网再跑这个"测试"脚本会真金下单。
4. **补 `NOTIONAL` 过滤器解析**：部分币种的最小名义额用 `NOTIONAL`
   （字段 `minNotional`，20U/100U 门槛）。旧版不认 → 退回默认 5U →
   开仓被 `-4164` 拒。现在按交易所真实门槛校验。
5. **上线前必须停掉 Windows 端旧 bot**：见第 0 节 ①.5。同一 session
   两处使用会被 Telegram 永久作废 auth key。
6. **FloodWait 不再 5 秒重启循环**：TG 限频时旧版直接退出，systemd 每
   5 秒重启一次、每次都再撞一次限频，50 次后服务变 `failed`，bot 彻底停摆。
   现在先在进程内等够限频时长（最多 15 分钟）再退出，下次启动就能连上。
   出现 `⏳ Telegram FloodWait` 时**不要手动反复重启**，让它自己等。
7. **监听器的告警出口修好了**：`TgListener` 里的 `self.ex` 从来没被赋值，
   导致「FloodWait 告警」「频道撤回开仓消息提醒」全部静默丢失（只剩日志）。
   现在注入真实执行器，这两类事件会正常发邮件。
8. **风控状态文件损坏改为 fail-closed**：以前损坏后按「全新统计」继续开仓
   （连亏几笔、当天亏多少全都不知道）。现在直接熔断，核对后
   `main.py resume --yes` 解除。
9. **`main.py --dry-run` 反向开关**：以前只有 `--live`（强制真单），没有反向
   开关，而帮助写的是「不加参数为 dry-run」。主网配置下 `main.py open` 不加
   参数会**真的下单**。现在 `--dry-run` 可以强制空跑；另外 `main.py --help`
   以前因为 help 文本里裸 `7%` 会直接抛异常，已修。
10. **`deploy/setup.sh` 统一转发到 `setup_full.sh`**：精简版不装
    `curl/git/unzip`，而自动更新脚本依赖它们（health 检查、拉代码）。
    照旧 README 走精简版的人，装完 bot 能跑但自动更新会静默失效。
11. **`main.py check` 补了三个自检**：
    - 邮件是否配置（主网开平仓唯一通知渠道），`--mail` 可**真发一封**验证
      VPS 到 SMTP 的链路（机房封 465 很常见）
    - 信号源（Telethon 的 `TG_CHANNEL`/api_id/api_hash）是否齐
    - `session` 文件是否存在（没登录会 `sys.exit(1)` 无限重启）
12. **TG 通知队列加上限（200）**：旧版无界，`api.telegram.org` 长期不可达时
    内存只涨不降。

#### 12-14.7 补的四条（信号误判 / 改单丢止盈 / 旧仓漏账）

13. **「接近 TP1」不再当成「TP1 已到达」，改为按现价锁利**。频道大量发
    「#LYN 两倍获利，接近TP1，求稳可先行手动减仓」这类**建议性**消息
    （真实语料 14 条）。旧版正则只挡了「第N次止盈」一种写法，`TP1` /
    `止盈1單` 两种漏掉 → 被当成真到达，止损按 **TP1 目标价**外侧 0.3% 算，
    挂不上退 1%/1.5%，最后退到**成本保本**（不是按现价）→ 一次正常回调就
    被扫出局。

    现在的行为：
    - **价格已在盈利侧** → 按 **现价**下方 0.3%（挂不上退 1% → 1.5%）移损，
      止盈不变。这就是「至少不会亏」：锁住已有浮盈。
    - **价格还在亏损侧** → 只是「接近」而已，**保留原止损不动**，
      避免把一次正常回调扫出局。
    - 消息里同时带了「止损」价位 → 说明是改单消息，仍走原来的 TPSL 解析。

    已用真实语料验证：14 条全部转成现价移损，409 条真实 TP 到达一条没误伤。
    日志里能看到 `💰 … 盈利移损（现价 …）→ 现价下0.3%` 或
    `… 仍在入场 … 的亏损侧（只是接近 TP，还没到），保留原止损不动`。
14. **改单不再静默丢掉止盈**。`amend_protection` 补另一边价位时用的是非 strict
    查询，algo 接口失败会被吞掉 → 以为没有止盈单 → 随后 `cancel_all` 把真实
    止盈撤了却不补挂，日志还写「成交」。现在查不清就**中止改单**（什么都不撤），
    并用本地 `pending.tp` 兜底。
15. **非移动止损场景也校验现价**。初次挂真实 TPSL 时旧版只比对入场价，
    「相对入场是正确一侧、但已被现价穿过」的止损会通过校验 → 撤掉旧止损 →
    新单 `-2021` 被拒 → 回滚（白烧 240+ 权重）。现在挂单前按现价再拦一次。
16. **同币旧仓不再漏账**。旧仓被交易所止盈/止损单平掉后，巡检要等
    `pos_check_interval`（默认 3 小时）才补记盈亏；这期间同币又来开仓信号，
    `pending` 会被新记录覆盖，旧那笔盈亏**永远进不了连亏/日亏统计**。
    现在开新仓前会先把旧记录结清（日志出现 `🧾 旧仓…开新仓前补记盈亏`）。

另外：`main.py amend` 现在会带上该仓的 `tp_all`（否则阶梯目标被塌成单档，
后续 TP1/TP2 算不出该移到哪），并新增 `--relaxed` 用于「止损已进盈利区」的手动移损。

> **建议**：`config.yaml` 的 `no_signal_alert_min` 以前是个死配置（只在日志里
> 打印，从来没发过提醒）。现在真的实现了——主网无人值守建议设成 `360`
> （6 小时没收到任何频道消息就发邮件），TG 被踢/账号被移出频道时能第一时间知道。
> 设 `0` 表示关闭。

---

_本手册对应交付包：`bot_update.zip`（ch1）、`bot_update_telegram2.zip`（ch2），各 37 文件（含 deploy 目录，不含 .env.bot / session / state / 历史消息）。_

---

_2026-12-11 部署前修订记录：新增上线 Checklist + 4.2.1 IP 白名单；
修正配置表(ch1/ch2 参数统一)、0.3% 移损、288/288、ufw 幂等放行
(不再 reset)、TG_PROXY 模板默认空、start_linux.sh 注释脚本名、
tradebot2.service 注释、36 文件清单。_
