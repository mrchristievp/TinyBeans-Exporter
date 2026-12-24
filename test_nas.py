import base64
import json
import smtplib
import urllib.error
import urllib.request
from datetime import datetime

import pytest
from PIL import Image

import nas
import review

FOLDER = "Kid (1)/aura/2024/"


def name(day):
    return f"{FOLDER}2024-05-{day:02d}_{day}.jpg"


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(nas, "DATA", tmp_path)
    for key in ("TINYBEANS_TOKEN", "RUN_AT", "MAX_PHOTOS_PER_NIGHT", "SMTP_USER",
                "EXISTING_PHOTOS", "REVIEW_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TINYBEANS_EMAIL", "me@example.com")
    monkeypatch.setenv("TINYBEANS_PASSWORD", "x")
    monkeypatch.setenv("FRAME_EMAIL", "frame@example.com")
    monkeypatch.setenv("MAIL_FROM", "me@example.com")
    monkeypatch.setenv("MAIL_PASSWORD", "x")

    class Box:
        root, fail_after, code = tmp_path, None, 0

        def add(self, *days):
            (tmp_path / FOLDER).mkdir(parents=True, exist_ok=True)
            for day in days:
                Image.new("RGB", (900, 600), "red").save(tmp_path / name(day))

        def to_frame(self):
            return [[a.get_filename() for a in m.iter_attachments()] for m in self.mails
                    if m["To"] == "frame@example.com"]

        def to_me(self):
            return [m["Subject"] for m in self.mails if m["To"] == "me@example.com"]

        def uploads(self):
            return sorted(p.name for p in (tmp_path / "upload-to-aura").rglob("*.jpg"))

    state = Box()
    state.mails = []

    class Server:
        def __enter__(self): return self
        def __exit__(self, *a): pass

        def send_message(self, m):
            if state.fail_after is not None and len(state.to_frame()) >= state.fail_after:
                raise smtplib.SMTPServerDisconnected("gone")
            state.mails.append(m)

    monkeypatch.setattr(nas, "connect_mail", Server)
    monkeypatch.setattr(nas, "backup", lambda: (state.code, "backup output"))
    monkeypatch.setattr(nas.time, "sleep", lambda s: None)
    return state


def test_nothing_reaches_the_frame_without_approval(box):
    box.add(1, 2)
    nas.run()
    box.add(3)
    nas.run()
    nas.run()
    assert box.to_frame() == [] and box.uploads() == []
    assert nas.test_frame() == 1
    assert box.to_me() == ["New Tinybeans photos to review"] * 2


def test_new_photos_approved_are_emailed_once_and_held_ones_never(box):
    nas.run()
    box.add(1, 2, 3)
    nas.run()
    nas.photos().decide([name(1), name(3)], [name(2)])
    nas.run()
    nas.run()
    assert box.to_frame() == [["2024-05-01_1.jpg"], ["2024-05-03_3.jpg"]]
    nas.photos().decide([], [name(1)])  # too late: already on the frame
    assert nas.photos().listing("sent") == [name(1), name(3)]


def test_existing_photos_go_to_the_upload_folder_and_can_be_taken_back(box, monkeypatch):
    box.add(1, 2, 3)
    nas.photos().scan()  # looking at the page during the first backup
    nas.run()
    nas.photos().decide([name(1), name(2)], [name(3)])
    assert box.uploads() == ["2024-05-01_1.jpg", "2024-05-02_2.jpg"]
    nas.photos().decide([], [name(2)])
    assert box.uploads() == ["2024-05-01_1.jpg"]
    assert (box.root / name(2)).exists()
    monkeypatch.setenv("EXISTING_PHOTOS", "email")
    nas.run()
    assert box.to_frame() == []


def test_existing_photos_can_be_emailed_with_a_nightly_limit(box, monkeypatch):
    monkeypatch.setenv("EXISTING_PHOTOS", "email")
    monkeypatch.setenv("MAX_PHOTOS_PER_NIGHT", "2")
    box.add(1, 2, 3)
    nas.run()
    nas.photos().decide([name(1), name(2), name(3)], [])
    nas.run()
    assert len(box.to_frame()) == 2
    nas.run()
    assert len(box.to_frame()) == 3 and box.uploads() == []


