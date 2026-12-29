"""A gateway with a made-up tela, colabctl.py and card. Run as a script it is the real `serve` with them."""

import hashlib
import json
import sys
from pathlib import Path
from unittest import mock

from h3_gateway import cli, config, files
from h3_gateway.backends import local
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
home = Path(__file__).resolve().parents[1]
args = sys.argv[3:]
def read(name, default):
    return json.loads((home / name).read_text()) if (home / name).exists() else default
with open(home / "calls", "a") as f: f.write(json.dumps(args) + "\\n")
if args[0] == "up" and (home / "slow").exists():
    import time
    (home / "state.json").write_text(json.dumps(dict(running=True, ready=False, phase="installing", preset="fl2va", gpu="T4", used=0)))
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
elif args[0] == "up":
    out = dict(running=True, ready=True, phase="ready", preset="fl2va", gpu=args[args.index("--gpu") + 1].split(",")[-1], used=0)
    (home / "state.json").write_text(json.dumps(out))
elif args[0] == "run":
    folder = Path(args[args.index("--out") + 1]); folder.mkdir()
    (folder / "x.mp4").write_bytes(b"colab video"); out = dict(files=[str(folder / "x.mp4")])
else: out = {}
print(json.dumps(out))
"""


def setting(folder, port=0, **change):
    """A config file and everything it names, under `folder`."""
    folder = Path(folder)
    (folder / "colab/tools").mkdir(parents=True)
    (folder / "colab/tools/colabctl.py").write_text(COLABCTL)
    (folder / "colab/config.toml").write_text('[budget]\nstop_balance = 50\n[machine]\noutputs = "raw/outputs"\n')
    (folder / "key").write_text("h3-test-key-0123456789")
    (folder / "config.toml").write_text(
        f'[server]\nport = {port}\ndata = "var"\ntoken_file = "{folder}/key"\n[local]\nreuse = []\n'
        f'[colab]\nenabled = true\ntool = "{folder}/colab/tools/colabctl.py"\n')
    cfg = config.load(folder / "config.toml")
    for part, rows in change.items():
        cfg[part] = cfg[part] | rows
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
            mock.patch.object(local, "WINDOW", 0)]


if __name__ == "__main__":
    for patch in patched():
        patch.start()
    local.Local.__init__.__defaults__ = (lambda: (9000, 0), lambda: 30000)
    print(json.dumps("up"), flush=True)
    cli.main(["--config", sys.argv[1], "serve"])
