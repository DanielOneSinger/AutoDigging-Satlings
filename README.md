# Satlings 挖矿脚本

**简体中文** | [English](README.en.md)

用 Python 查 BTC 区块、计算 ore、用 SQLite 记账，并按需直接提交 Satlings 的 Google 表单。需要 Linux/macOS 和 Python 3.6+（建议使用仍受支持的 Python）；当前提交方式不需要额外安装 Python 包、Docker 或 Playwright，也不需要登录 Google 账号。

## 配置和运行

依赖见 [`requirements.txt`](requirements.txt)：脚本仅使用 Python 标准库，无需执行 `pip install`。Python 需自带 `sqlite3` 和 `fcntl`。

把 `satlings.py` 和 `nfts.txt` 放在服务器同一个目录。`nfts.txt` 每行一只 NFT，格式为 `编号,物种,钱包地址`。同一文件可以填写不同的钱包，每次提交使用对应 NFT 这一行的 BTC 公开地址。也可追加第四列 `held_since`，即该 NFT 从哪个 BTC 区块起由此钱包持有（包含该高度）；只有知道真实高度时才填。

```text
nftid,species,<持有这只 NFT 的 BTC 钱包地址>
```

空行、以 `#` 开头的注释会忽略。编号不能重复。物种支持 Golden、Magma、Crystal、Shadow、Slime、Robo、Shroom、Ghost，大小写不敏感。

```bash
python3 satlings.py --once          # 试跑一轮，只计算并写试跑库
python3 satlings.py --submit        # 正式运行：默认自动补挖，再处理新区块
python3 satlings.py --submit --no-backfill  # 从启动时的链尖之后开始，不补挖
```

默认每轮结束后等 60 秒再查，`--interval 15` 则等 15 秒；网络查询和提交耗时另计。程序每轮重读 `nfts.txt`，转出 NFT 后请更新地址或从名单移除；脚本不会查询或验证所有权。

每轮先取链尖哈希，再按哈希查询区块详情和高度；mempool.space 不可用时，改走 Blockstream 同样的流程，不独立取链尖高度与哈希来拼。正式模式下，**同一块有 N 只符合条件的 NFT，就逐只发 N 次独立 POST**；某一笔回执不明会单独记账，不阻止其他 NFT 的提交。

更换钱包时，旧地址下尚未发送的记录会取消。如果 NFT 是项目开始后才转入当前钱包的，请填写这一行的 `held_since`，避免补交转入前的区块。试跑和正式运行使用独立数据库，切到正式模式不会上传试跑记录。

### 更新并恢复服务器运行

先停旧进程（前台用 `Ctrl+C`，后台向确认过的进程 PID 发送 `kill -TERM`）。只替换 `satlings.py`，**保留原 `nfts.txt` 和 `satlings-live.sqlite3`**。三列配置不需要补第四列；如果旧启动命令还带有 `--wallet`，请去掉。停机期间如果有手工提交，先按下文登记，再启动。不要同时运行两个正式实例，也不要清库重跑。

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
| 不传，或 `--auto-backfill` | 自动检查并补齐历史漏挖，然后处理新区块。 |
| `--no-backfill` | 只处理首次成功查询到的链尖**之后**的区块。跳过停机期间的区块；不发送启动时已排队的旧记录，也不删它们。若运行中两次轮询之间出了多个新区块，仍会逐块处理。 |
| `--backfill START END` | 只处理指定的历史范围，不进入常驻轮询；详见下文。 |

这些参数不能同时使用。下次改回默认模式或显式使用 `--auto-backfill` 时，仍可补上这次跳过的区块，并处理之前未发送的 `pending` 记录。只想试算、不发送表单时，不加 `--submit`。

### 自动补挖的范围

以北京时间 2026 年 12 月 7 日 12:28 的公告为起点，前一块 `979112` 的区块头时间为 12:12:04，公告后的第一块 `979113` 为 12:42:07。启动时对名单里的每只 NFT，从 **`979113`** 查到当前区块；如果第四列或数据库已有该钱包的实际持有高度，则不早于该高度。没有持有高度时，三列格式就能补挖，默认按公告开始时已持有处理，并不代表脚本已核实持仓。程序补齐 SQLite 中漏记的「区块高度 + NFT 编号」组合，然后继续常驻轮询。补挖逐块按哈希计算、先写数据库再提交；重启后不会重发 `submitted` 或 `unknown`。不需要传 `--backfill`。

