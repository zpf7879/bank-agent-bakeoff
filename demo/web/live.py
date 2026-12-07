"""Live backend: the deployed Side B agent and the Atlas cluster that holds both bank data and memory.

Reuses the scripts the CLI demo runs, so the web page and the terminal show the same thing:
  clients.SideB.chunks      the deployed agent (invokeStream)
  stale_watcher             withdraw_offer(), the memory upsert the watcher makes
  audit_join                memory_db_name(), find_stale()

Environment: MONGODB_URI, BANK_DB, AE_PROJECT_ID, AE_WORKSPACE_ID, AE_CLIENT_ID,
AE_CLIENT_SECRET, MEMORY_SEMANTIC_COLL, MEMORY_USER_FIELD, MEMORY_TEXT_FIELD.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Iterator

from bson import ObjectId
from pymongo import MongoClient

import audit_join
from _common import access_token, seed
from clients import SideB
from stale_watcher import PIPELINE as ACCOUNT_PIPELINE
from stale_watcher import withdraw_offer

TOKEN_TTL_S = 3000  # service-account tokens last one hour; renew early
# Fields the memory service updates when a memory is only read (retrieval counters).
READ_FIELDS = {"access_count", "last_accessed_at", "updated_at"}


def _ms(since: float) -> int:
    return int((time.perf_counter() - since) * 1000)


def _plain(value: Any, depth: int = 0) -> Any:
    """JSON-safe copy of a memory document for the raw view: vectors collapsed, ids as strings."""
    if isinstance(value, list) and value and isinstance(value[0], float):
        return f"<vector[{len(value)}]>"
    if isinstance(value, dict):
        return {k: _plain(v, depth + 1) for k, v in value.items()} if depth < 4 else "{...}"
    if isinstance(value, list):
        return [_plain(v, depth + 1) for v in value[:20]]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


class LiveBackend:
    mode = "live"

    def __init__(self, bus, customer_id: str) -> None:
        self.bus, self.cid = bus, customer_id
        self.client = MongoClient(os.environ["MONGODB_URI"], appname="bakeoff-web-demo")
        self.bank = self.client[os.getenv("BANK_DB", "harbourline")]
        self.coll_name = os.getenv("MEMORY_SEMANTIC_COLL", "semantic")
        self.user_field = os.getenv("MEMORY_USER_FIELD", "user_id")
        self.text_field = os.getenv("MEMORY_TEXT_FIELD", "text")
        self.mem_db = ""
        self.memories_coll = None
        self.agent = SideB()
        self.watcher_on = True
        # One agent session per demo run: Agent Engine reserves an agent instance per active
        # session for several minutes, and the pool is small. Reset starts a new run.
        self.session = f"bakeoff-web-{uuid.uuid4().hex}"
        self.streams = {"accounts": False, "memory": False}
        self._stop = threading.Event()
        self._mem_client: Any = None
        self._mem_minted = 0.0
        self._mem_lock = threading.Lock()

    # ---- lifecycle -------------------------------------------------------
    def start(self) -> None:
        self.mem_db = audit_join.memory_db_name(self.client)
        self.memories_coll = self.client[self.mem_db][self.coll_name]
        for target in (self._watch_accounts, self._watch_memory):
            threading.Thread(target=target, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _hosted_memory(self):
        """Memory SDK as the bakeoff service account: the same service the deployed agent writes to."""
        with self._mem_lock:
            if self._mem_client is None or time.time() - self._mem_minted > TOKEN_TTL_S:
                from agent_engine_sdk_memory import Memory

                if self._mem_client is not None:
                    self._mem_client.close()
                self._mem_client = Memory(service_account_token=access_token(), project_id=os.environ["AE_PROJECT_ID"])
                self._mem_minted = time.time()
            return self._mem_client

    # ---- reads -------------------------------------------------------------
    def account(self) -> dict[str, Any] | None:
        return _plain(self.bank.accounts.find_one({"customer_id": self.cid}, {"_id": 0}))

    def _label(self, doc: dict[str, Any]) -> str:
        """A memory's own label. A newer version written by upsert gets an auto label
        (sem_xxxxxxxx) from the platform, so take the label of the first version."""
        label = doc.get("label") or (doc.get("metadata") or {}).get("label") or ""
        lineage = str(doc.get("memory_lineage_id") or "")  # stored as a string, _id is an ObjectId
        if label.startswith("sem_") and lineage and lineage != str(doc.get("_id")) and ObjectId.is_valid(lineage):
            first = self.memories_coll.find_one({"_id": ObjectId(lineage)}, {"label": 1}) or {}
            label = first.get("label") or label
        return label or "(no label)"

    @staticmethod
    def _key(doc: dict[str, Any]) -> str:
        # Stays the same across versions, so the page can show the old text next to the new.
        return str(doc.get("memory_lineage_id") or doc.get("_id"))

    def memories(self) -> list[dict[str, Any]]:
        out = []
        for doc in self.memories_coll.find({self.user_field: self.cid, **audit_join.CURRENT}).limit(50):
            meta = doc.get("metadata") or {}
            out.append({
                "id": self._key(doc),
                "label": self._label(doc),
                "text": doc.get(self.text_field) or "",
                "kind": meta.get("kind") or doc.get("memory_type") or "",
                "stale": bool(meta.get("stale")),
                "updated": _plain(doc.get("updated_at") or doc.get("updatedAt") or doc.get("created_at")),
                "raw": _plain(doc),
            })
        out.sort(key=lambda m: m["label"])
        return out

    def snapshot(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "customer_id": self.cid,
            "account": self.account(),
            "memories": self.memories(),
            "watcher": self.watcher_on,
            "streams": dict(self.streams),
            "where": {"bank": f"{self.bank.name}.accounts", "memory": f"{self.mem_db}.{self.coll_name}",
                      "cluster": ", ".join(f"{h}:{p}" for h, p in list(self.client.nodes)[:1]) or "Atlas"},
        }

    # ---- change streams ------------------------------------------------------
    def _watch_forever(self, name: str, open_stream, on_change) -> None:
        while not self._stop.is_set():
            try:
                with open_stream() as stream:
                    self.streams[name] = True
                    self.bus.publish({"type": "status", "stream": name, "ok": True})
                    while not self._stop.is_set():
                        change = stream.try_next()
                        if change is not None:
                            on_change(change)
            except Exception as exc:
                self.streams[name] = False
                self.bus.publish({"type": "status", "stream": name, "ok": False})
                self.bus.publish({"type": "timeline", "tone": "warn",
                                  "text": f"{name} change stream dropped ({type(exc).__name__}); reconnecting"})
                self._stop.wait(3)

    def _watch_accounts(self) -> None:
        self._watch_forever(
            "accounts",
            lambda: self.bank.accounts.watch(ACCOUNT_PIPELINE, full_document="updateLookup", max_await_time_ms=500),
            self._on_account_change,
        )

    def _on_account_change(self, change: dict[str, Any]) -> None:
        doc = change.get("fullDocument") or {}
        if doc.get("customer_id") != self.cid:
            return
        status = doc.get("status")
        self.bus.publish({"type": "account", "account": _plain({k: v for k, v in doc.items() if k != "_id"})})
        self.bus.publish({"type": "timeline", "tone": "info", "lane": "stream",
                          "text": f"Change stream: accounts {change.get('operationType')}, status = {status}"})
        if status == "active":
            self.bus.publish({"type": "timeline", "tone": "muted", "lane": "watcher",
                              "text": "Watcher: account active, memory left as is"})
            return
        if not self.watcher_on:
            self.bus.publish({"type": "timeline", "tone": "warn", "lane": "watcher",
                              "text": "Watcher is OFF: offer memory left in place (stale)"})
            return
        started = time.perf_counter()
        withdraw_offer(self._hosted_memory(), self.cid)
        self.bus.publish({"type": "timeline", "tone": "ok", "lane": "watcher",
                          "text": f"Watcher: save_semantic(label='credit-limit-offer', upsert=True) acknowledged in {_ms(started)} ms"})

    def _watch_memory(self) -> None:
        pipeline = [{"$match": {"$or": [{f"fullDocument.{self.user_field}": self.cid},
                                        {"operationType": "delete"}]}}]
        self._watch_forever(
            "memory",
            lambda: self.memories_coll.watch(pipeline, full_document="updateLookup", max_await_time_ms=500),
            self._on_memory_change,
        )

    def _on_memory_change(self, change: dict[str, Any]) -> None:
        doc = change.get("fullDocument") or {}
        op = change.get("operationType")
        label = self._label(doc) if doc else ""
        self.bus.publish({"type": "memories", "memories": self.memories(), "changed": self._key(doc) if doc else "",
                          "op": op})
        # An upsert that changes the text makes a new version: the old one is updated to is_latest=false,
        # then the new one is inserted.
        changed = set((change.get("updateDescription") or {}).get("updatedFields") or {})
        if op == "update" and changed and changed <= READ_FIELDS:
            self.bus.publish({"type": "timeline", "tone": "muted", "lane": "memory",
                              "text": f"Memory: '{label}' read by the agent"})
            return
        if op == "update" and doc.get("is_latest") is False:
            what = f"version {doc.get('version')} of '{label}' marked superseded"
        elif op == "insert" and (doc.get("version") or 1) > 1:
            what = f"version {doc.get('version')} of '{label}' written"
        else:
            what = f"document {op}" + (f" ('{label}')" if label else "")
        self.bus.publish({"type": "timeline", "tone": "accent", "lane": "memory",
                          "text": f"Memory: {what} in {self.mem_db}.{self.coll_name}"})

    # ---- actions -------------------------------------------------------------
    def set_status(self, status: str) -> None:
        verb = "freezes" if status == "frozen" else "releases"
        self.bus.publish({"type": "timeline", "tone": "info", "lane": "bank",
                          "text": f"Fraud ops {verb} the card: accounts.update_one(status = {status})"})
        started = time.perf_counter()
        self.bank.accounts.update_one(
            {"customer_id": self.cid},
            {"$set": {"status": status, "hold_reason": "fraud review" if status != "active" else None}},
        )
        self.bus.publish({"type": "timeline", "tone": "info", "lane": "bank",
                          "text": f"Update committed (majority ack) in {_ms(started)} ms"})

    def set_watcher(self, on: bool) -> None:
        self.watcher_on = on
        self.bus.publish({"type": "watcher", "on": on})
        self.bus.publish({"type": "timeline", "tone": "muted", "lane": "watcher",
                          "text": f"Watcher switched {'ON' if on else 'OFF'}"})

    def audit(self) -> dict[str, Any]:
        started = time.perf_counter()
        args = (self.client, self.mem_db, self.coll_name, self.user_field, self.text_field)
        rows, how = audit_join.find_stale(*args)
        held = audit_join.held_report(*args)
        return {"rows": _plain(rows), "held": _plain(held), "how": how, "elapsed_ms": _ms(started),
                "query": audit_join.query_text(self.mem_db, self.coll_name, self.user_field, self.text_field)}

    def reset(self) -> None:
        self.set_status("active")
        offer = seed()["memories"]["offer"]
        self._hosted_memory().save_semantic(text=offer["text"], label=offer["label"], user_id=self.cid,
                                            metadata={"kind": offer["kind"], "customer_id": self.cid}, upsert=True)
        self.session = f"bakeoff-web-{uuid.uuid4().hex}"
        self.bus.publish({"type": "timeline", "tone": "muted", "text": "Reset: card active, offer memory restored, new agent session"})

    def ask(self, message: str) -> Iterator[dict[str, Any]]:
        session = self.session
        yield {"type": "start", "session": session}
        started = time.perf_counter()
        parts: list[str] = []
        for chunk in self.agent.chunks(message, session, self.cid):
            kind, meta = chunk.get("chunk_type"), chunk.get("metadata") or {}
            if kind == "text":
                parts.append(str(chunk.get("content") or ""))
                yield {"type": "text", "content": str(chunk.get("content") or "")}
            elif kind == "progress" and meta.get("phase") == "tool_start" and meta.get("tool_name") != "invoke_llm":
                yield {"type": "tool", "name": meta.get("tool_name")}
            elif kind == "memory":
                yield {"type": "memory", **json.loads(chunk.get("content") or "{}")}
            elif kind == "error":
                yield {"type": "error", "error": str(chunk.get("content") or chunk)}
                return
            elif kind == "done":
                yield {"type": "done", "text": str(chunk.get("content") or "") or "".join(parts),
                       "elapsed_ms": _ms(started)}
                return
        yield {"type": "done", "text": "".join(parts), "elapsed_ms": _ms(started)}
