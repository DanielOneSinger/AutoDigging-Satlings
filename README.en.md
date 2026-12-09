# Satlings digger

[简体中文](README.md) | **English**

A Python script that checks Bitcoin blocks, calculates ore, records digs in SQLite, and optionally submits them through Google Forms or the Satlings JSON API, depending on block height. It runs on Linux or macOS with Python 3.6 or later. A supported Python release is recommended. The current submission method does not need Docker, Playwright, or a Google login.

## Setup and usage

See [`requirements.txt`](requirements.txt). The script uses only the Python standard library, including `sqlite3` and `fcntl`; there is nothing to install with pip.

Place `satlings.py` and `nfts.txt` in the same directory. Enter one NFT per line, in the format `nft_id,species,wallet_address`. Each NFT can use a different public Bitcoin wallet. The optional fourth column, `held_since`, is the first block at which that wallet held the NFT, inclusive. Enter it if the NFT moved to that wallet after launch and you know the transfer height.

```text
2824,Magma,<public BTC wallet address holding the NFT>
```

Blank lines and lines beginning with `#` are ignored. NFT IDs must be unique. Supported species are Golden, Magma, Crystal, Shadow, Slime, Robo, Shroom, and Ghost (case-insensitive).

```bash
python3 satlings.py --once                       # One preview poll; no form submissions
python3 satlings.py --submit                     # Live mode with startup backfill
python3 satlings.py --submit --no-backfill       # Live mode, blocks after the startup tip only
```

The default wait after each poll is 60 seconds. Set `--interval 15` to wait 15 seconds; network and submission time are additional. The script reloads `nfts.txt` on every poll. Update the wallet or remove the entry when an NFT leaves your wallet. The script does not verify ownership. A wallet change cancels unsent records for the old wallet.

After each POST finishes, the script picks a random 3–8 second wait before the next POST can start. Live submissions, backfills, replays, and HTTP 302 retries share this wait.

The script fetches the tip hash and then reads the height from the details for that hash, falling back from mempool.space to Blockstream. In live mode, each eligible NFT on a block gets its own POST. An uncertain receipt for one submission does not stop the others. Preview and live modes use separate databases; preview results are not uploaded or used for live deduplication.

### Updating and restarting the server

Stop the old worker first (`Ctrl+C` in the foreground, or `kill -TERM` on the confirmed PID in the background). Replace `satlings.py` and **keep your original `nfts.txt` and `satlings-live.sqlite3`**. Three columns are enough for `nfts.txt`; remove `--wallet` from any legacy startup command. If the new API verified a dig while the worker was stopped, you can register it as shown below. Do not run two live workers or reset the database to start over.

```bash
cd /root/rgb/satlings
python3 -m py_compile satlings.py
nohup python3 -u satlings.py --submit --interval 15 >> log-15s.log 2>&1 &
tail -f log-15s.log
```

Add `--no-backfill` to the `nohup` command to skip backfill on that run.

## Backfill options

| Option | Startup behavior |
| --- | --- |
| No flag, or `--auto-backfill` | Catch up from `979113` using Google Forms before `979362` and the JSON API from `979362` onward. |
| `--no-backfill` | Process only blocks **after** the first successfully fetched tip at startup. Skip downtime blocks and defer migration of older records until backfill is enabled. Still process every new block if several arrive between polls. |
| `--backfill START END` | Process only the specified historical range, without starting the continuous worker. See below. |

These options are mutually exclusive. Starting a later run with the default or with `--auto-backfill` can recover skipped blocks and send older `pending` records. Omit `--submit` for a preview that does not submit any digs.

### Automatic backfill range

The API cutover was December 9, 2026, at **11:19 a.m. UTC+8**. Block `979361` has a header time of 11:13:46 and `979362` has a header time of 12:05:43. Starting at **`979362` inclusive**, the worker sends one JSON POST per dig to `https://trade.satlings.xyz/api/finds/submit`.

Startup scans by `(block height, NFT ID)` from `979113` through the current tip. The worker calculates missing digs from the actual block hash and writes them to SQLite. Before sending, it checks the block hash against the network and the wallet, species, and known holding height against the current configuration.

