"""The one Colab machine, running MiniMax H3 in ComfyUI, watched so that it never costs more than allowed.

`h3-gateway colab COMMAND` does one thing and ends; `watch` runs as a user service while a machine is up. The gateway
starts these commands as processes of their own too, so that a machine is always watched, whatever happens to it.
Exit status: 0 done, 2 refused or not possible, 1 a bug.
"""

import argparse
import contextlib
import datetime as dt
import fcntl
import http.client
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from importlib import resources
from pathlib import Path

from ..api import frames

DATA = None    # the folder for state and outputs, and the settings file; set by `main`
SETTINGS = None
UNIT = "h3-gateway-colab"
HOST = "root@h3-gateway-colab"
STATE = "state.json"
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
# Highest rates users measured (units per hour): the estimate before a start.
RATES = {"T4": 2.2, "L4": 2.8, "A100": 13.5, "G4": 12.5, "H100": 19.0}
HEARTBEAT_STALE = 1800  # the machine releases itself after this long without us
LONG_JOB = 7200         # tell the user when one job runs this long: a stuck one never counts as idle
CLEAN_UP = 150          # for a broken-off request to end and delete its machine
WEB = "https://colab.research.google.com/#create=true"  # a new notebook
WEB_PAUSE = 30          # between looks for the machine the user connects there
USAGE_PAUSE = 300       # between looks at the balance while a machine runs
USAGE_RETRY = 120       # after one that failed, so that a few misses do not end the machine (USAGE_BLIND)
USAGE_BLIND = 900       # stop when the balance could not be read for this long


class Refused(Exception):
    """Something the caller can act on: printed as one line, exit status 2."""


# ---------- pure parts (tested) ----------

def parse_usage(text):
    def number(label):
        found = re.search(rf"{label}:\s*([\d,]+(?:\.\d+)?)", text)
        if not found:
            raise ValueError("unexpected answer from `colab usage`")
        return float(found[1].replace(",", ""))
    return dict(balance=number("Current balance"), rate=number("Usage rate"),
                machines=int(number("Active assignments")))


def parse_sessions(text):
    rows = re.findall(r"^\[([^\]]+)\] (\S+) \| Hardware: (.+?) \| Shape", text, re.M)
    return [dict(name=n, endpoint=e, hardware=h) for n, e, h in rows if n != "colab"]


REGION = re.compile(r"-(us|eu|as|nane|nase|na|sa|me|af|au)(ne|nw|se|sw|so|s|n|e|w|c)?(\d+)[a-z]\d*(?=-)")
AREAS = dict(us="us", eu="europe", na="northamerica", nane="northamerica-northeast", nase="northamerica-south",
             sa="southamerica", me="me", af="africa", au="australia", **{"as": "asia"})
SIDES = dict(ne="northeast", nw="northwest", se="southeast", sw="southwest", so="south", s="south", n="north",
             e="east", w="west", c="central")


def region_of(endpoint):
    """gpu-l4-s-ase1b0-xyz -> asia-east1; None when the name does not say. `ass1` is asia-southeast1."""
    found = REGION.search(endpoint)
    if not found:
        return None
    area, side, number = found.groups()
    if area == "as" and side == "s":
        side = "se"
    return AREAS[area] + ("-" + SIDES[side] if side else "") + number


def region_blocked(region, blocked):
    return any(region.startswith(b) for b in blocked)


def refuse_start(usage, gpu, hours, budget):
    """Why a start is not allowed, or None. The stop balance holds even when approved."""
    hours = hours or 1  # no time limit: enough for an hour, then the stop line holds
    cost = RATES.get(gpu, max(RATES.values())) * hours
    left = usage["balance"] - budget["stop_balance"]
    if left <= 0:
        return f"balance {usage['balance']:.0f} is at or below the stop line {budget['stop_balance']}"
    if cost > left:
        return (f"{hours:g} h of {gpu} may use {cost:.0f} units and only {left:.0f} are left above the stop line; "
                f"at most {left / RATES.get(gpu, 19):.1f} h")
    return None


def must_stop(state, now, budget):
    """Why the running machine has to stop now, or None."""
    if state.get("balance") is not None and state["balance"] <= budget["stop_balance"]:
        return f"balance {state['balance']:.0f} reached the stop line {budget['stop_balance']}"
    if not state.get("approved") and state.get("rate", 0) > budget["max_rate"]:
        return f"it costs {state['rate']:.1f} units/h, over the limit {budget['max_rate']}"
    if state["deadline"] and now >= state["deadline"]:
        return "its time is up"
    if now - state.get("usage_at", state["started"]) > USAGE_BLIND:
        return "the balance could not be read for 15 minutes"
    if state["phase"] == "ready" and now - state["last_busy"] > state["idle_limit"] * 60:
        return f"idle for {state['idle_limit']:g} minutes"
    if state["phase"] != "ready" and now - state["started"] > 2700:
        return "the setup took over 45 minutes"
    return None


def add_sample(day, balance, today):
    """Units used today: the sum of decreases, so a monthly refill does not hide use."""
    if day.get("date") != today:
        day = dict(date=today, spent=0.0, last=day.get("last", balance))
    day["spent"] = round(day["spent"] + max(0.0, day["last"] - balance), 3)
    day["last"] = balance
    return day


def h3_graph(prompt, width, height, length, seed, turbo, steps, first=None, last=None, prefix="h3", audio=True, crf=None):
    """The official text / first frame / first-last frame workflow, without its switches."""
    g = {
        "unet": ("UNETLoader", dict(unet_name="minimax_h3_fl2va_pruned_int8_convrot.safetensors",
                                    weight_dtype="default")),
        "clip": ("CLIPLoader", dict(clip_name="", type="minimax", device="default")),
        "vae": ("VAELoader", dict(vae_name="minimax_h3_video_vae_int8_convrot.safetensors")),
        "avae": ("VAELoader", dict(vae_name="minimax_h3_audio_vae_fp32.safetensors")),
        "cond": ("MiniMaxH3ImageToVideo", dict(clip=["clip", 0], vae=["vae", 0], prompt=prompt, width=width,
                                               height=height, length=length)),
        "guide": ("BasicGuider", dict(model=["unet", 0], conditioning=["cond", 0])),
        "sampler": ("KSamplerSelect", dict(sampler_name="res_multistep")),
        "sigmas": ("BasicScheduler", dict(model=["unet", 0], scheduler="simple", steps=steps, denoise=1.0)),
        "noise": ("RandomNoise", dict(noise_seed=seed)),
        "sample": ("SamplerCustomAdvanced", dict(noise=["noise", 0], guider=["guide", 0], sampler=["sampler", 0],
                                                 sigmas=["sigmas", 0], latent_image=["cond", 1])),
        "images": ("VAEDecode", dict(samples=["sample", 0], vae=["vae", 0])),
        "sound": ("VAEDecodeAudio", dict(samples=["sample", 0], vae=["avae", 0])),
        "video": ("CreateVideo", dict(images=["images", 0], fps=24.0, audio=["sound", 0])),
        "save": ("SaveVideo", {"video": ["video", 0], "filename_prefix": prefix, "format": "auto",
                               "format.codec": "auto"}),
    }
    if turbo:
        g["lora"] = ("LoraLoaderModelOnly", dict(
            model=["unet", 0], lora_name="minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
            strength_model=1.0))
        g["guide"][1]["model"] = g["sigmas"][1]["model"] = ["lora", 0]
    if not audio:
        del g["sound"], g["avae"], g["video"][1]["audio"]
    if crf is not None:
        g["save"][1].update({"format": "mp4", "format.codec": "h264", "format.codec.encoding": "re-encode",
                             "format.codec.encoding.crf": crf})
    for key, name in (("first_frame", first), ("last_frame", last)):
        if name:
            g[key] = ("LoadImage", dict(image=name))
            g["cond"][1][key] = [key, 0]
    return {k: dict(class_type=c, inputs=i) for k, (c, i) in g.items()}


