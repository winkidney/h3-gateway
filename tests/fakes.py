"""A gateway with a made-up tela, Colab, Mac and card. Run as a script it is the real `serve` with them."""

import hashlib
import json
import sys
from pathlib import Path
from unittest import mock

from h3_gateway import cli, config, files
from h3_gateway.backends import colab, local, ssh
from h3_gateway.engines.tela import Tela

# Waits for the file `go`, notes that it ran, and writes a video or fails with the text in `fail`.
TELA = """#!/usr/bin/env python3
import sys, time
from pathlib import Path
top, out = Path(__file__).resolve().parents[1], Path(sys.argv[sys.argv.index("-o") + 1])
with open(top / "runs", "a") as f: f.write(str(out) + "\\n")
while not (top / "go").exists() and top.exists(): time.sleep(.05)  # a test that ended leaves no unit behind
if (top / "fail").exists():
    print((top / "fail").read_text()); sys.exit(3)
out.write_bytes(b"local video")
"""

# Keeps its machine in state.json. fail.json: command -> list of reasons, used up one by one.
COLABCTL = """
import json, sys
from pathlib import Path
home = Path(__file__).resolve().parent
args = sys.argv[1:]
def read(name, default):
    return json.loads((home / name).read_text()) if (home / name).exists() else default
with open(home / "calls", "a") as f: f.write(json.dumps(args) + "\\n")
if args[0] == "up" and (home / "slow").exists():
    import time
    (home / "state.json").write_text(json.dumps(dict(running=True, ready=False, phase="installing", preset="fl2va", gpu="T4", used=0, starting=True)))
    while (home / "slow").exists(): time.sleep(.05)
    print("connecting", file=sys.stderr, flush=True); print("x", flush=True)
    (home / "watched").touch()
fail = read("fail.json", {})
if fail.get(args[0]):
    why = fail[args[0]].pop(0)
    (home / "fail.json").write_text(json.dumps(fail))
    if why:
        if "was stopped" in why: (home / "state.json").unlink(missing_ok=True)
        print(why, file=sys.stderr); sys.exit(2)
if args[0] == "usage": out = dict(balance=read("balance.json", 900))
elif args[0] == "status": out = read("state.json", dict(running=False))
elif args[0] == "tidy" and (home / "state.json").exists():
    out = read("state.json", {}) | dict(watched=True)
    if out["ready"]: (home / "state.json").write_text(json.dumps(out))
    elif not out.get("starting"): (home / "state.json").unlink()
elif args[0] == "up":
    out = dict(running=True, ready=True, phase="ready", preset="fl2va", gpu=args[args.index("--gpu") + 1].split(",")[-1], used=0, watched=True)
    (home / "state.json").write_text(json.dumps(out))
elif args[0] == "run":
    folder = Path(args[args.index("--out") + 1]); folder.mkdir()
    (folder / "x.mp4").write_bytes(b"colab video"); out = dict(files=[str(folder / "x.mp4")])
else: out = {}
print(json.dumps(out))
"""


# A Mac: `ssh` runs the command here, in the home folder mac/home. The file `offline` breaks the connection; `cut` does
# it once, after the command was carried out. `mac/facts.json` changes what the Mac tells.
SSH = """#!{python}
import json, os, subprocess, sys
from pathlib import Path
top = Path("{top}")
with open(top / "asked", "a") as f: f.write(json.dumps(sys.argv[1:]) + "\\n")
def away():
    print("ssh: connect to host mac port 22: Host is down", file=sys.stderr); sys.exit(255)
if (top / "offline").exists(): away()
if (top / "noise").exists(): print("hello from .zshenv", flush=True)
env = os.environ | dict(HOME=str(top / "home"), PATH=str(top / "bin") + ":" + os.environ["PATH"])
code = subprocess.run(["/bin/sh", "-c", sys.argv[-1]], env=env, cwd=top / "home").returncode
if (top / "cut").exists() and "mac start" in sys.argv[-1]: (top / "cut").unlink(); away()
sys.exit(code)
"""
TELLS = dict(sysctl='case "$2" in hw.memsize) echo 34359738368;; hw.model) echo Mac14,6;; *) echo Apple M2 Max;; esac',
             memory_pressure='echo "System-wide memory free percentage: $(cat "{top}/free" 2>/dev/null || echo 80)%"',
             pmset='echo "Now drawing from \'$(cat "{top}/power" 2>/dev/null || echo AC) Power\'"',
             uname='echo Darwin arm64', sw_vers='echo 15.6', caffeinate='shift; exec "$@"')
