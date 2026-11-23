# BTC 动量策略 · Linux 一键部署手册

> 适用：把这套策略部署到 Linux 服务器，**代码由已有的 git 定时任务自动拉取**（拉取不用你管）。
> 本手册只讲：环境准备 → 目录权限 → **注册定时任务** → 日常运维 → 排错。
> 全程只需要标准 Python，**无需 pip 安装任何第三方包**。

> ⚠️ **部署前先确认一件事：同一个币安账户同一时段只能有一台机器下单。**
> 如果你原来的那台机器（Windows 或其他）也在跑同一策略、连同一账户，
> **必须先把它停掉**（把它的 `auto_live` 改成 `false` 或停掉定时任务），
> 再给这台 Linux 开自动下单。否则两台机器可能同时读到空仓、各自开仓 → **双倍仓位**。
> 程序的文件锁只在单机生效，跨机器拦不住。详见第 0 节第 4 点和第 8 节。

---

## 0. 先记住四件事（最重要）

1. **下载行情 ≠ 下单**。行情用 `data-api.binance.vision`（一般直连可用）；交易用 `fapi.binance.com`（国内机器常需代理）。
   能收到邮件 ≠ 能下单 —— 下单前务必用 `--status` 验证交易接口可达。
2. **定时任务默认只发邮件、不下单**。要让它自动下单，必须把配置里
   `binance.auto_live` 改成 `true`。**建议先保持 false 跑几天确认邮件正常，再开。**
3. **git 拉取会覆盖配置文件**。务必按第 2 节把 `monitor_config.json` 从 git 跟踪中排除，
   否则每次拉取都会把你填好的主网密钥冲掉。
4. **一个账户只能一台机器下单（防双倍仓位）**。程序的文件锁是**本机锁**，两台机器
   互相看不见；如果两台都开着自动下单，定时任务同时触发时可能各自读到空仓、各自开仓，
   结果账户变成双倍仓位。正确做法：
   - 迁移期间：先停旧机器（旧 config 的 `auto_live=false` 或停它定时任务），
     新 Linux 也先 `auto_live=false`，两边都只发邮件；
   - 确认只有一台在发信号、且仓位正常后，**只给这一台**开 `auto_live=true`；
   - 永远不要让两台机器同时 `auto_live=true`。

---

## 1. 环境准备（一次性）

```bash
# Ubuntu / Debian
sudo apt update
sudo apt install -y python3 cron

# CentOS / RHEL
sudo yum install -y python3 cronie
sudo systemctl enable --now crond

# Ubuntu 的 cron 装完通常自动启动，确认一下：
sudo systemctl enable --now cron
```

确认 Python ≥ 3.6（代码纯标准库，不需要 pip install）：

```bash
python3 --version
```

> 代码没有第三方依赖，也没用到 3.8+ 的新语法，3.6 即可；建议 3.8+ 更稳。

---

## 2. 目录与权限（关键，尤其 git 拉取场景）

假设部署目录是 `/opt/btc_strategy`（换成你的实际路径）。

### 2.1 放好文件

代码由你的 git 任务拉取到该目录。首次确认这几个文件都在：

```bash
cd /opt/btc_strategy
ls btc_monitor.py btc_strategy.py btc_trade.py daily_check.sh install.sh place_order.sh
```

### 2.2 保护配置文件不被 git 覆盖

在仓库根目录建 `.gitignore`（如果仓库里还没有）：

```bash
cat >> /opt/btc_strategy/.gitignore <<'EOF'
# 本机私有配置：含 API Key / 邮箱授权码，绝不入库，也不该被 git 拉取覆盖
monitor_config.json
# 运行态文件
trade_state.json
trade_alert_state.json
trade_log.csv
trade_run.log
cron.log
monitor_log.txt
monitor_state.json
exchange_rules.json
__pycache__/
EOF
```

**如果 `monitor_config.json` 已经被 git 跟踪过**，光加 `.gitignore` 不够，要从索引里移除（不会删除本地文件）：

```bash
cd /opt/btc_strategy
git rm --cached monitor_config.json
```

> ⚠ 这一步只在**仓库里**操作一次。你已有的拉取任务照常跑，之后它不会再动这个文件。
> 如果拉取任务用的是 `git checkout -f` 或 `git reset --hard`，仍需确认它不会重建被忽略文件；
> 最稳妥是拉取后由该任务跳过 config（这属于拉取脚本的职责，本手册不管）。

### 2.3 设置权限

配置文件含 API Key 和邮箱授权码，必须只有运行用户可读：

```bash
chmod 700 /opt/btc_strategy
chmod 600 /opt/btc_strategy/monitor_config.json
chmod +x /opt/btc_strategy/*.sh
```

### 2.4 填好配置