def test_photo_held_back_during_sending_is_not_sent(box, monkeypatch):
    nas.run()
    box.add(1, 2)
    nas.run()
    nas.photos().decide([name(1), name(2)], [])
    monkeypatch.setattr(nas.time, "sleep", lambda s: nas.photos().decide([], [name(2)]))
    nas.run()
    assert box.to_frame() == [["2024-05-01_1.jpg"]]


def test_interrupted_sending_resumes_without_repeats(box):
    nas.run()
    box.add(1, 2, 3)
    nas.run()
    nas.photos().decide([name(1), name(2), name(3)], [])
    box.fail_after = 1
    assert nas.run() == 1
    box.fail_after = None
    nas.run()
    assert [x[0][-5] for x in box.to_frame()] == ["1", "2", "3"]


def test_failed_login_is_reported_and_first_backup_stays_open(box):
    box.add(1)
    box.code = 2
    assert nas.run() == 1
    assert box.to_me() == ["Tinybeans backup needs attention"]
    assert not (box.root / "frame-photos.json").exists()


def test_synology_thumbnails_are_ignored(box):
    box.add(1)
    thumbs = box.root / "Kid (1)" / "aura" / "@eaDir"
    thumbs.mkdir()
    (thumbs / "a.jpg").write_bytes(b"x")
    assert nas.photos().scan() == 1


def test_settings_and_schedule(box, monkeypatch):
    assert nas.problems() == []
    now = datetime(2026, 1, 1, 3, 17)
    assert nas.next_run(now) == datetime(2026, 1, 2, 3, 17)
    assert nas.next_run(now.replace(hour=1)) == now
    monkeypatch.setenv("RUN_AT", "3am")
    monkeypatch.setenv("EXISTING_PHOTOS", "maybe")
    monkeypatch.setenv("TINYBEANS_PASSWORD", "")
    assert len(nas.problems()) == 3


def test_real_backup_process_failure_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(nas, "DATA", tmp_path)
    monkeypatch.setenv("TINYBEANS_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("TINYBEANS_EMAIL", "a")
    monkeypatch.setenv("TINYBEANS_PASSWORD", "b")
    monkeypatch.delenv("TINYBEANS_TOKEN", raising=False)
    code, output = nas.backup()
    assert code == 2 and "Could not reach Tinybeans" in output


def describe(box, **moments):
    folder = box.root / "Kid (1)" / "metadata"
    folder.mkdir(exist_ok=True)
    (folder / "journal.json").write_text(json.dumps(
        {"children": [{"id": 7, "firstName": "Ana"}, {"id": 8, "firstName": "Bo"}]}))
    (folder / "2024-05.json").write_text(json.dumps(
        [{"id": int(k[1:]), **v} for k, v in moments.items()]))


def test_filters_and_sorting(box):
    box.add(1, 2, 3, 4)
    describe(box, m1={"caption": "First BATH", "children": [{"childId": 7}]},
             m2={"caption": None, "children": [{"childId": 7}, {"childId": 8}],
                 "emotions": [{"id": 1}, {"id": 2, "deleted": True}], "totalCommentsCount": 2},
             m3={"emotions": [{"id": 1}], "comments": []})  # nothing recorded for photo 4
    view = nas.photos().view

    def days(**kw):
        return [int(n[-5]) for n in view("waiting", **kw)["names"]]

    assert days() == [1, 2, 3, 4] and days(sort="newest") == [4, 3, 2, 1]
    assert days(sort="loved") == [2, 3, 1, 4]
    assert sorted(days(sort="shuffle")) == [1, 2, 3, 4] and days(sort="shuffle") == days(sort="shuffle")
    assert days(child="Ana") == [1, 2] and days(child="Bo") == [2]
    assert days(words="bath first") == [1] and days(loved=True) == [2, 3]
    assert days(start="2024-06") == days(end="2024-04") == []
    assert days(start="2024-05", end="2024-05") == [1, 2, 3, 4]
    everything = view("waiting")
    assert everything["children"] == ["Ana", "Bo"] and everything["months"] == ["2024-05"]


def test_monthly_limit_counts_what_is_already_approved(box):
    box.add(*range(1, 9))
    describe(box, m7={"emotions": [{"id": 1}]})
    photos = nas.photos()
    assert photos.view("waiting", per_month=4)["names"] == [name(d) for d in (1, 3, 5, 7)]
    assert photos.view("waiting", per_month=1, sort="loved")["names"] == [name(7)]
    photos.decide([name(1), name(3)], [name(5)])
    found = photos.view("waiting", per_month=4)
    assert len(found["names"]) == 2 and len(found["matching"]) == 5
    photos.decide([name(2), name(4)], [])
    assert photos.view("waiting", per_month=4)["names"] == []


def test_playlists_have_their_own_upload_folders(box):
    box.add(1, 2, 3)
    photos = nas.photos()
    photos.scan()
    photos.decide([name(1), name(2)], [], "../Best / of: baby")
    photos.decide([name(3)], [])

    def folders():
        return {p.name[-5]: p.parent.name for p in (box.root / "upload-to-aura").rglob("*.jpg")}

    assert folders() == {"1": "Best of baby", "2": "Best of baby", "3": "2024"}
    assert photos.view("approved", playlist="Best of baby")["names"] == [name(1), name(2)]
    photos.decide([name(1)], [], "")
    photos.decide([name(3)], [], "Summer")
    photos.decide([], [name(2)])
    assert folders() == {"1": "2024", "3": "Summer"}


def test_choices_made_before_playlists_existed_still_work(box):
    box.add(1, 2)
    copy = box.root / "upload-to-aura" / "2024" / "2024-05-01_1.jpg"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"x")
    (box.root / "frame-photos.json").write_text(json.dumps({"first_backup_done": False, "photos": {
        name(1): {"status": "approved", "old": True, "via": "folder"},
        name(2): {"status": "held", "old": True, "via": "folder"}}}))
    photos = nas.photos()
    assert photos.view("held")["counts"] == {"waiting": 0, "approved": 1, "held": 1, "sent": 0}
    photos.decide([name(1)], [], "Summer")
    assert not copy.exists() and box.uploads() == ["2024-05-01_1.jpg"]


