"""`h3-gateway ssh plan | install | status | uninstall`: MiniMax H3 on a Mac, all in one folder there. No sudo, no
Homebrew, no service, no open port."""

import shlex
import time

from . import fetch, files
from .backends.base import Failed
from .backends.ssh import Away, Ssh, lock, pack, tools

NOTE = "installed.json"
MEMORY = 24  # GB, the smallest Mac the engine was measured on
LICENSE = "https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/LICENSE"

LOOK = """
echo "system=$(uname -sm)"
echo "macos=$(sw_vers -productVersion)"
echo "model=$(sysctl -n hw.model)"
echo "chip=$(sysctl -n machdep.cpu.brand_string)"
echo "memory=$(sysctl -n hw.memsize)"
echo "free=$(df -Pk "$HOME" | tail -1 | awk '{print $4}')"
cd "$HOME"/{folder} 2>/dev/null || exit 0
echo "there=1"
[ -f {note} ] && echo "ours=1"
[ -d models ] && echo "have=$(du -sk models | awk '{print $1}')"
[ -d models/text-encoder-4bit ] && echo "encoder=1"
exit 0
"""

# Everything but the weights. Each part is skipped when it is there already.
BASE = """set -eu
cd "$HOME"/{folder}
mkdir -p bin tasks models cache
if [ -f incoming/uv.tar.gz ]; then
  tar xzf incoming/uv.tar.gz -C bin --strip-components 1
  echo {uv} > bin/uv.version
fi
if [ -f incoming/engine.tar.gz ]; then
  rm -rf engine engine.part && mkdir engine.part
  tar xzf incoming/engine.tar.gz -C engine.part --strip-components 1
  echo {engine} > engine.part/.commit
  mv engine.part engine
fi
rm -rf tools && mv incoming/tools tools
rm -rf incoming
export UV_PYTHON_INSTALL_DIR="$PWD/python" UV_CACHE_DIR="$PWD/cache/uv" UV_NO_CONFIG=1 UV_PYTHON_PREFERENCE=only-managed
if ! venv/bin/python -c 'import sys; sys.exit(sys.version.split()[0] != "{python}")' 2>/dev/null; then
  for mirror in {mirrors}; do
    UV_PYTHON_INSTALL_MIRROR="$mirror" bin/uv python install -q --no-bin {python} && break
  done
  rm -rf venv && bin/uv venv -q --python {python} venv
fi
for index in https://pypi.tuna.tsinghua.edu.cn/simple https://pypi.org/simple; do
  VIRTUAL_ENV="$PWD/venv" bin/uv pip sync -q --require-hashes --index-url "$index" tools/h3_gateway/mac-requirements.txt && synced=1 && break
done
[ -n "${synced:-}" ]
rm -rf cache/uv
venv/bin/python -c 'import mlx.core as mx; mx.eval(mx.ones((8, 8)) @ mx.ones((8, 8))); print("GPU:", mx.device_info()["device_name"])'
"""

def fill(text, **values):
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def look(mac):
    text = mac.shell(fill(LOOK, folder=mac.cfg["folder"], note=NOTE), timeout=60).decode()
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def problem(seen, folder):
    """Why nothing can be installed there, or None."""
    if seen.get("system") != "Darwin arm64":
        return f"only Macs with Apple silicon are supported, not {seen.get('system')}"
    if int(seen["macos"].split(".")[0]) < 14:
        return f"macOS 14 or later is needed; it has {seen['macos']}"
    if int(seen["memory"]) < MEMORY * 1024**3:
        return f"{MEMORY} GB of memory is needed; it has {int(seen['memory']) / 1024**3:.0f} GB"
    if seen.get("there") and not seen.get("ours"):
        return f"~/{folder} is there already and not ours; choose another ssh.folder"
    return None


