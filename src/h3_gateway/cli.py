"""h3-gateway: MiniMax H3 for local programs, on a Colab machine, a Mac over SSH, or this computer's card."""

import argparse
import contextlib
import datetime as dt
import fcntl
import io
import os
import secrets
import shutil
import signal
import sys
import threading
from pathlib import Path

from . import api, comfy_gate, config, fetch, service, ssh_setup
from .backends.base import Failed
from .backends.colab import NONE, Colab
from .backends.local import Local
from .backends.ssh import Ssh
from .colab import control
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
    """The key callers have to send, or None when none is asked for, which is the default."""
    if not cfg["server"]["auth"]:
        return None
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
    say("No sudo, no change to other folders. `local uninstall` removes it again.")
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
    tasks, local, others = Tasks(cfg["data"] / "tasks"), Local(cfg), (Colab(cfg), Ssh(cfg))
    if not local.trouble and local.tela.engine_ready() and not local.usable():
        # Weights that lie here unread, after a change of `model` for one, must not send every clip elsewhere.
        # Before the port opens: a caller is refused at once instead of waiting for minutes.
        say("reading weights that were not checked before …")
        local.tela.plan()
    try:
        # The port first: when it is taken, no clip has been touched.
        made = api.server(cfg["server"]["port"], tasks, None, key)
    except OSError as e:
        raise SystemExit(f"port {cfg['server']['port']}: {e}") from None
    gate = None
    if cfg["comfy"]["enabled"]:
        try:
            gate = comfy_gate.server(cfg)
        except OSError as e:
            raise SystemExit(f"port {cfg['comfy']['port']}: {e}") from None
        threading.Thread(target=gate.serve_forever, daemon=True).start()
    made.scheduler = Scheduler(cfg, tasks, local, *others)
    threading.Thread(target=made.scheduler.forever, daemon=True).start()
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    ready = [machine.title for machine in made.scheduler.order if machine.usable()]
    say(f"H3 on http://127.0.0.1:{made.server_port}, {'with' if key else 'without'} a key; machines in this order: {', '.join(ready) or 'none'}")
    if gate:
        say(f"ComfyUI on http://127.0.0.1:{gate.port}, from Colab only: preset {cfg['comfy']['preset']}")
    try:
        made.serve_forever()
    except KeyboardInterrupt:
        say("stopped; tasks go on at the next start")


def machines(cfg):
    """(name, what it does now) in the order in which they get clips."""
    for name in cfg["order"]:
        if name == "local":
            local = Local(cfg)
            yield local.title, f"ready, {local.key}" if local.usable() else local.trouble or "not installed; see `local plan`"
        elif name == "ssh":
            yield "the Mac", ssh_setup.status(cfg)
        elif not cfg["colab"]["enabled"]:
            yield "Colab", "it is switched off"
        else:
            try:
                state = Colab(cfg).machine()
                yield "Colab", f"{state['gpu']}, {state['phase']}, used {state['used']} units" if state else NONE
            except Failed as e:
                yield "Colab", str(e)


def status(cfg):
    for name, what in machines(cfg):
        say(f"{name}: {what}")
    for task in sorted(Tasks(cfg["data"] / "tasks").rows.values(), key=lambda t: t["created"])[-20:]:
        when = dt.datetime.fromtimestamp(task["created"]).strftime("%m-%d %H:%M")
        took = f", {(task['updated'] - task['started']) / 60:.1f} min" if task["started"] and task["status"] == "succeeded" else ""
        say(f"{when} {task['id']} {task['status']}" + (f" on {task['key']}" if task.get("key") and task["backend"] else "")
            + f", {task['width']}x{task['height']}, {task['seconds']} s{took}" + (f": {task['error']}" if task["error"] else ""))


def local_command(cfg, args):
    if args.action == "plan":
        show_plan(cfg, Tela(cfg))
    else:
        with alone(cfg):
            (install if args.action == "install" else uninstall)(cfg, args.yes)


