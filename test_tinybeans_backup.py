"""Runs the real command against a fake Tinybeans server. Run: pytest"""
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from PIL import Image

import tinybeans_backup as tb


def picture(fmt="JPEG", size=(60, 40), exif=None, mode="RGB"):
    out = io.BytesIO()
    Image.new(mode, size, "red").save(out, fmt, **({"exif": exif} if exif else {}))
    return out.getvalue()


def rotated():
    exif = Image.Exif()
    exif[0x0112] = 6
    exif.get_ifd(0x8769)[0x9003] = "2020:02:01 08:09:10"
    exif.get_ifd(0x8825)[1] = "N"
    return picture(exif=exif)


MP4 = b"\x00\x00\x00\x18ftypisom" + b"0" * 100


def entry(id, day=5, **kw):
    return {"id": id, "type": "PHOTO", "year": 2020, "month": 2, "day": day,
            "caption": "Hé", "timestamp": 1, "blobs": {"o": f"/m/{id}-o", "l": f"/m/{id}-l"}, **kw}


class Fake:
    def __init__(self):
        self.bearer = False
        self.truncate = False
        self.hits = []
        self.auth_seen = {}
        self.flaky = {"/m/1-o": 1}
        self.media = {"/m/1-o": rotated(), "/m/2-l": picture("PNG", mode="RGBA"),
                      "/m/3-o": b"<html>sorry</html>", "/m/3-l": b"<html>sorry</html>",
                      "/v/4.mp4": MP4, "/v/7": MP4}
        self.entries = [
            entry(1), entry(2), entry(3),
            entry(4, attachmentType="VIDEO", attachmentUrl_mp4="/v/4.mp4"),
            entry(5, type="TEXT", blobs=None), entry(6, deleted=True),
            entry(7, attachmentType="AUDIO", attachmentUrl_audio="/v/7", blobs={})]


@pytest.fixture
def fake(monkeypatch, tmp_path):
    state = Fake()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def reply(self, code, body, kind="application/json"):
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if data["password"] != "right":
                return self.reply(200, {"status": "error", "message": "Bad credentials"})
            self.reply(200, {"status": "ok", "accessToken": "tok"})

        def do_GET(self):
            url = urlparse(self.path)
            q = {k: int(v[0]) for k, v in parse_qs(url.query).items() if v[0].isdigit()}
            state.hits.append(url.path)
            state.auth_seen[url.path] = self.headers.get("Authorization")
            if url.path in state.media or url.path.startswith(("/m/", "/v/")):
                if state.flaky.get(url.path):
                    state.flaky[url.path] -= 1
                    return self.reply(503, b"")
                if url.path not in state.media:
                    return self.reply(404, b"")
                return self.reply(200, state.media[url.path], "image/jpeg")
            if self.headers.get("Authorization") != ("Bearer tok" if state.bearer else "tok"):
                return self.reply(401, {})
            if url.path == "/api/1/journals":
                return self.reply(200, {"status": "ok", "journals": [
                    {"id": 9, "title": "A/B: Kid", "children": [{"dob": "2020-01-15"}]}]})
            if url.path == "/api/1/followings":
                return self.reply(200, {"status": "ok", "followings": []})
            rows = [e for e in state.entries if (e["year"], e["month"]) == (q["year"], q["month"])]
            if "day" in q:
                return self.reply(200, {"status": "ok",
                                        "entries": [e for e in rows if e["day"] == q["day"]]})
            cut = state.truncate and rows
            self.reply(200, {"status": "ok", "entries": rows[:1] if cut else rows,
                             "numEntriesRemaining": len(rows) - 1 if cut else 0})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    init = tb.Tinybeans.__init__
    monkeypatch.setattr(tb.Tinybeans, "__init__", lambda self: init(self, base, 0))
    monkeypatch.setenv("TINYBEANS_EMAIL", "a@example.com")
    monkeypatch.setenv("TINYBEANS_PASSWORD", "right")
    monkeypatch.delenv("TINYBEANS_TOKEN", raising=False)
    state.out = tmp_path
    state.run = lambda *a: tb.main(["-o", str(tmp_path), "--until", "2020-03", *a])
    yield state
    server.shutdown()


