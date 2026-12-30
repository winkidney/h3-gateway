"""Runs on the Colab machine: installs ComfyUI and the models, starts ComfyUI.

colabctl.py copies it there with /content/spec.json and reads
/content/setup-status.json: {"phase": ..., "done": bool, "error": str|null}.
ComfyUI listens on the machine's own 127.0.0.1 only.
"""

import concurrent.futures as futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path("/content")
COMFY = ROOT / "ComfyUI"
STATUS = ROOT / "setup-status.json"
START = time.time()


def say(phase, done=False, error=None):
    part = STATUS.with_suffix(".part")
    part.write_text(json.dumps(dict(phase=phase, done=done, error=error, seconds=round(time.time() - START))))
    part.replace(STATUS)
    print(f"[{time.time() - START:6.0f}s] {phase}", error or "", flush=True)


def run(*args, **kw):
    subprocess.run([str(a) for a in args], check=True, **kw)


def pip(*args):
    run(sys.executable, "-m", "pip", "install", "-q", *args)


def check_machine(need_bytes):
    out = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
                         capture_output=True, text=True, check=True).stdout.strip()
    name, driver, memory = (x.strip() for x in out.splitlines()[0].split(","))
    print("GPU:", name, driver, memory, flush=True)
    if int(driver.split(".")[0]) < 580:
        raise RuntimeError(f"driver {driver} is too old for CUDA 13 (580 or later needed)")
    free = shutil.disk_usage(ROOT).free
    if free < need_bytes:
        raise RuntimeError(f"only {free / 1e9:.0f} GB of disk is free, {need_bytes / 1e9:.0f} GB needed")


def install_comfy(revision):
    if not (COMFY / "main.py").exists():
        COMFY.mkdir(parents=True, exist_ok=True)
        run("git", "init", "-q", COMFY)
        run("git", "-C", COMFY, "fetch", "-q", "--depth", "1", "https://github.com/Comfy-Org/ComfyUI.git", revision)
        run("git", "-C", COMFY, "checkout", "-q", "--detach", "FETCH_HEAD")
    cuda = subprocess.run([sys.executable, "-c", "import torch;print(torch.version.cuda or '')"],
                          capture_output=True, text=True).stdout.strip()
    if not cuda.startswith("13"):
        pip("torch", "torchvision", "torchaudio", "--index-url", "https://download.pytorch.org/whl/cu130")
    pip("-r", COMFY / "requirements.txt", "huggingface_hub", "hf_xet")
    for folder in (COMFY / "custom_nodes").glob("*/requirements.txt"):
        pip("-r", folder)


def fetch(model):
    target = COMFY / "models" / model["file"].split("/")[0] / Path(model["file"]).name
    if model.get("subdir"):
        target = COMFY / "models" / model["subdir"] / Path(model["file"]).name
    if target.exists():
        return
    code = ("import sys;from huggingface_hub import hf_hub_download as d;"
            "print(d(repo_id=sys.argv[1],filename=sys.argv[2],revision=sys.argv[3],local_dir=sys.argv[4]))")
    got = ""
    for attempt in range(3):
        done = subprocess.run([sys.executable, "-c", code, model["repo"], model["file"], model["revision"],
                               str(ROOT / "hf")], capture_output=True, text=True)
        if done.returncode == 0:
            got = done.stdout.strip().splitlines()[-1]
            break
        print(done.stderr[-800:], flush=True)
        time.sleep(5 * (attempt + 1))
    if not got:
        raise RuntimeError("could not download " + model["file"])
    digest = hashlib.sha256()
    with open(got, "rb") as stream:
        while block := stream.read(16 << 20):
            digest.update(block)
    if digest.hexdigest() != model["sha256"]:
        raise RuntimeError("wrong SHA-256: " + model["file"])
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(got, target)
    print("ready:", target.name, flush=True)


def start_comfy():
    log = open(ROOT / "comfyui.log", "ab")
    process = subprocess.Popen([sys.executable, "main.py", "--listen", "127.0.0.1", "--port", "8188",
                                "--disable-auto-launch", "--disable-api-nodes", "--preview-method", "none"],
                               cwd=COMFY, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    for _ in range(150):
        if process.poll() is not None:
            break
        try:
            urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=2)
            return
        except OSError:
            time.sleep(2)
    raise RuntimeError("ComfyUI did not start: " + (ROOT / "comfyui.log").read_text(errors="ignore")[-1500:])


def main():
    os.environ["LD_LIBRARY_PATH"] = "/usr/lib64-nvidia:" + os.environ.get("LD_LIBRARY_PATH", "")
    os.environ["PATH"] += ":/usr/local/bin:/opt/bin"
    spec = json.loads((ROOT / "spec.json").read_text())
    say("checking the machine")
    # Models without a size here are the usual ones, which fit in 60 GB. ComfyUI and its packages take up to 20 GB.
    check_machine(max(60e9, 20e9 + sum(m.get("size", 0) for m in spec["models"])))
    say("installing ComfyUI")
    install_comfy(spec["revision"])
    say(f"downloading {len(spec['models'])} models")
    with futures.ThreadPoolExecutor(3) as pool:
        for job in [pool.submit(fetch, m) for m in spec["models"]]:
            job.result()
    say("starting ComfyUI")
    start_comfy()
    say("ready", done=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # reported to colabctl.py, which stops the machine
        say("failed", error=str(e)[-1800:] or type(e).__name__)
        sys.exit(1)
