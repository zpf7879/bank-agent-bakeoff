"""Scene 2 web demo, Side B: fraud freeze -> change stream -> agent memory updated in Atlas.

Run from the repo root with .env loaded:
  python demo/web/server.py            # live: deployed agent + your Atlas cluster
  python demo/web/server.py --mock     # offline rehearsal, nothing leaves the laptop
then open http://127.0.0.1:8765

Do not run side_b_atlas/scripts/stale_watcher.py at the same time: this server runs
the same watcher itself, so it can switch it on and off and time each step.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Iterator

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (HERE, ROOT / "demo", ROOT / "side_b_atlas" / "scripts"):
    sys.path.insert(0, str(p))

CUSTOMER_ID = "C-1001"
RUN_WINDOW_S = 60  # timeline entries within this long of a freeze show "+ms since freeze"


class Bus:
    """Fan-out of demo events to every open browser tab. publish() is safe from any thread."""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._t0: float | None = None
        self._lock = threading.Lock()

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def start_run(self) -> None:
        self._t0 = time.time()

    def publish(self, event: dict[str, Any]) -> None:
        if event.get("type") == "timeline":
            now = time.time()
            event.setdefault("t", int(now * 1000))
            if self._t0 and now - self._t0 < RUN_WINDOW_S:
                event.setdefault("dt", int((now - self._t0) * 1000))
        if self._loop is None:
            return
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            self._loop.call_soon_threadsafe(q.put_nowait, event)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subs.discard(q)


def sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, default=str)}\n\n"


def create_app(mock: bool) -> FastAPI:
    bus = Bus()
    if mock:
        from mock import MockBackend

        backend = MockBackend(bus, CUSTOMER_ID)
    else:
        from live import LiveBackend

        backend = LiveBackend(bus, CUSTOMER_ID)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        bus.bind(asyncio.get_running_loop())
        await asyncio.to_thread(backend.start)
        yield
        backend.stop()

    app = FastAPI(title="Card Agent Bake-off · Scene 2 · Side B", lifespan=lifespan)

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(HERE / "static" / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/events")
    async def events(request: Request) -> StreamingResponse:
        q = bus.subscribe()
        snapshot = await asyncio.to_thread(backend.snapshot)

        async def stream():
            try:
                yield sse({"type": "snapshot", **snapshot})
                while not await request.is_disconnected():
                    try:
                        yield sse(await asyncio.wait_for(q.get(), timeout=15))
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                bus.unsubscribe(q)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.post("/api/ask")
    async def ask(request: Request) -> StreamingResponse:
        body = await request.json()
        message = str(body.get("message") or "").strip()

        def stream() -> Iterator[str]:
            if not message:
                yield sse({"type": "error", "error": "empty message"})
                return
            try:
                for event in backend.ask(message):
                    yield sse(event)
            except Exception as exc:  # show the failure in the chat instead of a dead stream
                yield sse({"type": "error", "error": f"{type(exc).__name__}: {exc}"})

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.post("/api/account")
    async def set_status(request: Request) -> JSONResponse:
        status = (await request.json()).get("status")
        if status not in ("frozen", "active"):
            return JSONResponse({"error": "status must be frozen or active"}, status_code=400)
        if status == "frozen":
            bus.start_run()
        await asyncio.to_thread(backend.set_status, status)
        return JSONResponse({"ok": True})

    @app.post("/api/watcher")
    async def watcher(request: Request) -> JSONResponse:
        on = bool((await request.json()).get("on"))
        backend.set_watcher(on)
        return JSONResponse({"ok": True, "on": on})

    @app.post("/api/audit")
    async def audit() -> JSONResponse:
        return JSONResponse(await asyncio.to_thread(backend.audit))

    @app.post("/api/reset")
    async def reset() -> JSONResponse:
        await asyncio.to_thread(backend.reset)
        return JSONResponse({"ok": True})

    @app.exception_handler(Exception)
    async def _errors(_: Request, exc: Exception) -> JSONResponse:
        bus.publish({"type": "timeline", "tone": "warn", "text": f"{type(exc).__name__}: {exc}"})
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)

    return app


def main() -> None:
    import uvicorn

    p = argparse.ArgumentParser()
    p.add_argument("--mock", action="store_true", help="offline: fake agent and fake Atlas")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1", help="keep on localhost: the server holds your Atlas credentials")
    args = p.parse_args()
    print(f"Scene 2 demo ({'MOCK' if args.mock else 'LIVE'}) on http://{args.host}:{args.port}")
    uvicorn.run(create_app(args.mock), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
