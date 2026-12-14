"""H3 v1: one manually started process, one trusted profile, one in-flight job."""
import argparse
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
from fractions import Fraction

from backends import Comfy, Fixture, MAX_VIDEO, check, local, strict_json

ID = r"[0-9a-f]{64}"
MAX_REQUEST = 64 * 1024


def hash_file(stream):
    h = hashlib.sha256()
    for block in iter(lambda: stream.read(1 << 20), b""):
        h.update(block)
    stream.seek(0)
    return h.hexdigest()


def probe(file, profile):
    check(0 < file.stat().st_size <= MAX_VIDEO and file.suffix.lower() == ".mp4")
    with file.open("rb") as f:
        check(f.read(8)[4:] == b"ftyp")
    cmd = ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
           "-enable_drefs", "0", "-use_absolute_path", "0", "-count_frames", "-show_streams",
           "-of", "json", str(file)]
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=45,
                       env={k: v for k, v in os.environ.items() if k.upper() != "H3_BRIDGE_TOKEN"})
    check(r.returncode == 0 and not r.stderr)
    streams = strict_json(r.stdout)["streams"]
    check(all(s["codec_type"] in ("video", "audio") for s in streams))
    video, = [s for s in streams if s["codec_type"] == "video"]
    check(not video.get("disposition", {}).get("attached_pic"))
    check(not any(s.get("rotation") for s in video.get("side_data_list", [])))
    check(video["width"] == profile["width"] and video["height"] == profile["height"])
    check(int(video["nb_read_frames"]) == profile["frames"])
    check(Fraction(video["avg_frame_rate"]) == Fraction(video["r_frame_rate"]) == profile["fps"])
    check(abs(float(video["duration"]) - profile["frames"] / profile["fps"]) <= .002)


def state_dir(path):
    path = Path(path)
    if not path.exists():
        parent = local(path.parent, folder=True)
        path = parent / path.name
        path.mkdir(mode=0o700)
    root = local(path, folder=True)
    db = root / "bridge.sqlite"
    if any(root.iterdir()):
        local(db)
    return root


