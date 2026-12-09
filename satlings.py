#!/usr/bin/env python3
"""Poll Bitcoin blocks and record Satlings digs. Python 3.6+, Linux/macOS."""

import argparse
import fcntl
import json
import logging
from pathlib import Path
import random
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from html import unescape
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

APIS = ("https://mempool.space/api", "https://blockstream.info/api")
FORM_ENDPOINT = ("https://docs.google.com/forms/d/e/"
                 "1FAIpQLSfnG0Ke5cPNw-scjUeNeWDg8qyt3WgE-NSymS3kErMe2nOn5g/formResponse")
FORM_FIELDS = (("754714491", "wallet"), ("2002794206", "block"), ("2085213909", "hash"),
               ("125423587", "item"), ("1139567416", "species"), ("499580372", "vein"),
               ("1948022805", "find"))
FINDS_API = "https://trade.satlings.xyz/api/finds/submit"
SATLINGS_ORIGIN = "https://satlings.xyz"
VEINS = ((170, "Magma"), (330, "Crystal"), (480, "Shadow"), (630, "Slime"),
         (770, "Robo"), (890, "Shroom"), (1000, "Ghost"))
SPECIES = {name.lower(): name for _, name in VEINS + ((0, "Golden"),)}
HASH = re.compile(r"[0-9a-f]{64}")
WALLET = re.compile(r"bc1[qp][023456789acdefghjklmnpqrstuvwxyz]{10,71}")
SHANGHAI = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent
NETWORK_ERRORS = (OSError, HTTPException, ValueError)
BACKFILL_LIMIT = 100
HTTP_302_RETRIES = 3
SUBMISSION_DELAY_RANGE = (3, 8)
_next_post_at = None
DIG_START_HEIGHT = 979113
# First block after the API cutover at 2026-12-09 11:19 Asia/Shanghai.
API_START_HEIGHT = 979362
EXTERNAL_FILENAME = "submitted-elsewhere.txt"

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    id INTEGER PRIMARY KEY CHECK(id = 1), wallet TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL,
    next_height INTEGER NOT NULL, last_hash TEXT
);
CREATE TABLE IF NOT EXISTS nfts (
    nft_id INTEGER PRIMARY KEY, species TEXT NOT NULL, start_height INTEGER NOT NULL,
    held_since INTEGER, wallet TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS digs (
    height INTEGER NOT NULL, nft_id INTEGER NOT NULL, block_hash TEXT NOT NULL,
    species TEXT NOT NULL, vein TEXT NOT NULL, ore INTEGER NOT NULL,
    block_day TEXT NOT NULL, status TEXT NOT NULL, detail TEXT, wallet TEXT NOT NULL,
    api_attempted INTEGER NOT NULL DEFAULT 0,
    form_attempted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (height, nft_id)
);
CREATE INDEX IF NOT EXISTS digs_status ON digs(status, height, nft_id);
CREATE INDEX IF NOT EXISTS digs_day ON digs(block_day);
CREATE TABLE IF NOT EXISTS external_digs (
    height INTEGER NOT NULL, nft_id INTEGER NOT NULL,
    replay_on_api INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (height, nft_id)
);
"""


class ChainChanged(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    # Never follow a redirect from a submission or send its body to a different URL.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_nfts(path):
    result = {}
    for line_no, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) not in (3, 4) or not re.fullmatch(r"[0-9]{1,4}", parts[0]):
            raise ValueError("{}:{} expected nftid,species,wallet[,held_since]".format(path, line_no))
        nft_id, species = int(parts[0]), SPECIES.get(parts[1].lower())
        if not 1 <= nft_id <= 3333 or species is None or nft_id in result:
            raise ValueError("{}:{} invalid NFT, species, or duplicate ID".format(path, line_no))
        wallet = parts[2]
        if (wallet != wallet.lower() and wallet != wallet.upper()) or not WALLET.fullmatch(wallet.lower()):
            raise ValueError("{}:{} expected a bc1p/bc1q public wallet address".format(path, line_no))
        held_since = None
        if len(parts) == 4:
            if not re.fullmatch(r"[0-9]{1,10}", parts[3]):
                raise ValueError("{}:{} held_since must be a non-negative block height".format(path, line_no))
            held_since = int(parts[3])
        result[nft_id] = species, wallet.lower(), held_since
    return result


def read_external_digs(path):
    pairs = set()
    for line_no, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([0-9]{1,10})\s*,\s*([0-9]{1,4})", line)
        if match is None or not 1 <= int(match[2]) <= 3333 or not int(match[1]):
            raise ValueError("{}:{} expected block_height,nft_id".format(path, line_no))
        pairs.add((int(match[1]), int(match[2])))
    return pairs


def register_external_digs(db, pairs):
    if not pairs:
        return
    with db:
        db.executemany("INSERT OR IGNORE INTO external_digs (height,nft_id) VALUES (?,?)", sorted(pairs))
        db.executemany("UPDATE external_digs SET replay_on_api = 0 WHERE height = ? AND nft_id = ?", sorted(pairs))
        db.execute("UPDATE digs SET status = 'cancelled', detail = 'Submitted elsewhere' WHERE status = 'pending' "
                   "AND EXISTS (SELECT 1 FROM external_digs e WHERE e.height = digs.height AND e.nft_id = digs.nft_id "
                   "AND e.replay_on_api = 0)")


def calculate(block_hash, species):
    if not HASH.fullmatch(block_hash):
        raise ValueError("Invalid block hash")
    motherlode = "0000" in block_hash[-40:]
    roll = int(block_hash[-16:], 16) % 1000
    vein = "Golden" if motherlode else next(name for limit, name in VEINS if roll < limit)
    ore = int(block_hash[8:16], 16) % 90 + 10
    if species == "Golden":
        ore *= 10
    if motherlode:
        ore *= 5
    elif species == vein:
        ore *= 2
    return vein, ore


def get(api, route):
    with urlopen(Request(api + route, headers={"User-Agent": "SatlingsDigger/1.0"}), timeout=12) as response:
        return response.read().decode("utf-8").strip()


def chain_tip():
    for api in APIS:
        try:
            block_hash = get(api, "/blocks/tip/hash")
            height, block = block_by_hash(api, block_hash)
            return api, height, block
        except NETWORK_ERRORS as exc:
            logging.warning("%s tip unavailable: %s", api, exc)
    raise OSError("Both Bitcoin explorers are unavailable")


def block_hash_at(api, height):
    block_hash = get(api, "/block-height/{}".format(height))
    if not HASH.fullmatch(block_hash):
        raise ValueError("Invalid block hash at {}".format(height))
    return block_hash


def block_by_hash(api, block_hash):
    if not HASH.fullmatch(block_hash):
        raise ValueError("Invalid block hash")
    info = json.loads(get(api, "/block/" + block_hash))
    if (not isinstance(info, dict) or info.get("id") != block_hash
            or type(info.get("height")) is not int or info["height"] < 1
            or not HASH.fullmatch(str(info.get("previousblockhash")))
            or type(info.get("timestamp")) is not int or not 0 <= info["timestamp"] <= 0xffffffff):
        raise ValueError("Invalid or inconsistent block details for {}".format(block_hash))
    block_day = datetime.fromtimestamp(info["timestamp"], SHANGHAI).date().isoformat()
    return info["height"], (block_hash, info["previousblockhash"], block_day)


def read_block(api, height):
    actual_height, block = block_by_hash(api, block_hash_at(api, height))
    if actual_height != height:
        raise ValueError("Inconsistent block data at {}".format(height))
    return block


def redirect_detail(code, location, endpoint=FINDS_API):
    if not location:
        return "HTTP {}; Location missing".format(code)
    if any(ord(char) < 32 or ord(char) == 127 for char in location):
        return "HTTP {}; Location invalid".format(code)
    try:
        target = urlsplit(urljoin(endpoint, location))
        if target.scheme in ("http", "https") and target.hostname:
            # Omit query parameters, fragments and credentials from the log and database.
            safe_url = urlunsplit((target.scheme, target.hostname, target.path, "", ""))
            return "HTTP {}; Location: {}; not followed".format(code, safe_url)
    except ValueError:
        pass
    return "HTTP {}; Location invalid".format(code)


def api_receipt(code, body):
    detail = "HTTP {}".format(code)
    try:
        result = json.loads(body.decode("utf-8"))
    except ValueError:
        result = None
    if not isinstance(result, dict):
        return False, detail + "; expected a JSON object"
    status = result.get("status")
    if 200 <= code < 300 and result.get("ok") is True and status == "verified":
        return True, detail + "; API verified"
    for label, value in (("status", status), ("reason", result.get("reason"))):
        if isinstance(value, str) and value:
            detail += "; {}: {}".format(label, json.dumps(value[:250], ensure_ascii=False))
    return False, detail + "; API verification not confirmed"


def form_receipt(code, body):
    detail = "HTTP {}".format(code)
    html = body.decode("utf-8", errors="replace")
    html = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", "", html, flags=re.I | re.S)
    text = " ".join(unescape(re.sub(r"<!--.*?-->|<[^>]*>", " ", html, flags=re.S)).lower().split())
    receipts = ("your response has been recorded", "您的回复已记录", "我們已經收到您回覆的表格",
                "已記錄你的回覆", "已記錄您的回覆")
    if 200 <= code < 300 and any(receipt in text for receipt in receipts):
        return True, detail + "; Google Forms receipt confirmed"
    return False, detail + "; Google Forms receipt not confirmed"


def wait_before_submit():
    if _next_post_at is not None:
        remaining = _next_post_at - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)


def submit_find(row):
    global _next_post_at
    payload = {"wallet": row["wallet"], "block": row["height"], "hash": row["block_hash"],
               "item": row["nft_id"], "species": row["species"], "vein": row["vein"], "find": row["ore"]}
    headers = {"User-Agent": "SatlingsDigger/1.0"}
    if row["height"] < API_START_HEIGHT:
        endpoint, receipt = FORM_ENDPOINT, form_receipt
        body = urlencode([("entry." + field, payload[key]) for field, key in FORM_FIELDS]).encode("ascii")
        headers.update({"Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html",
                        "Accept-Language": "en"})
    else:
        endpoint, receipt = FINDS_API, api_receipt
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers.update({"Content-Type": "application/json", "Accept": "application/json",
                        "Origin": SATLINGS_ORIGIN, "Referer": SATLINGS_ORIGIN + "/"})
    request = Request(endpoint, data=body, headers=headers, method="POST")
    opener = build_opener(NoRedirect())
    for attempt in range(HTTP_302_RETRIES + 1):
        delay = random.randint(*SUBMISSION_DELAY_RANGE)
        try:
            with opener.open(request, timeout=25) as response:
                return receipt(response.status, response.read())
        except HTTPError as exc:
            with closing(exc):
                if not 300 <= exc.code < 400:
                    return receipt(exc.code, exc.read())
                detail = redirect_detail(exc.code, exc.headers.get("Location") if exc.headers else None, endpoint)
                if exc.code != 302 or attempt == HTTP_302_RETRIES:
                    return False, detail
            logging.warning("Block %s #%s: %s; retry %s/%s in %ss",
                            row["height"], row["nft_id"], detail, attempt + 1, HTTP_302_RETRIES, delay)
        finally:
            _next_post_at = time.monotonic() + delay
        wait_before_submit()


@contextmanager
def writer(db_path):
    with db_path.with_suffix(db_path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("A writer is already using {}".format(db_path))
        with closing(sqlite3.connect(str(db_path))) as db:
            db.row_factory = sqlite3.Row
            db.executescript(SCHEMA)
            with db:
                db.execute("BEGIN")
                columns = {row["name"] for row in db.execute("PRAGMA table_info(nfts)")}
                if "held_since" not in columns:
                    db.execute("ALTER TABLE nfts ADD COLUMN held_since INTEGER")
                # Legacy databases stored one wallet in state; preserve it on historical rows.
                if "wallet" not in columns:
                    db.execute("ALTER TABLE nfts ADD COLUMN wallet TEXT NOT NULL DEFAULT ''")
                    db.execute("UPDATE nfts SET wallet = COALESCE((SELECT wallet FROM state), '')")
                dig_columns = {row["name"] for row in db.execute("PRAGMA table_info(digs)")}
                if "wallet" not in dig_columns:
                    db.execute("ALTER TABLE digs ADD COLUMN wallet TEXT NOT NULL DEFAULT ''")
                    db.execute("UPDATE digs SET wallet = COALESCE((SELECT wallet FROM state), '')")
                if "api_attempted" not in dig_columns:
                    db.execute("ALTER TABLE digs ADD COLUMN api_attempted INTEGER NOT NULL DEFAULT 0")
                if "form_attempted" not in dig_columns:
                    db.execute("ALTER TABLE digs ADD COLUMN form_attempted INTEGER NOT NULL DEFAULT 0")
                external_columns = {row["name"] for row in db.execute("PRAGMA table_info(external_digs)")}
                if "replay_on_api" not in external_columns:
                    db.execute("ALTER TABLE external_digs ADD COLUMN replay_on_api INTEGER NOT NULL DEFAULT 0")
                    db.execute("UPDATE external_digs SET replay_on_api = 1 WHERE height >= ?", (API_START_HEIGHT,))
            yield db


def validate_state(db, mode):
    state = db.execute("SELECT * FROM state WHERE id = 1").fetchone()
    if state is not None and state["mode"] != mode:
        raise ValueError("This database belongs to another run mode")
    return state


def sync_nfts(db, mode, nfts, tip):
    with db:
        if validate_state(db, mode) is None:
            db.execute("INSERT INTO state (id, wallet, mode, next_height) VALUES (1, '', ?, ?)", (mode, tip + 1))
            logging.info("%s starts at block %s", mode, tip + 1)
        current = {row["nft_id"]: row for row in db.execute("SELECT * FROM nfts")}
        for nft_id, row in current.items():
            item = nfts.get(nft_id)
            if item is None or item[:2] != (row["species"], row["wallet"]):
                db.execute("DELETE FROM nfts WHERE nft_id = ?", (nft_id,))
                db.execute("UPDATE digs SET status = 'cancelled', detail = 'NFT list changed' "
                           "WHERE nft_id = ? AND status = 'pending'", (nft_id,))
        for nft_id, (species, wallet, held_since) in nfts.items():
            row = current.get(nft_id)
            if row is None or (row["species"], row["wallet"]) != (species, wallet):
                db.execute("INSERT INTO nfts (nft_id, species, start_height, held_since, wallet) VALUES (?,?,?,?,?)",
                           (nft_id, species, tip + 1, held_since, wallet))
                logging.info("#%s %s starts at block %s", nft_id, species, max(tip + 1, held_since or 0))
            elif held_since is not None and row["held_since"] != held_since:
                # Omitting an already-known height must not remove its safety check.
                db.execute("UPDATE nfts SET held_since = ? WHERE nft_id = ?", (held_since, nft_id))
                db.execute("UPDATE digs SET status = 'cancelled', detail = 'Before held_since' "
                           "WHERE nft_id = ? AND height < ? AND status = 'pending'", (nft_id, held_since))


def record_block(db, height, block, mode, include_history=False):
    block_hash, parent, block_day = block
    state = db.execute("SELECT next_height, last_hash FROM state WHERE id = 1").fetchone()
    if height != state["next_height"] or (state["last_hash"] and parent != state["last_hash"]):
        raise ChainChanged("Chain changed near block {}".format(height))
    status = "pending" if mode == "live" else "preview"
    rows = []
    for nft_id, species, wallet, start_height in db.execute(
            "SELECT nft_id, species, wallet, start_height FROM nfts n "
            "WHERE (held_since IS NULL OR held_since <= ?) "
            "AND NOT EXISTS (SELECT 1 FROM digs d WHERE d.height = ? AND d.nft_id = n.nft_id) "
            "AND NOT EXISTS (SELECT 1 FROM external_digs e WHERE e.height = ? AND e.nft_id = n.nft_id "
            "AND e.replay_on_api = 0)",
            (height, height, height)):
        if height < DIG_START_HEIGHT or (height < start_height and not include_history):
            continue
        vein, ore = calculate(block_hash, species)
        rows.append((height, nft_id, block_hash, species, vein, ore, block_day, status, wallet))
    with db:
        db.executemany("INSERT INTO digs (height,nft_id,block_hash,species,vein,ore,block_day,status,wallet) "
                       "VALUES (?,?,?,?,?,?,?,?,?)", rows)
        db.execute("UPDATE state SET next_height = ?, last_hash = ? WHERE id = 1", (height + 1, block_hash))
    logging.info("Block %s: %s digs, %s ore calculated", height, len(rows), sum(row[5] for row in rows))


def recover_sending(db):
    with db:
        count = db.execute("UPDATE digs SET status = 'unknown', detail = 'Submission interrupted before receipt was saved' "
                           "WHERE status = 'sending'").rowcount
    if count:
        logging.warning("%s interrupted submissions marked unknown", count)


def send_pending(db, api, tip, first_height=0):
    # Retry unresolved legacy form submissions once. At the API cutover, replay legacy receipts too.
    rows = db.execute("""
        SELECT d.* FROM digs d
        JOIN nfts n ON n.nft_id = d.nft_id AND n.wallet = d.wallet AND n.species = d.species
        WHERE d.height BETWEEN ? AND ?
          AND ((d.height < ? AND d.form_attempted = 0 AND d.status IN ('pending', 'unknown'))
               OR (d.height >= ? AND d.api_attempted = 0
                   AND (d.status IN ('pending', 'submitted', 'unknown') OR
                        (d.status = 'cancelled' AND d.detail = 'Submitted elsewhere'))))
          AND (n.held_since IS NULL OR n.held_since <= d.height)
          AND NOT EXISTS (SELECT 1 FROM external_digs e WHERE e.height = d.height
                          AND e.nft_id = d.nft_id AND e.replay_on_api = 0)
        ORDER BY d.height, d.nft_id
    """, (max(DIG_START_HEIGHT, first_height), tip, API_START_HEIGHT, API_START_HEIGHT)).fetchall()
    return send_rows(db, api, rows)


def send_rows(db, api, rows):
    checked_block = None
    confirmed_count = confirmed_ore = 0
    for row in rows:
        key = (row["height"], row["nft_id"])
        block_key = (row["height"], row["block_hash"])
        if block_key != checked_block:
            if block_hash_at(api, row["height"]) != row["block_hash"]:
                raise ChainChanged("Pending block {} changed".format(row["height"]))
            checked_block = block_key
        # Leave the row eligible if the worker stops while waiting to send it.
        wait_before_submit()
        use_form = row["height"] < API_START_HEIGHT
        attempt_column = "form_attempted" if use_form else "api_attempted"
        with db:
            db.execute("UPDATE digs SET status = 'sending', {} = 1 WHERE height = ? AND nft_id = ?"
                       .format(attempt_column), key)
        if row["status"] != "pending":
            logging.info("Block %s #%s: resubmitting legacy %s dig via %s", key[0], key[1], row["status"],
                         "Google Forms" if use_form else "API")
        try:
            confirmed, detail = submit_find(row)
            status = "submitted" if confirmed else "unknown"
        except Exception as exc:
            # Transmission may already have happened, including when reading/parsing the reply fails.
            status, detail = "unknown", str(exc)
        with db:
            db.execute("UPDATE digs SET status = ?, detail = ? WHERE height = ? AND nft_id = ?",
                       (status, detail) + key)
        logging.log(logging.INFO if status == "submitted" else logging.WARNING,
                    "Block %s #%s %s ore: %s (%s)", key[0], key[1], row["ore"], status, detail)
        if status == "submitted":
            confirmed_count += 1
            confirmed_ore += row["ore"]
    return confirmed_count, confirmed_ore


def queue_missing_history(db, api, tip, tip_block, ceiling, mode):
    if ceiling < DIG_START_HEIGHT:
        return 0
    # The synced database preserves an explicit holding height even if the fourth
    # column is later omitted. Without one, assume holdings began by the first digging block.
    eligible = [(number, species, wallet, max(DIG_START_HEIGHT, held_since or DIG_START_HEIGHT))
                for number, species, wallet, held_since in db.execute(
                    "SELECT nft_id, species, wallet, held_since FROM nfts "
                    "WHERE held_since IS NULL OR held_since <= ? ORDER BY nft_id", (ceiling,))]
    if not eligible:
        return 0
    first = min(row[3] for row in eligible)
    recorded = recorded_pairs(db, first, ceiling)
    status = "pending" if mode == "live" else "preview"
    count = 0
    for height in range(first, ceiling + 1):
        candidates = [row for row in eligible if row[3] <= height and (height, row[0]) not in recorded]
        if not candidates:
            continue
        block_hash, _, block_day = tip_block if height == tip else read_block(api, height)
        rows = []
        for number, species, wallet, _ in candidates:
            vein, ore = calculate(block_hash, species)
            rows.append((height, number, block_hash, species, vein, ore, block_day, status, wallet))
        with db:
            db.executemany("INSERT INTO digs (height,nft_id,block_hash,species,vein,ore,block_day,status,wallet) "
                           "VALUES (?,?,?,?,?,?,?,?,?)", rows)
        count += len(rows)
        logging.info("Backfill block %s: %s missing digs, %s ore calculated", height, len(rows),
                     sum(row[5] for row in rows))
    return count


def poll(db, mode, nfts, startup=False, external=None, live_from=None, tip_snapshot=None):
    api, tip, tip_block = tip_snapshot if tip_snapshot is not None else chain_tip()
    sync_nfts(db, mode, nfts, tip)
    if external is not None:
        register_external_digs(db, external)
    start, last_hash = db.execute("SELECT next_height, last_hash FROM state").fetchone()
    if last_hash and tip == start - 1 and tip_block[0] != last_hash:
        raise ChainChanged("Tracked tip {} changed".format(tip))
    first_height = max(DIG_START_HEIGHT, live_from or 0)
    if start < first_height:
        if tip < first_height - 1:
            return
        anchor = tip_block[0] if tip == first_height - 1 else block_hash_at(api, first_height - 1)
        with db:
            db.execute("UPDATE state SET next_height = ?, last_hash = ? WHERE id = 1", (first_height, anchor))
        logging.info("Skipping blocks %s through %s before start height %s", start, first_height - 1, first_height)
        start = first_height
    elif startup and nfts and last_hash and tip > start - 1 and block_hash_at(api, start - 1) != last_hash:
        raise ChainChanged("Tracked chain changed; review it before backfilling")
    if startup:
        count = queue_missing_history(db, api, tip, tip_block, min(tip, start - 1), mode)
        logging.info("Startup backfill from block %s: %s missing historical digs recorded before live cursor %s",
                     DIG_START_HEIGHT, count, start)
    for height in range(start, tip + 1):
        record_block(db, height, tip_block if height == tip else read_block(api, height), mode,
                     include_history=startup)
    if mode == "live":
        send_pending(db, api, tip, first_height=first_height)


def recorded_pairs(db, first, last):
    if db is None:
        return set()
    rows = {tuple(row) for row in db.execute("SELECT height,nft_id FROM digs WHERE height BETWEEN ? AND ?",
                                              (first, last))}
    # A read-only preview can see the old schema. Its external entries at the cutover
    # and later were recorded before the API migration.
    external_columns = {row[1] for row in db.execute("PRAGMA table_info(external_digs)")}
    if "replay_on_api" in external_columns:
        rows.update(tuple(row) for row in db.execute(
            "SELECT height,nft_id FROM external_digs WHERE height BETWEEN ? AND ? AND replay_on_api = 0",
            (first, last)))
    elif external_columns:
        rows.update(tuple(row) for row in db.execute(
            "SELECT height,nft_id FROM external_digs WHERE height BETWEEN ? AND ?",
            (first, min(last, API_START_HEIGHT - 1))))
    return rows


def plan_backfill(db, nfts, first, last, nft_id, external=()):
    if not 1 <= first <= last or last - first + 1 > BACKFILL_LIMIT:
        raise ValueError("Backfill needs an inclusive range of 1 to {} positive block heights".format(BACKFILL_LIMIT))
    first = max(first, DIG_START_HEIGHT)
    if first > last:
        return None, []
    if nft_id is not None and nft_id not in nfts:
        raise ValueError("NFT #{} is not in the NFT list".format(nft_id))
    eligible = []
    for number, (species, wallet, held_since) in sorted(nfts.items()):
        if nft_id is not None and nft_id != number:
            continue
        if held_since is None:
            logging.warning("Backfill skips #%s: provide a verified held_since in column 4", number)
        else:
            eligible.append((number, species, wallet, held_since))
    if not eligible:
        return None, []

    api, tip, tip_block = chain_tip()
    state = validate_state(db, "live") if db is not None else None
    ceiling = tip if state is None else min(tip, state["next_height"] - 1)
    if last > ceiling:
        raise ValueError("Backfill end {} exceeds {}; let the live worker process newer blocks".format(last, ceiling))
    if state is not None and state["last_hash"] and (
            block_hash_at(api, state["next_height"] - 1) != state["last_hash"]):
        raise ChainChanged("Tracked chain changed; review it before backfilling")

    recorded = recorded_pairs(db, first, last)
    recorded.update(external)
    rows = []
    skipped = 0
    for height in range(first, last + 1):
        candidates = []
        for number, species, wallet, held_since in eligible:
            if height >= held_since:
                if (height, number) in recorded:
                    skipped += 1
                else:
                    candidates.append((number, species, wallet))
        if not candidates:
            continue
        block_hash, _, block_day = tip_block if height == tip else read_block(api, height)
        if state is not None and height == state["next_height"] - 1 and state["last_hash"] not in (None, block_hash):
            raise ChainChanged("Backfill block {} no longer matches the tracked chain".format(height))
        for number, species, wallet in candidates:
            vein, ore = calculate(block_hash, species)
            rows.append((height, number, block_hash, species, vein, ore, block_day, wallet))
    logging.info("Backfill skipped %s block/NFT pairs already in the live database (any status)", skipped)
    return api, rows


def run_backfill(db_path, nfts_path, first, last, nft_id=None, submit=False):
    nfts = read_nfts(nfts_path)
    external_path = nfts_path.with_name(EXTERNAL_FILENAME)
    external = read_external_digs(external_path) if external_path.exists() else set()
    if submit:
        if not db_path.is_file():
            raise ValueError("Backfill submission requires the existing live database; run the live worker first")
        with writer(db_path) as db:
            if validate_state(db, "live") is None:
                raise ValueError("Run the live worker before submitting a backfill")
            register_external_digs(db, external)
            api, rows = plan_backfill(db, nfts, first, last, nft_id)
            if not rows:
                logging.info("No eligible unrecorded digs to submit")
                return
            # Only queue already-registered NFTs so the live worker can cancel pending rows
            # if the NFT is removed or transferred. Do not mutate the live NFT list or cursor.
            registered = {row["nft_id"]: (row["species"], row["wallet"]) for row in db.execute("SELECT * FROM nfts")}
            for number in sorted({row[1] for row in rows}):
                if registered.get(number) != nfts[number][:2]:
                    raise ValueError("NFT #{} is not registered with this species/wallet; run the live worker first"
                                     .format(number))
            pending = []
            with db:
                for row in rows:
                    cursor = db.execute(
                        "INSERT INTO digs (height,nft_id,block_hash,species,vein,ore,block_day,wallet,status) "
                        "VALUES (?,?,?,?,?,?,?,?,'pending')", row)
                    pending.append(db.execute("SELECT * FROM digs WHERE rowid = ?", (cursor.lastrowid,)).fetchone())
            confirmed, ore = send_rows(db, api, pending)
            logging.info("Backfill: %s/%s submission receipts confirmed, %s ore with receipts, %s unknown",
                         confirmed, len(rows), ore, len(rows) - confirmed)
        return

    if db_path.is_file():
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            _, rows = plan_backfill(db, nfts, first, last, nft_id, external)
    else:
        # A preview can calculate without local history, but cannot identify previously sent digs.
        logging.warning("No live database found: preview cannot check local submission history")
        _, rows = plan_backfill(None, nfts, first, last, nft_id, external)
    for height, number, _, species, vein, ore, _, _ in rows:
        print("Block {} #{} {} / vein {}: {} ore".format(height, number, species, vein, ore))
    print("Backfill preview: {} digs, {} ore; nothing submitted".format(len(rows), sum(row[5] for row in rows)))


def totals(db, day):
    return db.execute("SELECT status, COUNT(*), SUM(ore) FROM digs WHERE block_day = ? "
                      "GROUP BY status ORDER BY status", (day,)).fetchall()


def report(db_path, day):
    # URI mode=ro avoids creating a database or taking the worker lock.
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        print("{} Asia/Shanghai — {}".format(day, db_path.name))
        rows = totals(db, day)
        for status, count, ore in rows:
            print("{}: {} digs, {} ore".format(status, count, ore))
        if not rows:
            print("No digs recorded for this date.")
        for height, nft_id, detail in db.execute(
                "SELECT height, nft_id, detail FROM digs WHERE block_day = ? AND status = 'unknown' "
                "ORDER BY height, nft_id", (day,)):
            print("Needs review: block {} #{} ({})".format(height, nft_id, detail))


def run_worker(db_path, nfts_path, mode, interval, once=False, auto_backfill=True):
    last_day = datetime.now(SHANGHAI).date()
    startup = auto_backfill
    live_from = None
    logging.info("%s mode; NFT list: %s; database: %s; poll interval: %ss; startup backfill: %s",
                 mode, nfts_path, db_path, interval, "on" if auto_backfill else "off")
    while True:
        try:
            with writer(db_path) as db:
                validate_state(db, mode)
                recover_sending(db)
                while True:
                    try:
                        nfts = read_nfts(nfts_path)
                        tip_snapshot = None
                        if not auto_backfill and live_from is None:
                            tip_snapshot = chain_tip()
                            live_from = tip_snapshot[1] + 1
                            logging.info("Backfill disabled; only processing block %s and later", live_from)
                        poll(db, mode, nfts, startup=startup, live_from=live_from, tip_snapshot=tip_snapshot)
                        startup = False
                        today = datetime.now(SHANGHAI).date()
                        while last_day < today:
                            day = last_day.isoformat()
                            summary = "; ".join("{}: {} digs, {} ore".format(*row) for row in totals(db, day))
                            logging.info("%s Asia/Shanghai: %s", day, summary or "No digs recorded")
                            last_day += timedelta(days=1)
                        if once:
                            return 0
                    except sqlite3.Error:
                        # Close the failing connection. Reopening also quarantines any in-flight POST.
                        raise
                    except ChainChanged as exc:
                        logging.warning("Poll paused: %s; keeping the cursor and retrying next round. "
                                        "Review the chain if this persists.", exc)
                    except NETWORK_ERRORS as exc:
                        logging.warning("Poll incomplete: %s", exc)
                    except Exception:
                        logging.exception("Unexpected error; skipping this poll")
                    if once:
                        return 1
                    time.sleep(interval)
        except (sqlite3.Error, OSError) as exc:
            logging.warning("Database unavailable: %s; will reopen on the next round", exc)
            if once:
                return 1
            time.sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nfts", type=Path, default=ROOT / "nfts.txt")
    parser.add_argument("--db", type=Path, help="SQLite path; live and preview use separate files by default")
    parser.add_argument("--submit", action="store_true", help="enable live submissions via Google Forms or the Satlings API")
    parser.add_argument("--once", action="store_true", help="run one poll and exit")
    parser.add_argument("--interval", type=int, default=60, help="seconds between polls (default 60)")
    parser.add_argument("--report", nargs="?", const="today", metavar="YYYY-MM-DD", help="read daily totals and exit")
    backfill = parser.add_mutually_exclusive_group()
    backfill.add_argument("--backfill", nargs=2, type=int, metavar=("START", "END"),
                          help="preview an inclusive historical range; --submit actually sends it")
    backfill.add_argument("--auto-backfill", dest="auto_backfill", action="store_true", default=None,
                          help="scan for missing historical digs on startup (default)")
    backfill.add_argument("--no-backfill", dest="auto_backfill", action="store_false",
                          help="only send digs for blocks after the startup tip")
    parser.add_argument("--nft", type=int, metavar="ID", help="only backfill this NFT")
    args = parser.parse_args(argv)
    if args.interval < 1:
        parser.error("--interval must be at least 1 second")
    if args.backfill is not None and (args.report or args.once):
        parser.error("--backfill cannot be combined with --report or --once")
    if args.report and args.auto_backfill is not None:
        parser.error("--report cannot be combined with --auto-backfill or --no-backfill")
    if args.nft is not None and args.backfill is None:
        parser.error("--nft requires --backfill")
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    mode = "live" if args.submit else "preview"
    db_path = args.db or ROOT / ("satlings-{}.sqlite3".format(mode))
    try:
        if args.backfill is not None:
            live_path = args.db or ROOT / "satlings-live.sqlite3"
            run_backfill(live_path, args.nfts, *args.backfill, nft_id=args.nft, submit=args.submit)
            return 0
        if args.report:
            day = (datetime.now(SHANGHAI).date().isoformat() if args.report == "today"
                   else datetime.strptime(args.report, "%Y-%m-%d").date().isoformat())
            report(db_path, day)
            return 0
        return run_worker(db_path, args.nfts, mode, args.interval, args.once,
                          auto_backfill=args.auto_backfill is not False)
    except KeyboardInterrupt:
        logging.info("Stopped")
        return 0
    except NETWORK_ERRORS + (sqlite3.Error, ChainChanged) as exc:
        logging.error("%s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
