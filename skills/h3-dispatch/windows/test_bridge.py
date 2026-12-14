"""Offline integration tests: synthetic MP4 and loopback doubles only."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, HTTPServer

import bridge
from backends import Comfy, Fixture, digest

KEY = "a" * 64
JOB = dict(id=KEY, profile="local-test", prompt="模拟灯光", seed=17)
URL = "/v1/jobs/" + KEY


@contextlib.contextmanager
def running(server):
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        thread.join(3)
        server.server_close()


class FakeComfy(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, code=200):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        s = self.server
        s.gets.append(self.path)
        if "Authorization" in self.headers:
            s.leaked = True
        if self.path == "/queue":
            self.reply({"queue_running": s.running, "queue_pending": s.pending})
        elif self.path == "/system_stats":
            self.reply({"devices": [dict(index=0, type="cuda", vram_free=s.vram)]})
        elif self.path == "/object_info":
            self.reply(s.nodes)
        elif self.path == "/models/diffusion_models":
            self.reply(s.models)
        elif self.path.startswith("/history/"):
            self.reply(s.history)
        else:
            self.reply({}, 404)

    def do_POST(self):
        s = self.server
        if "Authorization" in self.headers:
            s.leaked = True
        if self.path != "/prompt":
            return self.reply({}, 404)
        obj = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s.posts.append(obj)
        if s.response == "disconnect":
            self.close_connection = True
            return
        if s.response == "redirect":
            self.send_response(307)
            self.send_header("Location", "/prompt")
            self.end_headers()
            return
        if s.response == "reject":
            return self.reply({"error": {"type": "invalid_prompt"}, "node_errors": {}}, 400)
        self.reply({"prompt_id": obj["prompt_id"], "node_errors": {}})


class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name).resolve()
        cls.sample = cls.root / "smoke.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                        "testsrc2=s=96x160:r=24", "-frames:v", "12", "-pix_fmt", "yuv420p",
                        "-c:v", "libx264", "-movflags", "+faststart", str(cls.sample)],
                       check=True, env={k: v for k, v in os.environ.items()
                                        if k.upper() != "H3_BRIDGE_TOKEN"})

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.base = self.root / self._testMethodName
        self.out = self.base / "output"
        self.out.mkdir(parents=True)
        self.state = self.base / "state"
        self.token = secrets.token_urlsafe(32)
        self.fake = f = HTTPServer(("127.0.0.1", 0), FakeComfy)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(running(f))
        f.vram, f.leaked = 1024 << 20, False
        f.history, f.posts, f.gets, f.running, f.pending = {}, [], [], [], []
        f.models, f.response = ["fake.safetensors"], "ok"
        graph = {
            "1": {"class_type": "LocalModel", "inputs": {"name": f.models[0]}},
            "2": {"class_type": "Text", "inputs": {"text": ""}},
            "3": {"class_type": "Sampler", "inputs": {"seed": 1}},
            "4": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "demo"}},
        }
        f.nodes = {n["class_type"]: {} for n in graph.values()}
        self.template = self.base / "workflow.json"
        self.template.write_text(json.dumps(graph))
        self.cfg = {
            "workflow": "workflow.json", "workflow_sha256": digest(self.template.read_bytes()),
            "verified": True, "comfy_port": f.server_port, "output_root": "output",
            "profile": dict(bridge_profile(), name=JOB["profile"], seconds=None),
            "device_index": 0, "min_free_mib": 512,
            "mapping": {"prompt": ["2", "text"], "seed": ["3", "seed"],
                        "prefix": ["4", "filename_prefix"]},
            "models": [{"category": "diffusion_models", "node": "1", "input": "name"}],
        }

    def configured(self):
        p = self.base / "cfg.json"
        p.write_text(json.dumps(self.cfg))
        return Comfy(p)

    @contextlib.contextmanager
    def online(self, backend=None):
        backend = backend or self.configured()
        ready = threading.Event()
        with bridge.Server(("127.0.0.1", 0), bridge.API) as api:
            api.tls, api.auth = None, ("Bearer " + self.token).encode()
            self.port = api.server_port

            def listen():
                api.store = bridge.Store(self.state, backend, 60)
                try:
                    ready.set()
                    api.serve_forever(poll_interval=.01)
                finally:
                    api.store.close()

            thread = threading.Thread(target=listen, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(3))
            try:
                yield
            finally:
                api.shutdown()
                thread.join(3)
        self.assertFalse(self.fake.leaked)

    def query(self, path="/v1/status", body=None, code=200, auth=True):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + (self.token if auth is True else auth)
        data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            c.request("POST" if body is not None else "GET", path, data, headers)
            r = c.getresponse()
            raw = r.read()
            if isinstance(code, tuple):
                self.assertIn(r.status, code)
            else:
                self.assertEqual(code, r.status, raw[:80])
            self.assertNotIn(self.token.encode(), raw)
            self.assertNotIn(JOB["prompt"].encode(), raw)
            self.assertEqual(int(r.getheader("Content-Length")), len(raw))
            if r.getheader("Content-Type") == "video/mp4":
                return raw
            return json.loads(raw)
        finally:
            c.close()

    def post(self, code=202, **kwargs):
        return self.query("/v1/jobs", dict(JOB, **kwargs), code)

    def finish(self):
        pid = self.fake.posts[-1]["prompt_id"]
        name = "h3_" + KEY + "_00001_.mp4"
        item = dict(filename=name, type="output", subfolder="")
        self.fake.history = {pid: {"outputs": {"4": {"images": [item]}},
                                   "status": {"status_str": "success", "completed": True}}}
        file = self.out / name
        shutil.copyfile(self.sample, file)
        return file, item

    def test_owner_and_credential_gates(self):
        for host, fixture, tls, token in [
                ("0.0.0.0", False, True, self.token), ("203.0.113.8", False, True, self.token),
                ("10.0.0.1", True, True, self.token), ("10.0.0.1", False, False, self.token),
                ("127.0.0.1", False, False, "a" * 40), ("localhost", True, False, self.token)]:
            with self.assertRaises(ValueError):
                bridge.policy(host, fixture, tls, tls, token)
        bridge.policy("10.0.0.1", False, True, True, self.token)  # no bind or connection
        for k, v in (("verified", False), ("models", []), ("workflow_sha256", "0" * 64),
                     ("min_free_mib", 0), ("mapping", {}), ("profile", bridge_profile())):
            old, self.cfg[k] = self.cfg[k], v
            with self.assertRaises((ValueError, KeyError)):
                self.configured()
            self.cfg[k] = old
        self.assertFalse(self.fake.posts)

    def test_strict_authenticated_schema(self):
        with self.online():
            for path in ["/v1/status", URL, URL + "/video"]:
                self.query(path, code=401, auth=False)
            self.query("/v1/jobs", JOB, code=401, auth=False)
            self.query("/v1/jobs", JOB, code=401, auth="wrong")
            for changes in ({"id": "../"}, {"seed": True}, {"seed": -1}, {"profile": "smoke"},
                            {"prompt": " "}, {"command": "no"}, {"workflow": {}}, {"path": "test"},
                            {"first_png_base64": "AAAA"}):
                self.post(400, **changes)
            for malformed in [b'{"id":"a","id":"b"}', b"[]", b" " * 65537]:
                self.query("/v1/jobs", malformed, 400)
            for path in [URL, URL + "/video", URL + "?other", "/v1/jobs/../video", "//v1/status"]:
                self.query(path, code=400 if path.startswith("//") else 404)
            self.assertFalse(self.fake.posts)

    def test_device_queue_workflow_and_model_checks(self):
        with self.online():
            self.assertTrue(self.query()["ready"])
            self.assertIsNone(self.query()["profiles"][0]["seconds"])
            for attr, val in (("pending", [[1, "other"]]), ("running", [[2, "other"]]),
                              ("vram", 1024), ("nodes", {}), ("models", [])):
                old = getattr(self.fake, attr)
                setattr(self.fake, attr, val)
                self.assertFalse(self.query()["ready"])
                self.post(503)
                self.query(URL, code=404)
                setattr(self.fake, attr, old)
            self.assertFalse(self.fake.posts)

    def test_real_adapter_emulated_queue_archive_retrieve_and_restart(self):
        with self.online():
            self.assertEqual(self.post()["state"], "queued")
            submitted, = self.fake.posts
            graph = submitted["prompt"]
            self.assertEqual(graph["2"]["inputs"]["text"], JOB["prompt"])
            self.assertEqual(graph["3"]["inputs"]["seed"], 17)
            self.assertEqual(graph["4"]["inputs"]["filename_prefix"], "h3_" + KEY)
            self.assertEqual(self.post(200)["state"], "queued")
            self.post(409, seed=19)
            self.post(503, id="b" * 64)
            self.assertTrue(self.query()["busy"])
            self.query(URL + "/video", code=409)
            self.fake.pending = [[1, submitted["prompt_id"]]]
            self.assertEqual(self.query(URL)["state"], "queued")
            self.fake.running, self.fake.pending = self.fake.pending, []
            self.assertEqual(self.query(URL)["state"], "running")
            self.fake.running = []
            file, _ = self.finish()
            raw = file.read_bytes()
            done = self.query(URL)
            self.assertEqual(done, dict(id=KEY, state="done", sha256=digest(raw), bytes=len(raw)))
            file.unlink()  # original emulator output no longer required
            self.assertEqual(self.query(URL + "/video"), raw)
        with self.online():
            self.assertEqual(self.post(200), done)
            self.assertEqual(self.query(URL + "/video"), raw)
            self.assertEqual(len(self.fake.posts), 1)
            (self.state / (KEY + ".mp4")).write_bytes(raw[::-1])
            self.query(URL + "/video", code=409)
        db = (self.state / "bridge.sqlite").read_bytes()
        self.assertNotIn(self.token.encode(), db)
        self.assertNotIn(JOB["prompt"].encode(), db)

    def test_concurrent_client_requests_share_a_single_submission(self):
        with self.online(), ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.post((200, 202)), range(4)))
            self.assertTrue(all(r == dict(id=KEY, state="queued") for r in results))
            self.assertEqual(len(self.fake.posts), 1)
            self.post(503, id="b" * 64)

    def test_disconnect_after_submit_recover_original_uuid_only(self):
        self.fake.response = "disconnect"
        with self.online():
            self.assertEqual(self.post()["state"], "unknown")
            self.assertEqual(self.query(URL)["state"], "unknown")
        with self.online():
            self.assertEqual(self.post(200)["state"], "unknown")
            self.post(503, id="c" * 64)
            self.finish()
            self.assertEqual(self.query(URL)["state"], "done")
            self.assertEqual(len(self.fake.posts), 1)

    def test_unknown_on_redirect_or_expiry_no_resubmit(self):
        self.fake.response = "redirect"
        with self.online():
            self.assertEqual(self.post()["state"], "unknown")
            self.fake.running = [[1, self.fake.posts[0]["prompt_id"]]]
            with patch("bridge.time.time", return_value=time.time() + 100):
                self.assertEqual(self.query(URL)["state"], "unknown")
            self.assertFalse(self.query()["ready"])
            self.post(200)
            self.assertEqual(len(self.fake.posts), 1)

    def test_only_confirmed_rejection_or_execution_error_fails(self):
        self.fake.response = "reject"
        with self.online():
            self.assertEqual(self.post()["state"], "failed")
            self.fake.response = "ok"
            other = "b" * 64
            self.post(id=other)
            pid = self.fake.posts[-1]["prompt_id"]
            self.fake.history[pid] = {"status": {"status_str": "error", "completed": False}}
            self.assertEqual(self.query("/v1/jobs/" + other)["state"], "failed")
            self.assertTrue(self.query()["ready"])

    def test_output_path_media_and_overwrite_guards(self):
        with self.online():
            self.post()
            file, meta = self.finish()
            for field, value in (("subfolder", ".."), ("filename", "bad.mp4"), ("type", "temp"),
                                 ("filename", "../" + file.name), ("filename", file.name + ":other")):
                old, meta[field] = meta[field], value
                self.assertEqual(self.query(URL)["state"], "unknown")
                meta[field] = old
            file.write_bytes(b"not an mp4")
            self.assertEqual(self.query(URL)["state"], "unknown")
            file.unlink()
            if os.name != "nt":
                file.symlink_to(self.sample)
                self.assertEqual(self.query(URL)["state"], "unknown")
                file.unlink()
            shutil.copyfile(self.sample, file)
            dest = self.state / (KEY + ".mp4")
            dest.write_bytes(b"preexisting")
            self.assertEqual(self.query(URL)["state"], "unknown")
            self.assertEqual(dest.read_bytes(), b"preexisting")
            self.query(URL + "/video", code=409)
            self.assertEqual(len(self.fake.posts), 1)

    def test_wrong_spec_fails_closed(self):
        self.cfg["profile"]["frames"] = 13
        with self.online():
            self.post()
            self.finish()
            self.assertEqual(self.query(URL)["state"], "unknown")
            self.assertFalse((self.state / (KEY + ".mp4")).exists())

    def test_fixture_isolated_exclusive_recoverable(self):
        with self.online(Fixture(self.sample)):
            with self.assertRaises(sqlite3.OperationalError):
                bridge.Store(self.state, Fixture(self.sample), 60)
            self.post(profile="smoke")
            self.assertEqual(self.query(URL)["state"], "done")
            self.assertEqual(self.query(URL + "/video"), self.sample.read_bytes())
        with self.assertRaises(ValueError):
            bridge.Store(self.state, self.configured(), 60)
        self.assertFalse(self.fake.posts)


def bridge_profile():
    return dict(name="smoke", mode="t2v", width=96, height=160, frames=12, fps=24, seconds=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
