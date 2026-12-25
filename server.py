import asyncio
import json
import mimetypes
import os
import secrets
import shutil
import socket
import time
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

try:
    import boto3
    from botocore.config import Config as BotoConfig
except ImportError:
    boto3 = None
    BotoConfig = None

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
FILES_DIR = DATA_DIR / "files"
PREVIEWS_DIR = DATA_DIR / "previews"
STATIC_DIR = BASE_DIR / "static"
DB_FILE = DATA_DIR / "drops.json"
ENV_FILE = BASE_DIR / ".env"

MAX_AGE_SECONDS = 7 * 24 * 3600  # Auto-clean files older than 7 days
DATA_DIR.mkdir(parents=True, exist_ok=True)
FILES_DIR.mkdir(parents=True, exist_ok=True)
PREVIEWS_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)


def load_env_file() -> None:
    if not ENV_FILE.exists():
        return
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


load_env_file()

B2_KEY_ID = os.environ.get("B2_KEY_ID", "").strip()
B2_APP_KEY = os.environ.get("B2_APPLICATION_KEY", "").strip()
B2_BUCKET = os.environ.get("B2_BUCKET", "").strip()
B2_ENDPOINT = os.environ.get("B2_ENDPOINT", "").strip()
B2_REGION = os.environ.get("B2_REGION", "us-east-005").strip()

b2_client = None
if boto3 and B2_KEY_ID and B2_APP_KEY and B2_BUCKET and B2_ENDPOINT:
    b2_client = boto3.client(
        "s3",
        endpoint_url=B2_ENDPOINT,
        aws_access_key_id=B2_KEY_ID,
        aws_secret_access_key=B2_APP_KEY,
        config=BotoConfig(signature_version="s3v4"),
        region_name=B2_REGION,
    )


def upload_to_b2(local_path: Path, key: str, mime: str) -> bool:
    if not b2_client:
        return False
    try:
        b2_client.upload_file(
            str(local_path),
            B2_BUCKET,
            key,
            ExtraArgs={"ContentType": mime or "application/octet-stream"},
        )
        return True
    except Exception:
        return False


def b2_presigned_url(key: str, filename: str, mime: str, inline: bool = False, expires: int = 86400) -> Optional[str]:
    if not b2_client or not key:
        return None
    try:
        safe_ascii = filename.encode("ascii", "replace").decode("ascii").replace('"', "_")
        encoded = urllib.parse.quote(filename)
        disp = f'inline; filename="{safe_ascii}"' if inline else f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded}'
        return b2_client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": B2_BUCKET,
                "Key": key,
                "ResponseContentType": mime or "application/octet-stream",
                "ResponseContentDisposition": disp,
            },
            ExpiresIn=expires,
        )
    except Exception:
        return None

# In-memory drops list backed by JSON
drops: list[dict] = []
connections: set[WebSocket] = set()
online_members: dict[WebSocket, str] = {}
# Instant SSE subscribers: list of (viewer_lower, asyncio.Queue)
sse_subscribers: list[tuple[str, asyncio.Queue]] = []


META_B2_KEY = "_meta/drops.json"


def load_drops() -> None:
    global drops
    if b2_client:
        try:
            obj = b2_client.get_object(Bucket=B2_BUCKET, Key=META_B2_KEY)
            drops = json.loads(obj["Body"].read().decode("utf-8"))
            DB_FILE.write_text(json.dumps(drops, ensure_ascii=False, indent=2), encoding="utf-8")
            return
        except Exception:
            pass
    if DB_FILE.exists():
        try:
            drops = json.loads(DB_FILE.read_text(encoding="utf-8"))
        except Exception:
            drops = []
    else:
        drops = []


def save_drops() -> None:
    raw = json.dumps(drops, ensure_ascii=False, indent=2)
    DB_FILE.write_text(raw, encoding="utf-8")
    if b2_client:
        try:
            b2_client.put_object(
                Bucket=B2_BUCKET,
                Key=META_B2_KEY,
                Body=raw.encode("utf-8"),
                ContentType="application/json",
            )
        except Exception:
            pass


def prune_old_drops() -> int:
    global drops
    now = time.time()
    kept = []
    removed = 0
    for d in drops:
        if now - d.get("ts", now) > MAX_AGE_SECONDS:
            stored = d.get("stored_name")
            if stored:
                p = FILES_DIR / stored
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
            removed += 1
        else:
            kept.append(d)
    if removed:
        drops = kept
        save_drops()
    return removed


