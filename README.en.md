# Satlings digger

[简体中文](README.md) | **English**

A Python script that checks Bitcoin blocks, calculates ore, records digs in SQLite, and optionally submits them directly to the Satlings Google Form. It runs on Linux or macOS with Python 3.6 or later. A supported Python release is recommended. The current submission method does not need Docker, Playwright, or a Google login.

## Setup and usage

See [`requirements.txt`](requirements.txt). The script uses only the Python standard library, including `sqlite3` and `fcntl`; there is nothing to install with pip.

Place `satlings.py` and `nfts.txt` in the same directory. Enter one NFT per line, in the format `nft_id,species,wallet_address`. Each NFT can use a different public Bitcoin wallet. The optional fourth column, `held_since`, is the first block at which that wallet held the NFT, inclusive. Enter it if the NFT moved to that wallet after launch and you know the transfer height.

```text
nftid,species,<public BTC wallet address holding the NFT>
```

Blank lines and lines beginning with `#` are ignored. NFT IDs must be unique. Supported species are Golden, Magma, Crystal, Shadow, Slime, Robo, Shroom, and Ghost (case-insensitive).

```bash
python3 satlings.py --once                       # One preview poll; no form submissions
python3 satlings.py --submit                     # Live mode with startup backfill
python3 satlings.py --submit --no-backfill       # Live mode, blocks after the startup tip only
```

The default wait after each poll is 60 seconds. Set `--interval 15` to wait 15 seconds; network and submission time are additional. The script reloads `nfts.txt` on every poll. Update the wallet or remove the entry when an NFT leaves your wallet. The script does not verify ownership. A wallet change cancels unsent records for the old wallet.

The script fetches the tip hash and then reads the height from the details for that hash, falling back from mempool.space to Blockstream. In live mode, each eligible NFT on a block gets its own POST. An uncertain receipt for one submission does not stop the others. Preview and live modes use separate databases; preview results are not uploaded or used for live deduplication.

### Updating and restarting the server

Stop the old worker first (`Ctrl+C` in the foreground, or `kill -TERM` on the confirmed PID in the background). Replace `satlings.py` and **keep your original `nfts.txt` and `satlings-live.sqlite3`**. Three columns are enough for `nfts.txt`; remove `--wallet` from any legacy startup command. If you submitted manually while the worker was stopped, register that dig as shown below before restarting. Do not run two live workers or reset the database to start over.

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
| No flag, or `--auto-backfill` | Scan for missing historical digs, then process new blocks. |
| `--no-backfill` | Process only blocks **after** the first successfully fetched tip at startup. Skip downtime blocks and leave older pending records intact but unsent. Still process every new block if several arrive between polls. |
| `--backfill START END` | Process only the specified historical range, without starting the continuous worker. See below. |

These options are mutually exclusive. Starting a later run with the default or with `--auto-backfill` can recover skipped blocks and send older `pending` records. Omit `--submit` for a preview that does not send any forms.

### Automatic backfill range

Backfill starts at block **`979113`**, the first block after the December 7, 2026, 12:28 p.m. announcement (UTC+8). If `held_since` is set in the fourth column or already stored for that wallet, the script does not go earlier than that height. Otherwise, it assumes the NFT was held at launch; it does not verify that assumption.

The existing database is checked by `(block height, NFT ID)`. Missing digs are calculated from the actual block hash and written to SQLite before submission. `submitted` and `unknown` records are not resent. The worker does not read or wait for `submitted-elsewhere.txt`; it only knows about external submissions already registered in its database. The project may have its own ownership or timing rules for accepting late submissions.

### Registering a dig submitted outside the worker

To prevent the worker from resending a confirmed manual submission, register its block height and NFT ID directly in the live database. This example marks `979153 / #2824`. Run it from the script directory with the worker stopped, and replace the example pair with your own if different. If you use a custom `--db`, use that same path. This command does not submit anything or contact Google.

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
    register_external_digs(db, {(979153, 2824)})
print('Registered manual submission: 979153 / #2824')
PY
```

### Optional: backfill a specific range

Range backfill requires the actual `held_since` in column four for each selected NFT; NFTs without it are skipped in this mode. The range is inclusive and limited to 100 blocks. Use `--nft` to select one NFT, or omit it to select all eligible NFTs. The heights below are examples; use a range you have confirmed is eligible for backfill.

```bash
python3 satlings.py --backfill 979128 979130 --nft 2824          # Read-only preview
python3 satlings.py --backfill 979128 979130 --nft 2824 --submit # Submit after reviewing
```

Stop the worker before submitting a range. Use the existing live database and make sure the selected NFTs are already registered in it. This mode does not move the worker's cursor and only handles blocks before it. It skips database records and pairs listed in `submitted-elsewhere.txt`. Ore comes from the actual block hash; it is not hardcoded to 10. Keep the database if a run is interrupted so unsent records can be handled later and uncertain submissions are not duplicated.

## Checking results

```bash
python3 satlings.py --report                    # Today's preview totals
python3 satlings.py --submit --report           # Today's live totals; read-only
python3 satlings.py --submit --report 2026-12-07 # A specific day
```

Reports use the block date in UTC+8. The worker also logs a daily summary when the date changes.

- **`submitted (HTTP 200)`** means Google returned HTTP 200 and a recognized receipt message. The script recognizes the Simplified Chinese message `您的回复已记录。`. A Google receipt does not mean Satlings has verified or credited the dig.
- **`unknown`** means a timeout, error, or unrecognized receipt. The form might have received the response, so the script does not automatically retry or reclassify it.
- **Project verification** is shown as `digs` and `verified ore` on the Satlings wallet checker. The checker refreshes in batches after verification. If you want to verify the direct-submission workflow, let the script submit a few new digs without submitting them manually, then compare the totals after a refresh. Do not resend old digs or reset the database because of a delay.

The continuous worker logs errors and retries on the next poll. It reopens the database after a SQLite error and pauses submissions in a round when it detects a block-hash mismatch. `--once` runs a single poll and exits with a nonzero code on failure.

Run `python3 -m unittest -v` to test locally. Tests mock network calls and do not submit live forms.