常驻程序启动补挖只以原 SQLite 库为查重依据，不读取、也不等待 `submitted-elsewhere.txt`。库中已导入的外部提交仍参与去重；未记入库的手工或 Grok 提交无法识别。补填或更正 `held_since` 后重启，可再次扫描。

试跑库的结果不用于正式去重。Google 确认收件不等于 Satlings 认可历史提交，脚本不验证项目的补交时限或持仓资格。

### 停机期间手工提交过，怎样避免重发？

如果确认某笔已经手工提交，只在正式库登记「区块高度 + NFT 编号」，不要回放表单。下面用 `979153 / #2824` 示范：在旧进程已停止时，从脚本目录运行。此命令只写本地数据库，不联网；没有手工提交就跳过。如果正式进程用的是自定义 `--db`，改为同一路径。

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
    register_external_digs(db, {(979153, 2824)})
print('已登记手工提交：979153 / #2824')
PY
```

## 可选：按区块范围手动补挖

为要补挖的 NFT 在 `nfts.txt` 第四列填写**确实由该行钱包持有的起始区块高度**，未填会跳过。每次明确指定起止高度（包含两端，最多 100 个区块）；`--nft` 可只选一只，否则预览名单中所有符合条件的 NFT。以下高度仅示范命令格式，请替换为确认漏报且允许补交的范围。

```bash
python3 satlings.py --backfill 979128 979130 --nft 2824          # 只读预览，不提交
python3 satlings.py --backfill 979128 979130 --nft 2824 --submit # 确认预览后才执行
```

正式补挖前先停掉常驻进程，完成后用原命令启动。正式补挖要求保留并使用同一个正式 SQLite 数据库（使用自定义 `--db` 时，预览和提交都传同一路径），且所选 NFT 已在正式模式登记。补挖不移动常驻游标，只处理游标之前的区块。对每个区块按实际哈希算矿脉和 ore（不写死为 10），每条独立 POST；结尾显示 Google 确认收件的笔数和 ore。

手动模式也会跳过本地已有记录和 `submitted-elsewhere.txt` 里的组合，并且不会补公告前的区块。若查询异常中断，保留数据库；已经排队但未发出的记录仍由常驻进程在复查区块哈希后处理，回执不明的不会重发。

## 查看结果

```bash
python3 satlings.py --report                 # 今日试跑汇总
python3 satlings.py --submit --report        # 今日正式汇总：这个命令只读，不提交
python3 satlings.py --submit --report 2026-12-07
```

统计按区块时间归入北京时间日期，进程跨日时也会写一条汇总到日志。

- **`submitted (HTTP 200)`**：脚本同时收到了 HTTP 200 和 Google 收件文案。新版能识别「您的回复已记录。」；这只表示表单收件，不代表 Satlings 已核验或记入奖励。
- **`unknown`**：HTTP 超时、报错或未识别收件文案。旧版可能把实际收件误记为 `unknown`；更新不会自动重发或重判这些记录。
- **项目核验结果**：看 Satlings 钱包查询页的 `digs` 和 `verified ore`。页面提示核验后分批刷新，短时间没有增长不等于提交无效。要确认当前 Python 直提是否被计入，选几笔只由脚本提交的新区块记录，等下一批刷新后对比。不要因为统计延迟就手工补发同一笔或清库重跑。

常驻模式下，网络、名单格式和轮询中的意外异常都会记日志并等下一轮；SQLite 异常会关闭并在下一轮重新打开数据库。检测到链上哈希不一致时，当前轮不会继续提交，进程保持运行并复查；若持续不一致，需要人工核对，不会擅自改历史记录或跳过高度。`--once` 是诊断模式，失败时返回非零退出码而不重试。

本地测试：`python3 -m unittest -v`。测试使用模拟网络，不会提交正式表单。