def files(root):
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


J = "AB Kid (9)"
O = f"{J}/originals/2020/2020-02/2020-02-05_"


def test_photos_only_by_default(fake, capsys):
    fake.run()
    assert not [f for f in files(fake.out) if f.endswith((".mp4", ".m4a"))]
    assert not [h for h in fake.hits if h.startswith("/v/")]
    assert "Skipped 2 videos" in capsys.readouterr().out


def test_full_backup(fake, capsys):
    assert fake.run("--videos") == 1  # entry 3 cannot be downloaded
    got = files(fake.out)
    assert got == {f"{O}1.jpg", f"{O}2.png", f"{O}4.mp4", f"{O}7.m4a",
                   f"{J}/aura/2020/2020-02-05_1.jpg", f"{J}/aura/2020/2020-02-05_2.jpg",
                   f"{J}/metadata/journal.json", f"{J}/metadata/2020-02.json"}
    assert (fake.out / f"{O}1.jpg").read_bytes() == fake.media["/m/1-o"]
    out = capsys.readouterr().out
    assert "2020-02-05_3" in out and "size 'l'" in out


def test_aura_copy_is_upright_dated_and_has_no_gps(fake):
    fake.run()
    with Image.open(fake.out / f"{J}/aura/2020/2020-02-05_1.jpg") as im:
        assert im.size == (40, 60)
        exif = im.getexif()
        assert exif.get_ifd(0x8769)[0x9003] == "2020:02:01 08:09:10"
        assert not exif.get_ifd(0x8825)
    with Image.open(fake.out / f"{J}/aura/2020/2020-02-05_2.jpg") as im:
        assert im.format == "JPEG"
        assert im.getexif().get_ifd(0x8769)[0x9003] == "2020:02:05 12:00:00"


def test_second_run_only_fetches_what_is_missing(fake):
    fake.run()
    fake.hits.clear()
    fake.media["/m/3-o"] = picture()
    assert fake.run() == 0
    assert [h for h in fake.hits if h.startswith(("/m/", "/v/"))] == ["/m/3-o"]


def test_removed_moments_stay_in_the_backup(fake):
    fake.run()
    before = files(fake.out)
    fake.entries = fake.entries[1:2]
    fake.run()
    after = files(fake.out)
    assert before <= after
    assert len([f for f in after - before if "/history/" in f]) == 1


def test_truncated_month_is_completed_day_by_day(fake):
    fake.truncate = True
    fake.run("--videos")
    assert f"{O}4.mp4" in files(fake.out)


def test_bearer_token_and_bad_password(fake, monkeypatch):
    fake.bearer = True
    assert fake.run("--list") == 0
    monkeypatch.setenv("TINYBEANS_PASSWORD", "wrong")
    assert fake.run("--list") == 2


def test_token_is_not_sent_to_other_hosts(fake):
    client = tb.Tinybeans()
    client.use_token("tok")
    client.host = "elsewhere.example"
    client.fetch("/m/1-o", fake.out / "x")
    assert fake.auth_seen["/m/1-o"] is None


def test_aura_size_limit(tmp_path, monkeypatch):
    Image.effect_noise((5000, 1000), 90).convert("RGB").save(tmp_path / "big.png")
    monkeypatch.setattr(tb, "AURA_MAX_BYTES", 2_000_000)
    tb.make_aura_copy(tmp_path / "big.png", tmp_path / "a.jpg", tb.datetime(2020, 1, 1), "")
    assert (tmp_path / "a.jpg").stat().st_size <= 2_000_000
    with Image.open(tmp_path / "a.jpg") as im:
        assert max(im.size) == 4096
