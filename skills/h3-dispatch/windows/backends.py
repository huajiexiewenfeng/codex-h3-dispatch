"""The only inference boundary. T2V via owner-pinned ComfyUI or a loopback fixture."""
import copy
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import stat
import uuid

SMOKE = dict(name="smoke", mode="t2v", width=96, height=160, frames=12, fps=24, seconds=5)
MAX_REPLY = 32 << 20
MAX_VIDEO = 512 << 20


def check(condition):
    if not condition:
        raise ValueError("invalid or unverified setting")


def strict_json(raw):
    def obj(items):
        result = dict(items)
        check(len(result) == len(items))
        return result
    return json.loads(raw.decode("utf-8"), object_pairs_hook=obj)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def local(path, *, folder=False):
    """Use only local, existing, non-linked paths. Reject junctions on Windows."""
    path = Path(path)
    check(not str(path).startswith(("\\\\", "//")))
    if os.name == "nt":
        check(not path.drive or (len(path.drive) == 2 and path.is_absolute()))
        check(":" not in str(path)[len(path.drive):])
    path = path.absolute()
    for component in [*reversed(path.parents), path]:
        info = component.lstat()
        check(not stat.S_ISLNK(info.st_mode) and
              not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    if folder:
        check(stat.S_ISDIR(info.st_mode))
    else:
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return path.resolve(strict=True)


class Fixture:
    fixture = True
    profile = SMOKE

    def __init__(self, sample):
        self.path = local(sample)
        check(0 < self.path.stat().st_size <= 8 << 20)
        self.identity = "fixture:" + digest(self.path.read_bytes())

    def availability(self):
        return True, False

    def submit(self, key, pid, body):
        return "queued", pid

    def observe(self, key, pid):
        check("fixture:" + digest(local(self.path).read_bytes()) == self.identity)
        return "output", self.path


class Comfy:
    """Read-only probes plus exactly one POST, without redirects, proxy or bridge token."""
    fixture = False

    def __init__(self, file):
        file = local(file)
        raw = file.read_bytes()
        cfg = strict_json(raw)
        check(set(cfg) == {"profile", "workflow", "workflow_sha256", "verified", "models",
                           "mapping", "output_root", "comfy_port", "device_index", "min_free_mib"})
        check(cfg["verified"] is True)
        profile = self.profile = cfg["profile"]
        check(set(profile) == set(SMOKE) and profile["mode"] == "t2v")
        check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", profile["name"]) and
              profile["name"].lower() != "smoke")
        for k, bound in (("width", 8192), ("height", 8192), ("fps", 240), ("frames", 10000)):
            check(type(profile[k]) is int and 0 < profile[k] <= bound)
        seconds = profile["seconds"]
        check(seconds is None or (type(seconds) in (int, float) and math.isfinite(seconds) and 0 < seconds < 86400))
        self.port, self.device = cfg["comfy_port"], cfg["device_index"]
        check(type(self.port) is int and 0 < self.port <= 65535)
        check(type(self.device) is int and self.device >= 0)
        check(type(cfg["min_free_mib"]) is int and cfg["min_free_mib"] > 0)
        self.min_free = cfg["min_free_mib"] * 1024**2

        def sibling(path, **kw):
            return local(file.parent / path, **kw)
        self.output = sibling(cfg["output_root"], folder=True)
        template = sibling(cfg["workflow"]).read_bytes()
        check(len(template) <= 4 << 20 and digest(template) == cfg["workflow_sha256"])
        self.graph = strict_json(template)
        check(isinstance(self.graph, dict) and self.graph)
        for item in self.graph.values():
            check(isinstance(item["class_type"], str) and isinstance(item["inputs"], dict))
        self.mapping = cfg["mapping"]
        check(set(self.mapping) == {"prompt", "seed", "prefix"})
        for field, names in (("prompt", {"text", "positive", "positive_prompt", "prompt"}),
                             ("seed", {"seed", "noise_seed"}), ("prefix", {"filename_prefix"})):
            pair = self.mapping[field]
            check(type(pair) is list and len(pair) == 2 and pair[1] in names)
            slot = self.graph[pair[0]]["inputs"][pair[1]]
            check(type(slot) is (int if field == "seed" else str))
        self.models = {}
        for item in cfg["models"]:
            check(set(item) == {"category", "node", "input"})
            cat = item["category"]
            check(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cat))
            check([item["node"], item["input"]] not in self.mapping.values())
            name = self.graph[item["node"]]["inputs"][item["input"]]
            check(type(name) is str and name)
            self.models.setdefault(cat, set()).add(name)
        check(self.models)
        self.identity = "comfy:" + digest(raw + str(self.output).encode())

    def request(self, path, payload=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            data = None if payload is None else json.dumps(payload, allow_nan=False).encode()
            conn.request("GET" if data is None else "POST", path, data,
                         {"Content-Type": "application/json", "Connection": "close"})
            response = conn.getresponse()
            check(response.status == 200 or (payload is not None and response.status == 400))
            raw = response.read(MAX_REPLY + 1)
            check(len(raw) <= MAX_REPLY)
            return response.status, strict_json(raw)
        finally:
            conn.close()

    def get(self, path):
        return self.request(path)[1]

    def queue(self):
        queue = self.get("/queue")
        groups = queue["queue_running"], queue["queue_pending"]
        check(all(type(x) is list for x in groups))
        return groups

    def availability(self):
        if any(self.queue()):
            return False, True
        gpu = next((d for d in self.get("/system_stats")["devices"]
                    if d["type"] == "cuda" and d["index"] == self.device), None)
        if not gpu or type(gpu["vram_free"]) is not int or gpu["vram_free"] < self.min_free:
            return False, False
        nodes = self.get("/object_info")
        check(type(nodes) is dict)
        if any(n["class_type"] not in nodes for n in self.graph.values()):
            return False, False
        for cat, names in self.models.items():
            listed = self.get("/models/" + cat)
            if type(listed) is not list or not names.issubset(listed):
                return False, False
        local(self.output, folder=True)
        if any(self.queue()):  # Inspect again after node/model queries.
            return False, True
        return True, False

    def submit(self, key, pid, body):
        graph = copy.deepcopy(self.graph)
        for name, value in (("prompt", body["prompt"]), ("seed", body["seed"]),
                            ("prefix", "h3_" + key)):
            node, slot = self.mapping[name]
            graph[node]["inputs"][slot] = value
        # Modern ComfyUI accepts caller UUIDs. Keep the actual UUID if an older server chose it.
        status, data = self.request("/prompt", {"prompt_id": pid, "prompt": graph})
        if status == 400:
            check(data.get("error") and "node_errors" in data and "prompt_id" not in data)
            return "failed", pid
        check(str(uuid.UUID(data["prompt_id"])) == data["prompt_id"])
        return "queued", data["prompt_id"]

    def observe(self, key, pid):
        data = self.get("/history/" + pid)
        if pid not in data:
            running, pending = self.queue()
            for rows, state in ((running, "running"), (pending, "queued")):
                if any(row[1] == pid for row in rows):
                    return state, None
            return "unknown", None
        history = data[pid]
        status = history["status"]
        if status["status_str"] == "error":
            return "failed", None
        check(status["status_str"] == "success" and status["completed"] is True)
        # Only this job's pinned save node. Never follow paths, URLs or arbitrary /view targets.
        entry = history["outputs"][self.mapping["prefix"][0]]
        files = [out for k in ("images", "videos", "gifs", "video") for out in entry.get(k, [])
                 if isinstance(out, dict) and out.get("type") == "output"
                 and out.get("subfolder") == ""
                 and re.fullmatch(r"h3_" + key + r"_[0-9]+_?\.mp4", out.get("filename", ""))]
        check(len(files) == 1)
        file = local(self.output / files[0]["filename"])
        check(file.parent == self.output)
        return "output", file
