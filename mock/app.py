"""The mock system of record over HTTP:  uvicorn mock.app:app
MOCK_DATA is a comma-separated list of data files; their collections and registries are merged."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .record import RecordStore, Timeout


def load_data() -> dict:
    merged: dict = {"registry": {}, "collections": {}}
    for path in filter(None, os.environ.get("MOCK_DATA", "").split(",")):
        data = json.loads(Path(path.strip()).read_text())
        merged["registry"].update(data.get("registry", {}))
        merged["collections"].update(data.get("collections", {}))
    return merged


store = RecordStore(load_data())
app = FastAPI(title="mock system of record")


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.api_route("/{path:path}", methods=["GET", "POST", "DELETE"])
async def anything(path: str, request: Request):
    raw = await request.body()
    body = json.loads(raw) if raw else None
    full = "/" + path + (f"?{request.url.query}" if request.url.query else "")
    try:
        status, reply = await asyncio.to_thread(store.handle, request.method, full, body, dict(request.headers))
    except Timeout:
        await asyncio.sleep(float(os.environ.get("MOCK_TIMEOUT_SECONDS", "30")))     # the reply never comes in time
        return JSONResponse({"error": "timeout"}, status_code=504)
    return JSONResponse(reply, status_code=status)
