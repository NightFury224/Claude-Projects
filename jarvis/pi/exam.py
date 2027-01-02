#!/usr/bin/env python3
"""Your memory exam: real questions from your own life, rerun after every change so Jarvis's memory
only gets better. Questions cover LongMemEval's five abilities: finding a detail, combining several
conversations, time ("when did...", "what changed since..."), updates (the newer fact wins), and saying
"not in memory" when it isn't there.

Questions live in ~/jarvis/exam.json: [{"q": "...", "expect": "...", "ability": "detail"}]. Add them
from Telegram with  /exam add QUESTION | EXPECTED ANSWER  (an expected answer of "not in memory" tests
abstention).
  exam.py           run the exam, store the score, print the report
"""
import json
import sys
import time

import ask
import brain
from common import HOME, config
from llm import LLMError, complete, parse_json
from memory import Memory

ABILITIES = ("detail", "multi-session", "time", "update", "abstention")
JUDGE = """Does the ANSWER agree with the EXPECTED answer on the facts that matter? Wording and extra detail
do not matter; a wrong name, date, number or decision does. If EXPECTED is "not in memory", the ANSWER
is correct only if it says it doesn't know or has nothing on it.

QUESTION: {q}
EXPECTED: {expect}
ANSWER: {answer}

Reply with JSON only: {{"correct": true or false, "note": "at most 12 words on what differs"}}"""


def path():
    return HOME / "exam.json"


def load():
    p = path()
    return json.loads(p.read_text()) if p.exists() else []


def add(question, expect, ability=None):
    qs = load()
    if ability not in ABILITIES:
        ability = "abstention" if expect.strip().lower() in ("not in memory", "unknown") else "detail"
    qs.append({"q": question.strip(), "expect": expect.strip(), "ability": ability})
    path().write_text(json.dumps(qs, ensure_ascii=False, indent=1))
    return len(qs)


def run(mem=None, cfg=None):
    cfg = cfg or config()
    own = mem is None
    mem = brain.ensure(mem or Memory(HOME / "memory.db"))
    mem.db.execute("CREATE TABLE IF NOT EXISTS exam_results(at_ms INTEGER, total INTEGER, correct INTEGER, detail TEXT)")
    results = []
    for item in load():
        got = ask.answer(mem, item["q"], cfg)
        try:
            verdict = parse_json(complete(JUDGE.format(q=item["q"], expect=item["expect"], answer=got["answer"]), cfg))
            ok = bool(verdict.get("correct"))
            note = str(verdict.get("note", ""))
        except (LLMError, ValueError) as e:
            ok, note = False, f"judge failed: {e}"
        results.append({**item, "answer": got["answer"], "correct": ok, "note": note})
    correct = sum(r["correct"] for r in results)
    with mem.db:
        mem.db.execute("INSERT INTO exam_results VALUES (?,?,?,?)",
                       (int(time.time() * 1000), len(results), correct, json.dumps(results, ensure_ascii=False)))
    if own:
        mem.close()
    return correct, results


def report(correct, results):
    if not results:
        return "No exam questions yet. Add one: /exam add QUESTION | EXPECTED ANSWER"
    by = {}
    for r in results:
        by.setdefault(r["ability"], [0, 0])
        by[r["ability"]][0] += r["correct"]
        by[r["ability"]][1] += 1
    lines = [f"Memory exam: {correct}/{len(results)}"]
    lines += [f"• {a}: {c}/{n}" for a, (c, n) in sorted(by.items())]
    lines += [f"✗ {r['q']} — {r['note']}" for r in results if not r["correct"]][:8]
    return "\n".join(lines)


if __name__ == "__main__":
    print(report(*run()))
