"""Decides which photos may go to the frame: a private web page plus its records.

Every photo starts as "waiting". Only an explicit approval on the page changes
that, and nothing is delivered to the frame without it.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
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
SORTS = ("oldest", "newest", "loved", "shuffle")


def playlist_name(text: str) -> str:
    """Playlists become folder names, so keep them simple and safe."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w '&+-]+", " ", text or "")).strip()[:40]


def month_of(name: str) -> str:
    return Path(name).name[:7]


def by_date(name: str) -> tuple[str, str]:
    return Path(name).name, name


class Details:
    """Captions, tagged children, hearts and comments, from the backup's metadata."""

    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.Lock()
        self.files: dict[Path, tuple[int, dict]] = {}

    @staticmethod
    def _read(path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if path.name == "journal.json":
                return {c["id"]: c.get("firstName") or "?" for c in data.get("children") or []}
            result = {}
            for entry in data:
                hearts = [e for e in entry.get("emotions") or [] if not e.get("deleted")]
                comments = entry.get("totalCommentsCount") or len(entry.get("comments") or [])
                result[str(entry["id"])] = {
                    "caption": entry.get("caption") or "",
                    "loved": len(hearts) + comments,
                    "children": [c.get("childId") or c.get("id")
                                 for c in entry.get("children") or []]}
            return result
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}  # filters are a convenience; photos still show without them

    def load(self) -> dict[str, dict]:
        """Details by "journal folder/moment id", rereading only files that changed."""
        with self.lock:
            found = {}
            for path in self.root.glob("*/metadata/*.json"):
                changed = path.stat().st_mtime_ns
                if self.files.get(path, (None,))[0] != changed:
                    self.files[path] = (changed, self._read(path))
                found[path] = self.files[path][1]
            names = {p.parent.parent.name: v for p, v in found.items() if p.name == "journal.json"}
            result = {}
            for path, entries in found.items():
                journal = path.parent.parent.name
                if path.name == "journal.json":
                    continue
                for key, entry in entries.items():
                    children = [names.get(journal, {}).get(c) for c in entry["children"]]
                    result[f"{journal}/{key}"] = {**entry, "children": [c for c in children if c]}
            return result