def files_of(record):
    """The saved files a finished prompt names, in ComfyUI's history."""
    found = []
    for output in record.get("outputs", {}).values():
        for rows in output.values():
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, dict) and row.get("filename") and row.get("type") == "output":
                    found.append(row)
    return found


# ---------- files ----------

def settings(cfg):
    """The gateway's settings and the shipped models and presets, in the parts this file reads."""
    given = cfg["colab"]
    shipped = tomllib.loads(resources.files("h3_gateway.data").joinpath("colab.toml").read_text(encoding="utf-8"))
    return dict(budget={k: given[k] for k in ("warn_balance", "stop_balance", "max_rate", "idle_minutes")},
                machine=dict({k: given[k] for k in ("gpus", "high_mem", "blocked_regions", "port", "key", "outputs", "project")},
                             session="h3"),
                comfy=shipped["comfy"], models=shipped["models"], presets=shipped["presets"] | given["presets"])


@contextlib.contextmanager
def locked(name, wait=True):
    DATA.mkdir(parents=True, exist_ok=True)
    # One start at a time for this user, also from another data folder: there is one account, one port and one watcher.
    path = RUNTIME / f"{UNIT}-up.lock" if name == "up" else DATA / f"{name}.lock"
    with open(path, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise Refused("another start or stop is in progress; look with `status`") from None
        yield


def read(name, default):
    try:
        return json.loads((DATA / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write(name, value):
    DATA.mkdir(parents=True, exist_ok=True)
    part = DATA / (name + ".part")
    part.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    part.replace(DATA / name)


def update(change):
    """Change the running machine's state; None when there is none (any more)."""
    with locked("state"):
        state = read(STATE, None)
        if state is None:
            return None
        change(state)
        write(STATE, state)
        return state


def event(text, urgent=False):
    """Told to the user by the next routine run; urgent ones also pop up now."""
    with locked("events"):
        rows = read("events.json", [])
        rows.append(dict(at=dt.datetime.now().isoformat(timespec="minutes"), text=text, told=False))
        write("events.json", rows[-50:])
    say(text)
    if urgent and shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Colab", "Colab", text], capture_output=True, timeout=10, check=False)


def key_of(cfg):
    key = Path(cfg["machine"]["key"]).expanduser()
    if not key.exists():
        key.parent.mkdir(mode=0o700, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "h3-gateway-colab", "-f", str(key)],
                       check=True)
    return key


# ---------- the colab CLI ----------

def colab_path():
    path = shutil.which("colab") or str(Path.home() / ".local/bin/colab")
    if not Path(path).exists():
        raise Refused("the Colab CLI is missing: uv tool install google-colab-cli")
    return path


def colab(*args, timeout=90):
    return run_cli([colab_path(), *args], args[0], timeout)


def cli_python():
    with open(colab_path(), encoding="utf-8", errors="replace") as program:
        python = program.readline().removeprefix("#!").strip()
    if not Path(python).is_file():
        raise Refused("the Colab CLI has no Python of its own: uv tool install --force google-colab-cli")
    return python


def official(cfg, *args, timeout=60):
    """The official API, asked with the Python and the sign-in of the CLI."""
    return run_cli([cli_python(), str(Path(__file__).with_name("official.py")), cfg["machine"]["project"], *args], f"api {args[0]}", timeout)


def bring(cfg, folder, out):
    """Copy a folder of ComfyUI's results here, past the slow SSH connection."""
    state = read(STATE, None)
    if not state or state["phase"] != "ready":
        raise Refused("no machine is ready")
    update(lambda s: s.update(last_busy=time.time()))
    return json.loads(run_cli([cli_python(), str(Path(__file__).with_name("bring.py")), cfg["machine"]["session"], folder, str(out)],
                              "bring", 3600).splitlines()[-1])


def run_cli(command, name, timeout):
    # Without input the CLI cannot ask for a sign-in code: it fails instead of waiting.
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
                               env=os.environ | {"COLAB_CLI_ASSIGN_RETRIES": "0"}, start_new_session=True)
    try:
        output, errors = process.communicate(timeout=timeout)
    except BaseException as e:
        process.terminate()  # a request for a machine takes itself back first
        try:
            process.communicate(timeout=CLEAN_UP)
        except BaseException:
            process.kill()
            process.communicate()
        if isinstance(e, subprocess.TimeoutExpired):
            raise Refused(f"`colab {name}` did not answer within {timeout} s") from None
        raise
    done = subprocess.CompletedProcess(command, process.returncode, output, errors)
    if done.returncode:
        output = done.stderr + done.stdout
        if re.search(r"accounts\.google\.com|authorization code|EOFError|invalid_grant", output, re.I):
            raise Refused("not signed in to Colab: run `colab usage` in a terminal and follow it")
        # The reason is on stderr; stdout only says what it was doing.
        lines = [x for x in (done.stderr.strip() or done.stdout.strip()).splitlines() if x.strip()] or ["no output"]
        raise Refused(f"`colab {name}` failed: {lines[-1][:600]}")
    return done.stdout


def usage():
    try:
        now = parse_usage(colab("usage", timeout=25))  # callers of the API wait a minute at most
    except ValueError as e:
        raise Refused(str(e)) from None
    with locked("day"):
        day = add_sample(read("day.json", {}), now["balance"], dt.date.today().isoformat())
        write("day.json", day)
    return dict(now, spent_today=day["spent"])


# ---------- ssh ----------

def control_path():
    return RUNTIME / (UNIT + ".sock")


def master_command(cfg):
    """The one connection everything shares. `cmd` mode never makes a machine when ours is gone."""
    key = key_of(cfg)
    proxy = shlex.join([cli_python(), str(Path(__file__).with_name("bridge.py")), "ssh", "--proxy-mode", "--colab-internal-mode", "cmd",
                        "-s", cfg["machine"]["session"], "-i", str(key)])
    options = ["ControlMaster=yes", f"ControlPath={control_path()}", "ExitOnForwardFailure=yes",
               "ServerAliveInterval=15", "ServerAliveCountMax=4", "StrictHostKeyChecking=no", "ConnectTimeout=40",
               "UserKnownHostsFile=/dev/null", "IdentitiesOnly=yes", "LogLevel=ERROR", "BatchMode=yes",
               f"ProxyCommand={proxy}"]
    return ["ssh", "-F", "none", "-N", "-i", str(key), *[x for o in options for x in ("-o", o)],
            "-L", f"127.0.0.1:{cfg['machine']['port']}:127.0.0.1:8188", HOST]


def remote(command, data=None, timeout=60):
    kw = dict(input=data) if data is not None else dict(stdin=subprocess.DEVNULL)
    return subprocess.run(["ssh", "-F", "none", "-o", f"ControlPath={control_path()}", "-o", "ControlMaster=no",
                           "-o", "BatchMode=yes", "-o", "ProxyCommand=false", HOST, command],
                          capture_output=True, timeout=timeout, **kw)


def remote_ok(command, data=None, timeout=60):
    done = remote(command, data, timeout)
    if done.returncode:
        raise Refused("on the machine: " + (done.stderr or done.stdout).decode(errors="replace").strip()[-300:])
    return done.stdout.decode(errors="replace")


# ---------- ComfyUI ----------

DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # a system proxy cannot reach 127.0.0.1


def url_of(cfg):
    return f"http://127.0.0.1:{cfg['machine']['port']}"


def comfy(cfg, path, body=None, timeout=20, raw=False, headers=None):
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url_of(cfg) + path, data=data,
                                     headers=headers or {"Content-Type": "application/json"})
    with DIRECT.open(request, timeout=timeout) as response:
        try:
            content = response.read()
        except http.client.HTTPException as e:  # cut off in the middle
            raise ConnectionError(f"the answer was cut off: {type(e).__name__}") from None
    return content if raw else json.loads(content)


