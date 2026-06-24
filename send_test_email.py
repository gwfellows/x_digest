#!/usr/bin/env python3
"""Send a single test email to verify SMTP / Gmail App Password setup.

Usage:  python3 send_test_email.py
Reads the same config.env as the main script. Sends one short email to
EMAIL_TO so you can confirm delivery works before relying on the digest.
"""

from datetime import datetime

import twitter_digest as td


def main():
    cfg = td.load_config()
    now = datetime.now().strftime("%a %b %-d, %Y %-I:%M %p")
    ok = td.send_email(
        subject=f"Twitter Digest — test email — {now}",
        html_body=(
            "<p>✅ Your Twitter Digest SMTP setup works.</p>"
            f"<p style='color:#666'>Sent {now} from "
            f"{td.html.escape(cfg['smtp_user'])}.</p>"
        ),
        text_body=f"Your Twitter Digest SMTP setup works. Sent {now}.",
        cfg=cfg,
    )
    print("Test email sent." if ok else "Send failed — see the SMTP error above.")


if __name__ == "__main__":
    main()
