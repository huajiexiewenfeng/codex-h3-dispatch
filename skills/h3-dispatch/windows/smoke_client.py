"""Exercise only a synthetic fixture on 127.0.0.1. No calls to a real backend."""
import argparse
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path


def require(ok):
    if not ok:
        raise SystemExit("模拟联调失败，请核对 fixture、状态目录、端口及样片。")


def run(sample, dest, port):
    bearer = os.environ["H3_BRIDGE_TOKEN"]
    source = sha256(sample.read_bytes()).hexdigest()
    key = sha256(("h3-v1-smoke:" + source).encode()).hexdigest()
    result = {"mode": "fixture", "id": key, "source_sha256": source, "requests": []}

    def call(method, route, codes, body=None, auth=True):
        client = HTTPConnection("127.0.0.1", port, timeout=8)
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + bearer
        try:
            client.request(method, route, json.dumps(body).encode() if body else None, headers)
            response = client.getresponse()
            require(response.getheader("X-H3-Mode") == "fixture" and response.status in codes)
            data = response.read(8 * 1024 * 1024 + 1)
            require(len(data) == int(response.getheader("Content-Length")))
            binary = response.getheader("Content-Type") == "video/mp4"
            reply = data if binary else json.loads(data)
            result["requests"].append([method, route, response.status, "MP4" if binary else reply])
            return reply
        finally:
            client.close()

    call("GET", "/v1/status", {401}, auth=False)
    status = call("GET", "/v1/status", {200})
    require(status["protocol"] == 1 and status["profiles"][0]["name"] == "smoke")
    req = {"id": key, "profile": "smoke", "seed": 17, "prompt": "synthetic test pattern"}
    call("POST", "/v1/jobs", {202, 200}, req)
    call("POST", "/v1/jobs", {200}, req)
    call("POST", "/v1/jobs", {409}, dict(req, seed=18))
    route = "/v1/jobs/" + key
    done = call("GET", route, {200})
    require(done["state"] == "done" and done["id"] == key)
    raw = call("GET", route + "/video", {200})
    require(sha256(raw).hexdigest() == done["sha256"] == source and len(raw) == done["bytes"])
    require(call("GET", route + "/video", {200}) == raw)
    with dest.open("xb") as f:
        f.write(raw)
    result.update(download_sha256=sha256(dest.read_bytes()).hexdigest(), bytes=len(raw))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--port", type=int, default=18763)
    args = parser.parse_args()
    run(args.sample, args.destination, args.port)