def upload(cfg, path):
    path = Path(path)
    if not path.is_file():
        raise Refused(f"no such file: {path}")
    name, edge = uuid.uuid4().hex[:12] + path.suffix.lower(), uuid.uuid4().hex
    body = (f'--{edge}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{edge}--\r\n".encode()
    answer = comfy(cfg, "/upload/image", body, 120, headers={"Content-Type": f"multipart/form-data; boundary={edge}"})
    return answer["name"]


def save_file(cfg, row, target):
    query = urllib.parse.urlencode({k: row.get(k, "") for k in ("filename", "subfolder", "type")})
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    part.write_bytes(comfy(cfg, "/view?" + query, timeout=300, raw=True))
    part.replace(target)
    return target


def outputs_folder(cfg, state):
    folder = Path(cfg["machine"]["outputs"] or "outputs").expanduser()
    return (DATA / folder) / dt.datetime.fromtimestamp(
        state["started"]).strftime("%Y-%m-%d-%H%M")


def save_finished(cfg, state):
    """Copy what finished prompts made to this computer: the machine's disk goes with it."""
    saved = set(state.get("saved", []))
    for pid, record in comfy(cfg, "/history").items():
        if pid in saved:
            continue
        for row in files_of(record):
            save_file(cfg, row, outputs_folder(cfg, state) / f"{pid[:8]}-{Path(row['filename']).name}")
        saved.add(pid)
    update(lambda s: s.update(saved=sorted(saved)))


def known(cfg, pid):
    """Whether ComfyUI has this prompt already, waiting, running or done."""
    queue = comfy(cfg, "/queue")
    return any(job[1] == pid for job in queue["queue_running"] + queue["queue_pending"]) or bool(comfy(cfg, f"/history/{pid}"))


def submit(cfg, graph, out, wait_minutes, pid=None):
    """Run an API-format graph and save its files under `out`. With an id used before, only wait for that one."""
    try:
        answer = (dict(prompt_id=pid) if pid and known(cfg, pid) else
                  comfy(cfg, "/prompt", dict(prompt=graph, client_id=uuid.uuid4().hex, **({"prompt_id": pid} if pid else {}))))
    except urllib.error.HTTPError as e:
        raise Refused("ComfyUI refused the graph: " + e.read().decode(errors="replace")[:1200]) from None
    except OSError as e:
        raise Refused(f"lost the connection to the machine ({e})") from None
    pid, began, misses = answer["prompt_id"], time.time(), 0
    while time.time() - began < wait_minutes * 60:
        time.sleep(3)
        try:
            record = comfy(cfg, f"/history/{pid}").get(pid)
            misses = 0
        except (OSError, ValueError):
            misses += 1
            if read(STATE, None) is None:
                raise Refused("the machine was stopped before this finished") from None
            if misses > 60:
                raise Refused("lost the connection to the machine") from None
            continue
        if not record:
            continue
        status = record.get("status", {})
        if status.get("status_str") == "error":
            why = [m[1].get("exception_message", "") for m in status.get("messages", []) if m[0] == "execution_error"]
            raise Refused("generation failed: " + ("; ".join(why)[:800] or "see ComfyUI's log"))
        rows = files_of(record)
        try:
            if out.suffix and len(rows) == 1:
                made = [save_file(cfg, rows[0], out)]
            else:
                folder = out.with_suffix("") if out.suffix else out
                made = [save_file(cfg, r, folder / Path(r["filename"]).name) for r in rows]
        except urllib.error.HTTPError as e:
            raise Refused(f"ComfyUI does not hand out its file: HTTP {e.code}") from None
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            raise Refused(f"lost the connection to the machine ({e})") from None
        return dict(prompt_id=pid, seconds=round(time.time() - began), files=[str(p) for p in made])
    raise Refused(f"not finished after {wait_minutes} minutes; it goes on, and its files land in {DATA / (cfg['machine']['outputs'] or 'outputs')}")


# ---------- start and stop ----------

def unit_active():
    return subprocess.run(["systemctl", "--user", "is-active", "-q", UNIT], check=False).returncode == 0


def start_watch():
    subprocess.run(["systemctl", "--user", "reset-failed", UNIT], capture_output=True, check=False)
    done = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={UNIT}",
                           "--property=Restart=on-failure", "--property=RestartSec=10",
                           f"--setenv=PATH={os.environ['PATH']}", f"--setenv=PYTHONPATH={Path(__file__).resolve().parents[2]}",
                           sys.executable, "-m", "h3_gateway.cli", "--config", str(SETTINGS), "colab", "watch"], capture_output=True, text=True, check=False)
    if done.returncode:
        raise Refused("could not start the watcher: " + done.stderr.strip()[-300:])


