#!/usr/bin/env python3
"""Generate readable dated logs from a Slack export.

Reads   source/slack/<channel>/YYYY-MM-DD.json
Writes  <channel>/YYYY/MM/DD.txt

Line format matches SeleniumHQ/irc-logs:

    [YYYY-MM-DD HH:MM:SS] nick: message

Times are UTC. Messages relayed from IRC by the slack-irc bridge that ran on
freenode from 2016 to 2021 are attributed to the IRC nick, not to the bot.
The later Matrix bridge used a different bot id but sets `username` the same
way, so it is attributed correctly without being special-cased.
"""

import argparse
import html
import json
import os
import re
from collections import defaultdict
from datetime import datetime, timezone

BRIDGE_BOT = "B0VMC3LJK"

# Ids that never appear in users.json.
EXTRA_NAMES = {"USLACKBOT": "Slackbot"}

# The bridge's own status replies ("No users are online matching X") carry no
# username; on the IRC side they came from this nick.
BRIDGE_NICK = "se-irc"

# Subtypes that carry no conversational content.
SKIP_SUBTYPES = {"channel_join", "channel_leave", "tombstone", "bot_add", "bot_remove"}

REPLY_INDENT = "    "

# Prefix for the 2nd and later lines of a multi-line message, so continuations
# are never mistaken for a new message (every message line starts with "[").
CONTINUATION = "  | "

# Prefix for the reactions attached to a message. Slack records no timestamp
# for a reaction, so it hangs off the message rather than sitting in sequence.
REACTION = "  + "


def load_users(path):
    """Map user id -> display name, preferring display_name."""
    names = {}
    for u in json.load(open(path, encoding="utf-8")):
        p = u.get("profile") or {}
        name = p.get("display_name") or u.get("real_name") or u.get("name") or u["id"]
        names[u["id"]] = name.strip()
    names.update(EXTRA_NAMES)
    return names


def resolve_text(text, names):
    """Turn Slack markup into plain readable text."""
    if not text:
        return ""

    # <@U123> and <@U123|label> -> nick
    def user_ref(m):
        return "@" + names.get(m.group(1), m.group(1))

    text = re.sub(r"<@(U[A-Z0-9]+)(?:\|[^>]*)?>", user_ref, text)

    # <#C123|name> -> #name ; <#C123> -> #C123
    text = re.sub(r"<#C[A-Z0-9]+\|([^>]+)>", r"#\1", text)
    text = re.sub(r"<#(C[A-Z0-9]+)>", r"#\1", text)

    # <!here>, <!channel>, <!subteam^S123|@group>
    text = re.sub(r"<!subteam\^[A-Z0-9]+(?:\|([^>]+))?>", lambda m: m.group(1) or "@group", text)
    text = re.sub(r"<!(here|channel|everyone)(?:\|[^>]*)?>", r"@\1", text)

    # <url|label> -> label (url) ; <url> -> url
    text = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2 (\1)", text)
    text = re.sub(r"<(https?://[^>]+)>", r"\1", text)
    text = re.sub(r"<mailto:([^|>]+)(?:\|[^>]*)?>", r"\1", text)

    text = html.unescape(text)
    # Newlines are preserved; render() emits them as continuation lines.
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def speaker(msg, names):
    """Who said it. Bridge messages carry the IRC nick in `username`."""
    if msg.get("bot_id") == BRIDGE_BOT:
        return msg.get("username") or BRIDGE_NICK
    if msg.get("username"):
        return msg["username"]
    uid = msg.get("user")
    if uid:
        return names.get(uid, uid)
    prof = msg.get("bot_profile") or {}
    return prof.get("name") or msg.get("bot_id") or "unknown"


def ts_to_dt(ts):
    return datetime.fromtimestamp(float(ts), tz=timezone.utc)


def render(msg, names):
    """One message -> display text, or None to drop it."""
    if msg.get("subtype") in SKIP_SUBTYPES:
        return None
    text = resolve_text(msg.get("text"), names)

    # Attachments and files often carry the real content for bot posts.
    extra = []
    for att in msg.get("attachments") or []:
        bits = [att.get("title"), att.get("text"), att.get("fallback")]
        bit = next((b for b in bits if b), None)
        if bit:
            extra.append(resolve_text(bit, names))
    for f in msg.get("files") or []:
        nm = f.get("name") or f.get("title") or "file"
        extra.append(f"[file: {nm}]")
    if extra:
        text = (text + " " + " ".join(extra)).strip() if text else " ".join(extra)

    if not text:
        return None
    kind = "action" if msg.get("subtype") == "me_message" else "say"
    return (kind, text, reactions(msg, names))


