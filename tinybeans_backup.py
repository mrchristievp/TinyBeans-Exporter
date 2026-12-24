#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["requests>=2.31", "pillow>=10.1", "pillow-heif>=0.16"]
# ///
"""Back up a Tinybeans journal and prepare its photos for an Aura frame.

Unofficial: uses the same private web API as tinybeans.com. Read-only; it never
changes or deletes anything on Tinybeans, and never deletes from your backup.
"""
from __future__ import annotations

import argparse
import calendar
import getpass
import io
import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from PIL import Image, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    pass

BASE_URL = os.environ.get("TINYBEANS_BASE_URL", "https://tinybeans.com")
# Public identifier of the Tinybeans web app; login is refused without one.
CLIENT_ID = "d324d503-0127-4a85-a547-d9f2439ffeae"
# "o" is the original; the others are progressively less certain stand-ins.
PHOTO_KEYS = ("o", "o2", "p", "l", "m")
# Aura's web uploader accepts JPEG/PNG/TIFF up to 9.5 MB.
AURA_MAX_BYTES = 9_000_000
AURA_MAX_SIDE = 4096
TIMEOUT = (15, 120)
RETRIES = 4


class AuthError(Exception):
    pass


class DownloadError(Exception):
    pass


# ---------------------------------------------------------------- API client

