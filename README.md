# Twitter Digest

A lightweight daily digest tool. It monitors a configurable list of X/Twitter
accounts via Nitter RSS, filters posts with Claude, dedups against what you've
already seen, and emails you a summary each morning. All configuration lives in
plain-text files — no code editing required to change accounts or behavior.

## How it works

Every run is a durable pipeline backed by a small SQLite queue (`digest.db`).
Each tweet moves through `pending → classified → delivered`, and work is
committed after every step — so a run interrupted partway (e.g. the laptop
sleeps) just resumes where it left off on the next run. Nothing is dropped or
shown twice.

1. **Fetch + enqueue** — reads your accounts (`accounts.txt`), fetches each
   Nitter RSS feed (posts from the last `LOOKBACK_HOURS`), and inserts new ones
   into the queue as `pending`. Exact repeats and reworded near-duplicates are
   dropped here.
2. **Classify** — sends `pending` tweets to Claude (Sonnet by default) via the
   Claude Code CLI in batches, using your `prompt.txt`. Each batch's KEEP/SKIP
   decisions and one-line call-to-action are committed before moving on. A
   batch that fails (timeout/crash) stays `pending` and is retried next run.
3. **Deliver** — once the queue is fully classified, emails the kept posts as a
   scannable, numbered list of call-to-action links (each links to the original
   tweet). If some tweets are still `pending`, it holds the digest so it arrives
   complete (see [Durability & delivery](#durability--delivery) below).

## Claude access (no API key needed)

Classification runs through the Claude Code CLI (`claude -p`), so it uses your
**Claude subscription's usage limits** — you do **not** need an Anthropic API
key or prepaid credits. Each run makes a few small batched calls (40 tweets
each), which is negligible against your plan.

1. Install Claude Code: https://code.claude.com/docs
2. Log in once with your Pro/Max plan: run `claude` and follow the sign-in
   prompt (or `claude login`).
3. Confirm it's on your PATH: `claude --version`. If it lives somewhere
   cron/launchd can't see, set `CLAUDE_BIN` to its full path in `config.env`.

## Setup

```bash
python3 -m venv .venv                  # a venv avoids macOS's "externally-managed
source .venv/bin/activate              #   environment" pip error and pins one interpreter
pip install -r requirements.txt        # feedparser, python-dotenv, requests
cp config.env.example   config.env     # then edit with your values
cp accounts.example.txt accounts.txt   # then edit with the accounts you follow
cp prompt.example.txt   prompt.txt     # then tailor to yourself
```

(`sqlite3` is part of the Python standard library, so there's nothing else to
install.) The three working files (`config.env`, `accounts.txt`, `prompt.txt`)
are gitignored so your secrets and personal profile stay private. The committed
`*.example.*` files are templates for anyone cloning the repo.

- **`config.env`** — secrets and settings (see below).
- **`accounts.txt`** — one handle per line; `#` lines are comments; `@` optional.
- **`prompt.txt`** — free-form instructions defining what "interesting" means.
  The file's contents are used verbatim as Claude's system prompt.

### `config.env`

| Key | Meaning |
|---|---|
| `NITTER_BASE` | Nitter instance base URL (default `https://nitter.net`) |
| `LOOKBACK_HOURS` | How far back to include posts (default `25`) |
| `EMAIL_TO` | Recipient address |
| `SMTP_HOST` / `SMTP_PORT` | SMTP server (e.g. `smtp.gmail.com` / `587`) |
| `SMTP_USER` / `SMTP_PASS` | SMTP login. For Gmail, use an **App Password** |
| `CLAUDE_BIN` | Optional. Path to the `claude` CLI if not on PATH |
| `CLAUDE_MODEL` | Optional. Defaults to `claude-sonnet-4-6`. Use `claude-opus-4-8` for sharper judgment, or `haiku` to save usage |
| `DEDUP_DAYS` | Optional. How long to remember shown items (default `7`) |
| `DEDUP_SIMILARITY` | Optional. 0-1 near-duplicate strictness (default `0.80`); higher = fewer things treated as dups |

> Gmail: enable 2FA, then create an App Password at
> myaccount.google.com → Security → App passwords. Use that as `SMTP_PASS`.

## Test your email setup

Before relying on the digest, send one test email to confirm SMTP / your
Gmail App Password works:

```bash
python3 send_test_email.py        # with the venv active (or .venv/bin/python3)
```

You should receive a short "SMTP setup works" email. If it fails, the SMTP
error prints to the terminal.

### Getting a Gmail App Password

App Passwords require 2-Step Verification.

1. Turn on 2-Step Verification: myaccount.google.com → Security.
2. Visit myaccount.google.com/apppasswords
3. Name it (e.g. `twitter-digest`) and click **Create**.
4. Copy the 16-character code into `SMTP_PASS` (spaces optional). Use your full
   Gmail address as `SMTP_USER`.

Google revokes App Passwords when you change your account password — generate a
new one if that happens.

## Run

```bash
python3 twitter_digest.py         # with the venv active (or .venv/bin/python3)
```

## Scheduling

The script re-reads `accounts.txt`, `prompt.txt`, and `config.env` on every
run, so you never need to reload the scheduler after editing those — only after
changing the schedule itself.

### macOS (launchd — recommended for a laptop)

A laptop is usually asleep at 7am. launchd runs a missed job when the Mac next
wakes, and because the run is idempotent (durable queue + dedup) it's safe to
schedule **several times a day** — whichever run succeeds delivers the digest,
and the rest find nothing new and stay quiet. This is the fix for the common
case where a single run dies during the sleep→wake transition.

A ready-made template is included: **`com.example.twitterdigest.plist`**. Copy
it, replace every `/ABSOLUTE/PATH/TO/x_digest` (and `YOUR_USERNAME`) with your
real paths, then install it:

```bash
mkdir -p logs
cp com.example.twitterdigest.plist ~/Library/LaunchAgents/
launchctl load -w ~/Library/LaunchAgents/com.example.twitterdigest.plist
```

It already fires at 7am/10am/1pm. Use **absolute paths** (launchd has a minimal
environment), keep `ProgramArguments` pointed at `.venv/bin/python3`, and set
`CLAUDE_BIN` in `config.env` to the output of `which claude` so launchd can find
the CLI. After any plist edit, reload with `launchctl unload` then `load`.

### Linux / always-on machine (cron)

```cron
0 7 * * * cd /path/to/twitter_digest && .venv/bin/python3 twitter_digest.py >> logs/digest.log 2>&1
```

Create the log directory first: `mkdir -p logs`.

## Error handling

| Failure | Behavior |
|---|---|
| A Nitter feed is unreachable | Logs it, skips that account, continues |
| Nothing fetched and queue empty | Sends a "nothing fetched — check Nitter" email |
| A classify batch fails (timeout/crash) | Those tweets stay `pending` and are retried next run — never dropped |
| Claude CLI missing entirely | Sends a short notice; all pending work is kept for the next run |
| SMTP failure | Prints the digest to stdout; tweets stay undelivered and retry next run |
| Fetch runs long / interrupted | After `RUN_BUDGET_SECONDS` of awake time it stops fetching; already-queued work is unaffected |

If the digest stops arriving, the most common cause is the Nitter instance
being down. Swap `NITTER_BASE` in `config.env` to a working instance.

## Durability & delivery

Because the laptop is often asleep at 7am, runs frequently get interrupted
mid-classification. The SQLite queue (`digest.db`) makes that safe: a tweet is
only marked done once its step actually completes, so an interrupted run loses
nothing — the next run picks up the `pending` leftovers.

Delivery waits for completeness: the digest is sent only once the queue is
**fully classified**, so you get one clean email rather than a half-finished
one. If a run can't finish classifying today (e.g. you close the lid), the
stragglers carry into the next run and arrive in that digest — a little later,
never dropped. A safety valve (`DELIVER_FLUSH_HOURS`, default 36) releases any
KEEP that's waited too long, so nothing sits undelivered forever.

**At most one email per day.** The schedule fires several times (see Scheduling)
for reliability, but only the day's *first* successful run delivers. Later runs
still fetch and classify — so nothing is missed — but they hold their keeps for
the next day's first delivery instead of sending a second email. A normal day is
one digest; opportunities that appear after it simply lead the next day's.

## Deduplication

The queue is also the dedup memory (kept for `DEDUP_DAYS` days). Each tweet is
dropped at enqueue if it's an exact repeat (same status id — stable across days
and Nitter instances) or a reworded near-duplicate (RTs and light edits,
matched by text similarity). It does **not** catch a heavy human paraphrase of
the same news — that would need an LLM comparison. Delete `digest.db` to reset
everything. If nothing new survives, no email is sent (logged but quiet).

## Per-account stats

The database keeps a running per-account tally — how many distinct posts each
account has produced and how many the filter kept — in an `account_stats` table
that **survives pruning**, so it accumulates over months. Use it to spot
low-yield accounts worth cutting:

```bash
python3 twitter_digest.py --stats
```

```
account                 posts  kept  keep%  since
-------------------------------------------------------
IntEngineering            412     0    0%   2026-06-23
nasa                       88     1    1%   2026-06-23
80000hours                 14     9   64%   2026-06-23
...
```

Accounts with lots of posts and a near-zero keep rate are the noise; a low
volume but high keep rate is a keeper. (Counts are of *distinct* posts —
exact/near-duplicates are excluded, same as the digest.)

## Non-goals

No web UI, no protected-account support, no automatic Nitter fallback rotation,
no semantic/paraphrase-level deduplication.