- **`979113`–`979361`**. Missing digs, unsent records, and unconfirmed legacy records including HTTP 302 go to the original Google Form. The worker skips confirmed receipts and records registered as submitted elsewhere. Legacy `unknown` records get one automatic round, with up to three additional retries on 302. If the round ends without a receipt, the worker keeps the `unknown` record for review and skips it on later polls and restarts.
- **`979362` onward**. Eligible legacy form records, including `submitted` and `unknown` rows and legacy external submissions, get one round through the JSON API. The worker records the first API attempt in SQLite before sending so it can resume the remaining work after a restart.

With a three-column NFT entry, the worker assumes holdings began by `979113`. If `held_since` is supplied or stored for that wallet, backfill starts at the later of that height and `979113`. Satlings verifies ownership and eligibility. The continuous worker uses the existing SQLite database and does not read `submitted-elsewhere.txt`.

### Registering a dig submitted outside the worker

If the new API already verified a manual submission, register its block height and NFT ID in the live database to skip it. This example marks `979362 / #2824`. Run it from the script directory with the worker stopped, and replace the example pair with your own if different. If you use a custom `--db`, use that same path. This command only writes to the local database.

```bash
python3 - <<'PY'
from pathlib import Path
from satlings import register_external_digs, validate_state, writer

path = Path('satlings-live.sqlite3')
if not path.is_file():
    raise SystemExit('Live database not found; check the current directory or path')
with writer(path) as db:
    if validate_state(db, 'live') is None:
        raise SystemExit('Live database is not initialized; check the path')
    register_external_digs(db, {(979362, 2824)})
print('Registered manual submission: 979362 / #2824')
PY
```

### Optional: backfill a specific range

Range backfill requires the actual `held_since` in column four for each selected NFT; NFTs without it are skipped in this mode. The range is inclusive and limited to 100 blocks. Use `--nft` to select one NFT, or omit it to select all eligible NFTs. The heights below are examples; use a range you have confirmed is eligible for backfill.

```bash
python3 satlings.py --backfill 979362 979364 --nft 2824          # Read-only preview
python3 satlings.py --backfill 979362 979364 --nft 2824 --submit # Submit after reviewing
```

Stop the worker before submitting a range. Use the existing live database and make sure the selected NFTs are already registered in it. This mode does not move the worker's cursor and handles blocks from `979113` up to that cursor, exclusive, choosing the submission channel by height. It skips database records and pairs listed in `submitted-elsewhere.txt`. Ore comes from the actual block hash; it is not hardcoded to 10. Keep the database if a run is interrupted so unsent records can be handled later.

## Checking results

```bash
python3 satlings.py --report                    # Today's preview totals
python3 satlings.py --submit --report           # Today's live totals; read-only
python3 satlings.py --submit --report 2026-12-07 # A specific day
```

Reports use the block date in UTC+8. The worker also logs a daily summary when the date changes.

- **`submitted (HTTP 200; API verified)`** means the new API returned `{"ok": true, "status": "verified"}`.
- **`submitted (HTTP 200; Google Forms receipt confirmed)`** means Google Forms displayed its receipt message.
- **`unknown`** means the submission channel did not confirm receipt or verification. Check the log or `--report` for the HTTP status or API reason.
- **`HTTP 302`** triggers up to three retries to the original endpoint, with a random 3–8 second wait before each attempt. The log records the redirect host and path without the query or fragment. A dig that keeps returning 302 ends as `unknown` and is not automatically resent.
- **Project verification** is shown as `digs` and `verified ore` on the Satlings wallet checker. The checker refreshes in batches after verification. If you want to verify the direct-submission workflow, let the script submit a few new digs without submitting them manually, then compare the totals after a refresh. Do not resend old digs or reset the database because of a delay.

The continuous worker logs errors and retries on the next poll. It reopens the database after a SQLite error and pauses submissions in a round when it detects a block-hash mismatch. `--once` runs a single poll and exits with a nonzero code on failure.

Run `python3 -m unittest -v` to test locally. Tests mock network calls and do not send live requests.