def ssh_command(cfg, args):
    if args.action == "status":
        return say(ssh_setup.status(cfg))
    if args.action == "plan":
        return ssh_setup.plan(cfg, say) and None
    try:
        if args.action == "install":
            ssh_setup.install(cfg, args.yes, args.accept_license, say)
        else:
            ssh_setup.uninstall(cfg, lambda: sure(args.yes), say)
    except KeyboardInterrupt:
        raise SystemExit("stopped looking") from None


def comfy_command(cfg, args):
    if args.action == "up":
        limits = [x for name in ("hours", "idle") if (value := getattr(args, name)) for x in (f"--{name}", str(value))]
        take = ["--take"] if args.take else []
        if limits and comfy_gate.ask(cfg)[0] != "off":
            raise SystemExit("a machine runs already; change its limits with `h3-gateway colab extend`")
        try:
            comfy_gate.up(cfg, say, lambda: main(["--config", str(cfg["path"]), "colab", "up", "--who", comfy_gate.WHO,
                                                  "--preset", cfg["comfy"]["preset"], *limits, *take]))
        except KeyboardInterrupt:
            raise SystemExit("broken off; `h3-gateway colab status` tells whether a machine runs") from None
    elif args.action == "status":
        say(": ".join(comfy_gate.ask(cfg)))
    else:
        colab = ["--config", str(cfg["path"]), "colab"]
        with contextlib.redirect_stdout(io.StringIO()):
            main([*colab, "release", "--who", comfy_gate.WHO])
        main([*colab, "down"])


def main(argv=None):
    parser = argparse.ArgumentParser(prog="h3-gateway", description=__doc__)
    parser.add_argument("--config", help="settings file (default: config.toml of the project, or $H3_GATEWAY_CONFIG)")
    sub = parser.add_subparsers(dest="command", required=True)

    def group(name, about, **actions):
        made = sub.add_parser(name, help=about).add_subparsers(dest="action", required=True)
        for action, told in actions.items():
            p = made.add_parser(action, help=told)
            if action in ("install", "uninstall") and name != "service":
                p.add_argument("--yes", action="store_true", help="do not ask")
        return made
    sub.add_parser("serve", help="answer on 127.0.0.1")
    sub.add_parser("status", help="machines and the last tasks")
    sub.add_parser("token", help="print the key a program has to send, when server.auth is on")
    group("service", "run `serve` as a user service", install="start it, now and at every sign-in", uninstall="stop and remove it")
    control.arguments(group("colab", "the Colab machine"))
    made = group("comfy", "ComfyUI itself, on the Colab machine", up="take over the machine you connect on Colab's page, and wait until it answers",
          status="whether it answers, and why not", down="stop the machine; refused while it works")
    control.limits(made.choices["up"])
    made = group("ssh", "a Mac over SSH", plan="what `install` would do there", install="install everything, or go on with it",
                 status="how it is", uninstall="delete what `install` made there")
    made.choices["install"].add_argument("--accept-license", action="store_true", help="you accept the MiniMax H3 Community License")
    group("local", "this computer's card", plan="what `install` would download and use",
          install="download the engine and the missing weights", uninstall="delete what `install` downloaded")
    args = parser.parse_args(argv)
    cfg = config.load(args.config)
    try:
        if args.command == "status":
            status(cfg)
        elif args.command == "token":
            say(token(cfg) or "no key is needed: programs that insist on one can send any text")
        elif args.command == "service":
            service.install(cfg, say) if args.action == "install" else service.uninstall(say)
        elif args.command == "colab":
            control.main(cfg, args)
        elif args.command == "comfy":
            comfy_command(cfg, args)
        elif args.command == "ssh":
            ssh_command(cfg, args)
        elif args.command == "local":
            local_command(cfg, args)
        else:
            with alone(cfg):
                serve(cfg)
    except (fetch.FetchFailed, Failed) as e:
        raise SystemExit(str(e)) from None


if __name__ == "__main__":
    main()