class Store:
    """Exclusive SQLite lock lives for the entire server lifetime, including Comfy calls."""
    def __init__(self, root, backend, limit):
        self.root, self.backend, self.limit = state_dir(root), backend, limit
        self.db = sqlite3.connect(self.root / "bridge.sqlite", timeout=0, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA locking_mode=EXCLUSIVE")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("BEGIN EXCLUSIVE")
            self.db.execute("CREATE TABLE IF NOT EXISTS binding (identity TEXT NOT NULL)")
            row = self.db.execute("SELECT identity FROM binding").fetchone()
            if row is None:
                self.db.execute("INSERT INTO binding VALUES (?)", (backend.identity,))
            else:
                check(row[0] == backend.identity)
            self.db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, fingerprint TEXT, pid TEXT, started REAL,
                state TEXT, sha256 TEXT, bytes INTEGER)""")
            self.db.execute("COMMIT")
        except Exception:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def availability(self):
        if self.db.execute("SELECT 1 FROM jobs WHERE state NOT IN ('done','failed')").fetchone():
            return False, True
        try:
            return self.backend.availability()
        except Exception:
            return False, False

    def get(self, key):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()

    @staticmethod
    def public(row):
        data = dict(id=row["id"], state=row["state"])
        if data["state"] == "done":
            data.update(sha256=row["sha256"], bytes=row["bytes"])
        return data

    def accept(self, body):
        if (type(body) is not dict or set(body) != {"id", "profile", "prompt", "seed"}
                or type(body["id"]) is not str or not re.fullmatch(ID, body["id"])
                or type(body["prompt"]) is not str or not body["prompt"].strip()
                or len(body["prompt"]) > 8192 or "\0" in body["prompt"]
                or type(body["profile"]) is not str or type(body["seed"]) is not int
                or not 0 <= body["seed"] < (1 << 64)):
            return 400, {"error": "invalid_job"}
        key = body["id"]
        fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        old = self.get(key)
        if old:
            if old["fingerprint"] != fingerprint:
                return 409, {"error": "id_conflict"}
            return 200, self.public(old)
        if body["profile"] != self.backend.profile["name"]:
            return 400, {"error": "invalid_profile"}
        ready, busy = self.availability()
        if not ready:
            return 503, {"error": "busy" if busy else "unavailable"}
        pid = str(uuid.uuid4())
        # FULL synchronous autocommit is intentional. A crash after this point must never re-POST.
        self.db.execute("INSERT INTO jobs VALUES (?,?,?,?,'unknown',NULL,NULL)",
                        (key, fingerprint, pid, time.time()))
        try:
            state, pid = self.backend.submit(key, pid, body)
        except Exception:
            return 202, self.public(self.get(key))
        self.db.execute("UPDATE jobs SET state=?,pid=? WHERE id=?", (state, pid, key))
        return 202, self.public(self.get(key))

    def archive(self, key, file):
        before = local(file).stat()
        check(0 < before.st_size <= MAX_VIDEO)
        target = self.root / (key + ".mp4")
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            draft = Path(tmp) / "part.mp4"
            with file.open("rb") as src, draft.open("xb") as out:
                check(os.path.samestat(before, os.fstat(src.fileno())))
                remaining = before.st_size
                while remaining:
                    block = src.read(min(1 << 20, remaining))
                    check(block)
                    remaining -= out.write(block)
                check(not src.read(1) and os.fstat(src.fileno()).st_mtime_ns == before.st_mtime_ns)
                out.flush()
                os.fsync(out.fileno())
            probe(draft, self.backend.profile)
            with draft.open("rb") as stream:
                sha = hash_file(stream)
            try:
                os.link(draft, target)  # Same volume; cannot replace an existing original.
            except FileExistsError:
                with local(target).open("rb") as original:
                    check(hash_file(original) == sha)
            if self.backend.fixture:
                check(self.backend.identity == "fixture:" + sha)
        return sha, before.st_size

    def observe(self, key):
        rec = self.get(key)
        if not rec or rec["state"] in ("done", "failed"):
            return rec
        sha = size = None
        try:
            state, file = self.backend.observe(key, rec["pid"])
            if state == "output":
                sha, size = self.archive(key, file)
                state = "done"
            elif state != "failed" and time.time() - rec["started"] >= self.limit:
                state = "unknown"
        except Exception:
            state = "unknown"
        self.db.execute("UPDATE jobs SET state=?,sha256=?,bytes=? WHERE id=?", (state, sha, size, key))
        return self.get(key)

    def open_video(self, row):
        file = local(self.root / (row["id"] + ".mp4")).open("rb")
        try:
            check(os.fstat(file.fileno()).st_size == row["bytes"] and hash_file(file) == row["sha256"])
            return file
        except Exception:
            file.close()
            raise


class API(BaseHTTPRequestHandler):
    # HTTP/1.0, one request per connection. Never put prompts, URLs or auth headers in logs.
    timeout = 10
    server_version = "H3/1"
    sys_version = ""

    def log_message(self, *args):
        pass

    def start(self, status, mime, size):
        self.send_response(status)
        self.send_header("X-H3-Mode", "fixture" if self.server.store.backend.fixture else "comfy")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.end_headers()

    def reply(self, status, data):
        raw = json.dumps(data, allow_nan=False).encode()
        self.start(status, "application/json", len(raw))
        self.wfile.write(raw)

    def parse_request(self):
        if not super().parse_request():
            return False
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1 or not hmac.compare_digest(headers[0].encode("latin1"), self.server.auth):
            self.reply(401, {"error": "unauthorized"})
            return False
        if ("Transfer-Encoding" in self.headers or self.command not in ("GET", "POST")
                or self.path != self.requestline.split()[1]):
            self.reply(400, {"error": "invalid_request"})
            return False
        return True

    def do_POST(self):
        if self.path != "/v1/jobs":
            return self.reply(404, {"error": "not_found"})
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,6}", lengths[0])
                or not 0 < int(lengths[0]) <= MAX_REQUEST
                or self.headers.get_content_type() != "application/json"):
            return self.reply(400, {"error": "invalid_body"})
        raw = self.rfile.read(int(lengths[0]))
        try:
            check(len(raw) == int(lengths[0]))
            payload = strict_json(raw)
            if type(payload) is dict and type(payload.get("prompt")) is str:
                payload["prompt"].encode("utf-8")  # also rejects unpaired JSON surrogates
        except (ValueError, RecursionError):
            return self.reply(400, {"error": "invalid_json"})
        try:
            status, response = self.server.store.accept(payload)
        except (OSError, ValueError, sqlite3.Error):
            return self.reply(500, {"error": "check_original_id"})
        self.reply(status, response)

    def do_GET(self):
        store = self.server.store
        if self.path == "/v1/status":
            ready, busy = store.availability()
            return self.reply(200, dict(protocol=1, node="win-home", ready=ready, busy=busy,
                                        profiles=[store.backend.profile]))
        m = re.fullmatch("/v1/jobs/(" + ID + ")(/video)?", self.path)
        if not m:
            return self.reply(404, {"error": "not_found"})
        key, video = m.groups()
        row = store.get(key) if video else store.observe(key)
        if row is None:
            return self.reply(404, {"error": "not_found"})
        if not video:
            return self.reply(200, store.public(row))
        if row["state"] != "done":
            return self.reply(409, {"error": "not_ready"})
        try:
            f = store.open_video(row)
        except (ValueError, OSError):
            return self.reply(409, {"error": "media_unavailable"})
        with f:
            self.start(200, "video/mp4", row["bytes"])
            shutil.copyfileobj(f, self.wfile, length=1 << 20)


def policy(host, fixture, cert, key, token):
    ip = ipaddress.IPv4Address(host)
    lan = any(ip in ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    check(bool(cert) == bool(key))
    check(ip.is_loopback or (not fixture and lan and cert and key))
    check(isinstance(token, str) and re.fullmatch(r"[!-~]{1,512}", token))
    if not fixture:
        check(len(token) >= 32 and len(set(token)) >= 12)


class Server(HTTPServer):
    allow_reuse_address = False

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(10)
        if self.tls:
            try:
                sock = self.tls.wrap_socket(sock, server_side=True)
            except Exception:
                sock.close()
                raise
        return sock, addr

    def handle_error(self, request, client_address):
        print("连接中断或请求处理异常。用原任务 ID 查询。", file=sys.stderr)


def serve(args, token):
    policy(args.listen, args.fixture is not None, args.cert, args.key, token)
    check(1 <= args.job_timeout <= 86400 and 1 <= args.port <= 65535)
    check(shutil.which("ffprobe") is not None)
    tls = None
    if args.cert:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(args.cert, args.key)
    backend = Fixture(args.fixture) if args.fixture else Comfy(args.config)
    if backend.fixture:
        probe(backend.path, backend.profile)
    else:
        check(args.port != backend.port)
    with Server((args.listen, args.port), API) as server:
        server.tls = tls
        server.auth = b"Bearer " + token.encode("ascii")
        server.store = Store(args.state_dir, backend, args.job_timeout)
        try:
            print("H3 v1", "fixture" if backend.fixture else "comfy", "HTTPS" if tls else "HTTP",
                  "port", args.port, flush=True)
            server.serve_forever()
        finally:
            server.store.close()


def main():
    p = argparse.ArgumentParser(description="H3 v1 单镜回传桥。按 Ctrl+C 退出。")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path, help="仅回环测试的 96x160、24fps、12 帧 MP4")
    mode.add_argument("--config", type=Path, help="本机签认的 T2V 配置文件")
    p.add_argument("--state-dir", required=True, type=Path, help="新建或复用本节点专属状态目录")
    p.add_argument("--listen", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18763)
    p.add_argument("--job-timeout", type=int, default=1800)
    p.add_argument("--cert", type=Path)
    p.add_argument("--key", type=Path)
    try:
        serve(p.parse_args(), os.environ.pop("H3_BRIDGE_TOKEN", ""))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        p.exit(2, "无法启动或运行，请核对配置、令牌、证书、样片、端口与独占状态目录。"
               + type(exc).__name__ + "\n")


if __name__ == "__main__":
    main()
