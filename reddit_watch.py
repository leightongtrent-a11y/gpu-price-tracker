"""Watch r/hardwareswap and r/homelabsales for listings matching GPU candidates
from gpu-candidates-r740xd-v2.xlsx, and push new matches to a phone via ntfy.

Uses Reddit's OAuth "script app" client-credentials grant (client_id + secret,
no username/password needed) in read-only mode - this only ever reads public
posts, well under the free tier's 100 requests/minute limit. Meant to be run
periodically (e.g. every 15-30 min via Task Scheduler), not continuously.

Setup:
1. Create a Reddit app at https://www.reddit.com/prefs/apps -> "create app"
   -> type "script" -> redirect uri can be anything, e.g. http://localhost:8080
2. Copy config.json.example to config.json and fill in client_id / client_secret
   (the "personal use script" string under the app name, and the "secret" field)
3. python reddit_watch.py check
"""
import json
import re
import sys
from pathlib import Path

import praw

from gpu_tracker import load_candidates

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.json"
SEEN_IDS_PATH = BASE_DIR / "data" / "reddit_seen_ids.txt"
SUBREDDITS = "hardwareswap+homelabsales"

BRAND_STRIP = {"nvidia", "tesla", "quadro", "instinct", "grid", "pro", "amd", "arc", "geforce"}
DROP_TOKENS = {"+", "adapter", "baseboard"}
SKIP_TITLE_MARKERS = ("wtb", "want to buy", "iso", "looking for")  # buyer requests, not listings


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


def load_config():
    if not CONFIG_PATH.exists():
        sys.exit(
            f"Missing {CONFIG_PATH}. Copy config.json.example to config.json and fill in "
            "your Reddit app's client_id/client_secret (see the module docstring for setup steps)."
        )
    return json.loads(CONFIG_PATH.read_text())


def load_seen_ids():
    if not SEEN_IDS_PATH.exists():
        return set()
    return set(SEEN_IDS_PATH.read_text().splitlines())


def save_seen_id(post_id):
    with SEEN_IDS_PATH.open("a") as f:
        f.write(post_id + "\n")


def send_ntfy(topic, title, message, url=None):
    import urllib.request

    headers = {"Title": title.encode("utf-8")}
    if url:
        headers["Click"] = url
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}", data=message.encode("utf-8"), headers=headers, method="POST"
    )
    urllib.request.urlopen(req, timeout=10)


def build_keyword_index():
    _, rows = load_candidates()
    index = {}
    for card, _ in rows:
        index[keyword_for(card).lower()] = card
    return index


def cmd_check(args):
    config = load_config()
    reddit = praw.Reddit(
        client_id=config["client_id"],
        client_secret=config["client_secret"],
        user_agent=config.get("user_agent", "gpu-price-watcher (personal use script)"),
    )
    keyword_index = build_keyword_index()
    seen = load_seen_ids()
    ntfy_topic = config.get("ntfy_topic")

    subreddit = reddit.subreddit(SUBREDDITS)
    new_matches = 0
    for submission in subreddit.new(limit=args.limit):
        if submission.id in seen:
            continue
        title_lower = submission.title.lower()
        if any(marker in title_lower for marker in SKIP_TITLE_MARKERS):
            save_seen_id(submission.id)
            continue

        matched_card = None
        for keyword, card in keyword_index.items():
            if keyword in title_lower:
                matched_card = card
                break

        if matched_card:
            new_matches += 1
            link = f"https://reddit.com{submission.permalink}"
            print(f"[{submission.subreddit.display_name}] {matched_card}: {submission.title}\n  {link}")
            if ntfy_topic:
                send_ntfy(ntfy_topic, f"GPU listing: {matched_card}", submission.title, url=link)

        save_seen_id(submission.id)

    if new_matches == 0:
        print("No new matching listings this run.")


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Watch r/hardwareswap + r/homelabsales for GPU candidate listings")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Run one pass over the newest posts")
    p_check.add_argument("--limit", type=int, default=100, help="How many newest posts to scan per run")
    p_check.set_defaults(func=cmd_check)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
