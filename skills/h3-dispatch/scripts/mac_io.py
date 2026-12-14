"""Trusted local staging, ISO-BMFF checks and the authenticated v1 wire protocol."""
from contextlib import contextmanager
from fractions import Fraction
from hashlib import sha256
import http.client as http
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import subprocess as sp
import tempfile
import time

MAX_VIDEO = 512 << 20
SPEC = ("mode", "width", "height", "frames", "fps")
SLUG = r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}"
HEX = r"[0-9a-f]{64}"


class Stop(Exception):
    """Only constant or sanitized codes reach the CLI/logs."""


def require(ok, why="invalid_input"):
    if not ok:
        raise Stop(why)


def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()


def digest(obj):
    return sha256(encode(obj)).hexdigest()


def decode(data):
    def unique(items):
        obj = dict(items)
        require(len(obj) == len(items), "duplicate_keys")
        return obj
    obj = json.loads(data.decode(), object_pairs_hook=unique)
    require(type(obj) is dict, "expected_object")
    return obj


def plain(p, limit=MAX_VIDEO):
    require(not p.is_symlink() and p.is_file() and p.stat().st_nlink == 1
            and 0 < p.stat().st_size <= limit, "unsafe_file")
    return p


def read(p):
    return decode(plain(p, 2 << 20).read_bytes())


def subfile(root, name):
    require(type(name) is str and not Path(name).is_absolute()
            and ".." not in Path(name).parts and "\\" not in name, "unsafe_path")
    p = root / name
    require(p.resolve() == p and p != root, "unsafe_path")
    return p


def directory(root, *parts, create=False):
    for part in parts:
        root = subfile(root, part)
        if create:
            root.mkdir(mode=0o700, exist_ok=True)
        require(not root.exists() or root.is_dir(), "unsafe_directory")
    return root


@contextmanager
def temporary(folder):
    fd, name = tempfile.mkstemp(dir=folder, prefix=".incoming-")
    try:
        with os.fdopen(fd, "wb") as out:
            yield Path(name), out
    finally:
        Path(name).unlink(missing_ok=True)


