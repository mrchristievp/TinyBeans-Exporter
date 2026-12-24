#!/usr/bin/env python3
"""Runs on the NAS: back up Tinybeans every night, then email approved photos to the frame.

    python nas.py          run now, then every night at RUN_AT
    python nas.py once     one full run, then stop
    python nas.py test     email one approved photo to the frame
"""
from __future__ import annotations

import fcntl
import os
import smtplib
import ssl
import subprocess
import sys
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

from review import Photos, start_page

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA_DIR", "/data"))


def setting(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def photos() -> Photos:
    return Photos(DATA, email_old=setting("EXISTING_PHOTOS", "folder").lower() == "email")


def log(message: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M}] {message}", flush=True)


# ------------------------------------------------------------------ settings

def problems() -> list[str]:
    found = []
    if not setting("TINYBEANS_TOKEN") and not (
            setting("TINYBEANS_EMAIL") and setting("TINYBEANS_PASSWORD")):
        found.append("TINYBEANS_EMAIL and TINYBEANS_PASSWORD are not filled in")
    if setting("FRAME_EMAIL") and not mail_ready():
        found.append("FRAME_EMAIL is set, but MAIL_FROM or MAIL_PASSWORD is missing")
    try:
        next_run(datetime.now())
        int(setting("MAX_PHOTOS_PER_NIGHT", "50"))
    except ValueError:
        found.append("RUN_AT must look like 03:17 and MAX_PHOTOS_PER_NIGHT must be a number")
    if setting("EXISTING_PHOTOS", "folder").lower() not in ("folder", "email"):
        found.append("EXISTING_PHOTOS must be folder or email")
    if not os.access(DATA, os.W_OK):
        found.append(f"cannot write to {DATA}; check PUID/PGID and the photos folder's permissions")
    return found


def mail_ready() -> bool:
    return bool(setting("MAIL_FROM") and setting("MAIL_PASSWORD"))


def next_run(now: datetime) -> datetime:
    at = datetime.strptime(setting("RUN_AT", "03:17"), "%H:%M")
    run = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    return run if run > now else run + timedelta(days=1)


# ---------------------------------------------------------------------- mail

def connect_mail() -> smtplib.SMTP:
    host, port = setting("SMTP_HOST", "smtp.gmail.com"), int(setting("SMTP_PORT", "587"))
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=120, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=120)
        server.starttls(context=context)
    server.login(setting("SMTP_USER", setting("MAIL_FROM")), setting("MAIL_PASSWORD"))
    return server


def message(to: str, subject: str, text: str, photo: Path | None = None) -> EmailMessage:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = setting("MAIL_FROM"), to, subject
    m.set_content(text)
    if photo:
        m.add_attachment(photo.read_bytes(), maintype="image", subtype="jpeg",
                         filename=photo.name)
    return m


def notify(subject: str, text: str) -> None:
    """Email the owner about photos to review, or a backup that stopped working."""
    if not mail_ready():
        return
    try:
        with connect_mail() as server:
            server.send_message(message(setting("MAIL_FROM"),
                                        subject, text))
    except (OSError, smtplib.SMTPException) as exc:
        log(f"Could not email you about it: {exc}")


# --------------------------------------------------------------------- frame

def send_approved(pause: float = 5) -> str | None:
    """Email approved photos not sent before. Returns a problem description, or None."""
    records = photos()
    ready = records.to_email()
    if not ready:
        log("No approved photos to email.")
        return None
    if not setting("FRAME_EMAIL"):
        log(f"{len(ready)} approved photos are waiting; FRAME_EMAIL is not set, so none were sent.")
        return None
    tonight = ready[:int(setting("MAX_PHOTOS_PER_NIGHT", "50"))]
    done = 0
    try:
        with connect_mail() as server:
            for name in tonight:
                if done:
                    time.sleep(pause)
                if not records.still_approved(name):
                    continue  # held back while this was running
                # Aura asks for one photo per email.
                server.send_message(message(setting("FRAME_EMAIL"), "New photo", "", DATA / name))
                records.mark_sent(name)  # after every email, so a crash cannot resend them all
                done += 1
    except (OSError, smtplib.SMTPException) as exc:
        return f"Emailed {done} of {len(tonight)} photos to the frame, then failed: {exc}"
    log(f"Emailed {done} photos to the frame. {len(ready) - len(tonight)} left for the next run.")
    return None


# ---------------------------------------------------------------------- runs

def backup() -> tuple[int, str]:
    """Run the backup, showing its output live and keeping it for a report."""
    lines = []
    process = subprocess.Popen(
        [sys.executable, "-u", str(HERE / "tinybeans_backup.py"), "-o", str(DATA)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in process.stdout:
        print(line, end="", flush=True)
        lines.append(line)
    return process.wait(), "".join(lines[-60:])


def run() -> int:
    with open(DATA / ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another run is still going; skipping this one.")
            return 1
        log("Backup starting.")
        code, output = backup()
        trouble = [] if code == 0 else [output]
        # Code 1 means some files failed but the rest are saved.
        if code in (0, 1):
            added = photos().scan(first_backup_done=True)
            if added:
                log(f"{added} photos were added for review.")
                notify("New Tinybeans photos to review",
                       f"{added} photos are waiting for your OK before they go to the frame."
                       f"\n\n{setting('REVIEW_URL')}")
            problem = send_approved()
            if problem:
                log(problem)
                trouble.append(problem)
        if trouble:
            notify("Tinybeans backup needs attention", "\n\n".join(trouble))
        log("Finished." if not trouble else "Finished with problems (see above).")
        return 1 if trouble else 0


def test_frame() -> int:
    records = photos()
    # Only ever an approved photo, never one that has not been reviewed.
    choices = records.listing("approved") or records.listing("sent")
    if not (choices and setting("FRAME_EMAIL") and mail_ready()):
        print("Needs an approved photo plus FRAME_EMAIL, MAIL_FROM and MAIL_PASSWORD.")
        return 1
    try:
        with connect_mail() as server:
            server.send_message(message(setting("FRAME_EMAIL"), "Test photo", "",
                                        DATA / choices[-1]))
    except (OSError, smtplib.SMTPException) as exc:
        print(f"Sending failed: {exc}")
        return 1
    print(f"Sent {Path(choices[-1]).name}. Check that it appears on the frame.")
    return 0


def main(argv: list[str]) -> int:
    command = argv[0] if argv else "nightly"
    if command not in ("nightly", "once", "test"):
        print(__doc__)
        return 2
    if command == "test":
        return test_frame()
    found = problems()
    if found:
        for problem in found:
            log(f"Settings problem: {problem}.")
        if command == "nightly":
            log("Fix settings.env or compose.yaml, then rebuild the project.")
            time.sleep(3600)  # stops the container restarting over and over
        return 2
    if command == "once":
        return run()
    if setting("REVIEW_PASSWORD"):
        start_page(photos(), setting("REVIEW_PASSWORD"), 8420)
        log("The review page is on port 8420.")
    else:
        log("The review page is off because REVIEW_PASSWORD is empty. No photos can be sent.")
    while True:
        try:
            run()
        except Exception as exc:  # keep the schedule alive whatever happens
            log(f"Unexpected problem: {exc!r}")
            notify("Tinybeans backup needs attention", f"Unexpected problem: {exc!r}")
        when = next_run(datetime.now())
        log(f"Next run: {when:%A %H:%M}.")
        while (left := (when - datetime.now()).total_seconds()) > 0:
            time.sleep(min(left, 300))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