def stop_machine(cfg, reason):
    """Save, stop, and make sure. Never says stopped when the server still counts the machine."""
    state = read(STATE, None) or {}
    with contextlib.suppress(Exception):
        if state.get("phase") == "ready":
            save_finished(cfg, state)
    problem = ""
    if state.get("runtime") and not state.get("endpoint"):  # broken off while it was asked for: only this name is known
        try:
            official(cfg, "delete", state["runtime"])
        except Refused as e:
            say(str(e))
    for target in (cfg["machine"]["session"], state.get("endpoint")):
        if not target:
            continue
        for _ in range(2):
            try:
                colab("stop", "-s", target)
            except Refused as e:
                problem = str(e)
            try:
                rows = parse_sessions(colab("sessions"))
                now = usage()
            except Refused as e:
                problem = str(e)
                time.sleep(5)
                continue
            # `sessions` prints an empty list when its request fails, so the two answers have to agree.
            mine = [r for r in rows if r["name"] == cfg["machine"]["session"] or r["endpoint"] == state.get("endpoint")]
            if not mine and len(rows) == now["machines"]:
                with locked("state"):
                    (DATA / STATE).unlink(missing_ok=True)
                used = state.get("used", 0.0) + max(0.0, state.get("balance", now["balance"]) - now["balance"]) / (now["machines"] + 1)
                if state.get("endpoint"):  # a start that never got a machine is no news
                    event(f"Colab 已关机：{reason}。这次用了约 {used:.1f} 个单元，还剩 {now['balance']:.0f} 个。")
                if strangers := sum(r["hardware"] != "CPU" for r in rows):
                    event(f"⚠️ 还有 {strangers} 台机器在运行，不是网关启动的，每小时扣 {now['rate']:.1f} 个单元。"
                          "没有替你关。", urgent=True)
                return dict(stopped=True, reason=reason, used=round(used, 1), balance=now["balance"])
            time.sleep(5)
    tell_once(state, "stop-failed", True,
              f"⚠️ Colab 没能确认关机（{reason}）：{problem or '服务器仍显示有机器'}。会继续重试；急的话到 "
              "https://colab.research.google.com/ 的「管理会话」里手动终止，它可能还在扣单元。")
    raise Refused("could not confirm that the machine stopped: " + (problem or "the server still counts it"))


def new_args(cfg, gpu):
    """`colab new` for this GPU; with more system RAM where the settings ask for it (offloading needs it)."""
    return ["new", "-s", cfg["machine"]["session"], "--gpu", gpu,
            *(["--high-mem"] if gpu in cfg["machine"].get("high_mem", []) else [])]


def ask_for(cfg, gpu, timeout=400):
    """One request for a machine, through the official API when a project is set. Raises Refused when there is none."""
    if not cfg["machine"]["project"]:
        return colab(*new_args(cfg, gpu), timeout=timeout)
    ident = "h3-" + uuid.uuid4().hex[:16]
    update(lambda s: s.update(runtime=ident))  # first: whatever happens now, `stop_machine` can delete it
    return official(cfg, "new", ident, cfg["machine"]["session"], gpu, *(["high-mem"] if gpu in cfg["machine"]["high_mem"] else []),
                    timeout=timeout)


def why_none(text):
    """Colab's reason in a few words: no GPU left is not the same as a limit on machines."""
    if "NO_RUNTIMES" in text:
        return "none free"
    if "rejected accelerator" in text:
        return "not in this plan"
    if re.search(r"precondition", text):
        return "refused: too many machines, or a usage limit"
    found = re.search(r"HTTP 50[234]", text)
    return found[0] if found else "timed out" if re.search(r"timed out|did not answer", text) else "not offered"


def allocate(cfg, gpus):
    """The first of `gpus` Colab has free. Each is asked for once: programs that kept asking got their accounts blocked."""
    reasons = []
    for gpu in gpus:
        try:
            ask_for(cfg, gpu)
            return gpu
        except Refused as e:
            if not re.search(r"HTTP 50[0234]|timed out|did not answer|precondition|rejected accelerator|NO_RUNTIMES", str(e)):
                raise
            reasons.append(f"{gpu} {why_none(str(e))}")
        # A request that failed can still have made a machine.
        if usage()["machines"]:
            raise Refused(f"asking for {gpu} failed, but Colab counts a machine now")
    raise Refused(f"Colab gave no {' or '.join(gpus)} ({', '.join(reasons)}); connect one at {WEB} instead, and run this without --ask")


def new_machine(cfg, gpus):
    """A machine with a GPU that was asked for, in a region the settings allow."""
    session = cfg["machine"]["session"]
    gpu = allocate(cfg, gpus)
    row = next((r for r in parse_sessions(colab("sessions")) if r["name"] == session), None)
    region = row and region_of(row["endpoint"])
    if row and gpu.lower() in row["hardware"].lower() and not (region and region_blocked(region, cfg["machine"]["blocked_regions"])):
        return dict(row, region=region, gpu=gpu)
    raise Refused(f"no usable {gpu} (got: {row['hardware'] + ' in ' + str(region) if row else 'nothing'})")


def from_web(cfg, wait_minutes, take, before):
    """The machine with a GPU that the user connects on Colab's page. This only reads the list and asks for nothing.
    One that was there before may hold the user's own work, and what is taken over is deleted in the end: only with `take`.
    `before`: how many machines Colab counted at the start; a list that shows fewer may come from a failed request."""
    until, told, looked = time.time() + wait_minutes * 60, False, False
    while True:
        rows, why, first = [], "", not looked
        try:
            rows = parse_sessions(colab("sessions"))
            looked = looked or len(rows) >= before
        except Refused as e:
            if re.search(r"not signed in|CLI is missing", str(e)):
                raise
            why = f"; the last look failed: {e}"
        # One under our own name is left from a start whose state was lost.
        found = [dict(r, gpu=g, region=region_of(r["endpoint"])) for r in rows if r["name"] in ("?", cfg["machine"]["session"])
                 for g in RATES if g in r["hardware"].upper().split()]
        if len(found) > 1:
            raise Refused(f"{len(found)} machines with a GPU run ({', '.join(r['endpoint'] for r in found)}); end all but one on Colab's page")
        if found:
            if first and not take and found[0]["name"] == "?":
                raise Refused(f"a machine with a {found[0]['gpu']} runs already ({found[0]['endpoint']}); if it holds nothing you need, add --take: "
                              "it is then taken over, and deleted when idle. Otherwise end it on Colab's page first")
            return found[0]
        if time.time() >= until:
            raise Refused(f"no machine with a GPU was connected; connect one at {WEB} and run this again{why}")
        if not told:
            told = True
            say(f"waiting up to {wait_minutes:g} min for a machine. In the browser, with the Google account of the Colab CLI:\n"
                f"  1. open {WEB}\n  2. Runtime > Change runtime type: choose the GPU, save\n"
                "  3. press Connect, and leave the page open until the machine is ready here\nUnits are used from the moment it connects.")
        time.sleep(WEB_PAUSE)


