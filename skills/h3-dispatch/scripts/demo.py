#!/usr/bin/env python3
"""Exercise the real bridge and router locally. No GPU, model or production credentials."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
from threading import Event

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "windows"))
import bridge


class CountAPI(bridge.API):
    def do_POST(self):
        self.server.submissions += 1
        super().do_POST()


def run_server(server, backend, folder, stop):
    # Create and use SQLite on the same thread.
    server.store = bridge.Store(folder, backend, 60)
    server.timeout = 0.2
    try:
        while not stop.is_set():
            server.handle_request()
    finally:
        server.store.close()


def demo(root):
    sample = root / "source.mp4"
    env = {"PATH": os.environ["PATH"]}
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi", "-i",
                    "testsrc2=size=96x160:rate=24", "-frames:v", "12", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(sample)], env=env, check=True, timeout=30)
    backend = bridge.Fixture(sample)
    bridge.probe(sample, backend.profile)
    manifest = root / "demo.json"
    manifest.write_text(json.dumps(dict(
        project="demo", version="v1", allow_generate=True, allow_windows=True, allow_mac=False,
        shots=[dict(shot="S01", device="windows", profile="smoke", mode="t2v", seed=17,
                    width=96, height=160, frames=12, fps=24, send=True, independent=True,
                    prompt="Local fixture only.")])) + "\n", encoding="utf-8")
    out = root / "h3-outputs/demo/v1/S01"
    token = secrets.token_urlsafe(32)
    host = "127.0.0.1"
    bridge.policy(host, True, False, False, token)
    stop = Event()
    with bridge.Server((host, 0), CountAPI) as server, ThreadPoolExecutor(1) as pool:
        server.submissions = 0
        server.tls = None
        server.auth = b"Bearer " + token.encode("ascii")
        task = pool.submit(run_server, server, backend, root / "state", stop)

        def route(action, *flags):
            cmd = [sys.executable, "-B", "-S", str(ROOT / "scripts/dispatch.py"), action,
                   str(manifest), "--fixture", "--bridge", f"http://{host}:{server.server_port}",
                   "--wait", "8", *flags]
            data = subprocess.check_output(cmd, env=dict(env, H3_BRIDGE_TOKEN=token), timeout=60)
            return json.loads(data)["shots"][0]

        try:
            if route("plan")["target"] != "windows" or out.exists() or server.submissions:
                raise RuntimeError("plan was not a read-only remote selection")
            if route("run").get("status") != "ready":
                raise RuntimeError("no delivery")
            replay = route("resume", "--collect-only")
        finally:
            stop.set()
            task.result(timeout=15)
        ready = json.loads((out / "READY.json").read_bytes())
        if not (replay["target"] == "reuse" and server.submissions == 1
                and ready["fixture"] is True and ready["status"] == "verified"
                and ready["media"]["fullDecode"] and ready["media"]["frames"] == 12
                and sample.read_bytes() == (out / "native.mp4").read_bytes()):
            raise RuntimeError("fixture verification failed")
        return dict(fixture=True, submissions=server.submissions, status=ready["status"],
                    frames=12, fullDecode=True, sameBytes=True, resume=replay["target"])


if __name__ == "__main__":
    if sys.version_info < (3, 10) or os.name != "posix":
        sys.exit("Use Python 3.10+ on macOS or Linux.")
    if not all(shutil.which(cmd) for cmd in ("ffmpeg", "ffprobe")):
        sys.exit("Install ffmpeg with libx264 and ffprobe, then add them to PATH.")
    with tempfile.TemporaryDirectory(prefix="h3-demo-") as tmp:
        print(json.dumps(demo(Path(tmp).resolve()), indent=2))
