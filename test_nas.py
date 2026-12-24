import json
import smtplib
from datetime import datetime

import pytest

import nas


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(nas, "DATA", tmp_path)
    for name in ("TINYBEANS_TOKEN", "FRAME_EMAIL", "RUN_AT", "MAX_PHOTOS_PER_NIGHT", "SMTP_USER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TINYBEANS_EMAIL", "me@example.com")
    monkeypatch.setenv("TINYBEANS_PASSWORD", "x")
    monkeypatch.setenv("MAIL_FROM", "me@example.com")
    monkeypatch.setenv("MAIL_PASSWORD", "x")

    class Box:
        mails, fail_after, code = [], None, 0

        def add(self, *names, size=10):
            folder = tmp_path / "Kid (1)" / "aura" / "2024"
            folder.mkdir(parents=True, exist_ok=True)
            for name in names:
                (folder / f"{name}.jpg").write_bytes(b"x" * size)

        def attachments(self):
            return [[a.get_filename()[:-4] for a in m.iter_attachments()] for m in self.mails]

    state = Box()
    state.mails = []

    class Server:
        def __enter__(self): return self
        def __exit__(self, *a): pass

        def send_message(self, m):
            if state.fail_after is not None and len(state.mails) >= state.fail_after:
                raise smtplib.SMTPServerDisconnected("gone")
            state.mails.append(m)

    monkeypatch.setattr(nas, "connect_mail", Server)
    monkeypatch.setattr(nas, "backup", lambda: (state.code, "backup output"))
    monkeypatch.setattr(nas.time, "sleep", lambda s: None)
    return state


def test_existing_photos_are_not_emailed_but_later_ones_are_once(box, monkeypatch):
    monkeypatch.setenv("FRAME_EMAIL", "frame@example.com")
    box.add("a", "b")
    assert nas.run() == 0 and box.mails == []
    box.add("c")
    nas.run()
    nas.run()
    assert box.attachments() == [["c"]]
    assert box.mails[0]["To"] == "frame@example.com"


def test_synology_thumbnails_are_ignored(box):
    box.add("a")
    thumbs = nas.DATA / "Kid (1)" / "aura" / "@eaDir"
    thumbs.mkdir()
    (thumbs / "a.jpg").write_bytes(b"x")
    assert len(nas.aura_photos()) == 1


def test_photos_wait_until_the_frame_address_is_set(box, monkeypatch):
    nas.run()
    box.add("a")
    nas.run()
    assert box.mails == []
    monkeypatch.setenv("FRAME_EMAIL", "frame@example.com")
    nas.run()
    assert box.attachments() == [["a"]]


def test_failed_login_does_not_mark_the_first_backup_done(box):
    box.code = 2
    assert nas.run() == 1
    assert not nas.sent_file().exists()
    assert box.mails[0]["To"] == "me@example.com" and "backup output" in box.mails[0].get_content()


def test_one_photo_per_email_up_to_the_nightly_limit(box, monkeypatch):
    monkeypatch.setenv("FRAME_EMAIL", "frame@example.com")
    monkeypatch.setenv("MAX_PHOTOS_PER_NIGHT", "2")
    nas.run()
    box.add("a", "b", "c")
    nas.run()
    assert box.attachments() == [["a"], ["b"]]
    nas.run()
    assert box.attachments() == [["a"], ["b"], ["c"]]


def test_interrupted_sending_resumes_without_repeats(box, monkeypatch):
    monkeypatch.setenv("FRAME_EMAIL", "frame@example.com")
    nas.run()
    box.add("a", "b", "c")
    box.fail_after = 1
    assert nas.run() == 1
    assert len(json.loads(nas.sent_file().read_text())) == 1
    box.fail_after = None
    nas.run()
    assert box.attachments() == [["a"], ["b"], ["c"]]


def test_settings_and_schedule(box, monkeypatch):
    assert nas.problems() == []
    now = datetime(2026, 1, 1, 3, 17)
    assert nas.next_run(now) == datetime(2026, 1, 2, 3, 17)
    assert nas.next_run(now.replace(hour=1)) == now
    monkeypatch.setenv("RUN_AT", "3am")
    monkeypatch.setenv("TINYBEANS_PASSWORD", "")
    assert len(nas.problems()) == 2


def test_real_backup_process_failure_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(nas, "DATA", tmp_path)
    monkeypatch.setenv("TINYBEANS_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("TINYBEANS_EMAIL", "a")
    monkeypatch.setenv("TINYBEANS_PASSWORD", "b")
    monkeypatch.delenv("TINYBEANS_TOKEN", raising=False)
    code, output = nas.backup()
    assert code == 2 and "Could not reach Tinybeans" in output