def reactions(msg, names):
    """":emoji: who, who" for each reaction on the message."""
    out = []
    for r in msg.get("reactions") or []:
        who = ", ".join(names.get(u, u) for u in r.get("users") or [])
        out.append(f":{r['name']}: {who}" if who else f":{r['name']}: x{r.get('count', 1)}")
    return out


def collect(channel_dir, names):
    """Read every day file; return messages keyed by the day they belong on."""
    threads = defaultdict(list)   # thread_ts -> replies
    standalone = []

    for path in sorted(os.listdir(channel_dir)):
        if not path.endswith(".json"):
            continue
        for msg in json.load(open(os.path.join(channel_dir, path), encoding="utf-8")):
            r = render(msg, names)
            if not r:
                continue
            kind, text, reacts = r
            item = {
                "dt": ts_to_dt(msg["ts"]),
                "who": speaker(msg, names),
                "text": text,
                "kind": kind,
                "reactions": reacts,
            }
            tts = msg.get("thread_ts")
            if tts and msg.get("ts") != tts:
                threads[tts].append(item)
            elif tts:
                item["thread_ts"] = tts
                standalone.append(item)
            else:
                standalone.append(item)
    return standalone, threads


def month_dir(out_root, channel, day):
    """Where a day's file belongs.

    Months that carry both an IRC and a Slack record are suffixed (`10-slack`
    alongside `10-irc`). Honour an existing suffixed directory rather than
    creating an unsuffixed duplicate beside it.
    """
    year = os.path.join(out_root, channel, f"{day:%Y}")
    suffixed = os.path.join(year, f"{day:%m}-slack")
    if os.path.isdir(suffixed):
        return suffixed
    return os.path.join(year, f"{day:%m}")


def line(item, indent=""):
    """Render one message. Multi-line text continues on `| ` prefixed lines."""
    stamp = item["dt"].strftime("%Y-%m-%d %H:%M:%S")
    head, *rest = item["text"].split("\n")
    if item["kind"] == "action":
        out = [f"{indent}[{stamp}] * {item['who']} {head}"]
    else:
        out = [f"{indent}[{stamp}] {item['who']}: {head}"]
    out.extend(f"{indent}{CONTINUATION}{r}" for r in rest)
    out.extend(f"{indent}{REACTION}{r}" for r in item.get("reactions") or [])
    return "\n".join(out)


def build(channel, source_root, out_root):
    names = load_users(os.path.join(source_root, "users.json"))
    channel_dir = os.path.join(source_root, channel)
    standalone, threads = collect(channel_dir, names)

    days = defaultdict(list)   # date -> list of (sort_key, rendered lines)

    for item in standalone:
        day = item["dt"].date()
        block = [line(item)]
        tts = item.get("thread_ts")
        if tts and threads.get(tts):
            replies = sorted(threads[tts], key=lambda r: r["dt"])
            for r in replies:
                block.append(line(r, REPLY_INDENT))
                # If a reply lands on a later day, leave a pointer there.
                if r["dt"].date() != day:
                    where = os.path.relpath(month_dir(out_root, channel, day),
                                            os.path.join(out_root, channel))
                    p = (f"[{r['dt']:%Y-%m-%d %H:%M:%S}] -> {r['who']} replied in thread "
                         f"started {item['dt']:%Y-%m-%d %H:%M:%S} "
                         f"(see {where}/{day:%d}.txt)")
                    days[r["dt"].date()].append((r["dt"], [p]))
        days[day].append((item["dt"], block))

    written = lines = 0
    for day, entries in days.items():
        entries.sort(key=lambda e: e[0])
        out = month_dir(out_root, channel, day)
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, f"{day:%d}.txt"), "w", encoding="utf-8") as fh:
            for _, block in entries:
                text = "\n".join(block)
                fh.write(text + "\n")
                lines += text.count("\n") + 1
        written += 1
    return written, lines


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("channels", nargs="*", default=None)
    ap.add_argument("--source", default="source/slack")
    ap.add_argument("--out", default=".")
    args = ap.parse_args()

    chans = args.channels or [
        d for d in sorted(os.listdir(args.source))
        if os.path.isdir(os.path.join(args.source, d))
    ]
    for c in chans:
        days, lines = build(c, args.source, args.out)
        print(f"{c}: {days} day files, {lines} lines")


if __name__ == "__main__":
    main()
