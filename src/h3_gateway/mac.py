"""Runs on the Mac, never here: `ssh install` copies it into ~/h3-gateway/tools with fetch.py, files.py and job.py, and
the gateway calls it over SSH. Standard library only. Everything it writes is inside ~/h3-gateway.

    python -m h3_gateway.mac begin               start `setup` in the background
    python -m h3_gateway.mac setup               download and convert the weights (goes on where it stopped)
    python -m h3_gateway.mac halt                stop `setup`
    python -m h3_gateway.mac state               one JSON line about this Mac
    python -m h3_gateway.mac start NAME          take a clip (a tar on stdin) and start it, once
    python -m h3_gateway.mac look NAME SECONDS   how it goes; waits so long for the end
    python -m h3_gateway.mac video NAME          the clip, on stdout
    python -m h3_gateway.mac forget NAME
"""

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from concurrent import futures
from pathlib import Path

from . import fetch, files

TOP = Path(__file__).resolve().parents[2]
MODELS, TASKS, ENGINE, PYTHON = TOP / "models", TOP / "tasks", TOP / "engine", TOP / "venv/bin/python"
OFFICIAL, DIT = MODELS / "MiniMax-H3/FL2VA", MODELS / "MiniMax-H3-MLX-Argus-Calibrated-INT8"
ENCODER, LORA = MODELS / "text-encoder-4bit", MODELS / "turbo-lora"
KEEP_DAYS = 7
SPARE = 25e9  # free disk that the conversions need besides the downloads

# The engine always asks ffmpeg for CRF 18 and always writes sound; it has no switch for either.
FFMPEG = """#!/bin/sh
last= at=0 count=$#
for arg; do
  shift
  at=$((at + 1))
  [ "$last" = -crf ] && [ -n "$H3_CRF" ] && arg=$H3_CRF
  [ $at -eq $count ] && [ -n "$H3_SILENT" ] && set -- "$@" -an
  last=$arg
  set -- "$@" "$arg"
done
exec "{real}" "$@"
"""


def say(text):
    print(text, flush=True)


