# Twitter Digest

A lightweight daily digest tool. It monitors a configurable list of X/Twitter
accounts via Nitter RSS, filters posts with Claude Haiku, and emails you a
summary each morning. All configuration lives in plain-text files — no code
editing required to change accounts or filtering behavior.

## How it works

1. Reads your account list (`accounts.txt`) and filter instructions (`prompt.txt`).
2. Fetches each account's Nitter RSS feed, keeping posts from the last
   `LOOKBACK_HOURS`.
3. Sends posts to Claude (Sonnet by default) via the Claude Code CLI, in
   batches; Claude returns a KEEP/SKIP decision plus a one-line call-to-action
   for each kept post, based on your prompt.
4. Emails the kept posts as a scannable, numbered list of call-to-action links
   — each action sentence links to the original tweet (with a plain-text
   fallback).

## Claude access (no API key needed)

Classification runs through the Claude Code CLI (`claude -p`), so it uses your
**Claude subscription's usage limits** — you do **not** need an Anthropic API
key or prepaid credits. One quick classification call per day is negligible
against your plan.

1. Install Claude Code: https://code.claude.com/docs
2. Log in once with your Pro/Max plan: run `claude` and follow the sign-in
   prompt (or `claude login`).
3. Confirm it's on your PATH: `claude --version`. If it lives somewhere cron
   can't see, set `CLAUDE_BIN` to its full path in `config.env`.

## Setup

```bash
pip install -r requirements.txt        # feedparser, python-dotenv, requests
cp config.env.example   config.env     # then edit with your values
cp accounts.example.txt accounts.txt   # then edit with the accounts you follow
cp prompt.example.txt   prompt.txt      # then tailor to yourself
```

The three working files (`config.env`, `accounts.txt`, `prompt.txt`) are
gitignored so your secrets and personal profile stay private. The committed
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

> Gmail: enable 2FA, then create an App Password at
> myaccount.google.com → Security → App passwords. Use that as `SMTP_PASS`.

## Test your email setup

Before relying on the digest, send one test email to confirm SMTP / your
Gmail App Password works:

```bash
python3 send_test_email.py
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
python3 twitter_digest.py
```

## Schedule (cron)

Run every morning at 7am on a Raspberry Pi or any always-on machine:

```cron
0 7 * * * cd /path/to/twitter_digest && python3 twitter_digest.py >> logs/digest.log 2>&1
```

Create the log directory first: `mkdir -p logs`.

## Error handling

| Failure | Behavior |
|---|---|
| A Nitter feed is unreachable | Logs it, skips that account, continues |
| All accounts fail | Sends a "nothing fetched — check Nitter" email |
| Claude CLI error / not found | Emails the raw, unfiltered tweets as a fallback |
| SMTP failure | Prints the digest to stdout (captured in the log) |
| Malformed Claude output | Logs it and treats all posts as SKIP |

If the digest stops arriving, the most common cause is the Nitter instance
being down. Swap `NITTER_BASE` in `config.env` to a working instance.

## Non-goals

No web UI, no database or tweet history, no cross-day deduplication (a post can
appear twice if it falls in two 25-hour windows), no protected-account support,
no automatic Nitter fallback rotation.