def zone_check(cfg, state):
    """The machine's own word on where it is. Unknown counts as not allowed, unless every region is allowed."""
    zone = remote("curl -s -m 5 -H 'Metadata-Flavor: Google' "
                  "http://metadata.google.internal/computeMetadata/v1/instance/zone").stdout.decode().strip()
    zone = zone.rsplit("/", 1)[-1]
    region = zone.rsplit("-", 1)[0] if re.fullmatch(r"[a-z]+-[a-z]+\d+-[a-z]", zone) else state.get("region")
    if not region and cfg["machine"]["blocked_regions"]:
        raise Refused("could not tell which region the machine is in, so H3's licence cannot be checked")
    if region_blocked(region, cfg["machine"]["blocked_regions"]):
        raise Refused(f"the machine is in {region}, which H3's licence does not cover")
    update(lambda s: s.update(region=region))


def send_nodes(folders):
    for folder in folders:
        folder = Path(folder).expanduser()
        if not (folder / "__init__.py").is_file():
            raise Refused(f"not a folder of ComfyUI nodes: {folder}")
        packed = io.BytesIO()
        # Links are followed: a small folder of nodes can point at a project elsewhere.
        with tarfile.open(fileobj=packed, mode="w:gz", dereference=True) as tar:
            tar.add(folder, arcname=folder.name.replace("-", "_"),
                    filter=lambda t: None if "__pycache__" in t.name or "/.git" in t.name else t)
        remote_ok("mkdir -p /content/ComfyUI/custom_nodes && tar xzf - -C /content/ComfyUI/custom_nodes",
                  packed.getvalue(), 120)


def say(text):
    print(text, file=sys.stderr, flush=True)


def up(cfg, args):
    preset = cfg["presets"].get(args.preset)
    if not preset:
        raise Refused(f"no preset {args.preset}; there are: {', '.join(cfg['presets'])}")
    budget = cfg["budget"]
    if args.gpu and not args.ask:
        raise Refused("the card is chosen on Colab's page; --gpu goes with --ask")
    gpus = [g.strip().upper() for g in (args.gpu or ",".join(cfg["machine"]["gpus"])).split(",")]
    hours, idle = args.hours, args.idle or budget["idle_minutes"]
    with locked("up", wait=False):
        state = read(STATE, None)
        if state:
            if state["preset"] != args.preset or (args.gpu and state["gpu"] not in gpus):
                raise Refused(f"it already runs {state['preset']} on {state['gpu']} for "
                              f"{', '.join(state['leases']) or 'nobody'}; stop it first or use that")
            if args.hours:
                raise Refused("it runs already; change its time limit with `extend --hours`")
            if state["phase"] != "ready":
                raise Refused("it is still being set up; look with `status`")
            update(lambda s: (s["leases"].update({args.who: time.time()}), s.update(last_busy=time.time(), idle_limit=args.idle or s["idle_limit"])))
            return dict(describe(cfg), joined=True)
        if args.ask and not args.approved:
            if extra := [g for g in gpus if g not in cfg["machine"]["gpus"]]:
                raise Refused(f"{', '.join(extra)} needs the user's approval (allowed: {', '.join(cfg['machine']['gpus'])})")
        now = usage()
        if args.ask and now["machines"]:  # one at a time, whoever started it
            raise Refused(f"{now['machines']} machine(s) the gateway did not start are running already; see `colab sessions`")
        # Which card the user will connect is not known yet: at least an hour of the cheapest.
        if why := refuse_start(now, max(gpus, key=lambda g: RATES.get(g, 19)), hours, budget) if args.ask else refuse_start(now, "T4", None, budget):
            raise Refused("not started: " + why)
        for folder in preset.get("nodes", []):
            if not (Path(folder).expanduser() / "__init__.py").is_file():
                raise Refused(f"not a folder of ComfyUI nodes: {folder}")
        key_of(cfg)
        found = None if args.ask else from_web(cfg, args.wait, args.take, now["machines"])
        if found:
            now = usage()  # the wait may have been long
            if why := refuse_start(now, found["gpu"], None, budget):
                raise Refused(f"not taken over: {why}. It uses units and nobody watches it: end it on Colab's page now")
        say(f"taking over the {found['gpu']} …" if found else f"asking Colab for {' or '.join(gpus)} …")
        began = time.time()
        # Written first: if this process dies now, the routine still finds and stops the machine.
        # A card the user connected is approved by that.
        write(STATE, new_state(cfg, now, found["gpu"] if found else gpus[0], args.preset, args.who, hours, idle, args.approved or found)
              | dict(endpoint=found and found["endpoint"]))
        try:
            if found:
                official(cfg, "adopt", found["endpoint"], cfg["machine"]["session"])
            machine = found or new_machine(cfg, gpus)
            update(lambda s: s.update(endpoint=machine["endpoint"], region=machine["region"], gpu=machine["gpu"], phase="connecting",
                                      started=time.time(), deadline=hours and time.time() + hours * 3600))
            say(f"{machine['hardware']} in {machine['region'] or 'an unnamed region'}; connecting …")
            start_watch()
            set_up(cfg, preset)
        except BaseException as e:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second one must not cut this short
            say("stopping the machine again …")
            subprocess.run(["systemctl", "--user", "stop", UNIT], capture_output=True, check=False)
            stop_machine(cfg, "启动没有完成" if isinstance(e, KeyboardInterrupt) else f"启动失败（{str(e)[:200]}）")
            raise
        update(lambda s: s.update(phase="ready", last_busy=time.time(), setup_seconds=round(time.time() - began)))
        return dict(describe(cfg), joined=False)


def new_state(cfg, now, gpu, preset, who, hours, idle, approved):
    began = time.time()
    return dict(session=cfg["machine"]["session"], endpoint=None, gpu=gpu, region=None, preset=preset, started=began,
                deadline=hours and began + hours * 3600, idle_limit=idle, phase="allocating", leases={who: began}, last_busy=began,
                usage_at=began, balance_start=now["balance"], balance=now["balance"], rate=0.0,
                used=0.0, spent_today=now["spent_today"], approved=bool(approved), warned=[], saved=[])


