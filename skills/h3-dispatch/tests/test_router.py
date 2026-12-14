"""Offline v1 contract. Never spawn mmh3 or contact any other machine."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
import base64
import contextlib
import hashlib
import io
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import dispatch as d
import mac_native as m
import mac_io as io_utils

PROFILE = dict(name="smoke", mode="t2v", width=96, height=160, frames=12, fps=24, seconds=5)
TOKEN = secrets.token_hex(24)


class VirtualClock:
    """Advance only the dispatcher's polling clock, never the HTTP or FFmpeg clocks."""
    def __init__(self):
        self.seconds = 0
        self.delays = []

    def monotonic(self):
        return self.seconds

    def sleep(self, seconds):
        if not 0 < seconds <= 15 or len(self.delays) > 500:
            raise AssertionError("unbounded waiting or invalid interval")
        self.delays.append(seconds)
        self.seconds += seconds


def shot(n="S01", **changes):
    s = dict(shot=n, independent=True, device="windows", profile="smoke", mode="t2v",
             width=96, height=160, frames=12, fps=24, seed=17, send=True, prompt="Simulated.")
    s.update(changes)
    return s


def standard(n="M1", **changes):
    return dict(shot(n, width=544, height=960, frames=107, device="auto", profile="wide",
                     mac_seconds=50), **changes)


def fixture(path, size="96x160", frames=12):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    f"testsrc2=size={size}:rate=24", "-frames:v", str(frames),
                    "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", path],
                   check=True)
    return path.read_bytes()


