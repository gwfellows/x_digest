#!/usr/bin/env python3
"""Twitter (X) digest tool.

Monitors a list of X/Twitter accounts via Nitter RSS, filters posts with
Claude Haiku, and emails a daily digest. All user-facing configuration lives
in plain-text files (accounts.txt, prompt.txt, config.env) — no code edits
needed to change behavior.

Classification runs via the Claude Code CLI in non-interactive mode
(`claude -p`), so it draws from your Claude subscription's usage limits
rather than a paid API key.
"""

import difflib
import html
import json
import os
import re
import shutil
import smtplib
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
SEEN_PATH = os.path.join(BASE_DIR, "seen.json")  # dedup memory across runs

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
def classify(tweets, prompt, cfg):
    """Ask Claude which tweets to keep. Returns kept tweets with reasons.

    Runs the Claude Code CLI in non-interactive mode (`claude -p`), which uses
    your Claude subscription's usage limits — no API key required. Raises on
    failure so the caller can send a fallback email.
    """
    claude_bin = cfg["claude_bin"]
    if shutil.which(claude_bin) is None:
        raise RuntimeError(
            f"'{claude_bin}' not found on PATH. Install Claude Code and log in "
            "with your subscription (or set CLAUDE_BIN in config.env)."
        )

    # Classify in batches: smaller calls keep Claude focused and avoid output
    # truncation when there are hundreds of tweets.
    batches = [
        tweets[i : i + CLASSIFY_BATCH_SIZE]
        for i in range(0, len(tweets), CLASSIFY_BATCH_SIZE)
    ]
    keep_map = {}   # id -> {"reason", "cta"}
    batch_failures = 0
    for n, batch in enumerate(batches, start=1):
        decisions = classify_batch(batch, prompt, cfg)
        if decisions is None:
            batch_failures += 1
            log(f"  batch {n}/{len(batches)}: could not parse output — skipped")
            continue
        for d in decisions:
            if not isinstance(d, dict):
                continue
            if str(d.get("decision", "")).upper() == "KEEP":
                keep_map[str(d.get("id"))] = {
                    "reason": d.get("reason", "") or "kept",
                    "cta": (d.get("call_to_action") or "").strip(),
                }
        log(f"  batch {n}/{len(batches)}: {len(batch)} in, kept so far {len(keep_map)}")

    # If every batch failed to parse, raise so the caller sends a raw fallback.
    if batches and batch_failures == len(batches):
        raise RuntimeError("all classification batches failed to parse")

    kept = []
    for tweet in tweets:
        info = keep_map.get(tweet["id"])
        if info:
            tweet = dict(tweet)
            tweet["reason"] = info["reason"]
            tweet["cta"] = info["cta"]
            kept.append(tweet)
    log(f"Claude kept {len(kept)} of {len(tweets)} tweet(s)")
    return kept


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
    proc = subprocess.run(
        cmd,
        input=full_prompt,
        capture_output=True,
        text=True,
        timeout=CLAUDE_TIMEOUT_SECONDS,
    )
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


def load_seen(cfg):
    """Load and prune the seen-items store. Returns a list of records."""
    if not os.path.exists(SEEN_PATH):
        return []
    try:
        with open(SEEN_PATH, encoding="utf-8") as fh:
            records = json.load(fh)
    except (json.JSONDecodeError, OSError) as exc:
        log(f"WARN: could not read {SEEN_PATH} ({exc}) — starting fresh")
        return []
    cutoff = (datetime.now().date() - timedelta(days=cfg["dedup_days"])).isoformat()
    return [r for r in records if isinstance(r, dict) and r.get("date", "") >= cutoff]


def save_seen(records):
    """Persist the seen-items store (best effort)."""
    try:
        with open(SEEN_PATH, "w", encoding="utf-8") as fh:
            json.dump(records, fh, ensure_ascii=False, indent=0)
    except OSError as exc:
        log(f"WARN: could not write {SEEN_PATH} ({exc})")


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


def drop_exact_seen(tweets, seen):
    """Drop tweets whose status id was already shown (exact repeats from the
    overlapping lookback window). Done before classify to save Claude calls."""
    seen_ids = {r.get("id") for r in seen}
    fresh = [t for t in tweets if t["sid"] not in seen_ids]
    dropped = len(tweets) - len(fresh)
    if dropped:
        log(f"Dedup: dropped {dropped} exact repeat(s) already shown")
    return fresh


def dedup_near(kept, seen, cfg):
    """Drop reworded near-duplicates of items shown recently (or earlier in
    this same run).

    Returns (fresh_items, new_records); append new_records to the seen store
    only after the digest is successfully sent.
    """
    today = datetime.now().date().isoformat()
    refs = [r.get("text_norm", "") for r in seen]  # grows to catch within-run dups
    fresh, new_records = [], []
    n_near = 0
    for t in kept:
        tn = normalize_text(t["text"])
        if is_near_dup(tn, refs, cfg["dedup_similarity"]):
            n_near += 1
            continue
        fresh.append(t)
        refs.append(tn)
        new_records.append({"id": t["sid"], "text_norm": tn, "date": today})
    if n_near:
        log(f"Dedup: dropped {n_near} reworded near-duplicate(s)")
    return fresh, new_records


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
def main():
    cfg = load_config()
    accounts = read_accounts()
    prompt = read_prompt()
    date_label = datetime.now().strftime("%a %b %-d, %Y")

    seen = load_seen(cfg)
    tweets = fetch_all(accounts, cfg)

    # Nothing fetched: notify and exit.
    if not tweets:
        log("No tweets fetched across all accounts")
        send_notice(
            "Twitter Digest — nothing fetched",
            f"No tweets were fetched on {date_label}. The Nitter instance "
            f"({cfg['nitter_base']}) may be down — try swapping NITTER_BASE "
            "in config.env.",
            cfg,
        )
        return

    # Drop exact repeats already shown (before classify, to save Claude calls).
    tweets = drop_exact_seen(tweets, seen)
    if not tweets:
        log("Everything fetched was already shown — nothing new")
        return  # quiet: a heartbeat email here would just be noise

    # Classify; on API error, fall back to emailing raw tweets.
    try:
        kept = classify(tweets, prompt, cfg)
    except Exception as exc:  # noqa: BLE001
        log(f"Claude classification failed ({exc}) — sending raw fallback")
        html_body, text_body = build_digest_bodies(tweets)
        send_email(
            f"Twitter Digest (UNFILTERED) — {len(tweets)} items — {date_label}",
            html_body,
            text_body,
            cfg,
        )
        return

    # Drop reworded near-duplicates of recently shown items.
    kept, new_records = dedup_near(kept, seen, cfg)

    if not kept:
        log("Nothing new passed the filter")
        return  # quiet: nothing worth a notice

    subject = f"Twitter Digest — {len(kept)} items — {date_label}"
    html_body, text_body = build_digest_bodies(kept)
    if send_email(subject, html_body, text_body, cfg):
        # Only remember items once we've actually delivered them, so a failed
        # send doesn't silently suppress them next run.
        save_seen(seen + new_records)


if __name__ == "__main__":
    main()
