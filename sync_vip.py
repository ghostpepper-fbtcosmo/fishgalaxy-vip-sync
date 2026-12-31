#!/usr/bin/env python3
"""Fish Galaxy VIP sync.

Every run (GitHub Actions, every 10 minutes) this script:
  1. reads the Discord server's members and their Patreon roles (Stargazer, Navigator, Captain),
  2. reads the #vrchat-name channel, where each patron types their exact VRChat name,
  3. rewrites the automatic part of the VIP list gist ("Tier: Name" lines) that the world loads,
  4. puts a check mark on each patron's name message once it's on the list.

Anything you write in the gist under the "# Manual" line is kept as it is,
so you can still add testers or friends by hand.

Secrets (set them in the repository's Settings > Secrets and variables > Actions):
  DISCORD_BOT_TOKEN  the bot's token from the Discord Developer Portal
  GIST_TOKEN         a GitHub fine-grained token with "Gists: Read and write"
Settings (in the workflow file, not secret):
  GIST_ID, GIST_FILE, NAME_CHANNEL, and optionally GUILD_ID

Only the Python standard library is used.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DISCORD = "https://discord.com/api/v10"
GITHUB = "https://api.github.com"
TIERS = ["stargazer", "navigator", "captain"]          # tier 1, 2, 3
TIER_NAMES = {1: "Stargazer", 2: "Navigator", 3: "Captain"}
MANUAL_MARK = "# Manual"                                # lines from here down are kept
CHECK = "%E2%9C%85"                                      # the check mark emoji, URL-encoded
MAX_NAME = 40


def env(name, default=None, required=True):
    value = os.environ.get(name, default)
    if required and not value:
        sys.exit(f"Missing setting: {name}")
    return value


def call(method, url, token_header, body=None, tries=4):
    data = None if body is None else json.dumps(body).encode("utf-8")
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", token_header)
        req.add_header("User-Agent", "FishGalaxyVIPSync (github actions, 1.0)")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if url.startswith(GITHUB):
            req.add_header("Accept", "application/vnd.github+json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code == 429:                            # Discord rate limit: wait and retry
                try:
                    wait = float(json.loads(e.read()).get("retry_after", 2))
                except Exception:
                    wait = 2.0
                time.sleep(min(wait + 0.25, 30))
                continue
            if e.code >= 500 and attempt < tries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            detail = e.read().decode("utf-8", "replace")[:300]
            raise SystemExit(f"{method} {url.split('?')[0]} failed: HTTP {e.code} {detail}")
    raise SystemExit(f"{method} {url.split('?')[0]} kept hitting the rate limit")


def clean_name(text):
    """First line of the message, without a 'VRChat name:' style prefix, trimmed."""
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    low = line.lower()
    for prefix in ("my vrchat name is", "vrchat name:", "vrchat:", "vrc name:", "vrc:", "name:"):
        if low.startswith(prefix):
            line = line[len(prefix):]
            break
    line = line.strip().strip("`\"'").strip()
    if not line or line.startswith("#") or len(line) > MAX_NAME:
        return ""
    return line


def main():
    bot = "Bot " + env("DISCORD_BOT_TOKEN")
    gh = "Bearer " + env("GIST_TOKEN")
    gist_id = env("GIST_ID")
    gist_file = env("GIST_FILE", "FishGalaxyVIP.txt")
    channel_name = env("NAME_CHANNEL", "vrchat-name").lower()
    guild_id = env("GUILD_ID", required=False)

    # 1. The server, its roles and the name channel
    if not guild_id:
        guilds = call("GET", f"{DISCORD}/users/@me/guilds", bot) or []
        if len(guilds) != 1:
            sys.exit(f"The bot is in {len(guilds)} servers; set GUILD_ID in the workflow.")
        guild_id = guilds[0]["id"]
    roles = call("GET", f"{DISCORD}/guilds/{guild_id}/roles", bot) or []
    role_tier = {r["id"]: TIERS.index(r["name"].strip().lower()) + 1
                 for r in roles if r["name"].strip().lower() in TIERS}
    if not role_tier:
        sys.exit("No Stargazer, Navigator or Captain role found in the server.")
    channels = call("GET", f"{DISCORD}/guilds/{guild_id}/channels", bot) or []
    chan = next((c for c in channels if c.get("name", "").lower() == channel_name), None)
    if not chan:
        sys.exit(f"No #{channel_name} channel found (or the bot can't see it).")

    # 2. Members and their highest tier (needs the Server Members Intent)
    tier_of = {}
    after = "0"
    while True:
        page = call("GET", f"{DISCORD}/guilds/{guild_id}/members?limit=1000&after={after}", bot) or []
        for m in page:
            t = max((role_tier.get(r, 0) for r in m.get("roles", [])), default=0)
            if t:
                tier_of[m["user"]["id"]] = t
        if len(page) < 1000:
            break
        after = page[-1]["user"]["id"]

    # 3. Each patron's newest name message (needs the Message Content Intent)
    newest = {}                                          # user id -> message
    before = None
    for _ in range(20):                                  # up to 2,000 messages back
        url = f"{DISCORD}/channels/{chan['id']}/messages?limit=100"
        if before:
            url += f"&before={before}"
        page = call("GET", url, bot) or []
        for msg in page:                                 # newest first
            uid = msg["author"]["id"]
            if uid in tier_of and uid not in newest and clean_name(msg.get("content")):
                newest[uid] = msg
        if len(page) < 100:
            break
        before = page[-1]["id"]

    entries = {}                                         # lower-case name -> (tier, name)
    for uid, msg in newest.items():
        name = clean_name(msg["content"])
        key = name.lower()
        if key not in entries or entries[key][0] < tier_of[uid]:
            entries[key] = (tier_of[uid], name)

    # 4. Rewrite the automatic part of the gist, keeping the manual part
    gist = call("GET", f"{GITHUB}/gists/{gist_id}", gh)
    old = (gist.get("files", {}).get(gist_file) or {}).get("content", "")
    lines = old.splitlines()
    manual = []
    for i, line in enumerate(lines):
        if line.strip().lower().startswith(MANUAL_MARK.lower()):
            manual = lines[i:]
            break
    if not manual:                                       # first run: keep the old names as manual
        manual = [MANUAL_MARK + " (added by hand, kept as-is by the sync)"]
        manual += [l for l in lines if l.strip() and not l.strip().startswith("#")]

    auto = sorted(entries.values(), key=lambda e: (-e[0], e[1].lower()))
    head = [
        "# Fish Galaxy VIP list. One VRChat name per line, exactly as it shows in VRChat.",
        "# Put the tier first: Stargazer, Navigator or Captain. A name with no tier counts as Stargazer.",
        "# Lines starting with # are ignored.",
        "# Automatic (from Patreon roles in Discord; rewritten every 10 minutes, don't edit):",
    ]
    new = "\n".join(head + [f"{TIER_NAMES[t]}: {n}" for t, n in auto] + [""] + manual).rstrip() + "\n"

    if new != old:
        call("PATCH", f"{GITHUB}/gists/{gist_id}", gh, {"files": {gist_file: {"content": new}}})
        print(f"Updated the list: {len(auto)} patrons from Discord, {len([l for l in manual if l.strip() and not l.startswith('#')])} by hand.")
    else:
        print(f"No change: {len(auto)} patrons from Discord.")

    # 5. Check-mark each name message that's on the list (needs Add Reactions)
    for uid, msg in newest.items():
        mine = any(r.get("me") and r.get("emoji", {}).get("name") == "\u2705" for r in msg.get("reactions", []))
        if not mine:
            try:
                call("PUT", f"{DISCORD}/channels/{chan['id']}/messages/{msg['id']}/reactions/{CHECK}/@me", bot)
                time.sleep(0.4)
            except SystemExit as e:
                print(f"Couldn't add the check mark: {e}")


if __name__ == "__main__":
    main()