class MockBridge(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, status, data, video=False):
        b = data if video else json.dumps(data).encode()
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/v1/forbidden")
        self.send_header("X-H3-Mode", self.server.mode)
        self.send_header("Content-Type", "video/mp4" if video else "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b[:len(b)//2] if video and self.server.fault == "cut" else b)

    def route(self):
        b = self.server
        b.calls.append((self.command, self.path))
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self.respond(401, {})
        if self.path == "/v1/status":
            b.status_count += 1
            return self.respond(200, dict(protocol=1, node="win-home", ready=True,
                                          busy=b.fault == "busy" or b.fault == "race" and b.status_count > 1,
                                          profiles=[b.profile]))
        if self.command == "POST":
            b.posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            b.id = b.posts[-1]["id"]
            if b.sync:
                b.sync.wait(5)
            if b.fault == "lost":
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if b.fault == "conflict":
                return self.respond(409, {})
            return self.respond(202, dict(id=b.id, state="queued"))
        if self.path == "/v1/jobs/" + b.id:
            if b.fault == "slow":
                elapsed = b.clock.monotonic() - b.started
                state = "queued" if elapsed < 40 else "running" if elapsed < 150 else "done"
                b.observed.append((elapsed, state))
                if state != "done":
                    return self.respond(200, dict(id=b.id, state=state))
            if b.fault == "404":
                return self.respond(404, {})
            if b.fault in ("unknown", "running", "failed"):
                return self.respond(200, dict(id=b.id, state=b.fault))
            return self.respond(200, dict(id="x" if b.fault == "id" else b.id, state="done",
                                          sha256="0"*64 if b.fault == "sha" else hashlib.sha256(b.data).hexdigest(),
                                          bytes=len(b.data) + (b.fault == "length")))
        if self.path == "/v1/jobs/" + b.id + "/video":
            if b.fault == "redirect":
                return self.respond(302, {})
            return self.respond(200, b.data, True)
        return self.respond(500, {})

    do_GET = do_POST = route


@contextmanager
def server(data):
    with HTTPServer(("127.0.0.1", 0), MockBridge) as b:
        b.fault, b.calls, b.posts, b.sync, b.status_count = "", [], [], None, 0
        b.mode, b.profile, b.data = "fixture", PROFILE.copy(), data
        b.url = f"http://127.0.0.1:{b.server_port}"
        th = threading.Thread(target=b.serve_forever, args=(.02,), daemon=True)
        th.start()
        try:
            yield b
        finally:
            b.shutdown()
            th.join(2)


class Planner(unittest.TestCase):
    def choose(self, inputs, **changes):
        p = dict(PROFILE, width=544, height=960, frames=107, name="wide")
        p.update(changes)
        return d.allocate(inputs, "available", {"wide": p}, 8, None)

    def test_continuity_timing_and_pins(self):
        self.assertEqual(self.choose([standard()], seconds=42)["M1"]["target"], "mac")
        self.assertEqual(self.choose([standard()], seconds=None)["M1"]["target"], "mac")
        self.assertEqual(self.choose([standard(mac_seconds=None)])["M1"]["target"], "mac")
        for x in [dict(send=False), dict(independent=False), dict(mode="i2va"),
                  dict(mode="i2v"), dict(device="mac"), dict(frames=90), dict(profile="different")]:
            self.assertEqual(self.choose([standard(**x)])["M1"]["target"], "mac")
        for x in [dict(send=False), dict(independent=False), dict(mode="i2va")]:
            self.assertEqual(self.choose([standard(device="windows", **x)])["M1"]["target"], "hold")
        decisions = self.choose([standard("A", independent=False), standard("B"), standard("C")], seconds=62)
        self.assertEqual([x["target"] for x in decisions.values()], ["mac", "windows", "mac"])

    def test_untrusted_destinations(self):
        for bad in ("http://127.0.0.1:1/","http://localhost:3","https://example.invalid:7",
                    "http://192.168.0.1:99","https://203.0.113.4:88","http://x@127.0.0.1:98",
                    "http://127.0.0.1:1?q=unsafe","http://127.0.0.1:10#bad"):
            with self.assertRaises((ValueError, d.Stop)):
                io_utils.Bridge(bad)
        self.assertTrue(io_utils.Bridge("https://10.0.0.1:44").context.check_hostname)

    def test_public_sample_skips_by_default(self):
        doc = json.loads((SKILL / "examples/paperboat.example.json").read_bytes())
        cfg = json.loads((SKILL / "examples/windows.example.json").read_bytes())
        self.assertFalse(cfg["verified"])
        self.assertFalse(doc["allow_generate"] or doc["allow_windows"] or doc["allow_mac"])
        self.assertFalse(doc["shots"][0]["send"])
        self.assertEqual(doc["shots"][0]["profile"], cfg["profile"]["name"])
        for key in io_utils.SPEC:
            self.assertEqual(doc["shots"][0][key], cfg["profile"][key])
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            d.validate(doc, base, False)
            rows = d.process(base, doc, type("Plan", (), {"fixture":False,
                             "collect_only":False, "action":"plan"})(), None)
            self.assertEqual(rows[0]["reason"], "no_new_generation")
            self.assertFalse(list(base.iterdir()))

    def test_local_engine_requires_owner_configuration(self):
        with patch.object(m, "ENGINE", Path(".")), patch.object(m, "LOCKS", ()):
            self.assertFalse(m.configured())
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            lock = base / "engine.lock"
            with patch.object(m, "ENGINE", base), patch.object(m, "MODELS", base), \
                    patch.object(m, "PIN", "a" * 64), patch.object(m, "LOCKS", (lock,)):
                self.assertFalse(m.configured())
                lock.touch()
                self.assertTrue(m.configured())

    def test_fixed_adapter(self):
        arg = m.arguments(standard(mode="i2va"), Path("."))
        self.assertIn("--first-frame", arg)
        self.assertNotIn("--first-frame", m.arguments(standard(), Path(".")))
        self.assertEqual(arg[0:2], [str(m.BINARY), "generate"])
        self.assertIn(m.DWD, arg)
        self.assertNotIn("Simulated.", arg)
        self.assertTrue(m.supports(standard(mode="i2va")))
        self.assertFalse(m.supports(shot()))


class Router(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = tempfile.TemporaryDirectory()
        root = Path(cls.env.name)
        cls.video = fixture(root/"valid.mp4")
        cls.big = fixture(root/"big.mp4", "544x960", 107)
        cls.wrong_frames = fixture(root/"wrong.mp4", frames=11)
        cls.wrong_size = fixture(root/"size.mp4", "160x96")
        cls.png = subprocess.check_output(["ffmpeg", "-v", "error", "-f", "lavfi",
                    "-i", "color=s=96x160", "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-"])

    @classmethod
    def tearDownClass(cls):
        cls.env.cleanup()

    def setUp(self):
        context = tempfile.TemporaryDirectory()
        self.addCleanup(context.cleanup)
        self.dir = Path(context.name).resolve()
        self.man = self.dir / "task.json"
        self.write()
        self.root = self.dir / "h3-outputs/lab/v1"
        self.out = self.root / "S01"
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.b = stack.enter_context(server(self.video))
        stack.enter_context(patch.dict(os.environ, H3_BRIDGE_TOKEN=TOKEN,
                                        HTTP_PROXY="http://127.0.0.1:1", NO_PROXY=""))
        self.opts = ["--fixture", "--bridge", self.b.url, "--wait", "2"]

    def write(self, shots=None, **kw):
        doc = dict(project="lab", version="v1", allow_generate=True, allow_mac=False,
                   allow_windows=True, transfer_seconds=2, shots=shots or [shot()])
        doc.update(kw)
        self.man.write_text(json.dumps(doc))
        return doc

    def invoke(self, cmd="run", ok=True, extra=()):
        args = ([cmd] if cmd else []) + [str(self.man), *self.opts, *extra]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = d.cli(args)
        self.assertEqual(rc, 0 if ok else 2, out.getvalue())
        self.assertNotIn(TOKEN, out.getvalue())
        return json.loads(out.getvalue())["shots"]

    def test_offline_default_and_permissions(self):
        self.assertEqual(self.invoke("")[0]["target"], "windows")
        self.assertFalse(self.b.posts or self.root.exists())
        self.b.calls.clear()
        for kw in [dict(allow_generate=False), dict(shots=[shot(generate=False)])]:
            self.write(**kw)
            self.assertEqual(self.invoke()[0]["target"], "skip")
        for kw in [dict(allow_windows=False), dict(shots=[shot(send=False)])]:
            self.write(**kw)
            self.invoke(ok=False)
        self.assertFalse(self.b.calls or self.root.exists())
        self.write()
        with patch.dict(os.environ, H3_BRIDGE_TOKEN=""):
            self.invoke(ok=False)
        self.assertFalse(self.b.calls)

    def test_verified_replay(self):
        self.invoke()
        self.assertEqual(self.b.posts, [dict(id=self.b.id, profile="smoke", prompt="Simulated.", seed=17)])
        ready = d.read(self.out/"READY.json")
        self.assertTrue(ready["fixture"] and ready["media"]["fullDecode"])
        self.assertEqual(ready["sha256"], hashlib.sha256(self.video).hexdigest())
        calls = len(self.b.calls)
        self.invoke()
        self.invoke("resume")
        self.assertEqual(len(self.b.calls), calls)
        for path in self.dir.rglob("*.json"):
            self.assertNotIn(TOKEN, path.read_text())
        self.write([shot(seed=18)])
        with self.assertRaises(d.Stop):
            self.invoke()
        self.assertEqual(len(self.b.posts), 1)

    def slow(self):
        self.opts = self.opts[:-2]  # remove the fixture's explicit --wait 2
        self.b.fault = "slow"
        self.b.observed = []
        self.b.started = 0
        self.b.clock = VirtualClock()
        return self.b.clock

    def test_default_run_waits_and_collects_after_120_seconds(self):
        clock = self.slow()
        with patch.object(d, "time", clock):
            rows = self.invoke("run")
        self.assertEqual(clock.delays[:6], [1, 2, 4, 8, 15, 15])
        self.assertEqual(clock.seconds, 150)
        self.assertEqual({s for _, s in self.b.observed}, {"queued", "running", "done"})
        self.assertEqual(rows[0]["status"], "ready")
        self.assertEqual(len(self.b.posts), 1)
        self.assertTrue(d.read(self.out/"READY.json")["media"]["fullDecode"])
        self.assertEqual((self.out/"native.mp4").read_bytes(), self.video)
        print("virtual run", self.b.observed, "POST=1 READY=true", file=sys.stderr)

    def test_short_wait_then_default_resume_collects_original(self):
        clock = self.slow()
        with patch.object(d, "time", clock):
            self.invoke("run", False, ["--wait", "0"])
            self.assertEqual((clock.seconds, self.b.observed), (0, []))
            self.invoke("resume", False, ["--wait", "2"])
            self.assertEqual(clock.seconds, 2)
            self.assertFalse((self.out/"READY.json").exists())
            self.invoke("resume", extra=["--collect-only"])
        self.assertEqual(clock.seconds, 152)
        self.assertEqual(len(self.b.posts), 1)
        self.assertEqual(d.read(self.out/"READY.json")["job"], self.b.posts[0]["id"])

    def test_default_wait_bounded_and_unknown_immediate(self):
        clock = self.slow()
        self.b.fault = "running"
        with patch.object(d, "time", clock):
            rows = self.invoke("run", False)
            self.assertEqual(rows[0]["status"], "running")
            self.assertEqual(clock.seconds, 1800)
            self.b.fault = "unknown"
            self.invoke("resume", False)
            self.assertEqual(clock.seconds, 1800)
            self.assertFalse((self.out/"READY.json").exists())
            self.b.fault = ""
            self.invoke("resume", extra=["--wait", "0"])
        self.assertEqual(len(self.b.posts), 1)
        self.assertEqual(clock.seconds, 1800)

    def test_wait_budget_independent_per_shot(self):
        clock = self.slow()
        self.write([shot("A"), shot("B")])
        original = self.b.posts
        class Starts(list):
            def append(inner, item):
                self.b.started = clock.seconds
                super().append(item)
        self.b.posts = Starts(original)
        with patch.object(d, "time", clock):
            self.invoke("run", extra=["--wait", "151"])
        self.assertEqual(clock.seconds, 300)
        self.assertEqual(len(self.b.posts), 2)
        self.assertTrue(all((self.root/n/"READY.json").is_file() for n in ("A", "B")))

    def test_lost_post_then_404_then_recover(self):
        for fault in ("lost", "404", "unknown", "id", "running"):
            self.b.fault = fault
            self.invoke("resume" if self.b.posts else "run", False, ["--wait", "0"])
            self.assertFalse((self.out/"READY.json").exists())
        self.b.fault = ""
        self.invoke("resume", extra=["--collect-only"])
        self.assertEqual(len(self.b.posts), 1)

    def test_409_and_failed_are_not_retried(self):
        self.b.fault = "conflict"
        self.invoke(ok=False)
        self.assertEqual(d.read(self.out/"run.json")["generation"], "conflict")
        self.b.fault = ""
        self.invoke("resume", False)
        self.assertFalse((self.out/"READY.json").exists())
        self.write([shot("B")])
        self.b.fault = "failed"
        self.invoke("run", False)
        self.invoke("run", False)
        self.assertEqual(len(self.b.posts), 2)
        self.assertFalse((self.root/"B/READY.json").exists())

    def test_interrupted_fetch_and_redirect(self):
        self.b.fault = "cut"
        self.invoke(ok=False)
        self.assertEqual(d.read(self.out/"run.json")["generation"], "done")
        self.assertFalse((self.out/"native.mp4").exists())
        self.b.fault = "redirect"
        self.invoke("resume", False)
        self.assertNotIn(("GET", "/v1/forbidden"), self.b.calls)
        self.b.fault = ""
        self.invoke("resume")
        self.assertEqual(len(self.b.posts), 1)
        self.assertEqual((self.out/"native.mp4").read_bytes(), self.video)
        self.assertFalse(list(self.out.glob(".incoming-*")))

    def test_reject_invalid_files(self):
        for i, (fault, data) in enumerate([("sha", self.video), ("length", self.video),
                   ("", b"not an mp4"), ("", b"\0\0\0 ft ypbad".replace(b" ",b"")),
                   ("", self.wrong_size), ("", self.wrong_frames), ("", self.video[:80])]):
            self.b.data, self.b.fault = data, fault
            self.write([shot(n=str(i))])
            self.invoke(ok=False)
            self.assertFalse((self.root/str(i)/"native.mp4").exists())
            self.assertFalse((self.root/str(i)/"READY.json").exists())

    def test_file_and_path_protection(self):
        self.out.mkdir(parents=True)
        saved = self.out/"native.mp4"
        saved.write_bytes(b"original")
        with self.assertRaises(d.Stop):
            self.invoke()
        self.assertEqual(saved.read_bytes(), b"original")
        for s in [shot("../escape"), shot(command="cmd"), shot(send="false")]:
            self.write([s])
            with self.assertRaises(d.Stop):
                self.invoke()
        (self.root/"link").symlink_to(self.dir)
        self.write([shot("link")])
        with self.assertRaises(d.Stop):
            self.invoke()
        self.assertFalse(self.b.posts)

    def test_changed_media_and_crash_gap(self):
        self.invoke()
        (self.out/"READY.json").unlink()
        self.invoke("resume")
        (self.out/"native.mp4").write_bytes(b"x")
        with self.assertRaises(d.Stop):
            self.invoke("resume")
        self.assertEqual(len(self.b.posts), 1)

    def test_missing_node_does_not_block_local(self):
        self.opts = self.opts[1:]
        self.b.mode = "comfy"
        self.b.profile.update(name="wide", width=544, height=960, frames=107)
        self.b.fault = "lost"
        remote = standard("R", device="windows")
        self.write([remote])
        self.invoke(ok=False)
        self.write([remote, standard("L", device="mac")], allow_mac=True, allow_windows=False)
        self.opts = []
        def local(s, folder, *_):
            folder.mkdir()
            (folder/"video.mp4").write_bytes(self.big)
            return 0
        with patch.object(m, "probe", return_value="available"), patch.object(m, "LOCKS", []), \
             patch.object(m, "execute", side_effect=local) as run:
            rows = self.invoke("resume", False)
            run.assert_called_once()
        self.assertEqual(rows[0]["target"], "hold")
        self.assertEqual(rows[1]["status"], "ready")
        self.assertEqual(len(self.b.posts), 1)

    def test_cross_process_lock(self):
        with m.locks([self.man]):
            with self.assertRaises(BlockingIOError):
                with m.locks([self.man]):
                    self.fail("lease bypass")
        import fcntl
        fd = os.open(self.dir, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = subprocess.run([sys.executable, "-B", d.__file__, "run", self.man, *self.opts],
                                 capture_output=True)
            self.assertEqual(res.returncode, 2)
            self.assertFalse(self.b.posts)
        finally:
            os.close(fd)

    def test_i2v_must_match_and_have_consent(self):
        self.b.mode = "comfy"
        self.b.profile.update(name="example", mode="i2v")
        self.opts = self.opts[1:]
        (self.dir/"first.png").write_bytes(self.png)
        s = shot(mode="i2v", first_png="first.png", profile="example")
        self.write([dict(s, first_png="../first.png")])
        with self.assertRaises(d.Stop):
            self.invoke()
        self.write([dict(s, send=False)])
        self.invoke(ok=False)
        self.assertFalse(self.b.calls)
        self.write([s])
        self.invoke()
        self.assertEqual(base64.b64decode(self.b.posts[0]["first_png_base64"]), self.png)

    def test_real_overlap_with_mocked_local_and_bridge(self):
        self.opts = self.opts[1:]
        self.b.mode = "comfy"
        self.b.profile.update(name="wide", width=544, height=960, frames=107)
        self.b.data = self.big
        self.b.sync = threading.Barrier(2)
        self.write([standard("A", independent=False), standard("B")], allow_mac=True)
        def local(s, folder, *_):
            folder.mkdir()
            self.b.sync.wait(5)
            (folder/"video.mp4").write_bytes(self.big)
            return 0
        with patch.object(m, "probe", return_value="available"), patch.object(m, "LOCKS", []), \
             patch.object(m, "execute", side_effect=local):
            self.invoke()
        self.assertEqual(d.read(self.root/"A/READY.json")["device"], "mac")
        self.assertEqual(d.read(self.root/"B/READY.json")["device"], "windows")
        self.assertEqual(len(self.b.posts), 1)

    def test_never_fallback_post_submission(self):
        self.opts = self.opts[1:]
        self.b.mode = "comfy"
        self.b.profile.update(name="wide", width=544, height=960, frames=107)
        self.b.fault = "lost"
        self.write([standard()], allow_mac=True)
        with patch.object(m, "probe", return_value="available"), patch.object(m, "execute") as run:
            self.invoke(ok=False)
            self.b.fault = "404"
            self.invoke("resume", False)
            run.assert_not_called()
        self.assertEqual(len(self.b.posts), 1)

    def test_before_post_fallback_only_once(self):
        self.opts = self.opts[1:]
        self.b.mode = "comfy"
        self.b.profile.update(name="wide", width=544, height=960, frames=107)
        self.b.fault = "race"
        self.write([standard()], allow_mac=True)
        def local(s, folder, *_):
            folder.mkdir()
            (folder/"video.mp4").write_bytes(self.big)
            return 0
        with patch.object(m, "probe", return_value="available"), patch.object(m, "LOCKS", []), \
             patch.object(m, "execute", side_effect=local) as run:
            self.invoke()
            self.invoke("resume")
            run.assert_called_once()
        self.assertFalse(self.b.posts)
        self.assertEqual(d.read(self.root/"M1/READY.json")["device"], "mac")

    def test_mac_busy_disabled_and_recover_complete(self):
        self.opts = []
        self.write([standard(device="mac")], allow_mac=True)
        with patch.object(m, "probe", return_value="mac_busy"), patch.object(m, "execute") as run:
            self.assertEqual(self.invoke(ok=False)[0]["reason"], "mac_busy")
            self.write([standard(device="mac")])
            self.assertEqual(self.invoke(ok=False)[0]["reason"], "mac_disabled")
            run.assert_not_called()
        self.write([standard(device="mac")], allow_mac=True)
        def interrupted(s, folder, *_):
            folder.mkdir()
            (folder/"video.mp4").write_bytes(self.big)
            raise TimeoutError
        with patch.object(m, "probe", return_value="available"), patch.object(m, "LOCKS", []), \
             patch.object(m, "execute", side_effect=interrupted) as run:
            self.invoke(ok=False)
            self.invoke("resume", extra=["--collect-only"])
            run.assert_called_once()
        self.assertTrue(d.read(self.root/"M1/run.json")["recovered"])

    def test_wrong_fixture_mode_and_identity(self):
        self.b.mode = "comfy"
        self.invoke(ok=False)
        self.assertFalse(self.b.posts)
        self.b.mode = "fixture"
        self.b.fault = "lost"
        self.invoke(ok=False)
        self.opts[2] = "http://127.0.0.1:1"
        self.assertEqual(self.invoke("resume", False)[0]["reason"], "resume_original_authorized_node_only")
        self.assertEqual(len(self.b.posts), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
