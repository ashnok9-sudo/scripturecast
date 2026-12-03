"""ScriptureCast - Free, offline, cross-platform AI Bible projection & OBS server."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import requests
import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import bible_db
from speech_listener import AudioLevelMonitor, SpeechVerseListener, list_audio_devices

BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
STATIC_DIR = BUNDLE_DIR / "static"
PORT = 8000
MDNS_NAME = "scripturecast.local"


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class MdnsBroadcaster:
    """Announces scripturecast.local on the Wi-Fi/LAN so no IP typing is needed."""

    def __init__(self, port: int = PORT) -> None:
        self.port = port
        self._zc = None
        self._info = None

    def start(self) -> None:
        try:
            from zeroconf import ServiceInfo, Zeroconf

            ip = get_local_ip()
            self._zc = Zeroconf()
            self._info = ServiceInfo(
                "_http._tcp.local.",
                "ScriptureCast._http._tcp.local.",
                addresses=[socket.inet_aton(ip)],
                port=self.port,
                properties={"path": "/"},
                server=f"{MDNS_NAME}.",
            )
            self._zc.register_service(self._info)
            print(f"[mDNS] Broadcasting http://{MDNS_NAME}:{self.port} ({ip})")
        except Exception as exc:
            print(f"[mDNS] Could not start mDNS broadcaster: {exc}")

    def stop(self) -> None:
        try:
            if self._zc and self._info:
                self._zc.unregister_service(self._info)
                self._zc.close()
        except Exception:
            pass


class AppState:
    def __init__(self) -> None:
        self.primary_translation: str = "KJV"
        self.secondary_translation: str = "NONE"
        self.live_verse: Optional[Dict[str, Any]] = None
        self.next_verse_preview: Optional[Dict[str, Any]] = None
        self.preview_book: str = "John"
        self.preview_chapter: int = 3
        self.chapter_verses: List[Dict[str, Any]] = []
        self.history: List[Dict[str, Any]] = []
        self.public_announcement: str = ""
        self.stage_alert: str = ""
        self.blackout: bool = False
        self.ai_running: bool = False
        self.ai_status: str = "AI listener stopped"
        self.last_transcript: str = ""
        self.audio_device_id: Optional[int] = None
        self.model_size: str = "tiny.en"
        self.quote_detection: bool = True
        self.freeshow_sync: bool = False
        self.freeshow_url: str = "http://localhost:5506"
        self.freeshow_status: str = ""

        self.clients: Set[WebSocket] = set()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.load_settings()

    @property
    def _settings_path(self) -> Path:
        return bible_db.DATA_DIR / "settings.json"

    def load_settings(self) -> None:
        try:
            if self._settings_path.exists():
                data = json.loads(self._settings_path.read_text(encoding="utf-8"))
                self.primary_translation = data.get("primary_translation", self.primary_translation)
                self.secondary_translation = data.get("secondary_translation", self.secondary_translation)
                self.audio_device_id = data.get("audio_device_id", self.audio_device_id)
                self.model_size = data.get("model_size", self.model_size)
                self.quote_detection = bool(data.get("quote_detection", self.quote_detection))
                self.freeshow_sync = bool(data.get("freeshow_sync", self.freeshow_sync))
                self.freeshow_url = data.get("freeshow_url", self.freeshow_url)
        except Exception:
            pass

    def save_settings(self) -> None:
        try:
            bible_db.DATA_DIR.mkdir(parents=True, exist_ok=True)
            payload = {
                "primary_translation": self.primary_translation,
                "secondary_translation": self.secondary_translation,
                "audio_device_id": self.audio_device_id,
                "model_size": self.model_size,
                "quote_detection": self.quote_detection,
                "freeshow_sync": self.freeshow_sync,
                "freeshow_url": self.freeshow_url,
            }
            self._settings_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception:
            pass

    def to_dict(self) -> Dict[str, Any]:
        return {
            "primary_translation": self.primary_translation,
            "secondary_translation": self.secondary_translation,
            "translations": bible_db.list_translations(),
            "live_verse": None if self.blackout else self.live_verse,
            "raw_live_verse": self.live_verse,
            "next_verse_preview": self.next_verse_preview,
            "preview_book": self.preview_book,
            "preview_chapter": self.preview_chapter,
            "chapter_verses": self.chapter_verses,
            "history": self.history[:15],
            "public_announcement": "" if self.blackout else self.public_announcement,
            "stage_alert": self.stage_alert,
            "blackout": self.blackout,
            "ai_running": self.ai_running,
            "ai_status": self.ai_status,
            "last_transcript": self.last_transcript,
            "audio_device_id": self.audio_device_id,
            "model_size": self.model_size,
            "quote_detection": self.quote_detection,
            "freeshow_sync": self.freeshow_sync,
            "freeshow_url": self.freeshow_url,
            "freeshow_status": self.freeshow_status,
            "urls": {
                "mdns": f"http://{MDNS_NAME}:{PORT}",
                "ip": f"http://{get_local_ip()}:{PORT}",
            },
        }


state = AppState()
mdns = MdnsBroadcaster(PORT)


async def broadcast_state() -> None:
    payload = json.dumps({"type": "state", "data": state.to_dict()})
    stale: List[WebSocket] = []
    for ws in list(state.clients):
        try:
            await ws.send_text(payload)
        except Exception:
            stale.append(ws)
    for ws in stale:
        state.clients.discard(ws)


def _schedule_broadcast() -> None:
    if state.loop and state.loop.is_running():
        asyncio.run_coroutine_threadsafe(broadcast_state(), state.loop)


async def broadcast_level(level: int) -> None:
    payload = json.dumps({"type": "audio_level", "level": level})
    for ws in list(state.clients):
        try:
            await ws.send_text(payload)
        except Exception:
            state.clients.discard(ws)


def _on_audio_level(level: int) -> None:
    if state.loop and state.loop.is_running():
        asyncio.run_coroutine_threadsafe(broadcast_level(level), state.loop)


def _send_freeshow_payload(payload: Dict[str, Any], label: str) -> None:
    if not state.freeshow_sync or not state.freeshow_url:
        return
    url = state.freeshow_url

    def _worker() -> None:
        try:
            r = requests.post(
                url,
                json=payload,
                headers={"Connection": "close"},
                timeout=3.0,
            )
            if r.ok:
                state.freeshow_status = f"Sent {label}"
            else:
                state.freeshow_status = f"FreeShow HTTP {r.status_code}"
        except Exception as exc:
            state.freeshow_status = f"FreeShow Error: {exc}"
        _schedule_broadcast()

    threading.Thread(target=_worker, daemon=True).start()


def _maybe_sync_freeshow(reference: str) -> None:
    _send_freeshow_payload(
        {
            "action": "start_scripture",
            "data": {"reference": reference},
            "reference": reference,
        },
        reference,
    )


def show_verse(book: str, chapter: int, v1: int, v2: int) -> bool:
    sec = state.secondary_translation
    verse_data = bible_db.get_verse_range(
        book, chapter, v1, v2, state.primary_translation, sec
    )
    if not verse_data:
        return False

    state.blackout = False
    state.live_verse = verse_data
    state.preview_book = book
    state.preview_chapter = chapter
    state.chapter_verses = bible_db.get_chapter(book, chapter, state.primary_translation)
    state.next_verse_preview = bible_db.get_verse_range(
        book, chapter, v2 + 1, v2 + 1, state.primary_translation, sec
    )

    # Prepend to history without immediate duplicate
    if not state.history or state.history[0]["reference"] != verse_data["reference"]:
        state.history.insert(0, verse_data)
        state.history = state.history[:20]

    _maybe_sync_freeshow(verse_data["reference"])
    return True


def _on_ai_reference(book: str, chap: int, v1: int, v2: int, _raw: str) -> None:
    if show_verse(book, chap, v1, v2):
        _schedule_broadcast()


def _on_ai_transcript(text: str) -> None:
    state.last_transcript = text
    _schedule_broadcast()


def _on_ai_status(running: bool, msg: str) -> None:
    state.ai_running = running
    state.ai_status = msg
    if not running:
        level_monitor.start(state.audio_device_id)
    _schedule_broadcast()


def _on_audio_error(msg: str) -> None:
    state.ai_status = msg
    _schedule_broadcast()


listener = SpeechVerseListener(_on_ai_reference, _on_ai_transcript, _on_ai_status, _on_audio_level)
level_monitor = AudioLevelMonitor(_on_audio_level, _on_audio_error)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    bible_db.init_db(download_if_empty=True)
    state.loop = asyncio.get_running_loop()
    state.chapter_verses = bible_db.get_chapter(
        state.preview_book, state.preview_chapter, state.primary_translation
    )
    mdns.start()
    level_monitor.start(state.audio_device_id)
    yield
    listener.stop()
    level_monitor.stop()
    mdns.stop()


app = FastAPI(title="ScriptureCast", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def page_operator():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/tv")
async def page_tv():
    return FileResponse(STATIC_DIR / "tv.html")


@app.get("/obs")
async def page_obs():
    return FileResponse(STATIC_DIR / "obs.html")


@app.get("/stage")
async def page_stage():
    return FileResponse(STATIC_DIR / "stage.html")


@app.get("/api/audio-devices")
async def api_audio_devices():
    try:
        return {"devices": list_audio_devices()}
    except Exception as exc:
        return {"devices": [], "error": str(exc)}


@app.get("/api/find-freeshow")
async def api_find_freeshow():
    """Scan local Wi-Fi subnet for FreeShow's REST port (5506) so no IP typing is needed."""
    from concurrent.futures import ThreadPoolExecutor

    local_ip = get_local_ip()
    prefix = ".".join(local_ip.split(".")[:3])
    candidates = ["127.0.0.1"] + [f"{prefix}.{i}" for i in range(1, 255)]

    def probe(ip: str) -> Optional[str]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.25)
        try:
            if s.connect_ex((ip, 5506)) == 0:
                return f"http://{ip}:5506"
        except Exception:
            pass
        finally:
            s.close()
        return None

    found_url = None
    with ThreadPoolExecutor(max_workers=64) as pool:
        for res in pool.map(probe, candidates):
            if res:
                found_url = res
                break

    if found_url:
        state.freeshow_url = found_url
        state.freeshow_sync = True
        state.save_settings()
        await broadcast_state()
        return {"found": True, "url": found_url}
    return {"found": False, "url": None}