def probe(cfg, gpus):
    """Ask for each GPU once and give it back at once: the only way to see what Colab has free."""
    with locked("up", wait=False):
        if read(STATE, None):
            raise Refused("a machine is in use or being started; probe when it is stopped")
        start = usage()
        if start["machines"]:
            raise Refused("a machine the gateway did not start is running")
        if why := refuse_start(start, max(gpus, key=lambda g: RATES.get(g, 19)), 0.1, cfg["budget"]):
            raise Refused("not probed: " + why)
        session, rows = cfg["machine"]["session"], []
        write(STATE, new_state(cfg, start, gpus[0], "probe", "probe", 0.1, 5, True))
        try:
            for gpu in gpus:
                began, region, result = time.time(), None, "free"
                try:
                    ask_for(cfg, gpu, timeout=400 if cfg["machine"]["project"] else 120)
                except Refused as e:
                    result = "none free" if re.search(r"NO_RUNTIMES|HTTP 50[0234]|timed out|did not answer", str(e)) else str(e)[:160]
                else:
                    row = next((r for r in parse_sessions(colab("sessions")) if r["name"] == session), None)
                    region = region_of(row["endpoint"]) if row else None
                    if row and gpu.lower() not in row["hardware"].lower():
                        result = f"gave {row['hardware']} instead"
                    elif region and region_blocked(region, cfg["machine"]["blocked_regions"]):
                        result = "free, but in a region H3's licence does not cover"
                    colab("stop", "-s", session)
                if usage()["machines"]:
                    raise Refused(f"a machine is still there after asking for {gpu}")
                rows.append(dict(at=dt.datetime.now().isoformat(timespec="minutes"), gpu=gpu, result=result,
                                 region=region, seconds=round(time.time() - began)))
                say(f"{gpu}: {result} {region or ''} ({rows[-1]['seconds']} s)")
        except BaseException:
            stop_machine(cfg, "探测中断")
            raise
        with locked("state"):
            (DATA / STATE).unlink(missing_ok=True)
        with open(DATA / "probes.jsonl", "a", encoding="utf-8") as log:
            log.writelines(json.dumps(r) + "\n" for r in rows)
        end = usage()
        return dict({r["gpu"]: f"{r['result']}{' (' + r['region'] + ')' if r['region'] else ''}" for r in rows},
                    used=round(max(0.0, start["balance"] - end["balance"]), 2), balance=end["balance"])


def set_up(cfg, preset):
    for _ in range(45):
        if control_path().exists() and remote("true", timeout=30).returncode == 0:
            break
        time.sleep(2)
    else:
        raise Refused("no SSH connection to the machine: see journalctl --user -u " + UNIT)
    zone_check(cfg, read(STATE, {}))
    update(lambda s: s.update(phase="installing"))
    spec = dict(revision=cfg["comfy"]["revision"], models=[cfg["models"][m] for m in preset["models"]])
    remote_ok("cat > /content/spec.json", json.dumps(spec).encode())
    remote_ok("cat > /content/remote_setup.py", Path(__file__).with_name("remote_setup.py").read_bytes())
    if preset.get("nodes"):
        send_nodes(preset["nodes"])
    remote_ok("cd /content && rm -f setup-status.json && "
              "(setsid nohup python3 remote_setup.py > setup.log 2>&1 < /dev/null &)")
    phase, began = "", time.time()
    while time.time() - began < 2400:
        time.sleep(5)
        if read(STATE, None) is None:
            raise Refused("the watcher stopped the machine during the setup")
        try:
            status = json.loads(remote("cat /content/setup-status.json", timeout=30).stdout or b"{}")
        except (subprocess.TimeoutExpired, ValueError):
            continue
        if status.get("phase") and status["phase"] != phase:
            phase = status["phase"]
            say(f"[{status['seconds']} s] {phase}")
        if status.get("error"):
            raise Refused("setup failed: " + status["error"][-600:])
        if status.get("done"):
            break
    else:
        raise Refused("the setup did not finish in 40 minutes")
    for _ in range(15):
        with contextlib.suppress(OSError, ValueError):
            if "MiniMaxH3ImageToVideo" in comfy(cfg, "/object_info/MiniMaxH3ImageToVideo"):
                return
        time.sleep(2)
    raise Refused("ComfyUI runs, but its H3 nodes do not answer on " + url_of(cfg))


def down(cfg, force, reason):
    with locked("up", wait=False):
        state = read(STATE, None)
        if not state:
            return dict(stopped=False, reason="nothing of ours is running")
        if not force:
            busy = False
            with contextlib.suppress(OSError, ValueError):
                queue = comfy(cfg, "/queue")
                busy = bool(queue["queue_running"] or queue["queue_pending"])
            if busy or len(state["leases"]) > 1:
                raise Refused(f"in use ({'generating' if busy else ', '.join(state['leases'])}); "
                              "use `release`, or --force when the user wants it stopped")
        subprocess.run(["systemctl", "--user", "kill", "--kill-whom=main", "-s", "STOP", UNIT], capture_output=True, check=False)
        try:
            return stop_machine(cfg, reason)
        finally:
            subprocess.run(["systemctl", "--user", "kill", "--kill-whom=main", "-s", "CONT", UNIT], capture_output=True, check=False)
            if read(STATE, None) is None:
                subprocess.run(["systemctl", "--user", "stop", UNIT], capture_output=True, check=False)


# ---------- the watcher ----------

KERNEL = """
import os, time
from google.colab import runtime
P = "/content/.heartbeat"
open(P, "w").write("{deadline}")
while True:
    time.sleep(20)
    try:
        end = float(open(P).read() or 0)
    except (OSError, ValueError):
        end = time.time() + 60
    if time.time() > end + 300 or time.time() - os.path.getmtime(P) > {stale}:
        runtime.unassign()
        time.sleep(60)
"""


def ours(state, seen):
    """(whether our machine is still there, how many share the costs). A notebook without a GPU costs next to nothing."""
    if seen["machines"] < 2 and not state.get("endpoint"):
        return seen["machines"] > 0, 1
    if not seen["machines"]:
        return False, 1
    try:
        rows = parse_sessions(colab("sessions"))
    except Refused:
        rows = []
    if len(rows) != seen["machines"]:  # an empty list is also what a failed request prints
        return True, seen["machines"]
    return any(r["endpoint"] == state.get("endpoint") for r in rows), max(1, sum(r["hardware"] != "CPU" for r in rows))


