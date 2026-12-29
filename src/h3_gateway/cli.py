"""h3-gateway: MiniMax H3 for local programs, on this computer's card or a Colab machine."""

import argparse
import contextlib
import datetime as dt
import fcntl
import os
import secrets
import shutil
import signal
import sys
import threading
from pathlib import Path

from . import api, config, fetch
from .backends.base import Failed
from .backends.colab import Colab
from .backends.local import Local
from .engines.tela import FOLDERS, Tela
from .scheduler import Scheduler
from .tasks import Tasks


def say(text):
    print(text, flush=True)


@contextlib.contextmanager
def alone(cfg):
    """One gateway, install or uninstall at a time in a data folder: two would start the same clip twice."""
    cfg["data"].mkdir(parents=True, exist_ok=True)
    with open(cfg["data"] / "lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"another h3-gateway works in {cfg['data']}") from None
        yield


def token(cfg):
    """The key callers send: a shared one that is only read, or our own."""
    if shared := cfg["server"]["token_file"]:
        try:
            text = Path(shared).expanduser().read_text(encoding="utf-8").strip()
        except OSError as e:
            raise SystemExit(f"server.token_file cannot be read: {e}") from None
        if len(text) < 16:
            raise SystemExit("server.token_file holds no usable key")
        return text
    path = cfg["data"] / "api-token"
    if not path.exists():
        cfg["data"].mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            stream.write("h3-" + secrets.token_urlsafe(32))
    return path.read_text(encoding="utf-8").strip()


def show_plan(cfg, tela):
    if why := tela.problem():
        raise SystemExit(f"this computer cannot make clips: {why}")
    print("Reading weights that were not checked before; this can take minutes …", file=sys.stderr)
    rows = tela.plan()
    for what, where, size in rows:
        say(f"{'download' if size else 'use     '}  {what:<14} {f'{size / 1e9:5.2f} GB' if size else '        '}  {where}")
    say(f"\nTo download: {sum(r[2] for r in rows) / 1e9:.1f} GB, all under {cfg['data']}.")
    say("No sudo, no service, no change to other folders. `uninstall` removes it again.")
    return any(r[2] for r in rows)


def sure(yes):
    if not yes and input("Go on? [y/N] ").strip().lower() != "y":
        raise SystemExit("nothing was changed")


def install(cfg, yes):
    tela = Tela(cfg)
    if show_plan(cfg, tela):
        sure(yes)
        tela.install(say)
    say("ready")


def uninstall(cfg, yes):
    """Only folders that `install` noted as its own. Weights that were reused lie elsewhere and stay."""
    if Tasks(cfg["data"] / "tasks").having("running"):
        raise SystemExit("a clip is still being made; start the gateway again and let it finish first")
    here = [p for p in (cfg["data"] / name for name in Tela(cfg).folders() if name in FOLDERS) if p.exists()]
    if not here:
        return say("nothing is installed")
    for path in here:
        say(f"delete  {path}")
    say("Tasks, videos and the key stay.")
    sure(yes)
    for path in here:
        shutil.rmtree(path)
    (cfg["data"] / "installed.json").unlink()


def serve(cfg):
    key = token(cfg)
    tasks, local, colab = Tasks(cfg["data"] / "tasks"), Local(cfg), Colab(cfg)
    if not local.trouble and local.tela.engine_ready() and not local.usable():
        # Weights that lie here unread, after a change of `model` for one, must not send every clip to Colab.
        # Before the port opens: a caller is refused at once instead of waiting for minutes.
        say("reading weights that were not checked before …")
        local.tela.plan()
    try:
        # The port first: when it is taken, no clip has been touched.
        made = api.server(cfg["server"]["port"], tasks, None, key)
    except OSError as e:
        raise SystemExit(f"port {cfg['server']['port']}: {e}") from None
    made.scheduler = Scheduler(cfg, tasks, local, colab)
    threading.Thread(target=made.scheduler.forever, daemon=True).start()
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    here = "ready" if local.usable() else local.trouble or "not installed, see `plan`"
    say(f"H3 on http://127.0.0.1:{made.server_port}; this computer: {here}; Colab: {'on' if colab.usable() else 'off'}")
    try:
        made.serve_forever()
    except KeyboardInterrupt:
        say("stopped; tasks go on at the next start")


def status(cfg):
    local, colab = Local(cfg), Colab(cfg)
    say("this computer: " + (f"ready, {local.key}" if local.usable() else local.trouble or "not installed; see `plan`"))
    if colab.usable():
        try:
            state = colab.machine()
            say("Colab: " + (f"{state['gpu']}, {state['phase']}, used {state['used']} units" if state else "off"))
        except Failed as e:
            say(f"Colab: {e}")
    for task in sorted(Tasks(cfg["data"] / "tasks").rows.values(), key=lambda t: t["created"])[-20:]:
        when = dt.datetime.fromtimestamp(task["created"]).strftime("%m-%d %H:%M")
        took = f", {(task['updated'] - task['started']) / 60:.1f} min" if task["started"] and task["status"] == "succeeded" else ""
        say(f"{when} {task['id']} {task['status']}" + (f" on {task['key']}" if task.get("key") and task["backend"] else "")
            + f", {task['width']}x{task['height']}, {task['seconds']} s{took}" + (f": {task['error']}" if task["error"] else ""))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="h3-gateway", description=__doc__)
    parser.add_argument("--config", help="settings file (default: config.toml of the project, or $H3_GATEWAY_CONFIG)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan", help="what `install` would download and use")
    sub.add_parser("serve", help="answer on 127.0.0.1")
    sub.add_parser("status", help="machines and the last tasks")
    sub.add_parser("token", help="print the key a program has to send")
    for name, about in (("install", "download the engine and the missing weights"), ("uninstall", "delete what `install` downloaded")):
        sub.add_parser(name, help=about).add_argument("--yes", action="store_true", help="do not ask")
    args = parser.parse_args(argv)
    cfg = config.load(args.config)
    try:
        if args.command == "plan":
            show_plan(cfg, Tela(cfg))
        elif args.command == "status":
            status(cfg)
        elif args.command == "token":
            say(token(cfg))
        else:
            with alone(cfg):
                serve(cfg) if args.command == "serve" else (install if args.command == "install" else uninstall)(cfg, args.yes)
    except fetch.FetchFailed as e:
        raise SystemExit(str(e)) from None
