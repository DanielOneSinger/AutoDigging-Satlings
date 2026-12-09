# Satlings 挖矿脚本

**简体中文** | [English](README.en.md)

用 Python 查 BTC 区块、计算 ore、用 SQLite 记账，并按区块高度选择 Google 表单或 Satlings JSON API 提交。需要 Linux/macOS 和 Python 3.6+（建议使用仍受支持的 Python）；当前提交方式不需要额外安装 Python 包、Docker 或 Playwright，也不需要登录 Google 账号。

## 配置和运行

依赖见 [`requirements.txt`](requirements.txt)：脚本仅使用 Python 标准库，无需执行 `pip install`。Python 需自带 `sqlite3` 和 `fcntl`。

把 `satlings.py` 和 `nfts.txt` 放在服务器同一个目录。`nfts.txt` 每行一只 NFT，格式为 `编号,物种,钱包地址`。同一文件可以填写不同的钱包，每次提交使用对应 NFT 这一行的 BTC 公开地址。也可追加第四列 `held_since`，即该 NFT 从哪个 BTC 区块起由此钱包持有（包含该高度）；只有知道真实高度时才填。

```text
2824,Magma,<持有这只 NFT 的 BTC 钱包地址>
```

空行、以 `#` 开头的注释会忽略。编号不能重复。物种支持 Golden、Magma、Crystal、Shadow、Slime、Robo、Shroom、Ghost，大小写不敏感。

```bash
python3 satlings.py --once          # 试跑一轮，只计算并写试跑库
python3 satlings.py --submit        # 正式运行：默认自动补挖，再处理新区块
python3 satlings.py --submit --no-backfill  # 从启动时的链尖之后开始，不补挖
```

默认每轮结束后等 60 秒再查，`--interval 15` 则等 15 秒；网络查询和提交耗时另计。程序每轮重读 `nfts.txt`，转出 NFT 后请更新地址或从名单移除；脚本不会查询或验证所有权。

每次 POST 结束后随机设定 3–8 秒的等待时间，时间到后才发下一次 POST。实时提交、补挖、旧记录重提和 HTTP 302 重试共用这个间隔。

每轮先取链尖哈希，再按哈希查询区块详情和高度；mempool.space 不可用时，改走 Blockstream 同样的流程，不独立取链尖高度与哈希来拼。正式模式下，**同一块有 N 只符合条件的 NFT，就逐只发 N 次独立 POST**；某一笔回执不明会单独记账，不阻止其他 NFT 的提交。

更换钱包时，旧地址下尚未发送的记录会取消。如果 NFT 是项目开始后才转入当前钱包的，请填写这一行的 `held_since`，避免补交转入前的区块。试跑和正式运行使用独立数据库，切到正式模式不会上传试跑记录。

### 更新并恢复服务器运行

先停旧进程（前台用 `Ctrl+C`，后台向确认过的进程 PID 发送 `kill -TERM`）。只替换 `satlings.py`，**保留原 `nfts.txt` 和 `satlings-live.sqlite3`**。三列配置不需要补第四列；如果旧启动命令还带有 `--wallet`，请去掉。如果停机期间已用新 API 核验了某笔，可按下文登记。不要同时运行两个正式实例，也不要清库重跑。

```bash
cd /root/rgb/satlings
python3 -m py_compile satlings.py
nohup python3 -u satlings.py --submit --interval 15 >> log-15s.log 2>&1 &
tail -f log-15s.log
```

如果这次不想补挖，在上面的 `nohup` 命令中加 `--no-backfill`。

## 是否补挖

| 参数 | 启动行为 |
| --- | --- |
| 不传，或 `--auto-backfill` | 从 `979113` 起补齐漏挖。`979362` 之前用原表单补交，`979362` 起用 JSON API。 |
| `--no-backfill` | 只处理首次成功查询到的链尖**之后**的区块。跳过停机期间的区块；跳过旧记录的迁移，待下次开启补挖时处理。若运行中两次轮询之间出了多个新区块，仍会逐块处理。 |
| `--backfill START END` | 只处理指定的历史范围，不进入常驻轮询；详见下文。 |

这些参数不能同时使用。下次改回默认模式或显式使用 `--auto-backfill` 时，仍可补上这次跳过的区块，并处理之前未发送的 `pending` 记录。只想试算时，不加 `--submit`。

### 自动补挖的范围

以北京时间 **2026 年 12 月 9 日 11:19** 的接口切换为界。前一块 `979361` 的区块头时间为 11:13:46，后一块 `979362` 为 12:05:43。脚本从 **`979362`（含）** 开始向 `https://trade.satlings.xyz/api/finds/submit` 逐笔发送 JSON POST。

启动时按「区块高度 + NFT 编号」从 `979113` 检查到当前链尖，按实际区块哈希计算漏挖并写入原 SQLite 库。发送前复查区块哈希、名单中的钱包和物种，以及已知的 `held_since`。