编辑 `monitor_config.json`，主网上线必查这几项：

| 字段 | 主网该是什么 | 说明 |
|---|---|---|
| `binance.use_testnet` | `false` | true=测试网，false=主网 |
| `binance.enabled` | `true` | 总开关，false 时任何 `--live` 都只演练 |
| `binance.api_key` / `api_secret` | 填主网 Key | 建议只在币安开「合约交易」权限，**不要开提现** |
| `binance.auto_live` | 先 `false`，确认几天后再 `true` | true 时定时任务会自动下单 |
| `binance.auto_stop_order` | `true` | 自动维护空头 5% 止损单，务必开 |
| `binance.margin_type` | `CROSSED` | 全仓 |
| `binance.leverage` | `2` | 不要 >3（爆仓线太近） |
| `binance.proxy` | 按机器情况 | 交易域名连不上时填 `http://127.0.0.1:7890` |
| `email.*` | 填全 | 告警邮件走这里，失败会推邮件 |

> 如果这台机器连不上 `fapi.binance.com`，需在 `proxy` 填本地代理地址，否则下单/查账户都会失败。

> ⚠️ **布尔值不要加引号**：`true`/`false` 就写 `"enabled": false`，
> 不要写成 `"enabled": "false"`。程序会拒绝含糊的布尔值并报错（防止「想关闭却下单」）。
> 配置文件是标准 JSON，改完可用 `python3 -m json.tool monitor_config.json` 校验格式。

---

## 3. 注册定时任务（本手册核心）

### 3.1 用现成脚本一键安装（推荐）

```bash
cd /opt/btc_strategy
bash install.sh
```

它会自动：检查 Python、校验文件、设权限、**按本机时区把 UTC 00:02 换算成 cron 时间**、注册定时任务、跑一次只读自检。

> **为什么是 UTC 00:02？** 币安日线按 UTC 00:00 收盘，留 2 分钟等交易所落库。
> 脚本会按本机时区自动换算：机器是北京时间 → 写 8:02；机器是 UTC → 写 0:02。
> **千万不要手动写死 8:02**，否则 UTC 时区的机器会晚 8 小时，成交价就不是开盘价了。

卸载定时任务：

```bash
bash install.sh --uninstall
```

### 3.2 手动注册（想自己控制时）

查看本机时区对应的本地时间：

```bash
python3 - <<'PY'
import datetime
utc = datetime.datetime.now(datetime.timezone.utc).replace(hour=0, minute=2, second=0, microsecond=0)
print("cron 应写：", utc.astimezone().strftime("%M %H") , "（分 时）", utc.astimezone().strftime("%Z"))
PY
```

假设输出 `02 8`（北京时间），编辑 crontab：

```bash
crontab -e
```

加入这一行（`>>` 把输出追加到 cron.log，`2>&1` 把报错也记下来）：

```cron
2 8 * * * cd /opt/btc_strategy && /usr/bin/python3 btc_monitor.py >> /opt/btc_strategy/cron.log 2>&1
```

> 把 `/usr/bin/python3` 换成 `which python3` 的实际路径；`cd` 到目录不能省（脚本里用相对路径）。
> 如果机器是 UTC 时区，这行应写成 `2 0 * * *`。

确认写进去了：

```bash
crontab -l
```

### 3.3 自动下单开关说明

- `auto_live=false`（**默认，建议先用这个**）：定时任务每天只跑检测、发邮件，**不下单**。
- `auto_live=true`：定时任务会自动下单，等于"无人值守全自动"。

要下单，最终需要同时满足：`enabled=true` + `api_key/api_secret` 填好 + `auto_live=true`。三者缺一不会下单。

> 强烈建议：**先 false 跑几天**，确认邮件里的信号、仓位、止损价都对，再改 true 开自动下单。

---

## 4. 日常运维命令

```bash
cd /opt/btc_strategy

# 手动跑一次检测（和定时任务一样，只发邮件，不下单）
bash daily_check.sh

# 只看一眼账户/持仓/止损，不发邮件不下单（最安全的检查）
python3 btc_trade.py --status

# 手动下单：先演练，输入 Y 才真下（推荐主网首单用这个）
bash place_order.sh

# 看日志
tail -f monitor_log.txt        # 策略检测日志
tail -f cron.log               # 定时任务输出
tail -f trade_run.log          # 下单过程

# 看交易流水 / 最近状态
cat trade_log.csv
cat trade_state.json

# 查看/卸载定时任务
crontab -l
bash install.sh --uninstall
```

---

## 5. 主网上线前验收清单（务必逐条过）

先保持 `auto_live=false`，用**极小资金**按下面顺序做：