def watch(cfg):
    """Runs as a user service while a machine is up: connection, balance, idle time, deadline.

    A cell in the machine's kernel does the last resort: it releases the machine when no heartbeat came for
    half an hour (this computer is off or offline) or its time is well over.
    """
    budget, ssh, cell = cfg["budget"], None, None
    next_beat = next_usage = 0.0
    running = (None, 0.0)  # the job seen last, and since when
    session = cfg["machine"]["session"]
    while True:
        state = read(STATE, None)
        if state is None:
            break
        now = time.time()
        if ssh is None or ssh.poll() is not None:
            control_path().unlink(missing_ok=True)
            ssh = subprocess.Popen(master_command(cfg), stdin=subprocess.DEVNULL)
        if cell is None:
            code = KERNEL.format(deadline=state["deadline"] or "inf", stale=HEARTBEAT_STALE)
            cell = subprocess.Popen([colab_path(), "exec", "-s", session, "--timeout", "0"],
                                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
            cell.stdin.write(code)
            cell.stdin.close()
        if now >= next_beat:
            with contextlib.suppress(subprocess.TimeoutExpired):
                remote(f"echo {state['deadline'] or 'inf'} > /content/.heartbeat", timeout=20)
            next_beat = now + 60
        if now >= next_usage:
            next_usage = now + USAGE_PAUSE
            try:
                seen = usage()
            except Refused as e:
                say(str(e))
                next_usage = now + USAGE_RETRY
            else:
                there, share = ours(state, seen)  # Colab only tells the sum of all machines
                state = update(lambda s: s.update(
                    used=s.get("used", 0.0) + max(0.0, s["balance"] - seen["balance"]) / share, balance=seen["balance"],
                    rate=round(seen["rate"] / share, 2), spent_today=seen["spent_today"], usage_at=time.time())) or state
                if state["phase"] != "allocating" and not there:  # Google took it back
                    with locked("state"):
                        (DATA / STATE).unlink(missing_ok=True)
                    event("Colab 机器被 Google 收回了，没保存的文件已丢失。需要的话重新启动。", urgent=True)
                    break
                tell_once(state, "balance", seen["balance"] <= budget["warn_balance"],
                          f"Colab 余量只剩 {seen['balance']:.0f} 个单元，到 {budget['stop_balance']} 个会自动关机。")
        if state["phase"] == "ready":
            with contextlib.suppress(OSError, ValueError, KeyError):
                queue = comfy(cfg, "/queue", timeout=10)
                if queue["queue_running"] or queue["queue_pending"]:
                    state = update(lambda s: s.update(last_busy=time.time())) or state
                for job in queue["queue_running"]:
                    if job[1] != running[0]:
                        running = (job[1], now)
                    tell_once(state, f"long{job[1]}", now - running[1] > LONG_JOB,
                              "Colab 上同一个任务已经跑了两个多小时，可能卡住了。它不算空闲，会一直扣单元；不要了就让我关机。")
                save_finished(cfg, state)
            if state["deadline"]:
                minutes = (state["deadline"] - now) / 60
                tell_once(state, f"deadline{state['deadline']:.0f}", 0 < minutes < 15,
                          f"Colab 还有 {minutes:.0f} 分钟到时，会自动关机；要继续用请延长。")
        if why := must_stop(state, now, budget):
            try:
                stop_machine(cfg, STOP_WORDS(why))
                break
            except Refused as e:
                say(str(e))
                time.sleep(60)
        time.sleep(15)
    for process in (ssh, cell):
        if process and process.poll() is None:
            process.terminate()


def STOP_WORDS(why):
    for start, words in (("balance", "余量到了停机线"), ("it costs", "每小时扣费超过上限"), ("idle", "闲置太久"),
                         ("its time", "到了约定时间"), ("the balance could", "读不到余量，无法监控费用"),
                         ("the setup", "安装超时")):
        if why.startswith(start):
            return words
    return why


def tell_once(state, key, when, text):
    if when and key not in state.get("warned", []):
        update(lambda s: s["warned"].append(key))
        event(text, urgent=True)


# ---------- looking ----------

def starting(state):
    """Whether a process is bringing this machine up now; one that died leaves the lock free."""
    if state["phase"] == "ready":
        return False
    try:
        with locked("up", wait=False):
            return False
    except Refused:
        return True


def describe(cfg):
    state = read(STATE, None)
    if not state:
        return dict(running=False)
    now = time.time()
    return dict(running=True, ready=state["phase"] == "ready", starting=starting(state), phase=state["phase"], url=url_of(cfg),
                preset=state["preset"], gpu=state["gpu"], region=state["region"], users=sorted(state["leases"]),
                minutes_up=round((now - state["started"]) / 60), minutes_left=state["deadline"] and round((state["deadline"] - now) / 60),
                idle_minutes=round((now - state["last_busy"]) / 60), idle_limit=state["idle_limit"], balance=state["balance"], rate=state["rate"],
                used=round(state.get("used", 0.0), 1),
                spent_today=state["spent_today"], watched=unit_active(), outputs=str(outputs_folder(cfg, state)))


def look_after(cfg):
    """Is there a machine, and does somebody watch it?"""
    state = read(STATE, None)
    if not state:
        return False
    if state["phase"] != "ready":
        # The lock is free only when nobody is starting it: a start that died left this behind.
        with contextlib.suppress(Refused), locked("up", wait=False):
            if (read(STATE, None) or {}).get("phase") not in (None, "ready"):
                stop_machine(cfg, "启动中断后留下的机器")
                subprocess.run(["systemctl", "--user", "stop", UNIT], capture_output=True, check=False)
    elif not unit_active():
        start_watch()
        event("Colab 的监控进程停过，已重新启动。")
    return True


def check(cfg):
    """For a routine. The watcher does the work while a machine runs; this makes sure it lives. Returns what is new."""
    memory = read("check.json", {})
    if not look_after(cfg):
        try:
            now = usage()
            memory["failures"] = 0
            if now["machines"] and memory.get("unknown") != now["machines"]:
                event(f"Colab 上有 {now['machines']} 台不是网关启动的机器在运行，每小时扣 {now['rate']:.1f} 个单元。",
                      urgent=True)
            memory["unknown"] = now["machines"]
            low = now["balance"] <= cfg["budget"]["warn_balance"]
            if low and not memory.get("low"):
                event(f"Colab 余量只剩 {now['balance']:.0f} 个单元。")
            memory["low"] = low
        except Refused as e:
            memory["failures"] = memory.get("failures", 0) + 1
            if memory["failures"] == 6:
                event(f"Colab 余量连续 6 次读不到：{e}")
        write("check.json", memory)
    with locked("events"):
        rows = read("events.json", [])
        new = [r["text"] for r in rows if not r["told"]]
        if new:
            write("events.json", [dict(r, told=True) for r in rows])
    return new


# ---------- command line ----------

def positive(text):
    value = float(text)
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError("has to be more than 0")
    return value


def limits(p):
    """How long this one machine may run, and which it may be."""
    p.add_argument("--take", action="store_true", help="also a machine that runs already; whatever is on it is deleted in the end")
    p.add_argument("--hours", type=positive, help="stop this long after it was taken over, also in the middle of a job; without it there is no time limit")
    p.add_argument("--idle", type=positive, metavar="MINUTES", help="stop after this long without a job (default: idle_minutes)")


def arguments(sub):
    """The commands, added to the ones of `h3-gateway colab`."""
    def add(name, **kw):
        p = sub.add_parser(name, **kw)
        p.add_argument("--json", action="store_true")
        return p
    add("setup", help="what is still missing before Colab can be used; starts nothing")
    add("usage", help="balance, units per hour, machines")
    add("status", help="what runs, until when, what it used")
    add("check", help="for a routine: prints only what is new")
    add("watch", help="what the user service runs while a machine is up")
    add("tidy", help="clean up after a start that died, and make sure a running machine is watched")
    p = add("up", help="take over the machine the user connects on Colab's page, or join the one that runs")
    p.add_argument("--who", required=True, help="who uses it: a person, program or project")
    p.add_argument("--preset", default="fl2va"), p.add_argument("--gpu", help="with --ask: one, or several in order: L4,A100 (default: all of `gpus`)")
    limits(p)
    p.add_argument("--wait", type=float, default=30, metavar="MINUTES", help="how long to wait for the machine the user connects")
    p.add_argument("--ask", action="store_true", help="ask Colab for a machine instead, once; only when the user wants that")
    p.add_argument("--approved", action="store_true", help="with --ask: only for a card the user approved for this start")
    p = add("probe", help="which GPUs are free now; asks for each and gives it back")
    p.add_argument("--gpus", required=True, help="like T4,L4; each is a real request, so not again and again")
    p = add("extend", help="change the limits of the running machine; without any option, no time limit")
    p.add_argument("--hours", type=positive, help="end so many hours from now, sooner or later than before")
    p.add_argument("--idle", type=positive, metavar="MINUTES", help="stop after this long without a job; leaves the time limit as it is")
    p = add("release", help="done with it; it stops when idle")
    p.add_argument("--who", required=True)
    p = add("bring", help="copy a folder of ComfyUI's results here, much faster than through ComfyUI's own address")
    p.add_argument("folder", help="inside ComfyUI's output folder"), p.add_argument("out", type=Path, help="folder on this computer")
    p = add("down", help="save the results and stop it now")
    p.add_argument("--force", action="store_true"), p.add_argument("--reason", default="按要求关机")
    p = add("generate", help="one clip from a prompt and pictures, on the running machine")
    p.add_argument("--prompt", required=True), p.add_argument("--out", type=Path, required=True)
    p.add_argument("--seconds", type=float, default=5), p.add_argument("--width", type=int, default=960)
    p.add_argument("--height", type=int, default=544), p.add_argument("--seed", type=int)
    p.add_argument("--first"), p.add_argument("--last"), p.add_argument("--steps", type=int)
    p.add_argument("--no-turbo", action="store_true"), p.add_argument("--wait", type=float, default=40)
    p = add("run", help="any ComfyUI graph in API format, on the running machine")
    p.add_argument("--graph", type=Path, required=True), p.add_argument("--out", type=Path, required=True)
    p.add_argument("--first"), p.add_argument("--last")  # for graphs with a `cond` node, as h3_graph makes them
    p.add_argument("--prompt-id", help="a UUID; asked again with the same one, it only waits")
    p.add_argument("--wait", type=float, default=60)


def main(whole, args):
    """`whole` is the gateway's settings. Exits with 2 on a refusal."""
    global DATA, SETTINGS
    DATA, SETTINGS = whole["data"] / "colab", whole["path"]
    try:
        obey(settings(whole), args)
    except Refused as problem:
        print(problem, file=sys.stderr)
        sys.exit(2)


def set_up_account(cfg):
    """The steps before a first start. Signing in is the user's own, in their terminal."""
    balance = usage()["balance"]
    key_of(cfg)
    low = balance <= cfg["budget"]["stop_balance"]
    return dict(signed_in=True, balance=balance, stops_at=cfg["budget"]["stop_balance"], cards=cfg["machine"]["gpus"],
                ready=not low)


def obey(cfg, args):
    if args.action in ("up", "probe"):
        signal.signal(signal.SIGTERM, signal.default_int_handler)  # give the machine back, as with Ctrl-C

    if args.action == "watch":
        return watch(cfg)
    if args.action == "check":
        for line in check(cfg):
            print(line)
        return None
    if args.action == "setup":
        result = set_up_account(cfg)
    elif args.action == "usage":
        result = usage()
    elif args.action == "tidy":
        result = dict(running=look_after(cfg) and read(STATE, None) is not None)
    elif args.action == "status":
        result = describe(cfg)
    elif args.action == "up":
        result = up(cfg, args)
    elif args.action == "probe":
        result = probe(cfg, [g.strip().upper() for g in args.gpus.split(",")])
    elif args.action == "down":
        result = down(cfg, args.force, args.reason)
    elif args.action == "bring":
        result = bring(cfg, args.folder, args.out.expanduser().resolve())
    elif args.action == "release":
        state = update(lambda s: s["leases"].pop(args.who, None))
        result = describe(cfg) if state else dict(running=False)
    elif args.action == "extend":
        result = extend(cfg, args)
    else:
        state = read(STATE, None)
        if not state or state["phase"] != "ready":
            raise Refused("no machine is ready; start one with `up`")
        if args.action == "run":
            graph = json.loads(args.graph.read_text(encoding="utf-8"))
            for key, name in (("first_frame", args.first), ("last_frame", args.last)):
                if name:
                    graph[key] = dict(class_type="LoadImage", inputs=dict(image=upload(cfg, name)))
                    graph["cond"]["inputs"][key] = [key, 0]
        else:
            if state["preset"] != "fl2va":
                raise Refused("generate needs the preset fl2va; send your own graph with `run`")
            turbo = not args.no_turbo
            seed = args.seed if args.seed is not None else uuid.uuid4().int % 2**32
            graph = h3_graph(args.prompt, args.width // 32 * 32, args.height // 32 * 32, frames(args.seconds), seed,
                             turbo, args.steps or (8 if turbo else 20),
                             args.first and upload(cfg, args.first), args.last and upload(cfg, args.last))
        if "clip" in graph and graph["clip"]["inputs"].get("clip_name") == "":
            graph["clip"]["inputs"]["clip_name"] = next(
                Path(cfg["models"][m]["file"]).name for m in cfg["presets"]["fl2va"]["models"] if m.startswith("text"))
        result = submit(cfg, graph, args.out.expanduser().resolve(), args.wait, getattr(args, "prompt_id", None))
    show(result, args.json)
    return None


def extend(cfg, args):
    state = read(STATE, None)
    if not state:
        raise Refused("nothing is running")
    change = dict(idle_limit=args.idle) if args.idle else {}
    if args.hours or not args.idle:
        end = args.hours and time.time() + args.hours * 3600
        sooner = end and (not state["deadline"] or end < state["deadline"])
        if not sooner and (why := refuse_start(usage(), state["gpu"], args.hours, cfg["budget"])):
            raise Refused("not extended: " + why)
        change["deadline"] = end
    update(lambda s: s.update(change))
    return describe(cfg)


def show(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for key, value in result.items():
            print(f"{key}: {', '.join(value) if isinstance(value, list) else value}")

