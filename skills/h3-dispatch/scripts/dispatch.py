#!/usr/bin/env python3
"""H3 shot router. Default = plan. Only run/resume can mutate a project."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

import mac_native as mac
from mac_io import (Bridge, HEX, MAX_VIDEO, SLUG, SPEC, Stop, digest, directory, fingerprint,
                    plain, read, require, save, subfile, temporary, verify)

TOP = {"project", "version", "allow_generate", "allow_mac", "allow_windows", "shots",
       "transfer_seconds"}
FIELDS = {"shot", *SPEC, "device", "profile", "prompt", "seed", "first_png",
          "send", "independent", "generate", "mac_seconds"}
PENDING = {"submitting", "unknown", "queued", "running"}
DONE = "ready"


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def code(exc):
    if isinstance(exc, BlockingIOError):
        return "lock_busy"
    return str(exc) if isinstance(exc, Stop) else type(exc).__name__


def png_for(base, s):
    if s["mode"] == "t2v":
        require("first_png" not in s, "unexpected_input")
        return b""
    p = subfile(base, s["first_png"])
    raw = plain(p, 12 << 20).read_bytes()
    require(p.suffix.lower() == ".png" and raw[:8] == b"\x89PNG\r\n\x1a\n"
            and raw[12:16] == b"IHDR" and raw[-8:] == b"IEND\xaeB\x60\x82"
            and int.from_bytes(raw[16:20], "big") == s["width"]
            and int.from_bytes(raw[20:24], "big") == s["height"], "invalid_png")
    return raw


def params(s, png, fixture):
    return dict({k: s[k] for k in (*SPEC, "prompt", "seed")}, profile=s.get("profile"),
                png=hashlib.sha256(png).hexdigest() if png else None, fixture=fixture)


def validate(doc, base, fixture):
    require(not set(doc) - TOP and all(re.fullmatch(SLUG, doc[k]) for k in ("project", "version")))
    require(type(doc["shots"]) is list and 1 <= len(doc["shots"]) <= 128)
    for k in ("allow_mac", "allow_windows", "allow_generate"):
        require(type(doc.get(k, False)) is bool)
    margin = doc.get("transfer_seconds")
    require(margin is None or type(margin) in (int, float) and 0 < margin < 86400)
    names = set()
    for s in doc["shots"]:
        require(type(s) is dict and not set(s) - FIELDS)
        name = s["shot"]
        require(re.fullmatch(SLUG, name) and name.casefold() not in names, "invalid_or_duplicate_shot")
        names.add(name.casefold())
        for k in ("send", "independent", "generate"):
            require(type(s.get(k, False)) is bool)
        require(s.get("device", "auto") in ("mac", "windows", "auto"))
        require(s["mode"] in ("t2v", "i2v", "i2va"))
        require(all(type(s[k]) is int and 0 < s[k] <= bound
                    for k, bound in zip(SPEC[1:], (8192, 8192, 10000, 240))))
        require(type(s["seed"]) is int and 0 <= s["seed"] < 2**64)
        require(type(s["prompt"]) is str and s["prompt"].strip()
                and len(s["prompt"]) <= 8192 and "\0" not in s["prompt"])
        cost = s.get("mac_seconds")
        require(cost is None or type(cost) in (int, float) and 0 < cost < 86400)
        if "profile" in s:
            require(re.fullmatch(SLUG, s["profile"]))
        if fixture:
            require(s.get("profile") == "smoke" and s["mode"] == "t2v"
                    and not doc.get("allow_mac"), "fixtures_only")
        else:
            require(s.get("profile", "").lower() != "smoke", "smoke_needs_fixture")
        if not s.get("generate", True):
            continue
        png = png_for(base, s)
        s["input"] = digest(params(s, png, fixture))
        s["id"] = digest([1, doc["project"], doc["version"], name, s["input"]])


def eligibility(s, profile):
    return (s.get("independent", False) and s.get("send", False)
            and s["mode"] != "i2va" and s["frames"] <= 6 * s["fps"]
            and profile is not None and all(profile[k] == s[k] for k in SPEC))


def allocate(shots, mac_status, profiles, margin, remote_reason):
    """Estimate completion of each serial lane, never use an unknown comparison."""
    eta = {"mac": 0, "windows": 0}
    choices = {}
    for s in shots:
        name, pin = s["shot"], s.get("device", "auto")
        local = mac_status if mac.supports(s) else "mac_unsupported_spec"
        profile = profiles.get(s.get("profile"))
        ok = eligibility(s, profile)
        cost = profile.get("seconds") if ok else None
        w = eta["windows"] + cost + margin if None not in (eta["windows"], cost, margin) else None
        m = eta["mac"] + s["mac_seconds"] if None not in (eta["mac"], s.get("mac_seconds")) else None
        if pin == "mac":
            target, why = ("mac", "explicit_mac") if local == "available" else ("hold", local)
        elif pin == "windows":
            target, why = ("windows", "explicit_windows") if ok else ("hold", remote_reason or "windows_ineligible")
        elif ok and w is not None and m is not None and w < m:
            target, why = "windows", "earlier_verified_return"
        elif local == "available":
            target = "mac"
            why = ("continuity" if not s.get("independent") else remote_reason or
                   ("windows_ineligible" if not ok else "unknown_eta" if None in (m, w) else "local_not_slower"))
        else:
            target, why = "hold", local + "+" + (remote_reason or "no_confirmed_remote_gain")
        if target == "mac":
            eta["mac"] = m
        if target == "windows":
            eta["windows"] = w
        choices[name] = dict(target=target, reason=why, macFinish=m,
                             windowsFinish=w, windowsSeconds=cost, macStatus=local)
    return choices


class Shot:
    def __init__(self, base, root, doc, s, opts):
        self.base, self.doc, self.s, self.opt = base, doc, s, opts
        self.path = directory(root, s["shot"])
        self.run, self.mp4, self.ready = (self.path / k for k in ("run.json", "native.mp4", "READY.json"))
        self.r = {}
        self.result = dict(shot=s["shot"], target="hold", id=s.get("id"), fixture=opts.fixture)
        self.fresh = False

    def inspect(self, bridge):
        s = self.s
        if not s.get("generate", True):
            self.result.update(target="skip", reason="reuse_only")
            return
        for p in (self.run, self.mp4, self.ready):
            require(not p.is_symlink(), "unsafe_output")
        if self.run.exists():
            r = read(self.run)
            require(r["id"] == s["id"] and r["input"] == s["input"] and r["shot"] == s["shot"],
                    "changed_job_use_new_version")
            require(r["device"] in ("windows", "mac") and r["job"] == s["id"] and
                    r["generation"] in PENDING | {"failed", "conflict", "done"}
                    and r["project"] == self.doc["project"] and r["version"] == self.doc["version"]
                    and r["fixture"] is self.opt.fixture, "invalid_state")
            self.r = r
            self.result.update(device=r["device"], generation=r["generation"], job=r["job"])
            if self.ready.exists():
                z = read(self.ready)
                require(r["generation"] == "done" and r["acceptance"] == "verified"
                        and z == self.handoff() and fingerprint(self.mp4) == r["receipt"], "damaged_delivery")
                self.result.update(target="reuse", status=DONE, ready=str(self.ready))
                return
            if r["generation"] in ("failed", "conflict"):
                self.result.update(reason=r["generation"] + "_manual_reconciliation")
                return
            if r["device"] == "windows" and not (
                    bridge and bridge.identity == r["bridge"] and s.get("send")
                    and s.get("device", "auto") != "mac"):
                # A missing endpoint must not stall unrelated Mac work.
                self.result.update(reason="resume_original_authorized_node_only")
                return
            self.result.update(target=r["device"], reason="recover_only")
            return
        require(not self.path.exists() or not any(self.path.iterdir()), "occupied_output")
        if not self.doc.get("allow_generate") or self.opt.collect_only:
            self.result.update(target="skip", reason="no_new_generation")
            return
        self.fresh = True

    def stamp(self, **fields):
        new = not self.r
        r = {**self.r, **fields, "updated": now()}
        save(self.run, r, update=not new)
        self.r = r
        self.result.update(device=r["device"], job=r["job"], generation=r["generation"],
                           acceptance=r["acceptance"])

    def begin(self, device, job, **extra):
        s = self.s
        if not self.path.exists():
            self.path.mkdir(mode=0o700)
        require(not any(self.path.iterdir()), "occupied_output")
        self.stamp(id=s["id"], job=job, shot=s["shot"], version=self.doc["version"],
                   project=self.doc["project"], input=s["input"], seed=s["seed"],
                   promptSha256=hashlib.sha256(s["prompt"].encode()).hexdigest(),
                   firstPngSha256=self.first_sha, queueStart=self.queue_start,
                   routerWaitSeconds=round(time.monotonic()-self.t0, 4),
                   fixture=self.opt.fixture, profile=s.get("profile"), device=device,
                   spec={k: s[k] for k in SPEC}, reason=self.result["reason"],
                   started=now(), generation="submitting", acceptance="pending", **extra)

    def png(self):
        img = png_for(self.base, self.s)
        obj = params(self.s, img, self.opt.fixture)
        require(digest(obj) == self.s["input"], "changed_input")
        self.first_sha = obj["png"]
        return img

    def complete(self, receipt, **extra):
        elapsed = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(self.r["started"])
        self.stamp(generation="done", completed=now(), receipt=receipt,
                   untilDoneSeconds=round(elapsed.total_seconds(), 3), **extra)

    def handoff(self):
        return dict(schema=1, status="verified", file="native.mp4", run="run.json",
                    runSha256=fingerprint(self.run)["sha256"], **self.r["receipt"],
                    **{k: self.r[k] for k in ("project", "version", "shot", "id", "job",
                                               "device", "input", "fixture", "media")})

    def deliver(self, bridge=None):
        receipt = self.r["receipt"]
        start = time.monotonic()
        require(self.r["generation"] == "done" and type(receipt["bytes"]) is int
                and 0 < receipt["bytes"] <= MAX_VIDEO and re.fullmatch(HEX, receipt["sha256"]),
                "bad_receipt")
        if self.mp4.exists():
            # Only finish our own interrupted commit with the pinned expected digest.
            require(self.r["acceptance"] in ("staged", "verified"), "occupied_output")
            media = verify(self.mp4, receipt, self.s)
        else:
            with temporary(self.path) as (tmp, out):
                if bridge:
                    bridge.download(self.r["job"], receipt, out)
                else:
                    with plain(subfile(self.path, "local/video.mp4")).open("rb") as src:
                        shutil.copyfileobj(src, out)
                out.flush()
                os.fsync(out.fileno())
                fetched = time.monotonic()
                media = verify(tmp, receipt, self.s)
                self.stamp(acceptance="staged", fetchSeconds=round(fetched-start, 4),
                           verifySeconds=round(time.monotonic()-fetched, 4))
                os.link(tmp, self.mp4)
        self.stamp(acceptance="verified", media=media)
        save(self.ready, self.handoff())
        self.result.update(status=DONE, ready=str(self.ready))

    def windows(self, bridge):
        if not self.r:
            s = self.s
            profile = bridge.available().get(s["profile"])
            require(eligibility(s, profile), "remote_changed_before_submit")
            if s.get("device", "auto") == "auto":
                require(profile["seconds"] is not None and
                        profile["seconds"] <= self.result["windowsSeconds"],
                        "remote_cost_changed")
            obj = dict(id=s["id"], profile=s["profile"], prompt=s["prompt"], seed=s["seed"])
            png = self.png()
            if png:
                obj["first_png_base64"] = base64.b64encode(png).decode()
            self.begin("windows", s["id"], bridge=bridge.identity)
            try:
                response = bridge.call("jobs", obj)
            except Stop as e:
                if code(e) == "bridge_http_409":
                    self.stamp(generation="conflict")
                raise
        elif self.r["generation"] == "done":
            return self.deliver(bridge)
        else:
            response = None
        end = time.monotonic() + self.opt.wait
        interval = 1
        while True:
            if response is None:
                response = bridge.call("jobs/" + self.r["job"])
            state = response["state"]
            require(response["id"] == self.s["id"] and state in PENDING | {"done", "failed"}
                    and state != "submitting", "unexpected_job_response")
            if state == "done":
                receipt = {k: response[k] for k in ("sha256", "bytes")}
                require(re.fullmatch(HEX, receipt["sha256"]) and type(receipt["bytes"]) is int
                        and 0 < receipt["bytes"] <= MAX_VIDEO, "bad_receipt")
                self.complete(receipt)
                return self.deliver(bridge)
            if self.r["generation"] != state:
                self.stamp(generation=state)
            left = end - time.monotonic()
            if state in ("failed", "unknown") or left <= 0:
                self.result.update(status=state)
                return
            # Only queued/running reach this point. Each shot owns a fresh foreground budget.
            time.sleep(min(interval, left))
            if time.monotonic() >= end:
                self.result.update(status=state)
                return
            interval = min(interval * 2, 15)
            response = None

    def local(self):
        if not self.r:
            s = self.s
            require(mac.supports(s), "mac_unsupported_spec")
            status = mac.probe()
            require(status == "available", status)
            with mac.locks(mac.LOCKS) as handles:
                png = self.png()
                self.begin("mac", s["id"], engineSha256=mac.PIN)
                rc = mac.execute(s, self.path / "local", png, handles)
                if rc:
                    self.stamp(generation="failed", exitCode=rc)
                    self.result.update(status="failed")
                    return
                local = subfile(self.path, "local/video.mp4")
                self.complete(fingerprint(local))
        if self.r["generation"] != "done":
            # Router interrupted: no second spawn. Only a complete local output can be recovered.
            with mac.locks(mac.LOCKS):
                source = subfile(self.path, "local/video.mp4")
                require(source.exists(), "local_result_unknown")
                receipt = fingerprint(source)
                verify(source, receipt, self.s)
                self.complete(receipt, recovered=True)
        self.deliver()

    def error(self, exc):
        reason = code(exc)
        if self.r and not self.ready.exists():
            try:
                state = self.r["generation"]
                if state in PENDING:
                    state = "unknown"
                self.stamp(generation=state, lastError=reason)
            except Exception:
                reason = "state_write_error_check_original"
        self.result.update(status="incomplete", error=reason)


def process(base, doc, opts, bridge):
    root = directory(base, "h3-outputs", doc["project"], doc["version"])
    shots = [Shot(base, root, doc, s, opts) for s in doc["shots"]]
    for x in shots:
        x.queue_start, x.t0 = now(), time.monotonic()
        x.inspect(bridge)
    new = [x.s for x in shots if x.fresh]
    local = mac.probe() if new and doc.get("allow_mac") else "mac_disabled"
    profiles, problem = {}, "windows_disabled"
    if bridge and any(s.get("device") != "mac" and s.get("independent") and s.get("send")
                      and s.get("profile") and s["mode"] != "i2va" for s in new):
        try:
            profiles, problem = bridge.available(), None
        except Exception as e:
            problem = code(e)
    choices = allocate(new, local, profiles, doc.get("transfer_seconds"), problem)
    for x in shots:
        if x.fresh:
            x.result.update(choices[x.s["shot"]])
    if opts.action != "plan" and any(x.result["target"] in ("mac", "windows") for x in shots):
        require(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg_or_ffprobe_missing")
        directory(base, "h3-outputs", doc["project"], doc["version"], create=True)
        backlog = []

        lanes = {k: [x for x in sorted(shots, key=lambda x: x.fresh) if x.result["target"] == k]
                 for k in ("mac", "windows")}

        def lane(device):
            blocked = False
            for x in lanes[device]:
                try:
                    if device == "windows":
                        if blocked and x.fresh:
                            raise Stop("previous_remote_job_pending")
                        x.windows(bridge)
                    else:
                        x.local()
                except Exception as e:
                    if (device == "windows" and not x.r and x.fresh and local == "available"
                            and mac.supports(x.s) and x.s.get("device", "auto") == "auto"):
                        x.result.update(target="mac", reason="before_submit_" + code(e))
                        backlog.append(x)
                    else:
                        x.error(e)
                if x.r.get("generation") in PENDING:
                    blocked = True

        with ThreadPoolExecutor(max_workers=2) as pool:
            work = [pool.submit(lane, d) for d in lanes]
            for w in work:
                w.result()
        for x in backlog:
            try:
                x.local()
            except Exception as e:
                x.error(e)
    return [x.result for x in shots]


def cli(argv=None):
    parser = argparse.ArgumentParser(description="H3 镜头调度和原片取回，省略动作只做计划")
    parser.add_argument("action", nargs="?", choices=["plan", "run", "resume"], default="plan")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--bridge", help="仅连接显式 IP 和端口，不用代理或重定向")
    parser.add_argument("--ca", help="HTTPS 的本地 CA 文件")
    parser.add_argument("--fixture", action="store_true", help="回环 smoke 模拟，禁止 Mac 推理")
    parser.add_argument("--collect-only", action="store_true", help="只回查已派任务")
    parser.add_argument("--wait", type=int, default=1800,
                        help="每个远端镜头本次前台等待秒数，0 至 86400，默认 1800，0 不等待")
    opt = parser.parse_args(argv)
    require(0 <= opt.wait <= 86400 and (not opt.ca or opt.bridge), "invalid_options")
    p = opt.manifest.absolute()
    require(not p.is_symlink(), "unsafe_manifest")
    base = p.parent.resolve(strict=True)
    doc = read(p)
    validate(doc, base, opt.fixture)
    bridge = Bridge(opt.bridge, opt.ca, opt.fixture) if opt.bridge and doc.get("allow_windows") else None
    if opt.action == "plan":
        rows = process(base, doc, opt, bridge)
    else:
        # flock on the project directory, without following a user-controlled lock file.
        import fcntl
        fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rows = process(base, doc, opt, bridge)
        finally:
            os.close(fd)
    print(json.dumps(dict(action=opt.action, planOnly=opt.action == "plan", shots=rows),
                     ensure_ascii=False, indent=2))
    return 0 if opt.action == "plan" or all(
        x["target"] == "skip" or x.get("status") == DONE for x in rows) else 2


if __name__ == "__main__":
    try:
        sys.exit(cli())
    except Exception as e:
        print(json.dumps({"error": code(e)}), file=sys.stderr)
        sys.exit(2)