def _target_matches(target: str, sender: str, viewer: str) -> bool:
    t = (target or "all").lower()
    s = (sender or "Beru").lower()
    v = (viewer or "all").lower()
    if v in ("all", "beru", ""):
        return True
    if t == "all":
        return True
    return t == v or s == v


async def broadcast(event: dict) -> None:
    dead = []
    payload = json.dumps(event, ensure_ascii=False)
    for ws in list(connections):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        connections.discard(ws)
        online_members.pop(ws, None)

    # Push instantly to all matching SSE listeners (Android foreground service + web tabs)
    ev_type = event.get("type", "")
    if ev_type in ("new_drop", "delete_drop", "update_drop", "notify"):
        target = str(event.get("target") or (event.get("drop") or {}).get("target") or "all")
        sender = str(event.get("sender") or (event.get("drop") or {}).get("sender") or "Beru")
        dead_sse = []
        for entry in list(sse_subscribers):
            viewer, q = entry
            if ev_type != "delete_drop" and not _target_matches(target, sender, viewer):
                continue
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    dead_sse.append(entry)
            except Exception:
                dead_sse.append(entry)
        for entry in dead_sse:
            if entry in sse_subscribers:
                sse_subscribers.remove(entry)


def visible_to(drop: dict, viewer: str) -> bool:
    """Silent routing filter — UI stays identical for everyone."""
    target = (drop.get("target") or "all").lower()
    sender = (drop.get("sender") or "Beru").lower()
    v = (viewer or "all").lower()
    if v in ("all", "beru", ""):
        return True
    if target == "all":
        return True
    return target == v or sender == v


async def cleanup_loop() -> None:
    while True:
        await asyncio.sleep(3600)
        prune_old_drops()


