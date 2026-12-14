"""Optional local pi-H3 runner. Requires owner-supplied paths and executable pin."""
import fcntl
import hashlib
import os
from contextlib import contextmanager, ExitStack
from pathlib import Path
import subprocess
import sys

# A manifest cannot choose an executable.
ENGINE = Path(os.environ.get("H3_MAC_ENGINE_DIR", ""))
BINARY = ENGINE / "target/release/mmh3"
PIN = os.environ.get("H3_MAC_ENGINE_SHA256", "")
MODELS = Path(os.environ.get("H3_MAC_MODELS_DIR", ""))
DWD = "minimax_h3_pih3_2step_dwd.safetensors"
WEIGHTS = ("diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors",
           "text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
           "vae/minimax_h3_video_vae_fp16.safetensors",
           "vae/minimax_h3_audio_vae_fp32.safetensors", "patches/" + DWD)
LOCKS = tuple(Path(name) for name in os.environ.get("H3_MAC_LOCK_FILES", "").split(os.pathsep) if name)


def configured():
    return (ENGINE.is_absolute() and MODELS.is_absolute() and len(PIN) == 64
            and all(c in "0123456789abcdef" for c in PIN)
            and bool(LOCKS) and len(set(LOCKS)) == len(LOCKS)
            and all(p.is_absolute() and not p.is_symlink() and p.is_file() for p in LOCKS))


def supports(s):
    # pi-H3 FL2VA uses chunks of 17 and a 5-frame tail. Restrict v1 to the short-shot canvas.
    return ((s["width"], s["height"]) in {(544, 960), (960, 544)}
            and s["fps"] == 24 and s["frames"] in range(22, 108, 17)
            and s["mode"] in {"t2v", "i2v", "i2va"})


@contextmanager
def locks(paths):
    with ExitStack() as stack:
        handles = [stack.enter_context(p.open("rb")) for p in paths]
        for handle in handles:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield tuple(f.fileno() for f in handles)


def probe():
    if sys.platform != "darwin":
        return "mac_platform"
    if not configured():
        return "mac_not_configured"
    try:
        if (BINARY.is_symlink() or not os.access(BINARY, os.X_OK)
                or hashlib.sha256(BINARY.read_bytes()).hexdigest() != PIN):
            return "mac_engine_unverified"
        if not all((MODELS / w).is_file() and (MODELS / w).stat().st_size for w in WEIGHTS):
            return "mac_models_missing"
        with locks(LOCKS):
            return "available"
    except BlockingIOError:
        return "mac_busy"
    except OSError:
        return "mac_preflight_error"


def arguments(s, folder):
    args = [str(BINARY), "generate", "--models", str(MODELS), "--devices", "0",
            "--prompt-file", str(folder / "prompt.txt"), "--out", str(folder / "video.mp4"),
            "--schedule", "pih3", "--steps", "2", "--sampler", "euler",
            "--shift-video", "12", "--shift-audio", "3", "--linear-precision", "int8",
            "--attention-precision", "fp16", "--attention", "sol", "--sparse-start", "0",
            "--sparse-tau", "1.3", "--dwd", DWD]
    for key in ("width", "height", "frames", "seed"):
        args.extend(["--" + key, str(s[key])])
    if s["mode"] != "t2v":
        args.extend(["--first-frame", str(folder / "first.png")])
    return args


def execute(s, folder, png, handles):
    folder.mkdir(mode=0o700)
    with (folder / "prompt.txt").open("xb") as f:
        f.write(s["prompt"].encode())
    if png:
        with (folder / "first.png").open("xb") as f:
            f.write(png)
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG") if k in os.environ}
    with (folder / "engine.log").open("xb") as f:
        # Inherit all leases even if the router itself disappears.
        return subprocess.run(arguments(s, folder), cwd=ENGINE, env=env, stdin=subprocess.DEVNULL,
                              stdout=f, stderr=subprocess.STDOUT, pass_fds=handles,
                              timeout=1200, check=False).returncode
