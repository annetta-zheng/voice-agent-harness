"""A scripted caller, over HTTP, against a running stack (docker compose up, or `make dev`).
It plays the part of the voice platform: it starts a call, makes the tool calls a model would make,
and prints what the agent would say. The one thing it does that a model cannot: it reads the
one-time code from the mock mailbox, the way a person reads their inbox.

    python scripts/demo.py                 the sales example: verify, code, pitch, two counters, read-back, book
    python scripts/demo.py --race 8        eight verified callers say yes to the same load in the same instant
    python scripts/demo.py --engine http://localhost:8080 --record http://localhost:8081

HARNESS_API_KEY, when set, is presented to the engine as a bearer token."""

from __future__ import annotations

import argparse
import os
import re
import threading
import time
from datetime import date, timedelta

import httpx

SUBJECTS = ["990002", "990003", "990007", "990008", "990001"]     # synthetic carriers from the seed


class Caller:
    def __init__(self, engine: str, record: str, quiet: bool = False):
        key = os.environ.get("HARNESS_API_KEY")
        self.http = httpx.Client(base_url=engine, timeout=30, headers={"Authorization": f"Bearer {key}"} if key else {})
        self.record = httpx.Client(base_url=record, timeout=30)
        self.quiet, self.turn = quiet, 0
        self.id = self.http.post("/v1/calls", json={"source": "test"}).json()["call_id"]

    def do(self, tool: str, **args) -> dict:
        self.turn += 1
        r = self.http.post(f"/v1/calls/{self.id}/tools/{tool}", json={"args": args, "turn": self.turn}).json()
        if not self.quiet:
            shown = ", ".join(f"{k}={v!r}" for k, v in args.items())
            print(f"\n  tool   {tool}({shown})\n  engine {r['status']}/{r.get('reason')}  stage={r.get('stage')}")
            if r.get("say") or r.get("ask"):
                print(f"  agent  \"{r.get('say') or r.get('ask')}\"")
        return r

    def code(self) -> str:
        mail = [m for m in self.record.get("/mailbox").json()["messages"] if (m.get("key") or "").startswith("code:")]
        return " ".join(re.search(r"\b(\d{4,8})\b", mail[-1]["text"]).group(1))

    def verify(self, number: str) -> None:
        self.do("verify_subject", identifier=" ".join(number))
        self.do("send_code")
        self.do("check_code", code=self.code())

    def end(self) -> dict:
        return self.http.post(f"/v1/calls/{self.id}/end", json={"reason": "caller_hung_up"}).json()


def pickup() -> str:
    d = date.today() + timedelta(days=2)          # the sample loads are dated relative to today
    return f"{d.strftime('%B')} {d.day}"


def one_call(engine: str, record: str) -> None:
    c = Caller(engine, record)
    print(f"call {c.id}")
    c.do("find_items", origin="Dallas", destination="Memphis")              # refused: nobody is verified yet
    c.verify("990001")
    pitch = c.do("find_items", origin="Dallas", destination="Memphis", pickup_date=pickup())
    load = pitch["data"]["item"]["ref"]
    c.do("evaluate_offer", load_id=load, amount="five thousand")            # far outside: the engine holds its line
    r = c.do("evaluate_offer", load_id=load, amount="twenty one fifty")
    while r.get("reason") == "counter":
        r = c.do("evaluate_offer", load_id=load, amount=str(r["data"]["offer"]))     # the caller takes the counter
    args = {"load_id": load, "quote_version": r["quote_version"]}
    c.do("commit", **args)                                                  # the read-back
    c.do("commit", **args, caller_confirmation="yes, that's right, book it")   # too soon: nobody heard the read-back yet
    time.sleep(2.5)                                                          # the time it takes to say it
    c.do("commit", **args, caller_confirmation="yes, that's right, book it")
    print(f"\n  ended  {c.end()}")


def race(engine: str, record: str, n: int) -> None:
    """The lead example. Every caller is verified, was pitched the same load and heard the read-back.
    Then all of them say yes in the same instant."""
    callers = [Caller(engine, record, quiet=True) for _ in range(n)]
    for i, c in enumerate(callers):
        c.verify(SUBJECTS[i % len(SUBJECTS)])
        pitch = c.do("find_items", origin="Atlanta", destination="Chicago")
        if not pitch.get("data", {}).get("item"):
            raise SystemExit(f"nothing to race for ({pitch['status']}/{pitch.get('reason')}). Either the load is already booked, or the "
                             "engine refused another code for a carrier (three sends an hour). Start clean: docker compose down -v && docker compose up")
        c.args = {"load_id": pitch["data"]["item"]["ref"], "quote_version": pitch["quote_version"]}
        c.do("commit", **c.args)                  # the read-back
    time.sleep(2.5)                               # every caller has heard it
    results, gate = {}, threading.Barrier(n)

    def say_yes(c):
        gate.wait()
        results[c.id] = c.do("commit", **c.args, caller_confirmation="yes")

    threads = [threading.Thread(target=say_yes, args=(c,)) for c in callers]
    [t.start() for t in threads]
    [t.join() for t in threads]
    tally: dict = {}
    for r in results.values():
        tally[f"{r['status']}/{r.get('reason')}"] = tally.get(f"{r['status']}/{r.get('reason')}", 0) + 1
    print(f"{n} callers said yes to {callers[0].args['load_id']} in the same instant:")
    for k, v in sorted(tally.items()):
        print(f"  {v} x {k}")
    lost = next((r for r in results.values() if r["status"] != "ok"), None)
    if lost:
        print(f"  a caller who lost hears: \"{lost.get('say')}\"")
    for c in callers:
        c.end()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--engine", default="http://localhost:8080")
    p.add_argument("--record", default="http://localhost:8081")
    p.add_argument("--race", type=int, default=0)
    a = p.parse_args()
    race(a.engine, a.record, a.race) if a.race else one_call(a.engine, a.record)
