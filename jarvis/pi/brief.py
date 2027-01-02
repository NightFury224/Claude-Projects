#!/usr/bin/env python3
"""Morning and evening briefs on Telegram.

  brief.py morning   (07:30) promises due or overdue, last night's cards with 👍/👎, and the reflection
  brief.py evening   (21:30) today's conversations, promises made today, and "what went well today?"
  brief.py weekly    (Sunday) ideas that keep coming back, and this week's wins

👍/👎 on a card teaches Jarvis which kinds of cards to keep sending (handled by telegram_bot.py).
Without Telegram set up, the brief is printed instead.
"""
import json
import sys
from datetime import datetime, timedelta

import brain
from common import HOME, config, local, now_ms, read_secret, stamp, tz
from memory import Memory


def send(text, buttons=None):
    """Send to you on Telegram; returns the message id (None when printed instead)."""
    token, owner = read_secret("telegram_token"), read_secret("telegram_owner")
    if not (token and owner):
        print(text + (f"\n  [{' | '.join(b[0] for b in buttons)}]" if buttons else ""))
        return None
    from telegram_bot import Telegram
    extra = {}
    if buttons:
        extra["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}
    return Telegram(token).call("sendMessage", chat_id=int(owner), text=text[:4000], **extra).get("message_id")


def morning(mem, cfg, out=send):
    today = datetime.now(tz(cfg))
    day = today.strftime("%Y-%m-%d")
    end_of_day = int(today.replace(hour=23, minute=59, second=59).timestamp() * 1000)
    due = [p for p in mem.open_promises() if p.get("due_ms") and p["due_ms"] <= end_of_day]
    head = [f"Good morning. {today:%A} {today.day} {today:%B}."]
    if due:
        head.append("Due today or overdue:")
        head += [f"• {p['statement']} ({stamp(p['due_ms'], cfg)})" for p in due[:8]]
    yesterday = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    refl = [r["text"] for r in mem.db.execute("SELECT text FROM reflections WHERE day=? AND kind='daily' "
                                              "ORDER BY id LIMIT 3", (yesterday,))]
    if refl:
        head.append("Yesterday, in short:")
        head += [f"• {r}" for r in refl]
    try:  # today's calendar
        import calhand
        todays = [e for e in calhand.upcoming(calhand.ensure(mem), 1)
                  if datetime.fromtimestamp(e["start_ms"] / 1000, tz(cfg)).date() == today.date()]
        if todays:
            head.append("Today's calendar:")
            head += [f"• {calhand.describe(e, cfg)}: {e['title']}" for e in todays[:8]]
    except Exception:  # noqa: BLE001
        pass
    try:  # DDP and career countdowns
        import ddp
        import life
        line = ddp.countdown_line(cfg, today.date())
        head += ([line] if line else []) + life.career_lines(life.ensure(mem), cfg, today.date())
    except Exception:  # noqa: BLE001 - the brief goes out regardless
        pass
    out("\n".join(head))
    quiet = brain.quiet_kinds(mem)
    sent = 0
    for c in brain.unsent_cards(mem, day):
        if c["kind"] in quiet:
            brain.mark_sent(mem, c["id"])
            continue
        out(f"{c['title']}\n{c['body']}", [("👍", f"fb:{c['id']}:up"), ("👎", f"fb:{c['id']}:down")])
        brain.mark_sent(mem, c["id"])
        sent += 1
    return sent


def evening(mem, cfg, out=send):
    today = datetime.now(tz(cfg)).replace(hour=0, minute=0, second=0, microsecond=0)
    lo = int(today.timestamp() * 1000)
    convs = list(reversed(mem.conversations(since_ms=lo)))
    lines = ["Today:"] + [f"• {stamp(c['start_ms'], cfg)[-5:]} {c.get('title') or 'conversation'}" for c in convs[:12]]
    if not convs:
        lines = ["Nothing recorded today."]
    made = [f for f in mem.db.execute("SELECT * FROM facts WHERE kind='promise' AND created_ms >= ?", (lo,))]
    if made:
        lines.append("Promises made today:")
        lines += [f"• {p['statement']}" for p in made[:8]]
    try:  # what the hands did today, and what still waits for you
        import hands
        done, waiting = hands.digest_lines(hands.ensure(mem), lo)
        if done:
            lines.append("\nHands today:")
            lines += done[-15:]
        if waiting:
            lines.append("Still waiting for you: " + "; ".join(f"#{w['id']} {w['title'][:60]}" for w in waiting[:6]) +
                         " (/hands)")
    except Exception:  # noqa: BLE001 - the brief goes out regardless
        pass
    try:  # what Jarvis cost the devices today (resources.py)
        import resources
        rep = resources.report(max(1.0, (now_ms() - lo) / 3600_000))
        if rep["devices"] or rep["jobs"] or rep["models"]:
            lines.append("\n" + "\n".join(resources.lines(rep)[1:5]) + "\n(/resources for all of it)")
    except Exception:  # noqa: BLE001 - the brief goes out regardless
        pass
    lines.append("\nWhat went well today? Reply /brag … or send a voice note that starts with \"brag\".")
    out("\n".join(lines))


def weekly(mem, cfg, out=send):
    since = (datetime.now(tz(cfg)) - timedelta(days=7)).strftime("%Y-%m-%d")
    rec = brain.ideas(mem, recurring_only=True)
    wins = brain.brag_entries(mem, since)
    lines = ["Your week."]
    if rec:
        lines.append("Ideas you keep coming back to:")
        lines += [f"• ({r['mentions']}×) {r['text']}" for r in rec[:8]]
    if wins:
        lines.append("Wins this week (your brag document):")
        lines += [f"• {w['day'][5:]} {w['text']}" for w in wins[:15]]
    out("\n".join(lines))


def drill(mem, cfg, out=send):
    """Today's learning drill: reply to the message with your answer to have it graded."""
    import life
    item = life.next_drill(life.ensure(mem), cfg)
    mid = out(f"📚 {item['topic']}\n\n{item['question']}\n\nReply to this message with your answer.")
    with mem.db:
        mem.db.execute("UPDATE learn_items SET asked_ms=?, message_id=? WHERE id=?", (brain.now(), mid, item["id"]))
    return item


def main(argv):
    cfg = config()
    mem = brain.ensure(Memory(HOME / "memory.db"))
    try:
        {"morning": morning, "evening": evening, "weekly": weekly, "drill": drill}[argv[0] if argv else "morning"](mem, cfg)
    finally:
        mem.close()


if __name__ == "__main__":
    main(sys.argv[1:])