- **`979113`–`979361`**：漏挖、未发送和旧库中未确认的记录（包括 HTTP 302）都走原 Google 表单。已收到表单回执或已登记为在别处提交的记录会跳过。旧库的 `unknown` 会自动补发一轮，遇 302 最多再试 3 次。该轮仍未收到回执则保留 `unknown` 供核对，后续轮询和重启会跳过这笔。
- **`979362` 起**：符合条件的旧表单记录（包括 `submitted`、`unknown` 和旧库登记的外部提交）通过 JSON API 重提一轮。每笔首次发往新接口前，脚本会在 SQLite 记录尝试标记，重启后接着处理剩余条目。

三列格式默认按 `979113` 时已持有处理。如果第四列或数据库已有该钱包的实际持有高度，补挖从 `979113` 和持有高度中较晚的开始。所有权和补交资格由项目核验。常驻模式使用原 SQLite 库，无需 `submitted-elsewhere.txt`。

### 停机期间手工提交过，怎样避免重发？

如果确认某笔已通过新 API 核验，可在正式库登记「区块高度 + NFT 编号」来跳过该笔。下面用 `979362 / #2824` 示范：在旧进程已停止时，从脚本目录运行。此命令只写本地数据库，不联网；没有手工提交就跳过。如果正式进程用的是自定义 `--db`，改为同一路径。

```bash
python3 - <<'PY'
from pathlib import Path
from satlings import register_external_digs, validate_state, writer

path = Path('satlings-live.sqlite3')
if not path.is_file():
    raise SystemExit('找不到原正式数据库；请确认当前目录或数据库路径')
with writer(path) as db:
    if validate_state(db, 'live') is None:
        raise SystemExit('正式数据库未初始化；请确认路径')
    register_external_digs(db, {(979362, 2824)})
print('已登记手工提交：979362 / #2824')
PY
```

## 可选：按区块范围手动补挖

为要补挖的 NFT 在 `nfts.txt` 第四列填写**确实由该行钱包持有的起始区块高度**，未填会跳过。每次明确指定起止高度（包含两端，最多 100 个区块）；`--nft` 可只选一只，否则预览名单中所有符合条件的 NFT。以下高度仅示范命令格式，请替换为确认漏报且允许补交的范围。

```bash
python3 satlings.py --backfill 979362 979364 --nft 2824          # 只读预览，不提交
python3 satlings.py --backfill 979362 979364 --nft 2824 --submit # 确认预览后才执行
```

正式补挖前先停掉常驻进程，完成后用原命令启动。正式补挖要求保留并使用同一个正式 SQLite 数据库（使用自定义 `--db` 时，预览和提交都传同一路径），且所选 NFT 已在正式模式登记。补挖不移动常驻游标，只处理游标之前的区块。对每个区块按实际哈希算矿脉和 ore（不写死为 10），每条独立 POST；结尾显示收到确认的笔数和 ore。

手动模式也会跳过本地已有记录和 `submitted-elsewhere.txt` 里的组合，并且从 `979113` 起按上述区块高度选择提交渠道。若查询异常中断，保留数据库；已经排队但未发出的记录仍由常驻进程在复查区块哈希后处理。

## 查看结果

```bash
python3 satlings.py --report                 # 今日试跑汇总
python3 satlings.py --submit --report        # 今日正式汇总：这个命令只读，不提交
python3 satlings.py --submit --report 2026-12-07
```

统计按区块时间归入北京时间日期，进程跨日时也会写一条汇总到日志。

- **`submitted (HTTP 200; API verified)`** 表示新接口返回了 `{"ok": true, "status": "verified"}`。
- **`submitted (HTTP 200; Google Forms receipt confirmed)`** 表示 Google 表单返回了收件确认文案。
- **`unknown`** 表示未收到提交渠道的确认。日志和 `--report` 显示 HTTP 状态或接口返回的原因。
- **`HTTP 302`** 会在原提交地址最多额外重试 3 次，每次随机间隔 3–8 秒。日志记录跳转主机和路径，省略查询参数及片段。连续收到 302 时，最终记为 `unknown`，该条记录不会再自动重发。
- **项目核验结果**：看 Satlings 钱包查询页的 `digs` 和 `verified ore`。页面提示核验后分批刷新，短时间没有增长不等于提交无效。要确认当前 Python 直提是否被计入，选几笔只由脚本提交的新区块记录，等下一批刷新后对比。不要因为统计延迟就手工补发同一笔或清库重跑。

常驻模式下，网络、名单格式和轮询中的意外异常都会记日志并等下一轮；SQLite 异常会关闭并在下一轮重新打开数据库。检测到链上哈希不一致时，当前轮不会继续提交，进程保持运行并复查；若持续不一致，需要人工核对，不会擅自改历史记录或跳过高度。`--once` 是诊断模式，失败时返回非零退出码而不重试。

本地测试：`python3 -m unittest -v`。测试使用模拟网络，不会发送真实请求。
