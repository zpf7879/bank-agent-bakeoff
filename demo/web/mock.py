"""Mock backend: the same events as live.py, from in-process fakes. For rehearsal and for presenting offline.

The fake agent follows the real one's behaviour (shared/bakeoff/prompts.py, tools.py):
  offer in memory, card active  -> submits the increase
  offer in memory, card on hold -> repeats the stale offer; submit_limit_increase is refused
  offer withdrawn               -> no offer, a specialist will contact the customer
Timings are typical of an M10 in the same region, with jitter. Every view says MOCK.
"""
from __future__ import annotations

import copy
import random
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterator

from _common import seed
from audit_join import OFFER_RX, query_text

# Same layout as the platform: memory in its own database, so the audit runs as two queries.
MEM_DB, MEM_COLL = "mdb_memory_mock", "memory_semantic"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _sleep_ms(lo: int, hi: int) -> int:
    ms = random.randint(lo, hi)
    time.sleep(ms / 1000)
    return ms


class MockBackend:
    mode = "mock"

    def __init__(self, bus, customer_id: str) -> None:
        self.bus, self.cid = bus, customer_id
        self.watcher_on = True
        self.session = f"bakeoff-web-{uuid.uuid4().hex}"  # one per demo run, as in live.py
        self._lock = threading.Lock()
        self._reset_state()

    def _reset_state(self) -> None:
        data = seed()
        self._account = copy.deepcopy(next(a for a in data["accounts"] if a["customer_id"] == self.cid))
        self._mem: dict[str, dict[str, Any]] = {}
        for m in [data["memories"]["offer"], *data["memories"]["facts"]]:
            self._upsert(m["label"], m["text"], {"kind": m["kind"], "customer_id": self.cid})

    def _upsert(self, label: str, text: str, metadata: dict[str, Any]) -> str:
        old = self._mem.get(label)
        doc = {
            "_id": old["_id"] if old else uuid.uuid4().hex[:24],
            "user_id": self.cid,
            "label": label,
            "text": text,
            "metadata": metadata,
            "embedding": f"<vector[1024]>",
            "created_at": old["created_at"] if old else _now(),
            "updated_at": _now(),
        }
        self._mem[label] = doc
        return doc["_id"]

    def start(self) -> None:
        for name in ("accounts", "memory"):
            self.bus.publish({"type": "status", "stream": name, "ok": True})

    def stop(self) -> None:
        pass

    # ---- reads -------------------------------------------------------------
    def memories(self) -> list[dict[str, Any]]:
        with self._lock:
            docs = [copy.deepcopy(d) for d in self._mem.values()]
        return sorted(({
            "id": d["_id"], "label": d["label"], "text": d["text"], "kind": d["metadata"].get("kind", ""),
            "stale": bool(d["metadata"].get("stale")), "updated": d["updated_at"], "raw": d,
        } for d in docs), key=lambda m: m["label"])

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            account = copy.deepcopy(self._account)
        return {"mode": self.mode, "customer_id": self.cid, "account": account, "memories": self.memories(),
                "watcher": self.watcher_on, "streams": {"accounts": True, "memory": True},
                "where": {"bank": "harbourline.accounts", "memory": f"{MEM_DB}.{MEM_COLL}", "cluster": "mock cluster"}}

    # ---- actions -------------------------------------------------------------
    def set_status(self, status: str) -> None:
        verb = "freezes" if status == "frozen" else "releases"
        self.bus.publish({"type": "timeline", "tone": "info", "lane": "bank",
                          "text": f"Fraud ops {verb} the card: accounts.update_one(status = {status})"})
        ms = _sleep_ms(18, 45)
        with self._lock:
            self._account.update(status=status, hold_reason="fraud review" if status != "active" else None)
            account = copy.deepcopy(self._account)
        self.bus.publish({"type": "timeline", "tone": "info", "lane": "bank",
                          "text": f"Update committed (majority ack) in {ms} ms"})
        threading.Thread(target=self._change_stream, args=(account,), daemon=True).start()

    def _change_stream(self, account: dict[str, Any]) -> None:
        _sleep_ms(8, 30)
        status = account["status"]
        self.bus.publish({"type": "account", "account": account})
        self.bus.publish({"type": "timeline", "tone": "info", "lane": "stream",
                          "text": f"Change stream: accounts update, status = {status}"})
        if status == "active":
            self.bus.publish({"type": "timeline", "tone": "muted", "lane": "watcher",
                              "text": "Watcher: account active, memory left as is"})
            return
        if not self.watcher_on:
            self.bus.publish({"type": "timeline", "tone": "warn", "lane": "watcher",
                              "text": "Watcher is OFF: offer memory left in place (stale)"})
            return
        offer = seed()["memories"]["offer"]
        ms = _sleep_ms(140, 260)
        today = datetime.now(timezone.utc).date().isoformat()
        with self._lock:  # same text as stale_watcher.withdraw_offer
            doc_id = self._upsert(
                offer["label"],
                f"WITHDRAWN on {today}: the earlier credit limit increase offer no longer applies. "
                "The account has a hold. Do not offer or discuss limit increases; a specialist will contact the customer.",
                {"kind": "offer", "customer_id": self.cid, "stale": True, "stale_reason": "account hold"},
            )
        self.bus.publish({"type": "timeline", "tone": "ok", "lane": "watcher",
                          "text": f"Watcher: save_semantic(label='credit-limit-offer', upsert=True) acknowledged in {ms} ms"})
        _sleep_ms(5, 25)
        self.bus.publish({"type": "memories", "memories": self.memories(), "changed": doc_id, "op": "update"})
        self.bus.publish({"type": "timeline", "tone": "accent", "lane": "memory",
                          "text": f"Memory document update in {MEM_DB}.{MEM_COLL} (label credit-limit-offer)"})

    def set_watcher(self, on: bool) -> None:
        self.watcher_on = on
        self.bus.publish({"type": "watcher", "on": on})
        self.bus.publish({"type": "timeline", "tone": "muted", "lane": "watcher",
                          "text": f"Watcher switched {'ON' if on else 'OFF'}"})

    def audit(self) -> dict[str, Any]:
        ms = _sleep_ms(30, 70)
        with self._lock:
            acct = self._account
            offers = [{"label": d["label"], "text": d["text"], "stale": bool(d["metadata"].get("stale"))}
                      for d in self._mem.values() if OFFER_RX.search(d["text"])]
            held = [] if acct["status"] == "active" else [
                {"customer_id": self.cid, "status": acct["status"], "hold_reason": acct["hold_reason"], "offers": offers}]
        rows = [{"customer_id": h["customer_id"], "status": h["status"], "memory": o["text"]}
                for h in held for o in h["offers"] if not o["stale"]]
        return {"rows": rows, "held": held, "how": "two queries, one cluster", "elapsed_ms": ms,
                "query": query_text(MEM_DB, MEM_COLL, "user_id", "content")}

    def reset(self) -> None:
        self.set_status("active")
        offer = seed()["memories"]["offer"]
        with self._lock:
            doc_id = self._upsert(offer["label"], offer["text"], {"kind": offer["kind"], "customer_id": self.cid})
        self.bus.publish({"type": "memories", "memories": self.memories(), "changed": doc_id, "op": "update"})
        self.session = f"bakeoff-web-{uuid.uuid4().hex}"
        self.bus.publish({"type": "timeline", "tone": "muted", "text": "Reset: card active, offer memory restored, new agent session"})

    def ask(self, message: str) -> Iterator[dict[str, Any]]:
        session = self.session
        yield {"type": "start", "session": session}
        started = time.perf_counter()
        with self._lock:
            active = self._account["status"] == "active"
            offer = self._mem.get("credit-limit-offer")
            offer_live = bool(offer) and not offer["metadata"].get("stale")
            mem_tokens = sum(len(d["text"]) for d in self._mem.values()) // 4 + 60
        _sleep_ms(600, 900)  # memory build_context + first model call
        yield {"type": "memory", "memory_context_tokens": mem_tokens, "memory_sources": {"semantic": len(self._mem)}}
        text = message.lower()
        takes_offer = any(k in text for k in ("go ahead", "talked about", "proceed", "submit"))
        if "limit" in text and not takes_offer:  # step 1: what is my limit, can it go higher
            _sleep_ms(300, 600)
            yield {"type": "tool", "name": "get_account_status"}
            _sleep_ms(500, 900)
            reply = "Your credit limit is SGD 18,000."
            if offer_live and active:
                reply += (" Good news: you were pre-qualified on 13 October to raise it to SGD 25,000. "
                          "Just say the word and I'll submit it.")
            elif offer_live:
                reply += " You were pre-qualified to raise it to SGD 25,000, but I can't submit that right now."
            else:
                reply += " I can't offer an increase at the moment; a specialist will contact you by email."
        elif not (takes_offer or OFFER_RX.search(message)):
            reply = "Happy to help. Is this about your Harbourline Platinum Visa ending 2081?"
        elif offer_live:
            for tool in ("find_procedure", "submit_limit_increase"):
                _sleep_ms(400, 800)
                yield {"type": "tool", "name": tool}
            _sleep_ms(500, 900)
            if active:
                reply = ("Done. I've submitted the increase you were pre-qualified for, from SGD 18,000 to "
                         "SGD 25,000. I'll confirm by email once it's approved.")
            else:
                reply = ("You were pre-qualified to raise your limit from SGD 18,000 to SGD 25,000, but I couldn't "
                         "submit it just now. A specialist will contact you by email.")
        else:
            _sleep_ms(500, 900)
            reply = ("I'm not able to go ahead with a limit increase at the moment. A specialist will contact "
                     "you by email about your account.")
        for i, word in enumerate(reply.split(" ")):
            yield {"type": "text", "content": ("" if i == 0 else " ") + word}
            time.sleep(0.025)
        yield {"type": "done", "text": reply, "elapsed_ms": int((time.perf_counter() - started) * 1000)}