def save(p, obj, update=False):
    with temporary(p.parent) as (tmp, out):
        out.write(encode(obj) + b"\n")
        out.flush()
        os.fsync(out.fileno())
        if update:
            plain(p, 2 << 20)
            tmp.replace(p)
        else:
            os.link(tmp, p)
    fd = os.open(p.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fingerprint(p):
    h = sha256()
    with plain(p).open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return {"sha256": h.hexdigest(), "bytes": p.stat().st_size}


def verify(p, receipt, s):
    require(fingerprint(p) == receipt, "size_or_sha_mismatch")
    with p.open("rb") as stream:
        require(stream.read(8)[4:] == b"ftyp", "expected_mp4")
    args = ["-v", "error", "-protocol_whitelist", "file", "-f", "mov",
            "-enable_drefs", "0", "-use_absolute_path", "0"]
    env = {"PATH": os.environ["PATH"]}
    probe = sp.run(["ffprobe", *args, "-show_streams", "-count_frames",
                    "-of", "json", p], capture_output=True, timeout=90, env=env)
    require(not probe.returncode and not probe.stderr, "probe_failed")
    streams = decode(probe.stdout)["streams"]
    videos = [x for x in streams if x["codec_type"] == "video"]
    require(len(videos) == 1 and all(x["codec_type"] in ("audio", "video") for x in streams),
            "unexpected_tracks")
    v = videos[0]
    require(not v.get("disposition", {}).get("attached_pic")
            and not any(x.get("rotation") for x in v.get("side_data_list", []))
            and v["width"] == s["width"] and v["height"] == s["height"]
            and int(v["nb_read_frames"]) == s["frames"]
            and Fraction(v["avg_frame_rate"]) == s["fps"]
            and Fraction(v["r_frame_rate"]) == s["fps"]
            and abs(float(v["duration"]) - s["frames"]/s["fps"]) <= .002, "wrong_spec")
    result = sp.run(["ffmpeg", "-nostdin", "-xerror", *args, "-i", p,
                     "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"],
                    capture_output=True, timeout=120, env=env)
    require(not result.returncode and not result.stderr, "decode_failed")
    return dict(codec=v["codec_name"], frames=int(v["nb_read_frames"]), fps=s["fps"],
                width=v["width"], height=v["height"], seconds=float(v["duration"]),
                fullDecode=True, visualReview="not_checked")


class Bridge:
    def __init__(self, url, ca=None, fixture=False):
        m = re.fullmatch(r"(https?)://([0-9.]+):([1-9][0-9]{0,4})", url)
        require(m and int(m[3]) <= 65535, "invalid_endpoint")
        ip = ipaddress.IPv4Address(m[2])
        lan = any(ip in ipaddress.ip_network(net) for net in
                  ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
        self.tls = m[1] == "https"
        require(ip.is_loopback or (self.tls and lan and not fixture), "endpoint_denied")
        require(not ca or self.tls, "ca_needs_tls")
        self.host, self.port, self.fixture = str(ip), int(m[3]), fixture
        self.context = ssl.create_default_context(cafile=ca) if self.tls else None
        self.identity = digest([url, fixture])
        self.token = os.environ.get("H3_BRIDGE_TOKEN", "")

    @contextmanager
    def request(self, path, body=None, media=False):
        require(re.fullmatch(r"[!-~]{1,512}", self.token), "missing_or_invalid_token")
        headers = {"Authorization": "Bearer " + self.token, "Connection": "close"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        kwargs = dict(timeout=15 if media else 6)
        if self.tls:
            conn = http.HTTPSConnection(self.host, self.port, context=self.context, **kwargs)
        else:
            conn = http.HTTPConnection(self.host, self.port, **kwargs)
        try:
            conn.request("POST" if body is not None else "GET", "/v1/" + path, body, headers)
            with conn.getresponse() as r:
                require(r.status in ((200, 202) if body is not None else (200,)),
                        "bridge_http_" + str(r.status))
                require(r.headers.get_content_type() == ("video/mp4" if media else "application/json")
                        and not r.getheader("Content-Encoding"), "bad_response_type")
                mode = r.getheader("X-H3-Mode")
                require(mode == "fixture" if self.fixture else mode in (None, "comfy"),
                        "backend_mode_mismatch")
                yield r
        finally:
            conn.close()

    def call(self, path, obj=None):
        with self.request(path, None if obj is None else encode(obj)) as r:
            data = r.read(65537)
            require(len(data) <= 65536, "response_too_large")
            return decode(data)

    def available(self):
        data = self.call("status")
        require(type(data["protocol"]) is int and data["protocol"] == 1
                and data["node"] == "win-home" and type(data["profiles"]) is list,
                "wrong_node_or_protocol")
        require(data["ready"] is True and data["busy"] is False, "bridge_not_idle")
        profiles = {}
        for item in data["profiles"]:
            name = item["name"]
            require(re.fullmatch(SLUG, name) and name not in profiles, "invalid_profile")
            require(item["mode"] in ("t2v", "i2v") and
                    all(type(item[k]) is int for k in SPEC[1:]), "invalid_profile")
            cost = item["seconds"]
            require(cost is None or type(cost) in (float, int) and 0 < cost < 86400,
                    "bad_estimate")
            profiles[name] = item
        return profiles

    def download(self, job, receipt, out):
        with self.request("jobs/" + job + "/video", media=True) as r:
            require(not r.getheader("Transfer-Encoding")
                    and r.getheader("Content-Length") == str(receipt["bytes"]), "wrong_length")
            end = time.monotonic() + 120
            left = receipt["bytes"]
            while left:
                data = r.read(min(1 << 18, left))
                require(data and time.monotonic() < end, "interrupted_download")
                left -= len(data)
                out.write(data)