def test_damaged_metadata_does_not_hide_photos(box):
    box.add(1)
    describe(box)
    (box.root / "Kid (1)" / "metadata" / "2024-05.json").write_text("[{")
    assert nas.photos().view("waiting")["names"] == [name(1)]


def test_page_needs_the_password_and_serves_only_known_photos(box):
    box.add(1)
    (box.root / "secret.jpg").write_bytes(b"x")
    server = review.start_page(nas.photos(), "pä:ss", 0)

    def call(path, password="pä:ss", data=None, **headers):
        if password is not None:
            code = base64.b64encode(f"me:{password}".encode()).decode()
            headers["Authorization"] = "Basic " + code
        url = f"http://127.0.0.1:{server.server_port}{path}"
        request = urllib.request.Request(url, data, {k.replace("_", "-"): v
                                                     for k, v in headers.items()})
        try:
            with urllib.request.urlopen(request) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, b""

    quoted = urllib.request.quote(name(1))
    for path in ("/", "/api/batch?status=waiting", "/thumb?name=" + quoted, "/photo?name=" + quoted):
        assert call(path, None)[0] == call(path, "wrong")[0] == 401
        assert call(path)[0] == 200
    for bad in ("secret.jpg", "../x", "/etc/passwd"):
        assert call("/photo?name=" + bad)[0] == call("/thumb?name=" + bad)[0] == 404
    choice = json.dumps({"approve": [name(1), "secret.jpg"]}).encode()
    assert call("/api/decide", "wrong", choice, X_Photo_Review="1")[0] == 401
    assert call("/api/decide", data=choice)[0] == 403
    assert call("/api/decide", data=b"[1]", X_Photo_Review="1")[0] == 400
    assert nas.photos().listing("approved") == []
    assert call("/api/decide", data=choice, X_Photo_Review="1")[0] == 200
    assert nas.photos().listing("approved") == [name(1)]
    box.add(2, 3)
    assert json.loads(call("/api/batch?status=waiting&sort=newest&start=2024-05&skip=1")[1])[
        "photos"][0]["name"] == name(2)
    matching = json.dumps({"start": "2024-05", "approve": [name(2)]}).encode()
    assert call("/api/hold-matching", data=matching)[0] == 403
    assert call("/api/hold-matching", data=matching, X_Photo_Review="1")[1] == b'{"held": 2}'
    assert nas.photos().listing("held") == [name(2), name(3)]
    server.shutdown()