class Photos:
    """The review records, in one JSON file next to the photos.

    Each photo has a status, and "old" if it was already there when the first
    backup finished. Approved old photos go to a folder for bulk upload, unless
    email_old is on; newer ones are emailed.
    """

    def __init__(self, root: Path, email_old: bool = False):
        self.root, self.email_old = root, email_old
        self.file = root / "frame-photos.json"
        self.details = Details(root)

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

    def view(self, status: str, start: str = "", end: str = "", child: str = "",
             words: str = "", loved: bool = False, playlist: str = "",
             per_month: int = 0, sort: str = "oldest") -> dict:
        """The photos matching the filters, in order, and what there is to filter by."""
        self.scan()
        details = self.details.load()
        with self.records() as data:
            photos = {n: p for n, p in data["photos"].items() if (self.root / n).is_file()}
        nothing = {"caption": "", "loved": 0, "children": []}

        def about(name: str) -> dict:
            moment = Path(name).stem.split("_", 1)[-1]
            return details.get(f"{name.split('/', 1)[0]}/{moment}", nothing)

        wanted = words.casefold().split()
        names = []
        for name, photo in photos.items():
            info = about(name)
            if (photo["status"] == status
                    and (not start or month_of(name) >= start)
                    and (not end or month_of(name) <= end)
                    and (not child or child in info["children"])
                    and (not loved or info["loved"])
                    and (not playlist or photo.get("playlist") == playlist)
                    and all(w in info["caption"].casefold() for w in wanted)):
                names.append(name)
        names.sort(key=by_date)
        matching = list(names)
        if per_month:
            names = self._some_per_month(names, photos, per_month,
                                         (lambda n: about(n)["loved"]) if sort == "loved" else None)
        if sort == "newest":
            names.reverse()
        elif sort == "loved":
            names.sort(key=lambda n: -about(n)["loved"])
        elif sort == "shuffle":  # the same shuffle every time, so pages do not repeat
            names.sort(key=lambda n: hashlib.sha1(n.encode()).digest())
        counts = {s: 0 for s in STATUSES}
        for photo in photos.values():
            counts[photo["status"]] += 1
        return {
            "names": names, "matching": matching, "counts": counts,
            "about": {n: {**about(n), "playlist": photos[n].get("playlist", "")} for n in names},
            "months": sorted({month_of(n) for n in photos}),
            "children": sorted({c for n in photos for c in about(n)["children"]}),
            "any_loved": any(about(n)["loved"] for n in photos),
            "playlists": sorted({p["playlist"] for p in photos.values() if p.get("playlist")}),
        }

    @staticmethod
    def _some_per_month(names, photos, limit, score) -> list[str]:
        """Up to `limit` a month, counting photos already approved for that month.

        Takes the best scoring ones, or else spreads the choice across the month.
        """
        chosen: dict[str, int] = {}
        for name, photo in photos.items():
            if photo["status"] in ("approved", "sent"):
                chosen[month_of(name)] = chosen.get(month_of(name), 0) + 1
        months: dict[str, list[str]] = {}
        for name in names:
            months.setdefault(month_of(name), []).append(name)
        result = []
        for month, group in months.items():
            room = max(0, limit - chosen.get(month, 0))
            if score:
                group = sorted(sorted(group, key=lambda n: -score(n))[:room], key=by_date)
            elif len(group) > room:
                group = [group[i * len(group) // room] for i in range(room)]
            result += group
        return result

    def decide(self, approve: list[str], hold: list[str], playlist: str | None = None) -> None:
        """Approve or hold back. A playlist of None leaves the current one alone."""
        with self.records() as data:
            for name, status in [(n, "approved") for n in approve] + [(n, "held") for n in hold]:
                photo = data["photos"].get(name)
                if not photo or photo["status"] == "sent":
                    continue  # already on the frame: only the Aura app can remove it
                self._upload_copy(name, photo).unlink(missing_ok=True)
                photo["status"] = status
                if playlist is not None and status == "approved":
                    photo["playlist"] = playlist_name(playlist)
                # Fixed at approval, so changing the setting later cannot send twice.
                photo["via"] = "folder" if photo["old"] and not self.email_old else "email"
                if status == "approved" and photo["via"] == "folder":
                    copy = self._upload_copy(name, photo)
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.link(self.root / name, copy)  # takes no extra space
                    except OSError:
                        shutil.copy2(self.root / name, copy)

    def _upload_copy(self, name: str, photo: dict) -> Path:
        folder = photo.get("playlist") or Path(name).parent.name
        return self.root / UPLOAD_FOLDER / folder / Path(name).name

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


def number(text) -> int:
    return int(text) if str(text or "").isdigit() else 0


def filters(query: dict) -> dict:
    def text(key: str) -> str:
        return str(query.get(key) or "")

    return {"start": text("start"), "end": text("end"), "child": text("child"),
            "words": text("words"), "loved": text("loved") == "1", "playlist": text("playlist"),
            "per_month": number(query.get("per_month")),
            "sort": text("sort") if text("sort") in SORTS else "oldest"}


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
                found = photos.view(status, **filters(query))
                skip = number(query.get("skip"))
                page = found["names"][skip:skip + BATCH]
                return self.reply(200, {
                    "photos": [{"name": n, **found["about"][n]} for n in page],
                    "shown": len(found["names"]), "matching": len(found["matching"]),
                    **{k: found[k] for k in ("counts", "months", "children", "any_loved",
                                             "playlists")}})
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
            if self.path not in ("/api/decide", "/api/hold-matching") or self.headers.get("X-Photo-Review") != "1":
                return self.reply(403, {})
            try:
                size = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(min(size, 1_000_000)))
                if self.path == "/api/hold-matching":
                    # Only ever holds back: photos cannot be approved unseen.
                    names = photos.view("waiting", **filters(body))["matching"]
                    photos.decide([], names)
                    return self.reply(200, {"held": len(names)})
                approve, hold = body.get("approve", []), body.get("hold", [])
                playlist = body.get("playlist")
                if playlist is not None and not isinstance(playlist, str):
                    raise ValueError
                if not all(isinstance(n, str) for n in approve + hold):
                    raise ValueError
            except (ValueError, AttributeError, TypeError):
                return self.reply(400, {})
            photos.decide(approve, hold, playlist)
            return self.reply(200, {"ok": True})

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
