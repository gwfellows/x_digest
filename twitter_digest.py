#!/usr/bin/env python3
"""Twitter (X) digest tool.

Monitors a list of X/Twitter accounts via Nitter RSS, filters posts with
Claude, and emails a daily digest. All user-facing configuration lives in
plain-text files (accounts.txt, prompt.txt, config.env) — no code edits
needed to change behavior.

Classification runs via the Claude Code CLI in non-interactive mode
(`claude -p`), so it draws from your Claude subscription's usage limits
rather than a paid API key.

Durability: every tweet flows through a small SQLite queue
(fetched -> classified -> delivered). Work is committed after each step, so a
run interrupted by sleep simply resumes where it left off — nothing is ever
dropped or shown twice.
"""

import difflib
import html
import json
import os
import re
import shutil
import smtplib
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime

import feedparser
import requests

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv optional; fall back to os.environ
    load_dotenv = None

# --------------------------------------------------------------------------
# Paths & constants
# --------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.env")
ACCOUNTS_PATH = os.path.join(BASE_DIR, "accounts.txt")
PROMPT_PATH = os.path.join(BASE_DIR, "prompt.txt")
DB_PATH = os.path.join(BASE_DIR, "digest.db")  # durable queue + dedup memory

DEFAULT_CLAUDE_MODEL = "claude-sonnet-4-6"
CLAUDE_TIMEOUT_SECONDS = 240
CLASSIFY_BATCH_SIZE = 40  # tweets per Claude call (smaller = sharper + safer output)
REQUEST_SLEEP_SECONDS = 1.0
HTTP_TIMEOUT_SECONDS = 20

# Dedup: don't show the same item (or a reworded near-copy) twice.
DEDUP_DAYS = 7             # how long to remember shown items
DEDUP_SIMILARITY = 0.80    # 0-1; higher = stricter (fewer things treated as dups)
DEDUP_MIN_LEN = 50         # skip fuzzy matching on very short texts (false-match risk)

# Runtime budget: cap awake fetch time so a slow/interrupted run ends itself
# and emails what it has, instead of lingering and blocking the next run.
RUN_BUDGET_SECONDS = 1800   # 30 minutes

# Delivery (design B): wait until the queue is fully classified before sending
# one clean digest, EXCEPT flush KEEPs that have waited this long regardless,
# so nothing ever sits undelivered forever.
DELIVER_FLUSH_HOURS = 36


def log(msg):
    """Timestamped log line to stdout (captured by cron redirect)."""
    print(f"[{datetime.now().isoformat(timespec='seconds')}] {msg}", flush=True)


# --------------------------------------------------------------------------
# Startup / config loading
# --------------------------------------------------------------------------
def load_config():
    """Load config.env into os.environ and return a settings dict."""
    if load_dotenv is not None and os.path.exists(CONFIG_PATH):
        load_dotenv(CONFIG_PATH)
    elif os.path.exists(CONFIG_PATH):
        # Minimal .env parser fallback if python-dotenv isn't installed.
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())

    def get(key, default=None, required=False):
        val = os.environ.get(key, default)
        if required and not val:
            log(f"FATAL: required config '{key}' is missing")
            sys.exit(1)
        return val

    cfg = {
        "claude_bin": get("CLAUDE_BIN", "claude"),
        "claude_model": get("CLAUDE_MODEL", DEFAULT_CLAUDE_MODEL) or DEFAULT_CLAUDE_MODEL,
        "nitter_base": get("NITTER_BASE", "https://nitter.net").rstrip("/"),
        "lookback_hours": float(get("LOOKBACK_HOURS", "25")),
        "dedup_days": int(get("DEDUP_DAYS", str(DEDUP_DAYS))),
        "dedup_similarity": float(get("DEDUP_SIMILARITY", str(DEDUP_SIMILARITY))),
        "email_to": get("EMAIL_TO", required=True),
        "smtp_host": get("SMTP_HOST", required=True),
        "smtp_port": int(get("SMTP_PORT", "587")),
        "smtp_user": get("SMTP_USER", required=True),
        "smtp_pass": get("SMTP_PASS", required=True),
    }
    return cfg