| # | 动作 | 期望 |
|---|---|---|
| 1 | `python3 btc_trade.py --status` | 能读到账户；连接目标显示**主网**；无持仓无挂单时 CROSSED |
| 2 | `bash daily_check.sh --no-mail` | 自检通过，信号/收盘价正常，配置闸没报警（退出码 0） |
| 3 | `bash place_order.sh`（演练后输入 Y） | 开仓成功，日志显示「已设置 CROSSED 全仓 2×」 |
| 4 | `python3 btc_trade.py --status` | 有持仓、**已挂止损单 1 张**，触发价 = 成本 ×1.05 |
| 5 | 再跑一次 `bash place_order.sh` | 「已对齐，无需操作」，**不重复开仓** |
| 6 | 币安 App 手动平掉一半 | 再跑 → 「持仓期间不调仓」，不动 |
| 7 | 币安 App 手动全平 | 再跑 → 补回仓位，**止损单仍只剩 1 张** |
| 8 | 币安 App 手动改错止损价 | 再跑 → 撤旧挂新，`--status` 显示新价 |

**任何一步报 ✘ 或收到告警邮件，都不要开 `auto_live`**，先把 `trade_run.log` 发出来查。

全部通过后，把 `auto_live` 改成 `true`，定时任务即可无人值守自动下单。

---

## 6. 排错

**Q：定时任务没跑 / 没邮件？**
```bash
crontab -l                       # 有没有那一行
tail -30 cron.log                # 定时任务的输出/报错
sudo systemctl status cron       # cron 服务是否活着
```
常见原因：cron 行里的路径不对、python3 路径不对、脚本没执行权限。

**Q：`--status` 读不到账户 / 报网络错？**
交易域名连不上。确认 `binance.proxy` 配了可用的本地代理；或该机器出口 IP 被币安限制。
如果 API 开了 IP 白名单，确认本机公网 IP 在白名单里。

**Q：邮件里信号日期比今天早一天？**
多半是行情没拉到新日线。手动 `bash daily_check.sh --refresh` 重拉。
代码有硬闸：行情滞后超过 3 天会拒绝下单（防止用旧信号）。

**Q：改了配置怕不生效？**
配置即时生效，无需重启任何服务。改完 `python3 btc_trade.py --status` 看「配置：」那行确认。

**Q：git 拉取后配置被冲掉了？**
说明 `.gitignore` 没生效或文件已被跟踪过。回到 2.2 节执行 `git rm --cached monitor_config.json`，
并确认拉取任务不会 `git checkout -f` 重建它。

**Q：日志里的 CRLF / 中文乱码？**
Linux 下中文正常（代码按 UTF-8 读写）。如果出现 `^M`，是文件从 Windows 拷来没转换行：
```bash
sed -i 's/\r$//' btc_monitor.py btc_strategy.py btc_trade.py
```

---

## 7. 安全提醒

- `monitor_config.json` 权限保持 600，不要提交到 git、不要发聊天群。
- API Key 只开「合约交易」权限，**绝不开提现**。
- 告警邮件是最后一道防线：任何失败都会推邮件，**收到告警就停手核对**，不要假设没事。
- `auto_live=true` 前，务必确认第 5 节全部通过；不确定就保持 false，只收邮件。

---

## 8. 多机器部署检查表（防双倍仓位，迁移必看）

如果你是从原来的机器（Windows 或其他）迁到这台 Linux，**这一步最重要**：

```
□ 旧机器：把 monitor_config.json 的 binance.auto_live 改成 false
          （或直接停掉旧机器的定时任务 / 任务计划程序里的策略任务）
□ 新 Linux：先保持 auto_live=false，只发邮件，不下单
□ 两边都跑几天，确认只有一套信号邮件（避免两边都发、你也分不清谁在跑）
□ 确认旧机器确实不会下单后，只给新 Linux 开 auto_live=true
□ 之后永远保持「同一账户只有一台 auto_live=true」
```

**为什么这么麻烦**：程序的下单锁是**本机文件锁**，只防同一台机器上的并发
（定时任务 + 手动双击），**跨机器完全无效**。两台机器若在日线更新瞬间同时触发，
可能各自读到空仓、各自下单 → 账户变成双倍仓位，风险极大。

**验证只有一台在跑**：看邮件里有没有重复的两封（同一信号发两次 = 两台都在跑），
或临时把其中一台改成 `--no-mail` 观察。确认清楚再开自动下单。

**万一已经双开了**：立刻把两台的 `auto_live` 都改 false 停手，
到币安 App 核对实际持仓，`--status` 看仓位是否是策略目标的 2 倍；
多出来的部分手动平掉，对齐到策略目标后再重新只开一台。

- 机器时间要准（NTP）：日线按 UTC 00:00 收盘，机器时间偏了会导致信号错日。
  ```bash
  timedatectl status    # 确认 NTP synchronized: yes
  ```
