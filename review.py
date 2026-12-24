"""Decides which photos may go to the frame: a private web page plus its records.

Every photo starts as "waiting". Only an explicit approval on the page changes
that, and nothing is delivered to the frame without it.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hmac
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image

PAGE = Path(__file__).resolve().parent / "review.html"
UPLOAD_FOLDER = "upload-to-aura"
BATCH = 60
STATUSES = ("waiting", "approved", "held", "sent")


class Photos:
    """The review records, in one JSON file next to the photos.

    Each photo has a status, and "old" if it was already there when the first
    backup finished. Approved old photos go to a folder for bulk upload, unless
    email_old is on; newer ones are emailed.
    """

    def __init__(self, root: Path, email_old: bool = False):
        self.root, self.email_old = root, email_old
        self.file = root / "frame-photos.json"

    @contextlib.contextmanager
    def records(self):
        """Read, change and save the records without clashing with another run."""
        with open(self.root / ".frame-photos.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = {"first_backup_done": False, "photos": {}}
            if self.file.exists():
                data = json.loads(self.file.read_text())
            before = json.dumps(data)
            yield data
            after = json.dumps(data)
            if after != before:
                tmp = self.file.with_suffix(".tmp")
                tmp.write_text(after)
                tmp.replace(self.file)

    def scan(self, first_backup_done: bool = False) -> int:
        """Add photos that are new on disk. Returns how many were added."""
        found = [p.relative_to(self.root).as_posix()
                 for p in self.root.glob("*/aura/*/*.jpg")
                 if p.is_file() and "@eaDir" not in p.parts]  # Synology thumbnails
        added = 0
        with self.records() as data:
            for name in found:
                if name not in data["photos"]:
                    data["photos"][name] = {"status": "waiting",
                                            "old": not data["first_backup_done"]}
                    added += 1
            if first_backup_done:
                data["first_backup_done"] = True
        return added

    def listing(self, status: str) -> list[str]:
        with self.records() as data:
            names = [n for n, p in data["photos"].items()
                     if p["status"] == status and (self.root / n).is_file()]
        return sorted(names, key=lambda n: (Path(n).name, n))

    def known(self, name: str) -> Path | None:
        with self.records() as data:
            if name in data["photos"]:
                return self.root / name
        return None

    def decide(self, approve: list[str], hold: list[str]) -> None:
        with self.records() as data:
            for name, status in [(n, "approved") for n in approve] + [(n, "held") for n in hold]:
                photo = data["photos"].get(name)
                if not photo or photo["status"] == "sent":
                    continue  # already on the frame: only the Aura app can remove it
                photo["status"] = status
                # Fixed at approval, so changing the setting later cannot send twice.
                photo["via"] = "folder" if photo["old"] and not self.email_old else "email"
                copy = self.root / UPLOAD_FOLDER / Path(name).parent.name / Path(name).name
                if status == "approved" and photo["via"] == "folder":
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    if not copy.exists():
                        try:
                            os.link(self.root / name, copy)  # takes no extra space
                        except OSError:
                            shutil.copy2(self.root / name, copy)
                elif copy.exists():
                    copy.unlink()

    def to_email(self) -> list[str]:
        with self.records() as data:
            names = [n for n, p in data["photos"].items()
                     if p["status"] == "approved" and p["via"] == "email"
                     and (self.root / n).is_file()]
        return sorted(names, key=lambda n: (Path(n).name, n))

    def still_approved(self, name: str) -> bool:
        with self.records() as data:
            return data["photos"].get(name, {}).get("status") == "approved"

    def mark_sent(self, name: str) -> None:
        with self.records() as data:
            data["photos"][name]["status"] = "sent"

    def thumbnail(self, name: str) -> bytes | None:
        source = self.known(name)
        if not source or not source.is_file():
            return None
        small = self.root / ".thumbnails" / Path(name).name
        if not small.exists():
            small.parent.mkdir(exist_ok=True)
            with Image.open(source) as image:
                image.draft("RGB", (480, 480))
                image.thumbnail((480, 480))
                tmp = small.with_name(f"{small.name}.{threading.get_ident()}.tmp")
                image.convert("RGB").save(tmp, "JPEG", quality=78)
            tmp.replace(small)
        return small.read_bytes()


def start_page(photos: Photos, password: str, port: int) -> ThreadingHTTPServer:
    expected = password.encode()
    few_at_once = threading.Semaphore(2)  # resizing is heavy for a small NAS

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code: int, body: bytes | dict, kind="application/json", headers=()):
            if isinstance(body, dict):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cache-Control", "private, no-store")
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def allowed(self) -> bool:
            """Any user name works; only the password is checked."""
            kind, _, value = (self.headers.get("Authorization") or "").partition(" ")
            try:
                given = base64.b64decode(value).split(b":", 1)[1]
            except (ValueError, IndexError):
                given = b""
            if kind.lower() == "basic" and hmac.compare_digest(given, expected):
                return True
            self.reply(401, b"Password needed", "text/plain",
                       [("WWW-Authenticate", 'Basic realm="Photo review", charset="UTF-8"')])
            return False

        def do_GET(self):
            if not self.allowed():
                return
            url = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/":
                return self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/batch":
                status = query.get("status")
                if status not in STATUSES:
                    return self.reply(400, {"error": "unknown status"})
                photos.scan()
                lists = {s: photos.listing(s) for s in STATUSES}
                names = lists[status]
                skip = int(query["skip"]) if query.get("skip", "").isdigit() else 0
                return self.reply(200, {"photos": names[skip:skip + BATCH],
                                        "counts": {s: len(x) for s, x in lists.items()}})
            if url.path == "/thumb":
                with few_at_once:
                    try:
                        body = photos.thumbnail(query.get("name", ""))
                    except OSError:
                        body = None
                return self.reply(200, body, "image/jpeg") if body else self.reply(404, {})
            if url.path == "/photo":
                path = photos.known(query.get("name", ""))
                if path and path.is_file():
                    return self.reply(200, path.read_bytes(), "image/jpeg")
            return self.reply(404, {})

        def do_POST(self):
            if not self.allowed():
                return
            # Other websites cannot send this header, so they cannot approve photos.
            if self.path != "/api/decide" or self.headers.get("X-Photo-Review") != "1":
                return self.reply(403, {})
            try:
                size = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(min(size, 1_000_000)))
                approve, hold = body.get("approve", []), body.get("hold", [])
                if not all(isinstance(n, str) for n in approve + hold):
                    raise ValueError
            except (ValueError, AttributeError, TypeError):
                return self.reply(400, {})
            photos.decide(approve, hold)
            return self.reply(200, {"ok": True})

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
