"""Bridge eBay saved-search alert emails into ntfy pushes.

Polls Gmail via IMAP - read-only (BODY.PEEK + readonly mailbox select, so
nothing ever gets marked as read or otherwise modified) - for recent emails
from eBay, matches subject/body against the same GPU candidate keyword list
used by reddit_watch.py, and forwards new ones to ntfy so eBay + Reddit
alerts land in one place on your phone.

Setup:
1. Turn on 2-Step Verification: https://myaccount.google.com/security
2. Create an App Password: https://myaccount.google.com/apppasswords
3. Add "gmail_address" and "gmail_app_password" to config.json
4. python email_watch.py check
"""
import email
import imaplib
import re
from datetime import datetime, timedelta
from email.header import decode_header
from pathlib import Path

from gpu_tracker import load_candidates, load_config, send_ntfy

BASE_DIR = Path(__file__).parent
SEEN_IDS_PATH = BASE_DIR / "data" / "email_seen_ids.txt"
LOOKBACK_DAYS = 3

BRAND_STRIP = {"nvidia", "tesla", "quadro", "instinct", "grid", "pro", "amd", "arc", "geforce"}
DROP_TOKENS = {"+", "adapter", "baseboard"}


def keyword_for(card):
    name = re.sub(r"\(.*?\)", "", card)
    name = re.sub(r"\b\d+\s?GB\b", "", name, flags=re.IGNORECASE)
    name = re.sub(r"\b(PCIe|SXM2|SXM3|NVLink)\b", "", name, flags=re.IGNORECASE)
    tokens = [t for t in name.split() if t.lower() not in DROP_TOKENS]
    stripped = []
    while tokens and tokens[0].lower() in BRAND_STRIP:
        stripped.append(tokens.pop(0))
    keyword = " ".join(tokens).strip()
    if len(keyword.replace(" ", "")) <= 3 and stripped:
        keyword = f"{stripped[0]} {keyword}"
    return keyword


def decode_mime_str(raw):
    if not raw:
        return ""
    parts = decode_header(raw)
    return "".join(
        text.decode(charset or "utf-8", errors="ignore") if isinstance(text, bytes) else text
        for text, charset in parts
    )


def build_keyword_index():
    _, rows = load_candidates()
    return {keyword_for(card).lower(): card for card, _ in rows}


def load_seen_ids():
    if not SEEN_IDS_PATH.exists():
        return set()
    return set(SEEN_IDS_PATH.read_text().splitlines())


def save_seen_id(message_id):
    with SEEN_IDS_PATH.open("a") as f:
        f.write(message_id + "\n")


def get_text_body(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
        return ""
    payload = msg.get_payload(decode=True)
    return payload.decode(msg.get_content_charset() or "utf-8", errors="ignore") if payload else ""


def cmd_check(args):
    config = load_config()
    address = config.get("gmail_address")
    app_password = config.get("gmail_app_password")
    ntfy_topic = config.get("ntfy_topic")
    if not address or not app_password:
        raise SystemExit("Missing gmail_address / gmail_app_password in config.json")
    if not ntfy_topic:
        raise SystemExit("Missing ntfy_topic in config.json")

    keyword_index = build_keyword_index()
    seen = load_seen_ids()
    since = (datetime.now() - timedelta(days=LOOKBACK_DAYS)).strftime("%d-%b-%Y")

    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    mail.login(address, app_password)
    mail.select("INBOX", readonly=True)

    _, data = mail.search(None, f'(FROM "ebay.com" SINCE {since})')
    ids = data[0].split() if data and data[0] else []

    new_matches = 0
    for num in ids:
        typ, msg_data = mail.fetch(num, "(BODY.PEEK[])")
        if typ != "OK" or not msg_data or not msg_data[0]:
            continue
        msg = email.message_from_bytes(msg_data[0][1])
        message_id = msg.get("Message-ID", f"seqnum-{num.decode()}")
        if message_id in seen:
            continue

        subject = decode_mime_str(msg.get("Subject", ""))
        body = get_text_body(msg)
        haystack = f"{subject} {body}".lower()

        matched_card = next((card for kw, card in keyword_index.items() if kw in haystack), None)

        # Forward if we matched a candidate keyword, or it looks like a saved-search
        # alert at all (eBay's exact wording may need tuning after seeing real examples)
        should_forward = args.calibrate or matched_card or "saved search" in haystack
        if should_forward:
            new_matches += 1
            title = f"eBay: {matched_card}" if matched_card else "eBay email (calibrating)"
            sender = decode_mime_str(msg.get("From", ""))
            send_ntfy(ntfy_topic, title, f"From: {sender}\nSubject: {subject or '(no subject)'}")

        save_seen_id(message_id)

    mail.logout()
    if new_matches == 0:
        print("No new matching eBay emails this run.")
    else:
        print(f"Forwarded {new_matches} new eBay alert(s) to ntfy.")


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Forward eBay saved-search emails to ntfy")
    sub = parser.add_subparsers(dest="command", required=True)
    p_check = sub.add_parser("check", help="Run one pass over recent eBay emails")
    p_check.add_argument(
        "--calibrate", action="store_true",
        help="Forward every eBay email regardless of keyword match, to help identify the real saved-search alert format"
    )
    p_check.set_defaults(func=cmd_check)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