@app.get("/api/search")
async def api_search(q: str = ""):
    parsed = bible_db.parse_reference(q)
    if parsed:
        book, chap, v1, v2 = parsed
        exact = bible_db.get_verse_range(
            book, chap, v1, v2, state.primary_translation, state.secondary_translation
        )
        return {"exact": exact, "matches": [exact] if exact else []}
    matches = bible_db.search_text(q, state.primary_translation, limit=12)
    return {"exact": None, "matches": matches}


@app.post("/api/action")
async def api_action(body: Dict[str, Any]):
    action = body.get("action")

    if action == "start_verse":
        book = body.get("book", state.preview_book)
        chap = int(body.get("chapter", state.preview_chapter))
        v1 = int(body.get("v1", 1))
        v2 = int(body.get("v2", v1))
        show_verse(book, chap, v1, v2)

    elif action == "load_chapter":
        book = body.get("book", state.preview_book)
        chap = int(body.get("chapter", 1))
        state.preview_book = book
        state.preview_chapter = chap
        state.chapter_verses = bible_db.get_chapter(book, chap, state.primary_translation)

    elif action == "next_verse":
        if state.live_verse:
            show_verse(
                state.live_verse["book"],
                state.live_verse["chapter"],
                state.live_verse["verse_end"] + 1,
                state.live_verse["verse_end"] + 1,
            )

    elif action == "prev_verse":
        if state.live_verse and state.live_verse["verse_start"] > 1:
            v = state.live_verse["verse_start"] - 1
            show_verse(state.live_verse["book"], state.live_verse["chapter"], v, v)

    elif action == "blackout":
        state.blackout = bool(body.get("value", not state.blackout))
        if state.blackout:
            _send_freeshow_payload({"action": "clear_slide"}, "Clear")

    elif action == "set_translations":
        state.primary_translation = body.get("primary", state.primary_translation)
        state.secondary_translation = body.get("secondary", state.secondary_translation)
        listener.translation = state.primary_translation
        state.chapter_verses = bible_db.get_chapter(
            state.preview_book, state.preview_chapter, state.primary_translation
        )
        if state.live_verse:
            show_verse(
                state.live_verse["book"],
                state.live_verse["chapter"],
                state.live_verse["verse_start"],
                state.live_verse["verse_end"],
            )
        state.save_settings()

    elif action == "set_announcement":
        state.public_announcement = str(body.get("text", "")).strip()
        if state.public_announcement:
            state.blackout = False

    elif action == "set_stage_alert":
        state.stage_alert = str(body.get("text", "")).strip()

    elif action == "toggle_ai":
        if listener.running:
            listener.stop()
        else:
            level_monitor.stop()
            dev_id = body.get("device_id")
            state.audio_device_id = int(dev_id) if dev_id not in (None, "") else None
            state.model_size = body.get("model_size", state.model_size)
            state.save_settings()
            listener.start(
                device_id=state.audio_device_id,
                model_size=state.model_size,
                quote_detection=state.quote_detection,
                translation=state.primary_translation,
            )

    elif action == "set_quote_detection":
        state.quote_detection = bool(body.get("enabled", True))
        listener.quote_detection = state.quote_detection
        state.save_settings()

    elif action == "set_ai_prefs":
        if "device_id" in body:
            dev_id = body.get("device_id")
            state.audio_device_id = int(dev_id) if dev_id not in (None, "") else None
            if not listener.running:
                level_monitor.start(state.audio_device_id)
        if "model_size" in body:
            state.model_size = str(body["model_size"])
        state.save_settings()

    elif action == "set_freeshow_sync":
        state.freeshow_sync = bool(body.get("enabled", False))
        if body.get("url"):
            state.freeshow_url = str(body["url"]).strip()
        state.save_settings()

    await broadcast_state()
    return JSONResponse({"ok": True, "state": state.to_dict()})


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    state.clients.add(ws)
    try:
        await ws.send_text(json.dumps({"type": "state", "data": state.to_dict()}))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        state.clients.discard(ws)
    except Exception:
        state.clients.discard(ws)


if __name__ == "__main__":
    print(f"\nScriptureCast starting...")
    print(f"  Zero-IP URL : http://{MDNS_NAME}:{PORT}")
    print(f"  Local IP URL: http://{get_local_ip()}:{PORT}\n")
    threading.Timer(1.5, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