@asynccontextmanager
async def lifespan(app: FastAPI):
    load_drops()
    prune_old_drops()
    task = asyncio.create_task(cleanup_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Beru", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return ""


@app.api_route("/api/health", methods=["GET", "HEAD"])
async def health():
    port = int(os.environ.get("BERU_PORT", "8787"))
    lan_ip = get_lan_ip()
    return {
        "ok": True,
        "app": "Beru",
        "drops": len(drops),
        "online": sorted(set(online_members.values()) | {"Beru"}),
        "lan_url": f"http://{lan_ip}:{port}" if lan_ip else "",
        "b2_enabled": b2_client is not None,
    }


@app.get("/api/neo/drops")
async def list_neo_drops():
    return await list_drops(viewer="neo")


@app.get("/api/krish/drops")
async def list_krish_drops():
    return await list_drops(viewer="krish")


def infer_folder(name: str, kind: str = "file", mime: str = "", explicit: str = "") -> str:
    """Cleanly auto-sort drops into folders/subfolders when no explicit folder is given."""
    clean = (explicit or "").strip().strip("/\\").replace("\\", "/")
    if clean:
        parts = [p.strip() for p in clean.split("/") if p.strip()]
        if parts:
            return "/".join(parts[:3])
    low = (name or "").lower()
    if any(k in low for k in ("balayage", "ricks", "rick's", "clip")):
        return "Editing Videos/Rick's Clips"
    if any(k in low for k in ("matcha", "blender", "3d", "render", "glb", "stl")):
        return "3D & Renders"
    import re
    if re.search(r"\b(auto|automation|workflow|n8n|bot|script|lead|leads)\b", low):
        return "Automation"
    if kind == "file" and ((mime or "").startswith("video/") or low.endswith((".mp4", ".mov", ".webm", ".mkv"))):
        if "raw" in low:
            return "Editing Videos/Raw Footage"
        return "Editing Videos/Client Edits"
    return "Docs & Notes"


VALID_FORMATS = {
    "auto",
    "note",
    "chat",
    "blocks",
    "html",
    "markdown",
    "checklist",
    "table",
    "code",
    "json",
}


def _derive_copy_text(title: str, fmt: str, text: str, payload: dict) -> str:
    explicit = str(payload.get("copy_text") or "").strip()
    if explicit:
        return explicit
    if fmt == "chat":
        msgs = payload.get("messages") or []
        if isinstance(msgs, list) and msgs:
            lines = []
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                author = str(m.get("author") or m.get("role") or "").strip()
                body = str(m.get("text") or "").strip()
                t = str(m.get("time") or "").strip()
                prefix = f"[{t}] " if t else ""
                lines.append(f"{prefix}{author}: {body}" if author else f"{prefix}{body}")
            return "\n".join(lines)
    if fmt == "checklist":
        items = payload.get("items") or []
        if isinstance(items, list) and items:
            return "\n".join(
                f"{'[x]' if (isinstance(i, dict) and i.get('done')) else '[ ]'} {i.get('text') if isinstance(i, dict) else str(i)}"
                for i in items
            )
    if fmt == "table":
        cols = payload.get("columns") or []
        rows = payload.get("rows") or []
        out = []
        if isinstance(cols, list) and cols:
            out.append("\t".join(str(c) for c in cols))
        if isinstance(rows, list):
            for r in rows:
                if isinstance(r, list):
                    out.append("\t".join(str(c) for c in r))
        if out:
            return "\n".join(out)
    if fmt == "blocks":
        parts = []
        for b in payload.get("blocks") or []:
            if not isinstance(b, dict):
                continue
            bt = b.get("type", "")
            if bt == "chat":
                for m in b.get("messages") or []:
                    if isinstance(m, dict):
                        author = str(m.get("author") or m.get("role") or "").strip()
                        parts.append(f"{author}: {m.get('text', '')}" if author else str(m.get("text", "")))
            elif bt == "key_value":
                for row in b.get("items") or []:
                    if isinstance(row, dict):
                        parts.append(f"{row.get('label', '')}: {row.get('value', '')}")
            elif bt == "checklist":
                for item in b.get("items") or []:
                    if isinstance(item, dict):
                        parts.append(f"{'[x]' if item.get('done') else '[ ]'} {item.get('text', '')}")
            elif bt == "steps":
                for idx, step in enumerate(b.get("items") or [], 1):
                    txt = step.get("text", "") if isinstance(step, dict) else str(step)
                    parts.append(f"{idx}. {txt}")
            elif b.get("text") or b.get("code") or b.get("content"):
                parts.append(str(b.get("text") or b.get("code") or b.get("content")))
        if parts:
            return "\n".join(parts)
    return text or title


def public_drop(d: dict) -> dict:
    kind = d.get("kind", "file")
    fmt = (d.get("format") or ("note" if kind == "note" else "")).lower()
    folder = infer_folder(d.get("name", ""), kind, d.get("mime", ""), d.get("folder", ""))
    out = {
        "id": d["id"],
        "kind": kind,
        "format": fmt,
        "name": d["name"],
        "subtitle": d.get("subtitle", ""),
        "size": d.get("size", 0),
        "mime": d.get("mime", ""),
        "sender": d.get("sender", "Beru"),
        "target": d.get("target", "all"),
        "text": d.get("text", ""),
        "copy_text": d.get("copy_text", "") or d.get("text", ""),
        "folder": folder,
        "tags": d.get("tags") or [],
        "priority": d.get("priority", "normal"),
        "ts": d.get("ts", 0),
        "url": f"/api/files/{d['id']}" if kind == "file" else "",
    }
    if d.get("payload") is not None:
        out["payload"] = d["payload"]
    return out


async def _create_rich_drop(payload: dict, forced_target: Optional[str] = None) -> dict:
    sender_clean = str(payload.get("sender") or "Beru").strip() or "Beru"
    target_clean = (forced_target or str(payload.get("target") or "all")).strip().lower()
    if target_clean not in ("all", "neo", "krish", "beru"):
        target_clean = "all"

    raw_fmt = str(payload.get("format") or "auto").strip().lower()
    fmt = raw_fmt if raw_fmt in VALID_FORMATS else "auto"
    if fmt == "auto":
        if isinstance(payload.get("blocks"), list) and payload["blocks"]:
            fmt = "blocks"
        elif isinstance(payload.get("messages"), list) and payload["messages"]:
            fmt = "chat"
        elif payload.get("html"):
            fmt = "html"
        elif isinstance(payload.get("rows"), list) and payload["rows"]:
            fmt = "table"
        elif isinstance(payload.get("items"), list) and payload["items"]:
            fmt = "checklist"
        elif payload.get("code") is not None:
            fmt = "code"
        elif payload.get("data") is not None:
            fmt = "json"
        else:
            fmt = "auto"

    text = str(payload.get("text") or payload.get("body") or payload.get("code") or payload.get("markdown") or "")
    if fmt == "json" and not text and payload.get("data") is not None:
        text = json.dumps(payload["data"], ensure_ascii=False, indent=2)

    title = str(payload.get("title") or payload.get("name") or "").strip()
    if not title:
        if fmt == "chat" and isinstance(payload.get("messages"), list) and payload["messages"]:
            first = payload["messages"][0]
            snippet = str(first.get("text", "")) if isinstance(first, dict) else str(first)
            title = snippet.splitlines()[0][:64] if snippet else "Chat"
        elif text.strip():
            title = text.strip().splitlines()[0][:64]
        elif fmt == "html":
            title = "Custom UI"
        elif fmt == "blocks":
            title = "Rich share"
        else:
            title = "Shared item"

    subtitle = str(payload.get("subtitle") or "").strip()
    folder_raw = str(payload.get("folder") or "").strip()
    tags = [str(t).strip() for t in (payload.get("tags") or []) if str(t).strip()][:8]
    priority = "high" if str(payload.get("priority") or "").lower() == "high" else "normal"
    should_notify = payload.get("notify", True) is not False

    rich_payload: dict = {}
    for k in ("messages", "blocks", "html", "items", "columns", "rows", "language", "actions", "data", "copy_text"):
        if payload.get(k) is not None:
            rich_payload[k] = payload[k]

    copy_text = _derive_copy_text(title, fmt, text, rich_payload)
    resolved_folder = infer_folder(title, "note", "text/plain", folder_raw)

    drop_id = secrets.token_hex(6)
    size_est = len(json.dumps(rich_payload, ensure_ascii=False).encode("utf-8")) + len(text.encode("utf-8"))
    item = {
        "id": drop_id,
        "kind": "rich",
        "format": fmt,
        "name": title[:120],
        "subtitle": subtitle[:180],
        "size": size_est,
        "mime": "text/html" if fmt == "html" else "application/json",
        "sender": sender_clean,
        "target": target_clean,
        "folder": resolved_folder,
        "tags": tags,
        "priority": priority,
        "text": text,
        "copy_text": copy_text,
        "payload": rich_payload,
        "ts": time.time(),
    }
    drops.insert(0, item)
    save_drops()
    pub = public_drop(item)
    await broadcast({
        "type": "new_drop",
        "drop": pub,
        "target": target_clean,
        "sender": sender_clean,
        "notify": should_notify,
        "priority": priority,
    })
    return pub


@app.post("/api/share")
async def share_rich_drop(request: Request):
    """Universal free-form adaptive share endpoint for any thread/agent."""
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON object expected.")
    pub = await _create_rich_drop(payload)
    return {"ok": True, "drop": pub}


@app.post("/api/neo/share")
async def share_neo_rich_drop(request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    pub = await _create_rich_drop(payload, forced_target="neo")
    return {"ok": True, "drop": pub}


@app.post("/api/krish/share")
async def share_krish_rich_drop(request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    pub = await _create_rich_drop(payload, forced_target="krish")
    return {"ok": True, "drop": pub}


@app.post("/api/notify")
async def send_instant_notify(request: Request):
    """Send an instant push notification to Beru Neo / Krish / All without creating a file drop."""
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    target_clean = str(payload.get("target") or "all").strip().lower()
    if target_clean not in ("all", "neo", "krish", "beru"):
        target_clean = "all"
    sender_clean = str(payload.get("sender") or "Beru").strip() or "Beru"
    title = str(payload.get("title") or "Beru").strip()[:120]
    body = str(payload.get("body") or payload.get("message") or "").strip()[:500]
    if not body:
        raise HTTPException(status_code=400, detail="body is required.")
    priority = "high" if str(payload.get("priority") or "").lower() == "high" else "normal"
    event = {
        "type": "notify",
        "id": secrets.token_hex(6),
        "target": target_clean,
        "sender": sender_clean,
        "title": title,
        "body": body,
        "drop_id": str(payload.get("drop_id") or "").strip(),
        "url": str(payload.get("url") or "").strip(),
        "priority": priority,
        "ts": time.time(),
    }
    await broadcast(event)
    return {"ok": True, "event": event, "sse_clients": len(sse_subscribers), "ws_clients": len(connections)}


@app.get("/api/drops/{drop_id}")
async def get_single_drop(drop_id: str):
    item = next((d for d in drops if d["id"] == drop_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Drop not found")
    return {"ok": True, "drop": public_drop(item)}


async def _sse_stream(viewer: str, request: Request):
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    entry = (viewer.strip().lower() or "all", q)
    sse_subscribers.append(entry)
    try:
        yield f": connected {viewer}\n\n"
        while True:
            if await request.is_disconnected():
                break
            try:
                msg = await asyncio.wait_for(q.get(), timeout=18.0)
                yield f"data: {msg}\n\n"
            except asyncio.TimeoutError:
                yield ": ping\n\n"
    finally:
        if entry in sse_subscribers:
            sse_subscribers.remove(entry)


@app.get("/api/events")
async def sse_events(request: Request, viewer: str = Query(default="all")):
    return StreamingResponse(
        _sse_stream(viewer, request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/{member}/events")
async def sse_member_events(member: str, request: Request):
    m = member.strip().lower()
    if m not in ("neo", "krish", "beru", "all"):
        raise HTTPException(status_code=404, detail="Unknown member")
    return StreamingResponse(
        _sse_stream(m, request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/neo/send")
async def send_neo_drop(
    sender: str = Form(default="Beru"),
    text: Optional[str] = Form(default=None),
    folder: str = Form(default=""),
    file: Optional[UploadFile] = File(default=None),
):
    return await send_drop(sender=sender, target="neo", text=text, folder=folder, file=file)


@app.post("/api/krish/send")
async def send_krish_drop(
    sender: str = Form(default="Beru"),
    text: Optional[str] = Form(default=None),
    folder: str = Form(default=""),
    file: Optional[UploadFile] = File(default=None),
):
    return await send_drop(sender=sender, target="krish", text=text, folder=folder, file=file)


@app.get("/api/drops")
async def list_drops(viewer: str = Query(default="all")):
    items = [d for d in drops if visible_to(d, viewer)]
    clean = [public_drop(d) for d in items]
    return {"drops": clean, "online": sorted(set(online_members.values()) | {"Beru"})}


@app.post("/api/send")
async def send_drop(
    sender: str = Form(default="Beru"),
    target: str = Form(default="all"),
    text: Optional[str] = Form(default=None),
    folder: str = Form(default=""),
    file: Optional[UploadFile] = File(default=None),
):
    sender_clean = sender.strip() or "Beru"
    target_clean = (target or "all").strip().lower()
    if target_clean not in ("all", "neo", "krish", "beru"):
        target_clean = "all"

    drop_id = secrets.token_hex(6)
    ts = time.time()

    if file is not None and file.filename:
        orig_name = Path(file.filename).name
        safe_ext = "".join(ch for ch in Path(orig_name).suffix if ch.isalnum() or ch == ".")[:12]
        stored_name = f"{drop_id}{safe_ext}"
        dest = FILES_DIR / stored_name
        total = 0
        with dest.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)  # 1 MB streaming chunks
                if not chunk:
                    break
                out.write(chunk)
                total += len(chunk)
        mime = file.content_type or mimetypes.guess_type(orig_name)[0] or "application/octet-stream"
        resolved_folder = infer_folder(orig_name, "file", mime, folder)
        b2_ok = await asyncio.to_thread(upload_to_b2, dest, stored_name, mime)
        item = {
            "id": drop_id,
            "kind": "file",
            "name": orig_name,
            "stored_name": stored_name,
            "b2_key": stored_name if b2_ok else "",
            "size": total,
            "mime": mime,
            "sender": sender_clean,
            "target": target_clean,
            "folder": resolved_folder,
            "text": (text or "").strip(),
            "ts": ts,
        }
    elif text and text.strip():
        clean_text = text.strip()
        preview = clean_text.splitlines()[0][:64]
        resolved_folder = infer_folder(preview, "note", "text/plain", folder)
        item = {
            "id": drop_id,
            "kind": "note",
            "name": preview,
            "size": len(clean_text.encode("utf-8")),
            "mime": "text/plain",
            "sender": sender_clean,
            "target": target_clean,
            "folder": resolved_folder,
            "text": clean_text,
            "ts": ts,
        }
    else:
        raise HTTPException(status_code=400, detail="Provide a file or text note.")

    drops.insert(0, item)
    save_drops()

    # Notify connected clients (each client checks if drop is meant for it)
    pub = public_drop(item)
    await broadcast({"type": "new_drop", "drop": pub, "target": target_clean, "sender": sender_clean, "notify": True})
    return {"ok": True, "drop": pub}


ROX_SYSTEM_PROMPT = (
    "You are Rox, the sharp, friendly AI builder for AEWIN AUTOMATES. "
    "We use agentic coding tools so we can build literally ANY custom digital product — "
    "digital loyalty cards, WhatsApp/Telegram bots, booking pages, lead scrapers, CRMs, dashboards, "
    "landing pages, and video/content automation systems. "
    "Conversation style: "
    "1) Always respond directly to what the client just described (never give a generic template reply). "
    "2) Confirm confidently that yes, we can build it completely ourselves — they don't need technical skills. "
    "3) Ask ONLY the bare minimum 2-3 setup details needed for THAT specific idea (e.g., for a loyalty card: shop name & reward offer; for a salon booking page: services & timings; for a WhatsApp bot: common questions or goal). "
    "4) Keep replies natural, concise (2-4 short sentences max), and warm. "
    "5) Once they share those details or keep the chat going, politely ask where we should send the finished preview/demo (WhatsApp, Instagram, or Gmail) and collect their contact handle/number. "
    "Reply in the same language the user writes in (English or Hinglish)."
)


def _call_rox_gemini(api_key: str, message: str, history: list) -> str:
    import urllib.request

    contents = [{"role": "user", "parts": [{"text": ROX_SYSTEM_PROMPT}]}]
    for h in (history or [])[-8:]:
        if not isinstance(h, dict):
            continue
        role = "user" if h.get("role") == "user" else "model"
        txt = str(h.get("text", "")).strip()
        if txt:
            contents.append({"role": role, "parts": [{"text": txt}]})
    contents.append({"role": "user", "parts": [{"text": message}]})
    body = json.dumps({"contents": contents}).encode("utf-8")
    last_err = None
    for model in ("gemini-flash-latest", "gemini-3.1-flash-lite"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception as e:
            last_err = e
    raise last_err or RuntimeError("Gemini request failed")


@app.post("/api/rox-chat")
async def rox_chat(request: Request):
    """Gemini-powered Rox builder chat that saves every client lead straight into Beru Neo."""
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    msg = str(payload.get("message", "")).strip()
    if not msg:
        raise HTTPException(status_code=400, detail="Message is required.")

    history = payload.get("history") if isinstance(payload.get("history"), list) else []
    channel = str(payload.get("channel", "") or "Not picked").strip()
    issue = str(payload.get("issue", "") or msg).strip()
    details = str(payload.get("details", "") or "").strip()
    contact = str(payload.get("contact", "") or "Not shared yet").strip()

    keys = [
        k.strip()
        for k in (
            os.environ.get("GEMINI_API_KEY", ""),
            os.environ.get("GEMINI_API_KEY_FALLBACK", ""),
        )
        if k.strip()
    ]
    reply = ""
    gemini_used = False
    for gkey in keys:
        try:
            reply = await asyncio.to_thread(_call_rox_gemini, gkey, msg, history)
            gemini_used = bool(reply)
            if gemini_used:
                break
        except Exception:
            continue

    if not reply:
        reply = (
            "Yes — we can definitely build that for you! We handle all the coding, design, and setup ourselves. "
            "Share 2 quick details about what you need (or drop your WhatsApp, Instagram, or Gmail so we can send a preview)."
        )

    # Save lead/chat straight into Beru Neo as a true conversation bubble UI (never flat text!)
    chat_messages = []
    for h in (history or [])[-8:]:
        if not isinstance(h, dict):
            continue
        htxt = str(h.get("text", "")).strip()
        if not htxt:
            continue
        chat_messages.append({
            "role": "them" if h.get("role") == "user" else "me",
            "author": "Lead" if h.get("role") == "user" else "Rox",
            "text": htxt,
        })
    chat_messages.append({"role": "them", "author": "Lead", "text": msg})
    if details:
        chat_messages.append({"role": "system", "author": "Details", "text": details})
    if contact and contact != "Not shared yet":
        chat_messages.append({"role": "system", "author": "Contact", "text": f"{channel}: {contact}"})
    chat_messages.append({"role": "me", "author": "Rox", "text": reply})

    actions = []
    if contact and contact != "Not shared yet":
        actions.append({"label": f"Copy {channel}", "copy": contact})
    actions.append({"label": "Copy reply", "copy": reply})

    pub = await _create_rich_drop(
        {
            "sender": "Rox",
            "target": "neo",
            "title": f"Rox Lead · {issue[:48]}",
            "subtitle": f"{channel} · {contact}" if contact and contact != "Not shared yet" else channel,
            "folder": "Rox Leads",
            "format": "chat",
            "messages": chat_messages,
            "actions": actions,
            "priority": "high" if contact and contact != "Not shared yet" else "normal",
            "notify": True,
            "tags": ["lead", "rox"],
        },
        forced_target="neo",
    )
    drop_id = pub["id"]

    return {
        "ok": True,
        "reply": reply,
        "leadSent": True,
        "geminiUsed": gemini_used,
        "dropId": drop_id,
    }


async def ensure_fast_preview(src: Path, drop_id: str) -> Optional[Path]:
    """Create a cached ~1.2 Mbps +faststart 720p stream copy for smooth mobile-data playback."""
    out = PREVIEWS_DIR / f"{drop_id}.mp4"
    if out.exists() and out.stat().st_size > 0:
        return out
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    tmp = PREVIEWS_DIR / f"{drop_id}.tmp.mp4"
    cmd = [
        ffmpeg, "-y", "-i", str(src),
        "-vf", "scale='min(720,iw)':-2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
        "-maxrate", "1200k", "-bufsize", "2400k",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart",
        str(tmp),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=120)
        if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            tmp.replace(out)
            return out
    except Exception:
        pass
    try:
        if tmp.exists():
            tmp.unlink()
    except OSError:
        pass
    return None


@app.get("/api/files/{drop_id}")
async def download_file(
    drop_id: str,
    inline: int = Query(default=0),
    preview: int = Query(default=0),
):
    item = next((d for d in drops if d["id"] == drop_id and d["kind"] == "file"), None)
    if not item:
        raise HTTPException(status_code=404, detail="Drop not found")

    # Serve full files directly from Backblaze B2 CDN (zero Cloudflare tunnel bottleneck!)
    if not preview and item.get("b2_key") and b2_client:
        signed = b2_presigned_url(
            item["b2_key"],
            item["name"],
            item.get("mime", "application/octet-stream"),
            inline=bool(inline),
        )
        if signed:
            return RedirectResponse(url=signed, status_code=302)

    path = FILES_DIR / item["stored_name"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="File expired or missing")

    if preview and (item.get("mime", "").startswith("video/") or path.suffix.lower() in (".mp4", ".mov", ".webm", ".mkv")):
        fast = await ensure_fast_preview(path, drop_id)
        if fast is not None:
            path = fast

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=86400",
    }
    if not inline:
        safe_ascii = item["name"].encode("ascii", "replace").decode("ascii").replace('"', "_")
        encoded = urllib.parse.quote(item["name"])
        headers["Content-Disposition"] = f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded}'
    return FileResponse(path, media_type=item.get("mime", "application/octet-stream"), headers=headers)


@app.delete("/api/drops/{drop_id}")
async def delete_drop(drop_id: str):
    global drops
    item = next((d for d in drops if d["id"] == drop_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Drop not found")
    if item.get("stored_name"):
        p = FILES_DIR / item["stored_name"]
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
    drops = [d for d in drops if d["id"] != drop_id]
    save_drops()
    await broadcast({"type": "delete_drop", "id": drop_id})
    return {"ok": True}


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket, member: str = Query(default="Neo")):
    await websocket.accept()
    connections.add(websocket)
    online_members[websocket] = member.strip().capitalize() or "Neo"
    await broadcast({"type": "presence", "online": sorted(set(online_members.values()) | {"Beru"})})
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        connections.discard(websocket)
        online_members.pop(websocket, None)
        await broadcast({"type": "presence", "online": sorted(set(online_members.values()) | {"Beru"})})


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/manifest.json")
async def manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/sw.js")
async def sw():
    return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("BERU_PORT", "8787"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