GENERATE = """
import os, sys, time
from pathlib import Path
top = Path("{top}")
out = Path(next(a for a in sys.argv if a.startswith("--output="))[9:])
with open(top / "runs", "a") as f: f.write(str(out) + "\\n")
while not (top / "go").exists() and top.exists(): time.sleep(.05)
if (top / "fail").exists(): print((top / "fail").read_text()); sys.exit(1)
out.write_bytes(b"mac video")
"""


def mac(cfg, folder):
    """The Mac as `ssh install` leaves it, with a made-up engine and no weights. Returns its folder of switches."""
    top = Path(folder) / "mac"
    (top / "bin").mkdir(parents=True), (Path(folder) / "bin").mkdir(exist_ok=True)
    program = Path(folder) / "bin/ssh"
    program.write_text(SSH.replace("{python}", sys.executable).replace("{top}", str(top)))
    program.chmod(0o755)
    for name, script in TELLS.items():
        (top / "bin" / name).write_text("#!/bin/sh\n" + script.replace("{top}", str(top)) + "\n")
        (top / "bin" / name).chmod(0o755)
    there = top / "home/h3-gateway"
    for name in ("venv/bin", "engine/scripts", "tasks", "bin", "tools/h3_gateway"):
        (there / name).mkdir(parents=True)
    (there / "venv/bin/python").symlink_to(sys.executable)
    (there / "engine/scripts/generate.py").write_text(GENERATE.replace("{top}", str(top)))
    for name, data in ssh.tools().items():
        (there / "tools/h3_gateway" / name).write_bytes(data)
    (there / "tools/version").write_text(ssh.version())
    files.write(there / "setup.json", dict(done=True, error=None))
    files.write(there / "installed.json", [])
    files.write(cfg["data"] / "ssh.json", dict(host="mac", folder="h3-gateway"))
    return top


def setting(folder, port=0, **change):
    """A config file and everything it names, under `folder`."""
    folder = Path(folder)
    (folder / "colab").mkdir(parents=True)
    (folder / "colab/control.py").write_text(COLABCTL)
    (folder / "config.toml").write_text(f'[server]\nport = {port}\n[local]\nenabled = true\nreuse = []\n[colab]\nenabled = true\n'
                                        f'key = "{folder}/key"\n')
    cfg = config.load(folder / "config.toml")
    for part, rows in change.items():
        cfg[part] = cfg[part] | rows if isinstance(rows, dict) else rows
    return cfg


def install(cfg):
    """The made-up engine and weights, as `install` would leave them."""
    tela = Tela(cfg)
    (tela.root / "bin").mkdir(parents=True)
    (tela.root / "bin/tela").write_text(TELA)
    (tela.root / "bin/tela").chmod(0o755)
    files.write(tela.root / "installed.json", dict(sha256=tela.lock["sha256"]))
    for item in weights(tela).values():
        tela.own(item).parent.mkdir(parents=True, exist_ok=True)
        tela.own(item).write_bytes(Path(item["file"]).name.encode())
        tela.find(item, check=True)
    return tela.root


def weights(tela):
    for item in tela.models.values():
        name = Path(item["file"]).name.encode()
        item.update(size=len(name), sha256=hashlib.sha256(name).hexdigest())
    return tela.models


def patched():
    """No NVIDIA card needed, and the small made-up weights are the pinned ones."""
    real = Tela.__init__

    def init(self, cfg):
        real(self, cfg)
        weights(self)
    return [mock.patch.object(Tela, "__init__", init), mock.patch.object(Tela, "problem", lambda self: None),
            mock.patch.object(local, "WINDOW", 0),
            mock.patch.object(colab, "command", lambda cfg: [sys.executable, str(cfg["path"].parent / "colab/control.py")])]


if __name__ == "__main__":
    for patch in patched():
        patch.start()
    local.Local.__init__.__defaults__ = (lambda: (9000, 0), lambda: 30000)
    print(json.dumps("up"), flush=True)
    cli.main(["--config", sys.argv[1], "serve"])
