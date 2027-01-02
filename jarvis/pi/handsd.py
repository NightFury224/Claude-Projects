#!/usr/bin/env python3
"""The hands' clock, run every 5 minutes by jarvis-hands.timer: follow-ups, keep-in-touch, bills, document
expiry, meeting briefs and notes, calendar-triggered rules, daily rules, page watches and mail triage (each
at its own pace). Everything it sends goes to your Telegram; acts wait for your tap unless a rule allows them.

  handsd.py tick        one round (what the timer runs)
  handsd.py status      hands, their trust, and the last actions
"""
import sys
import time

import hands
from common import HOME, config
from memory import Memory

MAIL_EVERY_S = 30 * 60


def tick(mem, cfg, send):
    import calhand
    import everyday
    import rules
    import workhands
    out = []
    for name, job in (("everyday", lambda: everyday.tick(mem, cfg, send)), ("calendar", lambda: calhand.tick(mem, cfg, send)),
                      ("rules", lambda: rules.tick_time(mem, send=send)),
                      ("web", lambda: workhands.check_watches(mem, cfg, send=send))):
        try:
            out += job() or []
        except Exception as e:  # noqa: BLE001 - one hand failing doesn't stop the others
            hands.log(mem, None, "tick failed", f"{name}: {type(e).__name__}: {e}")
    day = time.strftime("%Y-%m-%d")
    if hands._state(mem, "photos:last_day") != day:        # once a day: old photos go
        hands._set_state(mem, "photos:last_day", day)
        try:
            import photos
            photos.cleanup(photos.ensure(mem), cfg)
        except Exception as e:  # noqa: BLE001
            hands.log(mem, None, "tick failed", f"photos: {e}")
    try:
        import photos
        photos.describe_pending(photos.ensure(mem), cfg)   # only if you turned descriptions on
    except Exception as e:  # noqa: BLE001
        hands.log(mem, None, "tick failed", f"photo descriptions: {e}")
    last = hands._state(mem, "mail:last_run", 0)
    if time.time() - last >= MAIL_EVERY_S:
        hands._set_state(mem, "mail:last_run", time.time())
        try:
            import mailhand
            mailhand.triage(mem, cfg, send=send)
        except Exception as e:  # noqa: BLE001
            hands.log(mem, None, "tick failed", f"mail: {type(e).__name__}: {e}")
    return out


def status(mem):
    lines = ["Hands" + (" (PAUSED: /go to resume)" if hands.paused(mem) else "") + ":"]
    for name, (what, top, _) in hands.HANDS.items():
        lines.append(f"  {name:9} level {hands.trust(mem, name)}/{top}  {what}")
    lines.append("Last actions:")
    for a in hands.recent(mem, limit=10):
        lines.append(f"  #{a['id']} {a['status']:9} {a['hand']:9} {a['title'][:70]}")
    return "\n".join(lines)


def main(argv):
    import brief
    cfg = config()
    mem = hands.ensure(Memory(HOME / "memory.db"))
    try:
        if argv and argv[0] == "status":
            print(status(mem))
        else:
            tick(mem, cfg, brief.send)
    finally:
        mem.close()


if __name__ == "__main__":
    main(sys.argv[1:])