def read_accounts():
    """Parse accounts.txt: one handle per line, skip blanks and # comments."""
    if not os.path.exists(ACCOUNTS_PATH):
        log(f"FATAL: {ACCOUNTS_PATH} not found")
        sys.exit(1)
    accounts = []
    with open(ACCOUNTS_PATH, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            accounts.append(line.lstrip("@"))
    return accounts


def read_prompt():
    """Read prompt.txt verbatim as the Claude system prompt."""
    if not os.path.exists(PROMPT_PATH):
        log(f"FATAL: {PROMPT_PATH} not found")
        sys.exit(1)
    with open(PROMPT_PATH, encoding="utf-8") as fh:
        return fh.read().strip()


# --------------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------------
_TAG_RE = re.compile(r"<[^>]+>")


def strip_html(text):
    """Remove HTML tags and unescape entities."""
    if not text:
        return ""
    return html.unescape(_TAG_RE.sub("", text)).strip()


def entry_datetime(entry):
    """Return a timezone-aware datetime for an RSS entry, or None."""
    for attr in ("published", "updated"):
        value = entry.get(attr)
        if value:
            try:
                dt = parsedate_to_datetime(value)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except (TypeError, ValueError):
                pass
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        return datetime(*parsed[:6], tzinfo=timezone.utc)
    return None


def fetch_account(account, cfg, cutoff):
    """Fetch and return recent tweets for one account. Never raises."""
    url = f"{cfg['nitter_base']}/{account}/rss"
    tweets = []
    try:
        # Fetch via requests so we get a hard timeout — feedparser.parse(url)
        # has no timeout and can hang the entire run on a dead Nitter feed.
        resp = requests.get(
            url,
            headers={"User-Agent": "twitter-digest/1.0"},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
        if feed.bozo and not feed.entries:
            log(f"  {account}: feed error ({feed.bozo_exception}) — skipping")
            return tweets
        for entry in feed.entries:
            dt = entry_datetime(entry)
            if dt is None or dt < cutoff:
                continue
            text = strip_html(entry.get("title") or entry.get("summary") or "")
            link = entry.get("link", "")
            tweets.append(
                {
                    "account": account,
                    "text": text,
                    "link": link,
                    "dt": dt,
                    "sid": status_id(link),  # stable cross-day dedup key
                }
            )
        log(f"  {account}: {len(tweets)} tweet(s) within window")
    except Exception as exc:  # noqa: BLE001 — must not crash the run
        log(f"  {account}: fetch failed ({exc}) — skipping")
    return tweets


def fetch_all(accounts, cfg):
    """Fetch every account, sleeping between requests. Returns flat list."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=cfg["lookback_hours"])
    log(f"Fetching {len(accounts)} account(s); cutoff = {cutoff.isoformat()}")
    started = time.monotonic()  # monotonic pauses during sleep -> bounds AWAKE time
    all_tweets = []
    for i, account in enumerate(accounts):
        if time.monotonic() - started > RUN_BUDGET_SECONDS:
            log(f"Runtime budget hit after {i} account(s) — proceeding with "
                f"{len(all_tweets)} tweet(s) so far")
            break
        all_tweets.extend(fetch_account(account, cfg, cutoff))
        if i < len(accounts) - 1:
            time.sleep(REQUEST_SLEEP_SECONDS)
    # Assign stable ids after collection.
    for idx, tweet in enumerate(all_tweets):
        tweet["id"] = str(idx)
    log(f"Fetched {len(all_tweets)} tweet(s) total")
    return all_tweets


# --------------------------------------------------------------------------
# Classify
# --------------------------------------------------------------------------
def classify_pending(conn, prompt, cfg):
    """Classify all pending rows in batches, committing after each batch.

    Each tweet is decided (KEEP/SKIP) and written to the store before moving
    on, so a batch that fails (timeout/crash/parse) simply leaves its tweets
    pending to be retried on a later run — nothing is dropped, nothing is
    classified twice. Raises only if the claude CLI is missing entirely.
    Returns (n_decided_this_run, n_still_pending).
    """
    if shutil.which(cfg["claude_bin"]) is None:
        raise RuntimeError(
            f"'{cfg['claude_bin']}' not found on PATH. Install Claude Code and "
            "log in with your subscription (or set CLAUDE_BIN in config.env)."
        )

    rows = pending_rows(conn)
    if not rows:
        log("Classify: nothing pending")
        return 0, 0

    batches = [
        rows[i : i + CLASSIFY_BATCH_SIZE]
        for i in range(0, len(rows), CLASSIFY_BATCH_SIZE)
    ]
    log(f"Classify: {len(rows)} pending in {len(batches)} batch(es)")
    n_decided = 0
    for n, batch in enumerate(batches, start=1):
        items = [
            {"id": r["sid"], "account": r["account"], "text": r["text"]}
            for r in batch
        ]
        decisions = classify_batch(items, prompt, cfg)
        if decisions is None:
            log(f"  batch {n}/{len(batches)}: failed — left pending for next run")
            continue
        batch_sids = {r["sid"] for r in batch}
        sid_account = {r["sid"]: r["account"] for r in batch}
        results = []  # (decision, reason, cta, sid)
        keeps_by_account = {}
        for d in decisions:
            if not isinstance(d, dict):
                continue
            sid = str(d.get("id"))
            if sid not in batch_sids:
                continue
            decision = "KEEP" if str(d.get("decision", "")).upper() == "KEEP" else "SKIP"
            results.append(
                (decision, d.get("reason", "") or "",
                 (d.get("call_to_action") or "").strip(), sid)
            )
            if decision == "KEEP":
                acct = sid_account[sid]
                keeps_by_account[acct] = keeps_by_account.get(acct, 0) + 1
        mark_classified(conn, results)
        bump_account_keeps(conn, keeps_by_account)
        conn.commit()  # checkpoint: these tweets are now durably decided
        n_decided += len(results)
        n_keep = sum(1 for r in results if r[0] == "KEEP")
        log(f"  batch {n}/{len(batches)}: {len(batch)} in, {len(results)} decided "
            f"({n_keep} keep)")

    remaining = count_pending(conn)
    log(f"Classify: {n_decided} decided this run, {remaining} still pending")
    return n_decided, remaining


def classify_batch(batch, prompt, cfg):
    """Classify one batch of tweets. Returns a decisions list or None."""
    payload = [
        {"id": t["id"], "account": t["account"], "text": t["text"]} for t in batch
    ]
    full_prompt = (
        prompt
        + "\n\nClassify each tweet in this JSON array and return only the JSON "
        "array of decisions described above:\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    cmd = [cfg["claude_bin"], "-p", "--model", cfg["claude_model"]]
    try:
        proc = subprocess.run(
            cmd,
            input=full_prompt,
            capture_output=True,
            text=True,
            timeout=CLAUDE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        # Usually the laptop slept mid-call and the API connection died.
        # Skip this batch instead of aborting the whole run.
        log(f"  claude timed out after {CLAUDE_TIMEOUT_SECONDS}s — skipping batch")
        return None
    except Exception as exc:  # noqa: BLE001
        log(f"  claude call failed ({exc}) — skipping batch")
        return None
    if proc.returncode != 0:
        log(f"  claude exited {proc.returncode}: {proc.stderr.strip()[:300]}")
        return None
    return parse_decisions(proc.stdout.strip())


def parse_decisions(raw):
    """Parse a JSON array out of Claude's response. Returns list or None."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    # Salvage: grab the outermost [ ... ] block.
    start = raw.find("[")
    end = raw.rfind("]")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            return None
    return None


# --------------------------------------------------------------------------
# Dedup
# --------------------------------------------------------------------------
_STATUS_RE = re.compile(r"/status/(\d+)")


def status_id(link):
    """Extract the numeric tweet/status id from a Nitter link.

    The status id is stable across days and Nitter instances, so it's the
    right key for "have I already shown this exact post?". Falls back to the
    full link if no id is found.
    """
    m = _STATUS_RE.search(link or "")
    return m.group(1) if m else (link or "")


def normalize_text(text):
    """Lowercase, drop URLs / 'RT by @x:' prefixes / handles / punctuation,
    collapse whitespace — so reworded copies compare as similar."""
    t = (text or "").lower()
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"^rt by @\w+:\s*", " ", t)
    t = re.sub(r"@\w+", " ", t)
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _token_jaccard(a_tokens, b_tokens):
    """Word-set overlap — robust to reordering and small wording changes."""
    if not a_tokens or not b_tokens:
        return 0.0
    inter = len(a_tokens & b_tokens)
    return inter / len(a_tokens | b_tokens)


def is_near_dup(text_norm, references, threshold):
    """True if text_norm is highly similar to any reference string.

    Blends a character-level ratio (catches near-verbatim repeats and RTs)
    with word-set overlap (catches reordered / lightly reworded copies). This
    is string-based: it reliably catches the same post reappearing, but won't
    catch a heavy human paraphrase of the same news — that would need an LLM.
    """
    if len(text_norm) < DEDUP_MIN_LEN:
        return False  # too short to fuzzy-match safely
    a_tokens = set(text_norm.split())
    for ref in references:
        if not ref:
            continue
        ratio = difflib.SequenceMatcher(None, text_norm, ref).ratio()
        jacc = _token_jaccard(a_tokens, set(ref.split()))
        if max(ratio, jacc) >= threshold:
            return True
    return False


# --------------------------------------------------------------------------
# Durable store (SQLite)
#
# One table, `tweets`, keyed by status id. status moves pending -> classified
# -> delivered. The store is also the dedup memory: a status id already present
# is an exact repeat; recent text_norms are compared for near-duplicates.
# --------------------------------------------------------------------------
def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # crash-safe, survives interruptions
    return conn


def db_init(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tweets (
            sid          TEXT PRIMARY KEY,
            account      TEXT NOT NULL,
            text         TEXT NOT NULL,
            link         TEXT,
            dt           TEXT,
            text_norm    TEXT,
            status       TEXT NOT NULL DEFAULT 'pending',
            decision     TEXT,
            reason       TEXT,
            cta          TEXT,
            first_seen   TEXT NOT NULL,
            delivered_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_status ON tweets(status);

        -- Long-term, per-account tallies. Survives pruning of the tweets
        -- table, so it accumulates over months for later "which accounts to
        -- cut?" analysis. tweets = distinct posts seen; keeps = how many the
        -- filter kept.
        CREATE TABLE IF NOT EXISTS account_stats (
            account    TEXT PRIMARY KEY,
            tweets     INTEGER NOT NULL DEFAULT 0,
            keeps      INTEGER NOT NULL DEFAULT 0,
            first_seen TEXT,
            last_seen  TEXT
        );
        """
    )
    conn.commit()


def bump_account_tweets(conn, counts):
    """counts: {account: n_new_posts}. Adds to the running per-account total."""
    now = datetime.now(timezone.utc).isoformat()
    for account, n in counts.items():
        conn.execute(
            "INSERT INTO account_stats (account, tweets, keeps, first_seen, last_seen) "
            "VALUES (?, ?, 0, ?, ?) "
            "ON CONFLICT(account) DO UPDATE SET "
            "  tweets = tweets + excluded.tweets, "
            "  last_seen = excluded.last_seen, "
            "  first_seen = COALESCE(first_seen, excluded.first_seen)",
            (account, n, now, now),
        )


def bump_account_keeps(conn, counts):
    """counts: {account: n_kept}. Adds to the running per-account keep total."""
    for account, n in counts.items():
        conn.execute(
            "UPDATE account_stats SET keeps = keeps + ? WHERE account = ?",
            (n, account),
        )


def db_prune(conn, cfg):
    """Drop finished rows (delivered, or classified-SKIP) older than the dedup
    window. Pending and undelivered KEEPs are never pruned — they're work."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=cfg["dedup_days"])).isoformat()
    cur = conn.execute(
        "DELETE FROM tweets WHERE first_seen < ? AND "
        "(status='delivered' OR (status='classified' AND decision='SKIP'))",
        (cutoff,),
    )
    conn.commit()
    if cur.rowcount:
        log(f"Pruned {cur.rowcount} old item(s) from the store")


def enqueue(conn, tweets, cfg):
    """Insert newly-seen tweets as 'pending'. Skips exact repeats (status id
    already stored) and reworded near-duplicates of recent items."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=cfg["dedup_days"])).isoformat()
    refs = [
        r["text_norm"]
        for r in conn.execute(
            "SELECT text_norm FROM tweets WHERE first_seen >= ?", (cutoff,)
        )
        if r["text_norm"]
    ]
    now_iso = datetime.now(timezone.utc).isoformat()
    n_new = n_exact = n_near = 0
    new_by_account = {}
    for t in tweets:
        sid = t["sid"]
        if conn.execute("SELECT 1 FROM tweets WHERE sid=?", (sid,)).fetchone():
            n_exact += 1
            continue
        tn = normalize_text(t["text"])
        if is_near_dup(tn, refs, cfg["dedup_similarity"]):
            n_near += 1
            continue
        dt_iso = t["dt"].isoformat() if t.get("dt") else None
        conn.execute(
            "INSERT INTO tweets (sid, account, text, link, dt, text_norm, "
            "status, first_seen) VALUES (?,?,?,?,?,?, 'pending', ?)",
            (sid, t["account"], t["text"], t.get("link", ""), dt_iso, tn, now_iso),
        )
        refs.append(tn)
        n_new += 1
        new_by_account[t["account"]] = new_by_account.get(t["account"], 0) + 1
    bump_account_tweets(conn, new_by_account)
    conn.commit()
    if n_exact or n_near:
        log(f"Dedup: skipped {n_exact} exact + {n_near} near-duplicate(s) at enqueue")
    log(f"Enqueued {n_new} new tweet(s)")
    return n_new


def pending_rows(conn):
    return conn.execute(
        "SELECT * FROM tweets WHERE status='pending' ORDER BY dt"
    ).fetchall()


def count_pending(conn):
    return conn.execute(
        "SELECT COUNT(*) AS c FROM tweets WHERE status='pending'"
    ).fetchone()["c"]


def mark_classified(conn, results):
    """results: list of (decision, reason, cta, sid). Caller commits."""
    conn.executemany(
        "UPDATE tweets SET status='classified', decision=?, reason=?, cta=? "
        "WHERE sid=?",
        results,
    )


def undelivered_keeps(conn):
    return conn.execute(
        "SELECT * FROM tweets WHERE status='classified' AND decision='KEEP' "
        "ORDER BY dt"
    ).fetchall()


def mark_delivered(conn, sids):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        "UPDATE tweets SET status='delivered', delivered_at=? WHERE sid=?",
        [(now_iso, s) for s in sids],
    )
    conn.commit()


def delivered_today(conn):
    """True if a digest has already been delivered on the current local day.

    Caps delivery at one email per day: extra scheduled runs still fetch and
    classify, but their keeps wait for tomorrow's first delivery rather than
    triggering a second email.
    """
    row = conn.execute(
        "SELECT delivered_at FROM tweets WHERE delivered_at IS NOT NULL "
        "ORDER BY delivered_at DESC LIMIT 1"
    ).fetchone()
    if not row or not row["delivered_at"]:
        return False
    last_local = datetime.fromisoformat(row["delivered_at"]).astimezone().date()
    return last_local == datetime.now().astimezone().date()


def row_to_item(row):
    """Turn a DB row into the dict shape build_digest_bodies expects."""
    dt = datetime.fromisoformat(row["dt"]) if row["dt"] else datetime.now(timezone.utc)
    return {
        "account": row["account"],
        "text": row["text"],
        "link": row["link"] or "",
        "dt": dt,
        "cta": row["cta"] or "",
        "reason": row["reason"] or "",
    }


# --------------------------------------------------------------------------
# Email
# --------------------------------------------------------------------------
def truncate(text, limit=280):
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def cta_line(tweet):
    """The headline action sentence — CTA if present, else a sensible fallback."""
    return tweet.get("cta") or tweet.get("reason") or truncate(tweet["text"], 140)


def build_digest_bodies(kept):
    """Return (html_body, text_body) as a scannable list of call-to-action links.

    Each item's action sentence is the clickable link; it points at the tweet's
    Nitter URL. A muted second line gives the handle, time, and a short snippet
    for context.
    """
    today = datetime.now().strftime("%a %b %-d, %Y")
    count = len(kept)

    # ---- HTML ----
    parts = [
        "<html><body style=\"font-family:-apple-system,Segoe UI,Helvetica,"
        "Arial,sans-serif;max-width:640px;margin:0 auto;color:#1a1a1a;\">",
        "<h2 style=\"margin-bottom:2px;\">Twitter Digest</h2>",
        f"<p style=\"color:#666;margin-top:0;\">{today} — {count} opportunit"
        f"{'y' if count == 1 else 'ies'}</p>",
        "<ol style=\"padding-left:18px;\">",
    ]
    for t in kept:
        ts = t["dt"].astimezone().strftime("%b %-d")
        action = html.escape(cta_line(t))
        link = html.escape(t["link"])
        snippet = html.escape(truncate(t["text"], 160))
        action_html = (
            f"<a href=\"{link}\" style=\"font-weight:600;text-decoration:none;"
            f"color:#0b5cad;\">{action}</a>" if link else
            f"<span style=\"font-weight:600;\">{action}</span>"
        )
        parts.append(
            "<li style=\"margin:0 0 14px 0;\">"
            f"{action_html}"
            f"<div style=\"font-size:12px;color:#888;margin-top:2px;\">"
            f"@{html.escape(t['account'])} · {ts}</div>"
            f"<div style=\"font-size:13px;color:#555;margin-top:2px;\">{snippet}</div>"
            "</li>"
        )
    parts.append("</ol>")
    parts.append(
        "<hr style=\"border:none;border-top:1px solid #eee;margin-top:24px;\">"
        "<p style=\"color:#999;font-size:12px;\">Sourced via Nitter RSS, "
        "filtered by Claude. Links open the original post.</p></body></html>"
    )
    html_body = "\n".join(parts)

    # ---- Plain text ----
    lines = [f"Twitter Digest — {today} — {count} opportunit"
             f"{'y' if count == 1 else 'ies'}", ""]
    for i, t in enumerate(kept, start=1):
        ts = t["dt"].astimezone().strftime("%b %-d")
        lines.append(f"{i}. {cta_line(t)}")
        lines.append(f"   @{t['account']} · {ts}")
        if t["link"]:
            lines.append(f"   {t['link']}")
        lines.append("")
    lines.append("Sourced via Nitter RSS, filtered by Claude.")
    text_body = "\n".join(lines)

    return html_body, text_body


def send_email(subject, html_body, text_body, cfg):
    """Send a multipart email via SMTP+STARTTLS. Returns True on success."""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = cfg["smtp_user"]
    msg["To"] = cfg["email_to"]
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    if html_body:
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    try:
        with smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"],
                          timeout=HTTP_TIMEOUT_SECONDS) as server:
            server.starttls()
            server.login(cfg["smtp_user"], cfg["smtp_pass"])
            server.sendmail(cfg["smtp_user"], [cfg["email_to"]], msg.as_string())
        log(f"Email sent: {subject!r}")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"SMTP failure ({exc}) — printing digest to stdout instead")
        print("\n" + "=" * 60)
        print(subject)
        print("=" * 60)
        print(text_body)
        return False


def send_notice(subject, message, cfg):
    """Send a plain short notice email (warnings/errors)."""
    send_email(subject, f"<p>{html.escape(message)}</p>", message, cfg)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def print_stats(conn):
    """Print the per-account tally: posts seen, kept, keep-rate, active dates.

    Sorted by volume so the noisiest low-yield accounts (lots of posts, few or
    no keeps) surface at a glance — the candidates to cut.
    """
    rows = conn.execute(
        "SELECT account, tweets, keeps, first_seen, last_seen "
        "FROM account_stats ORDER BY tweets DESC, account"
    ).fetchall()
    if not rows:
        print("No stats yet — run the digest at least once first.")
        return
    tot_t = sum(r["tweets"] for r in rows)
    tot_k = sum(r["keeps"] for r in rows)
    print(f"{'account':22} {'posts':>6} {'kept':>5} {'keep%':>6}  since")
    print("-" * 55)
    for r in rows:
        rate = (100 * r["keeps"] / r["tweets"]) if r["tweets"] else 0.0
        since = (r["first_seen"] or "")[:10]
        print(f"{r['account']:22} {r['tweets']:6} {r['keeps']:5} {rate:5.0f}%  {since}")
    print("-" * 55)
    overall = (100 * tot_k / tot_t) if tot_t else 0.0
    print(f"{'TOTAL':22} {tot_t:6} {tot_k:5} {overall:5.0f}%  ({len(rows)} accounts)")


def main():
    if "--stats" in sys.argv:
        conn = db_connect()
        db_init(conn)
        try:
            print_stats(conn)
        finally:
            conn.close()
        return

    cfg = load_config()
    accounts = read_accounts()
    prompt = read_prompt()
    date_label = datetime.now().strftime("%a %b %-d, %Y")

    conn = db_connect()
    db_init(conn)
    db_prune(conn, cfg)
    try:
        run_pipeline(conn, accounts, prompt, cfg, date_label)
    finally:
        conn.close()


def run_pipeline(conn, accounts, prompt, cfg, date_label):
    # 1. Fetch + durably enqueue. Dedup happens here.
    tweets = fetch_all(accounts, cfg)
    enqueue(conn, tweets, cfg)

    # Outage signal: nothing fetched AND no outstanding work in the queue.
    if not tweets and count_pending(conn) == 0 and not undelivered_keeps(conn):
        log("No tweets fetched and the queue is empty")
        send_notice(
            "Twitter Digest — nothing fetched",
            f"No tweets were fetched on {date_label} and the queue is empty. "
            f"The Nitter instance ({cfg['nitter_base']}) may be down — try "
            "swapping NITTER_BASE in config.env.",
            cfg,
        )
        return

    # 2. Classify all pending, checkpointing each batch. Failed batches stay
    #    pending and resume on the next run — nothing is dropped.
    try:
        _, remaining = classify_pending(conn, prompt, cfg)
    except Exception as exc:  # noqa: BLE001 — e.g. claude CLI missing
        log(f"Classification unavailable ({exc}) — pending kept for next run")
        send_notice(
            f"Twitter Digest — classification unavailable — {date_label}",
            f"Couldn't run Claude classification ({exc}). Pending tweets are "
            "saved in the queue and will be classified on the next run — "
            "nothing is lost. Check that the 'claude' CLI works and is logged in.",
            cfg,
        )
        return

    # 3. Deliver (design B): hold the digest until the queue is fully
    #    classified, so it arrives complete. A flush valve releases KEEPs that
    #    have waited too long, so nothing sits undelivered forever.
    keeps = undelivered_keeps(conn)
    if not keeps:
        log(f"Nothing to deliver ({remaining} still pending)")
        return

    # One email per day: if a digest already went out today, later runs hold
    # their keeps for tomorrow's first delivery instead of sending again.
    if delivered_today(conn):
        log(f"Already delivered today — holding {len(keeps)} keep(s) for tomorrow")
        return

    if remaining == 0:
        why = "queue fully classified"
    else:
        oldest = min(datetime.fromisoformat(r["first_seen"]) for r in keeps)
        age_h = (datetime.now(timezone.utc) - oldest).total_seconds() / 3600
        if age_h >= DELIVER_FLUSH_HOURS:
            why = f"flush valve, oldest KEEP {age_h:.0f}h old"
        else:
            log(f"Holding {len(keeps)} KEEP(s); {remaining} still pending — "
                "will deliver one clean digest once the queue drains")
            return

    items = [row_to_item(r) for r in keeps]
    subject = f"Twitter Digest — {len(items)} items — {date_label}"
    html_body, text_body = build_digest_bodies(items)
    log(f"Delivering {len(items)} item(s) ({why})")
    if send_email(subject, html_body, text_body, cfg):
        # Mark delivered only after a successful send, so a failed send retries.
        mark_delivered(conn, [r["sid"] for r in keeps])


if __name__ == "__main__":
    main()