def environment():
    """The engine's receipt for the licence and its caches stay in our folder too."""
    return dict(XDG_CONFIG_HOME=str(TOP / "config"), XDG_CACHE_HOME=str(TOP / "cache"), HF_HOME=str(TOP / "cache/hf"),
                HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")


def held(path):
    """The open lock, or None when another process has it."""
    handle = open(path, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except BlockingIOError:
        handle.close()
        return None


# ---------- weights ----------

def script(name, *args):
    done = subprocess.run([str(PYTHON), str(ENGINE / "scripts" / name), *map(str, args)], env=os.environ | environment(),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
    if done.returncode:
        raise fetch.FetchFailed(f"{name} failed: " + " ".join(done.stdout.split())[-800:])


def convert(target, name, arguments):
    """Into a new folder that gets its name when it is whole."""
    part = target.with_name(target.name + ".part")
    shutil.rmtree(part, ignore_errors=True)
    say(f"making {target.name}")
    script(name, *arguments(part))
    part.rename(target)


def missing(rows):
    """The files still to download. A file whose bytes were checked is not read again until it changes."""
    known, left = files.read(TOP / "checked.json", {}), []
    for row in rows:
        made = {"encoder": ENCODER, "lora": LORA}.get(row.get("until"))  # only needed to make this one
        if made and made.exists():
            continue
        path = MODELS / row["to"]
        if not path.exists() or known.get(row["to"]) != [row["sha256"], path.stat().st_size, path.stat().st_mtime_ns]:
            left.append(row)
    return left


def get(row):
    path = MODELS / row["to"]
    source = fetch.fetch(fetch.model_urls(row), path, row["size"], row["sha256"], say)
    say(f"{row['to']}: {source if source == 'already here' else 'from ' + source}")
    return row["to"], [row["sha256"], path.stat().st_size, path.stat().st_mtime_ns]


def setting_up():
    lock = held(TOP / "setup.lock")
    if lock:
        lock.close()
    return lock is None


def begin():
    if setting_up():
        return
    (TOP / "setup.json").unlink(missing_ok=True)
    with open(TOP / "setup.log", "wb") as log:
        subprocess.Popen(["caffeinate", "-is", str(PYTHON), "-m", "h3_gateway.mac", "setup"], stdin=subprocess.DEVNULL, stdout=log,
                         stderr=log, start_new_session=True, cwd=TOP)
    end = time.monotonic() + 15
    while not (TOP / "setup.json").exists() and time.monotonic() < end:
        time.sleep(.1)


def halt():
    """It has a process group of its own, with caffeinate and the conversions in it."""
    if setting_up():
        os.killpg(files.read(TOP / "setup.json")["group"], signal.SIGKILL)
        while setting_up():
            time.sleep(.1)


def setup():
    lock = held(TOP / "setup.lock")
    if not lock:
        return
    files.write(TOP / "setup.json", dict(done=False, error=None, group=os.getpgrp()))
    try:
        rows = json.loads(Path(__file__).with_name("mac.lock.json").read_text(encoding="utf-8"))["files"]
        left = missing(rows)
        have = sum((MODELS / (r["to"] + ".part")).stat().st_size for r in left if (MODELS / (r["to"] + ".part")).exists())
        have += sum(r["size"] for r in left if (MODELS / r["to"]).exists())
        need = sum(r["size"] for r in left) - have
        if (free := shutil.disk_usage(TOP).free) < need + SPARE:
            raise fetch.FetchFailed(f"{free / 1e9:.0f} GB of disk is free; {(need + SPARE) / 1e9:.0f} GB needed")
        say(f"{len(left)} files to get, {need / 1e9:.1f} GB")
        with futures.ThreadPoolExecutor(3) as pool:
            for task in futures.as_completed([pool.submit(get, r) for r in sorted(left, key=lambda r: r["size"])]):
                name, mark = task.result()
                files.write(TOP / "checked.json", files.read(TOP / "checked.json", {}) | {name: mark})
        script("accept_license.py", "--accept-license")  # `ssh install` asked the user
        if not LORA.exists():
            source, = (r for r in rows if r.get("until") == "lora")
            convert(LORA, "convert_comfy_lora_to_mlx.py", lambda out: (
                "--source", MODELS / source["to"], "--config", DIT / "config.json", "--output-dir", out, "--source-repo", source["repo"]))
        if not ENCODER.exists():
            convert(ENCODER, "quantize_text_encoder.py", lambda out: (
                "--source", OFFICIAL / "text_encoder", "--output", out, "--bits", 4, "--group-size", 64, "--num-layers", 50))
        for row in rows:
            if row.get("until"):
                (MODELS / row["to"]).unlink(missing_ok=True)
        real = subprocess.run([str(PYTHON), "-c", "import imageio_ffmpeg as f; print(f.get_ffmpeg_exe())"], text=True,
                              stdout=subprocess.PIPE, check=True).stdout.strip()
        (TOP / "bin/ffmpeg").write_text(FFMPEG.replace("{real}", real))
        (TOP / "bin/ffmpeg").chmod(0o755)
        files.write(TOP / "setup.json", dict(done=True, error=None))
        say("ready")
    except Exception as e:  # told to the one who installs
        files.write(TOP / "setup.json", dict(done=False, error=str(e) or type(e).__name__))
        say(f"failed: {e}")


# ---------- clips ----------

def words(*args):
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False).stdout


def running(folder):
    """Whether its process lives. Once a clip was started its process holds the lock until it ends."""
    if not (folder / "started.json").exists() or (folder / "exit.json").exists():
        return False
    lock = held(folder / "alive.lock")
    if lock:
        lock.close()
    return lock is None


def state():
    free = re.search(r"free percentage: (\d+)%", words("memory_pressure", "-Q"))
    memory = int(words("sysctl", "-n", "hw.memsize") or 0)
    return dict(version=(TOP / "tools/version").read_text().strip(), setup=files.read(TOP / "setup.json", dict(done=False, error=None)),
                setting_up=setting_up(), chip=words("sysctl", "-n", "machdep.cpu.brand_string").strip(),
                ac="AC Power" in words("pmset", "-g", "batt"), free_ram_mib=int(memory * int(free[1]) / 100 / 1024**2) if free else 0,
                free_disk=shutil.disk_usage(TOP).free, busy=[p.name for p in TASKS.glob("[0-9a-f]*") if running(p)])


def command(folder, task):
    """The engine reads every layer from the SSD when it needs it: this Mac's memory is also its video memory, so there
    is nowhere else to put 38 GB of weights."""
    argv = [PYTHON, ENGINE / "scripts/generate.py", f"--checkpoint={OFFICIAL}", f"--transformer={DIT}", f"--text-encoder={ENCODER}",
            f"--vision-encoder={OFFICIAL / 'text_encoder'}", f"--turbo-lora={LORA}", "--low-memory", "--stream-blocks",
            "--memory-pressure-guard", "--video-vae-dtype=bfloat16", f"--resolution={task['width']}x{task['height']}",
            f"--duration={task['frames'] / 24!r}", "--steps=9",  # 9 noise levels are 8 steps
            "--sigma-shift-video=12", "--sigma-shift-audio=3", f"--seed={task['seed']}", "--require-muxed-mp4",
            f"--ffmpeg={TOP / 'bin/ffmpeg'}", f"--output={folder / 'video.mp4'}"]
    for role in task["pictures"]:
        argv += [f"--image={folder / role}.png", f"--anchor={role.split('_')[0]}"]
    # Last, after `--`: a prompt that starts with a dash is no switch.
    return [str(a) for a in (*argv, "--", task["prompt"])]


def start(folder):
    if not files.read(TOP / "setup.json", {}).get("done"):  # it may be replacing the engine at this moment
        return dict(refused="it is being installed")
    if not folder.exists():
        part = TASKS / f".{folder.name}.part"
        shutil.rmtree(part, ignore_errors=True)
        part.mkdir(parents=True)
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as pack:
            pack.extractall(part, filter="data")
        task = files.read(part / "task.json")
        env = environment() | dict(H3_CRF=str(task["crf"])) | ({} if task["audio"] else dict(H3_SILENT="1"))
        files.write(part / "job.json", dict(argv=command(folder, task), env=env, limit=task["limit"]))
        part.rename(folder)
    if not (folder / "started.json").exists():
        with open(folder / "start.log", "ab") as log:
            # -i -s: neither idle nor, on mains power, any other sleep until it is done.
            subprocess.Popen(["caffeinate", "-is", str(PYTHON), "-m", "h3_gateway.job", str(folder)], stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, start_new_session=True, cwd=TOP)
        end = time.monotonic() + 15
        while not (folder / "started.json").exists():
            if time.monotonic() > end:
                return dict(refused="the engine did not start")
            time.sleep(.1)
    for old in TASKS.iterdir():
        if old != folder and not running(old) and time.time() - old.stat().st_mtime > KEEP_DAYS * 86400:
            shutil.rmtree(old, ignore_errors=True)
    return dict(refused=None)


def look(folder, seconds):
    end = time.monotonic() + seconds
    while True:
        alive = running(folder)
        if (ended := files.read(folder / "exit.json")) is not None:
            video = folder / "video.mp4"
            made = dict(size=video.stat().st_size, sha256=fetch.digest(video)) if ended["code"] == 0 and video.is_file() else None
            return dict(state="done", video=made, log="" if made else tail(folder), **ended)
        if not (folder / "started.json").exists():
            return dict(state="new")
        if not alive:
            return dict(state="lost")
        if time.monotonic() > end:
            return dict(state="running")
        time.sleep(1)


def tail(folder):
    try:
        lines = (folder / "engine.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "no log"
    return " ".join(x.strip() for x in lines[-8:] if x.strip())[-600:]


def main():
    action, *rest = sys.argv[1:]
    if action in ("begin", "setup", "halt"):
        return dict(begin=begin, setup=setup, halt=halt)[action]()
    if action == "state":
        return print(json.dumps(state()))
    if not re.fullmatch(r"[0-9a-f-]{36}-[0-9]{1,3}", rest[0]):
        raise SystemExit("no such clip")
    folder = TASKS / rest[0]
    if action == "video":
        with open(folder / "video.mp4", "rb") as stream:
            return shutil.copyfileobj(stream, sys.stdout.buffer)
    if action == "forget":
        shutil.rmtree(folder, ignore_errors=True)
        return print("{}")
    return print(json.dumps(start(folder) if action == "start" else look(folder, float(rest[1]))))


if __name__ == "__main__":
    main()