def plan(cfg, say):
    """Shows what would happen. Returns what the Mac told."""
    if not cfg["ssh"]["host"]:
        raise SystemExit(f"name the Mac first: host = \"…\" under [ssh] in {cfg['path']}")
    mac, pins = Ssh(cfg), lock()
    seen = look(mac)
    say(f"{cfg['ssh']['host']}: {seen.get('model')}, {seen.get('chip')}, {int(seen.get('memory', 0)) / 1024**3:.0f} GB of memory, "
        f"macOS {seen.get('macos')}, {int(seen.get('free', 0)) / 1e6:.0f} GB free")
    if why := problem(seen, cfg["ssh"]["folder"]):
        raise SystemExit(why)
    all_of_it = sum(r["size"] for r in pins["files"])
    kept = sum(r["size"] for r in pins["files"] if not r.get("until"))
    say(f"Everything goes into ~/{cfg['ssh']['folder']} there; no sudo, no Homebrew, no service, no open port:")
    say(f"  uv {pins['uv']['version']}, Python {pins['python']}, MLX and ffmpeg          about 0.7 GB")
    say(f"  minimax-h3-mac {pins['engine']['version']} ({pins['engine']['commit'][:8]}), the engine   about 0.1 GB")
    say(f"  MiniMax H3 int8 for MLX, its encoders, VAEs and 8-step LoRA: {all_of_it / 1e9:.0f} GB to download, "
        f"about {kept / 1e9 + 12:.0f} GB after the text encoder was converted to 4 bits")
    if seen.get("have"):
        say(f"  ({int(seen['have']) / 1e6:.0f} GB of weights are there already)")
    say("Sources: ModelScope, then hf-mirror, then Hugging Face; every file is checked by SHA-256.")
    return seen


def install(cfg, yes, accept, say=print):
    plan(cfg, say)
    say(f"\nThe weights are under the MiniMax H3 Community License: {LICENSE}\n"
        "It does not cover the US, the EU, the UK and South Korea, and published clips have to be marked as made by AI.")
    if not accept and (yes or input("Do you accept it? [y/N] ").strip().lower() != "y"):
        raise SystemExit("nothing was changed; the licence has to be accepted, here or with --accept-license")
    if not yes and input("Install now? [y/N] ").strip().lower() != "y":
        raise SystemExit("nothing was changed")
    mac, pins, folder = Ssh(cfg), lock(), cfg["ssh"]["folder"]
    # The folder and the note that it is ours are made in one step: `uninstall` deletes nothing without the note.
    mac.shell(fill('cd "$HOME" && if [ ! -d {folder} ]; then rm -rf .{folder}.new && mkdir .{folder}.new && echo "[]" > .{folder}.new/{note} '
                   '&& mv .{folder}.new {folder}; fi && [ -f {folder}/{note} ]', folder=folder, note=NOTE))
    if busy := look_busy(mac):
        raise SystemExit(f"it makes a clip now ({busy}); try again when it is done")
    # From here on it takes no clip; one that was started in this very moment counts as well.
    mac.shell(f'cd "$HOME"/{folder}; [ ! -f setup.json ] || mv setup.json setup.old')
    if busy := look_busy(mac):
        mac.shell(f'cd "$HOME"/{folder}; [ ! -f setup.old ] || mv setup.old setup.json')
        raise SystemExit(f"it makes a clip now ({busy}); try again when it is done")
    halt(mac)
    marks = mac.shell(f'cd "$HOME"/{folder}; cat bin/uv.version engine/.commit 2>/dev/null; true').decode().split()
    rows = {f"incoming/tools/h3_gateway/{name}": data for name, data in tools().items()} | {"incoming/tools/version": mac.version.encode()}
    for name, mark in (("uv", pins["uv"]["version"]), ("engine", pins["engine"]["commit"])):
        if mark not in marks:
            path = cfg["data"] / "downloads" / f"mac-{name}-{mark[:12]}.tar.gz"
            source = fetch.fetch(fetch.github_urls(pins[name]["url"]), path, pins[name]["size"], pins[name]["sha256"], say)
            say(f"{name}: from {source}")
            rows[f"incoming/{name}.tar.gz"] = path.read_bytes()
    say("installing Python, MLX and the engine …")
    mac.shell(f'cd "$HOME"/{folder} && rm -rf incoming && tar xf -', data=pack(rows), timeout=900)
    release = "https://github.com/astral-sh/python-build-standalone/releases/download"
    told = mac.shell(fill(BASE, folder=folder, uv=pins["uv"]["version"], engine=pins["engine"]["commit"], python=pins["python"],
                          mirrors=" ".join(shlex.quote(u) for u in fetch.github_urls(release))), timeout=1800)
    say(told.decode().strip())
    mac.shell(mac.python("begin"), timeout=60)
    follow(mac, folder, say)
    files.write(mac.note, dict(host=cfg["ssh"]["host"], folder=folder))
    say("ready" if cfg["ssh"]["enabled"] else "ready; set enabled = true under [ssh] to use it")