class Tinybeans:
    def __init__(self, base_url: str = BASE_URL, delay: float = 0.2):
        self.base = base_url.rstrip("/") + "/"
        self.host = urlparse(self.base).netloc
        self.delay = delay
        self.token = None
        self.session = requests.Session()

    def _is_tinybeans(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.netloc == self.host:
            return True
        return parsed.scheme == "https" and (parsed.hostname or "").endswith(".tinybeans.com")

    def _get(self, url: str, params=None, stream=False) -> requests.Response:
        """GET with retries. The token is only ever sent to Tinybeans itself."""
        headers = {}
        if self.token and self._is_tinybeans(url):
            headers["Authorization"] = self.token
        error = None
        for attempt in range(RETRIES):
            if attempt:
                time.sleep(self.delay * 5 * 2 ** attempt)
            try:
                r = self.session.get(url, params=params, headers=headers,
                                     stream=stream, timeout=TIMEOUT)
            except requests.RequestException as exc:
                error = exc
                continue
            if r.status_code == 429 or r.status_code >= 500:
                error = DownloadError(f"HTTP {r.status_code}")
                r.close()
                continue
            time.sleep(self.delay)
            return r
        raise DownloadError(f"gave up after {RETRIES} tries: {error}")

    def api(self, path: str, **params) -> dict:
        r = self._get(urljoin(self.base, "api/1/" + path), params=params)
        if r.status_code in (401, 403):
            raise AuthError(f"Tinybeans refused access (HTTP {r.status_code}). "
                            "Your login may have expired.")
        if r.status_code != 200:
            raise DownloadError(f"{path}: HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError:
            raise DownloadError(f"{path}: reply was not JSON; the API may have changed")
        if data.get("status") != "ok":
            raise DownloadError(f"{path}: {describe_error(data)}")
        return data

    def login(self, email: str, password: str) -> None:
        r = self.session.post(
            urljoin(self.base, "api/1/authenticate"),
            json={"username": email, "password": password, "clientId": CLIENT_ID,
                  "doNotCreateUser": True, "captchaToken": ""},
            timeout=TIMEOUT)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code != 200 or data.get("status") != "ok" or not data.get("accessToken"):
            raise AuthError(f"Login failed: {describe_error(data) or f'HTTP {r.status_code}'}")
        self.use_token(data["accessToken"])

    def use_token(self, token: str) -> None:
        """Known clients disagree on whether a 'Bearer' prefix is needed; try both."""
        token = token.strip()
        bare = token[7:].strip() if token.lower().startswith("bearer ") else token
        for candidate in (bare, f"Bearer {bare}"):
            self.token = candidate
            try:
                self.api("journals")
                return
            except AuthError:
                continue
        self.token = None
        raise AuthError("Tinybeans did not accept the login token.")

    def journals(self) -> list[dict]:
        return self.api("journals").get("journals") or []

    def followed(self) -> list[dict]:
        rows = self.api("followings", clientId=CLIENT_ID).get("followings") or []
        return [row["journal"] for row in rows if row.get("journal")]

    def month(self, journal_id: int, year: int, month: int) -> list[dict]:
        path = f"journals/{journal_id}/entries"
        data = self.api(path, year=year, month=month)
        entries = {e["id"]: e for e in data.get("entries") or []}
        if (data.get("numEntriesRemaining") or 0) > 0:
            # The server says the month was cut short, so ask day by day.
            for day in range(1, calendar.monthrange(year, month)[1] + 1):
                extra = self.api(path, year=year, month=month, day=day)
                if (extra.get("numEntriesRemaining") or 0) > 0:
                    raise DownloadError(f"{year}-{month:02d}-{day:02d}: Tinybeans "
                                        "returned only part of this day")
                entries.update((e["id"], e) for e in extra.get("entries") or [])
        return [e for e in entries.values() if not e.get("deleted")]

    def fetch(self, url: str, part: Path) -> None:
        """Download to a temporary file, checking that all of it arrived."""
        r = self._get(urljoin(self.base, url), stream=True)
        with r:
            if r.status_code != 200:
                raise DownloadError(f"HTTP {r.status_code}")
            size = 0
            with open(part, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
                    size += len(chunk)
            expected = r.headers.get("Content-Length")
            if expected and not r.headers.get("Content-Encoding") and int(expected) != size:
                raise DownloadError(f"incomplete: {size} of {expected} bytes")


def describe_error(data: dict) -> str:
    return str(data.get("detailedMessage") or data.get("message") or data.get("status") or "")


# ------------------------------------------------------------------- helpers

def safe_name(text: str) -> str:
    return re.sub(r"[^\w\- ]+", "", text or "").strip()[:60] or "journal"


def file_kind(path: Path) -> str | None:
    """Identify media from its content, so an error page is never kept as a photo."""
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return ".tif"
    if head[4:8] == b"ftyp":
        if head[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"hevc"):
            return ".heic"
        if head[8:11] in (b"M4A", b"M4B"):
            return ".m4a"
        return ".mov" if head[8:10] == b"qt" else ".mp4"
    if head[4:8] in (b"moov", b"mdat", b"wide", b"free"):
        return ".mov"
    if head.startswith(b"\x1aE\xdf\xa3"):
        return ".webm"
    return None


# Voice notes are MP4 containers and are not always labelled as audio.
EXTS = {"video": {".mp4", ".mov", ".webm"},
        "audio": {".m4a", ".mp4", ".mov"},
        "photo": {".jpg", ".png", ".gif", ".webp", ".tif", ".heic"}}


def month_range(start: date, end: date):
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        yield year, month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def default_start(journal: dict) -> date:
    """A year before the first child's birth or the journal's creation."""
    dates = []
    for child in journal.get("children") or []:
        try:
            dates.append(date.fromisoformat(child["dob"][:10]))
        except (KeyError, TypeError, ValueError):
            pass
    if journal.get("timestamp"):
        dates.append(datetime.fromtimestamp(journal["timestamp"] / 1000, timezone.utc).date())
    first = min(dates) if dates else date(2012, 1, 1)  # Tinybeans launched in 2012
    return date(first.year - 1, first.month, 1)


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def entry_date(entry: dict) -> datetime:
    # year/month/day is the date shown in the journal; timestamp is the upload time.
    return datetime(entry["year"], entry["month"], entry["day"], 12)


# ----------------------------------------------------------------- Aura copy

def make_aura_copy(source: Path, target: Path, when: datetime, caption: str) -> None:
    """Write an upright JPEG within Aura's limit, dated so the frame sorts it."""
    with Image.open(source) as opened:
        taken = opened.getexif().get_ifd(0x8769).get(0x9003)
        icc = opened.info.get("icc_profile")
        image = ImageOps.exif_transpose(opened)
        if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
            icc = None
        elif image.mode != "RGB":
            image, icc = image.convert("RGB"), None
        image.thumbnail((AURA_MAX_SIDE, AURA_MAX_SIDE), Image.Resampling.LANCZOS)

    stamp = taken if isinstance(taken, str) and re.match(r"[12]\d{3}:\d\d:\d\d ", taken) \
        else when.strftime("%Y:%m:%d %H:%M:%S")
    exif = Image.Exif()  # fresh, so GPS coordinates are not passed on
    exif[0x0132] = stamp
    exif.get_ifd(0x8769)[0x9003] = stamp
    if caption:
        exif[0x010E] = caption[:1000].encode("ascii", "ignore").decode()

    extra = {"icc_profile": icc} if icc else {}
    for quality in (92, 85, 75, 60):
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=quality, exif=exif, **extra)
        if buffer.tell() <= AURA_MAX_BYTES:
            break
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    tmp.write_bytes(buffer.getvalue())
    tmp.replace(target)
    os.utime(target, (when.timestamp(), when.timestamp()))


# -------------------------------------------------------------------- backup

class Backup:
    def __init__(self, client: Tinybeans, root: Path, aura: bool = True, videos: bool = False):
        self.client, self.root, self.aura = client, root, aura
        self.videos = videos
        self.new = self.kept = self.aura_new = self.skipped = 0
        self.failed: list[str] = []
        self.lower_quality: list[str] = []

    def run(self, journal: dict, start: date, end: date) -> None:
        folder = self.root / f"{safe_name(journal.get('title'))} ({journal['id']})"
        write_json(folder / "metadata" / "journal.json", journal)
        for year, month in month_range(start, end):
            label = f"{year}-{month:02d}"
            try:
                entries = self.client.month(journal["id"], year, month)
            except DownloadError as exc:
                self.failed.append(f"month {label}: {exc}")
                print(f"  {label}: FAILED ({exc})")
                continue
            if not entries:
                continue
            self.save_metadata(folder, label, entries)
            before = self.new
            for entry in entries:
                self.save_entry(folder, entry)
            print(f"  {label}: {len(entries)} moments, {self.new - before} new files")

    @staticmethod
    def save_metadata(folder: Path, label: str, entries: list[dict]) -> None:
        """Keep the old version if captions change or moments vanish from Tinybeans."""
        path = folder / "metadata" / f"{label}.json"
        if path.exists():
            old = path.read_text(encoding="utf-8")
            if json.loads(old) == entries:
                return
            history = folder / "metadata" / "history"
            history.mkdir(exist_ok=True)
            path.replace(history / f"{label}.{time.time_ns()}.json")
        write_json(path, entries)

    def save_entry(self, folder: Path, entry: dict) -> None:
        when = entry_date(entry)
        stem = f"{when:%Y-%m-%d}_{entry['id']}"
        month_dir = folder / "originals" / f"{when:%Y}" / f"{when:%Y-%m}"
        kind = {"VIDEO": "video", "AUDIO": "audio"}.get(entry.get("attachmentType"), "photo")
        if kind != "photo" and not self.videos:
            self.skipped += 1
            return
        blobs = entry.get("blobs") or {}
        if kind == "audio":
            sources = [(k, entry.get(k)) for k in ("attachmentUrl_audio", "attachmentUrl")]
        elif kind == "video":
            sources = [(k, entry.get(k)) for k in
                       ("attachmentUrl", "attachmentUrl_mp4", "attachmentUrl_webm")]
        else:
            sources = [(k, blobs.get(k)) for k in PHOTO_KEYS]
        sources = [(k, u) for k, u in sources if u]
        if not sources:
            if kind != "photo" or entry.get("type") == "PHOTO":
                self.failed.append(f"{stem}: Tinybeans gave no download link")
            return  # text-only moments live in the metadata

        path = self.existing(month_dir, stem)
        if path:
            self.kept += 1
        else:
            path = self.download(month_dir, stem, sources, kind, when)
            if not path:
                return
        if self.aura and kind == "photo":
            target = folder / "aura" / f"{when:%Y}" / f"{stem}.jpg"
            if not target.exists():
                try:
                    make_aura_copy(path, target, when, entry.get("caption") or "")
                    self.aura_new += 1
                except Exception as exc:  # one odd image must not stop the backup
                    self.failed.append(f"{stem}: saved, but no Aura copy ({exc})")

    @staticmethod
    def existing(month_dir: Path, stem: str) -> Path | None:
        for path in month_dir.glob(f"{stem}.*"):
            if path.suffix != ".part" and path.stat().st_size:
                return path
        return None

    def download(self, month_dir, stem, sources, kind, when) -> Path | None:
        month_dir.mkdir(parents=True, exist_ok=True)
        part = month_dir / f"{stem}.part"
        errors = []
        for key, url in sources:
            for _ in range(2):  # a transfer can break off after it starts
                try:
                    self.client.fetch(url, part)
                    ext = file_kind(part)
                    if ext not in EXTS[kind]:
                        raise DownloadError(f"not a {kind} file")
                except (DownloadError, requests.RequestException) as exc:
                    errors.append(f"{key}: {exc}")
                    part.unlink(missing_ok=True)
                    continue
                if kind == "audio":
                    ext = ".m4a"
                final = month_dir / (stem + ext)
                part.replace(final)
                os.utime(final, (when.timestamp(), when.timestamp()))
                self.new += 1
                if kind == "photo" and key != "o":
                    self.lower_quality.append(f"{stem} (used size '{key}')")
                return final
        self.failed.append(f"{stem}: {'; '.join(errors)}")
        return None

    def report(self) -> int:
        print(f"\n{self.new} new files, {self.kept} already backed up, "
              f"{self.aura_new} new Aura copies.")
        if self.skipped:
            print(f"Skipped {self.skipped} videos and voice notes (--videos includes them).")
        if self.lower_quality:
            print(f"\n{len(self.lower_quality)} photos had no original available; "
                  "saved the best size offered:")
            print("\n".join("  " + x for x in self.lower_quality))
        if self.failed:
            print(f"\n{len(self.failed)} problems. Run the same command again to retry them:")
            print("\n".join("  " + x for x in self.failed))
            return 1
        return 0


# ----------------------------------------------------------------------- CLI

def parse_month(text: str) -> date:
    try:
        return datetime.strptime(text, "%Y-%m").date()
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM, for example 2021-03")


def connect(args) -> Tinybeans:
    client = Tinybeans()
    token = os.environ.get("TINYBEANS_TOKEN")
    if args.token and not token:
        token = getpass.getpass("Tinybeans token (hidden): ")
    if token:
        client.use_token(token)
        return client
    email = os.environ.get("TINYBEANS_EMAIL") or input("Tinybeans email: ").strip()
    password = os.environ.get("TINYBEANS_PASSWORD") or getpass.getpass("Password (hidden): ")
    client.login(email, password)
    return client


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("-o", "--output", type=Path, default=Path("tinybeans-photos"),
                   help="backup folder (default: ./tinybeans-photos)")
    p.add_argument("--list", action="store_true", help="show your journals and stop")
    p.add_argument("--journal", type=int, action="append", metavar="ID",
                   help="only this journal, owned or followed (repeatable)")
    p.add_argument("--since", type=parse_month, metavar="YYYY-MM",
                   help="first month (default: a year before the first birth)")
    p.add_argument("--until", type=parse_month, metavar="YYYY-MM", help="last month")
    p.add_argument("--videos", action="store_true",
                   help="also save videos and voice notes (default: photos only)")
    p.add_argument("--no-aura", action="store_true", help="skip the Aura-ready copies")
    p.add_argument("--token", action="store_true",
                   help="paste a browser token instead of a password (see README)")
    args = p.parse_args(argv)

    try:
        client = connect(args)
        own = client.journals()
        followed = []
        if args.list or args.journal or not own:
            ids = {j["id"] for j in own}
            followed = [j for j in client.followed() if j["id"] not in ids]
        if args.list or (not own and not args.journal):
            for kind, group in (("yours", own), ("followed", followed)):
                for j in group:
                    print(f"{j['id']}  {j.get('title')}  ({kind})")
            if not args.list:
                print("You own no journals. Choose a followed one with --journal ID.")
            return 0 if args.list else 1
        chosen = own
        if args.journal:
            chosen = [j for j in own + followed if j["id"] in args.journal]
            missing = set(args.journal) - {j["id"] for j in chosen}
            if missing:
                print(f"No such journal: {', '.join(map(str, missing))}. Try --list.")
                return 1
        backup = Backup(client, args.output, aura=not args.no_aura, videos=args.videos)
        for journal in chosen:
            start = args.since or default_start(journal)
            print(f"{journal.get('title')}: checking from {start:%Y-%m}")
            backup.run(journal, start, args.until or date.today())
        print(f"\nSaved in {args.output.resolve()}")
        return backup.report()
    except AuthError as exc:
        print(f"\n{exc}\nIf your password is right, use --token (see README). "
              "Files already saved are kept.", file=sys.stderr)
        return 2
    except (DownloadError, requests.RequestException) as exc:
        print(f"\nCould not reach Tinybeans properly: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped. Run the same command to pick up where you left off.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