def halt(mac):
    """Stop a setup that still runs there; without Python there is none."""
    mac.shell(f'cd "$HOME"/{mac.cfg["folder"]}; [ ! -x venv/bin/python ] || [ ! -f tools/h3_gateway/mac.py ] || '
              "PYTHONPATH=tools venv/bin/python -m h3_gateway.mac halt", timeout=60)


def look_busy(mac):
    try:
        return ", ".join(mac.remote("state")["busy"])
    except Away:
        raise
    except Failed:
        return ""  # nothing installed yet


def follow(mac, folder, say):
    """The setup goes on by itself there; this only shows it, and can be stopped and asked for again."""
    say("The Mac downloads and converts by itself now. Ctrl-C only stops looking; `ssh install` again goes on.")
    at, away = None, 0
    while True:
        try:
            if at is None:
                at = int(mac.shell(f'wc -c < "$HOME"/{folder}/setup.log')) if away else 0
            state = mac.remote("state", timeout=40)
            text = mac.shell(f'tail -c +{at + 1} "$HOME"/{folder}/setup.log').decode(errors="replace")
            at, away = at + len(text.encode()), 0
            if text.strip():
                say(text.strip())
        except Away as e:
            away += 1
            if away == 1:
                say(f"no connection ({e}); trying again")
            time.sleep(15)
            continue
        if state["setup"]["done"]:
            return
        if state["setup"]["error"]:
            raise SystemExit("not installed: " + state["setup"]["error"])
        if not state["setting_up"]:
            raise SystemExit("the setup was stopped there; run `h3-gateway ssh install` again")
        time.sleep(5)


def status(cfg):
    """One line about the Mac."""
    mac = Ssh(cfg)
    if not cfg["ssh"]["host"]:
        return "not set up; see [ssh] in the settings"
    try:
        state = mac.state()
    except Failed as e:
        return str(e)
    if why := mac.trouble():
        return ("setting up now" if state["setting_up"] else why)
    doing = f"makes {', '.join(state['busy'])}" if state["busy"] else "ready"
    return (f"{doing}, {state['chip']}, {state['free_ram_mib'] / 1024:.0f} GB of memory and {state['free_disk'] / 1e9:.0f} GB of disk free"
            + ("" if mac.usable() else "; not used (set enabled = true under [ssh])" if not cfg["ssh"]["enabled"] else "; run `ssh install`"))


def uninstall(cfg, sure, say=print):
    mac, folder = Ssh(cfg), cfg["ssh"]["folder"]
    seen = look(mac)
    if not seen.get("ours"):
        mac.note.unlink(missing_ok=True)
        return say(f"~/{folder} is not there or not ours; nothing is deleted")
    if busy := look_busy(mac):
        raise SystemExit(f"it makes a clip now ({busy}); try again when it is done")
    say(f"delete  {cfg['ssh']['host']}:~/{folder}  (all of it, {int(seen.get('have', 0)) / 1e6:.0f} GB of weights too)")
    sure()
    mac.note.unlink(missing_ok=True)
    halt(mac)
    mac.shell(fill('cd "$HOME" && [ -f {folder}/{note} ] && rm -rf -- {folder}', folder=folder, note=NOTE), timeout=600)
    say("deleted")
