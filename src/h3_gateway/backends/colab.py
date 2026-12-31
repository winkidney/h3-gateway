"""One Colab machine, through `h3-gateway colab`: that holds the balance limits, watches the machine and stops it when
idle. This file never talks to Colab itself, and never starts a machine: the user connects one on Colab's page."""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from ..colab.control import RATES, WEB, h3_graph
from .base import WAIT, Failed, Lost

WHO = "h3-gateway"
TIDY_PAUSE = 60      # between looks after a machine that is there
RETRY = 20           # between tries to reach a machine that is still there
NONE = f"no machine runs; connect one at {WEB}, then run `h3-gateway colab up --who NAME`"
GONE = re.compile(r"no machine is ready|was stopped|lost the connection|URLError|urlopen error|Connection|timed out|RemoteDisconnected")


def graph(task, crf):
    return h3_graph(task["prompt"], task["width"], task["height"], task["frames"], task["seed"], turbo=True, steps=8,
                    prefix=WHO, audio=task["audio"], crf=crf)


def command(cfg):
    return [sys.executable, "-m", "h3_gateway.cli", "--config", str(cfg["path"]), "colab"]


class Colab:
    name, title = "colab", "Colab"

    def __init__(self, cfg):
        self.cfg, self.crf, self.command = cfg["colab"], cfg["server"]["crf"], command(cfg)
        self.state = cfg["data"] / "colab" / "state.json"
        self.outputs = cfg["data"] / "colab" / Path(self.cfg["outputs"] or "outputs").expanduser()
        self.keys = [f"colab:{gpu}" for gpu in RATES]
        self.next_tidy, self.why = 0.0, ""
        self.balance_at, self.balance = 0.0, None

    def control(self, *args):
        """In a process of its own, which finishes even when this service is killed. It writes to files and not to
        pipes: with nobody reading, its next message would end it, between taking a machine over and watching it."""
        with tempfile.TemporaryFile("w+") as out, tempfile.TemporaryFile("w+") as err:
            code = subprocess.run([*self.command, *args, "--json"], stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                                  env=os.environ | {"PYTHONPATH": str(Path(__file__).parents[2])},
                                  start_new_session=True, check=False).returncode
            out.seek(0), err.seek(0)
            if code:
                lines = [x for x in err.read().splitlines() if x.strip()]
                raise Failed(lines[-1][:600] if lines else f"`h3-gateway colab` ended with {code}")
            return json.loads(out.read().strip().splitlines()[-1])

    def usable(self):
        return self.cfg["enabled"]

    def machine(self):
        """What runs now, or None."""
        state = self.control("status")
        return state if state["running"] else None

    def refuses(self):
        """Why it takes no clip at all now, as (HTTP status, words), or None. The balance is asked once a minute at most."""
        try:
            if self.balance is None or time.monotonic() - self.balance_at > 60:
                self.balance, self.balance_at = self.control("usage")["balance"], time.monotonic()
            machine = self.machine()
        except Failed as e:
            return 429, f"the Colab balance cannot be read now, so nothing is started: {e}"
        stop, need = self.cfg["stop_balance"], 0 if machine and machine["ready"] else RATES["L4"]  # an hour's worth
        if self.balance <= stop + need:
            return 402, f"insufficient balance: {self.balance:.0f} Colab units are left and it stops at {stop}"
        return None

    # ---------- the machine ----------

    def offer(self, kinds):
        try:
            machine = self.machine()
        except Failed as e:
            self.why = str(e)
            return None
        if not machine:
            self.why = NONE
            return None
        if machine["preset"] != "fl2va":  # somebody's other work; it is left alone
            self.why = f"the machine runs {machine['preset']} for others"
            return None
        if not machine["ready"]:
            if machine["starting"]:  # `up` is still setting it up
                return WAIT
            self.why = "a start was broken off; the machine is being stopped"
            return None
        if not machine["watched"]:
            self.why = "nobody watched the machine; that is being mended"
            return None
        key = f"colab:{machine['gpu']}"
        self.why = "" if key in kinds else f"the {machine['gpu']} that runs is too slow for this clip"
        return key

    def look_after(self):
        """Called all the time, whether clips wait or not: a machine that nobody watches costs units. `tidy` stops one
        whose start died, tries again when a stop was not confirmed, and starts the watcher of one that lost it."""
        if time.time() < self.next_tidy or not self.state.exists():
            return
        self.next_tidy = time.time() + TIDY_PAUSE
        threading.Thread(target=self.tidy, daemon=True).start()

    def tidy(self):
        try:
            self.control("tidy")
        except Failed as e:
            self.why = str(e)
            print(f"Colab: {e}", flush=True)

    # ---------- one clip ----------

    def render(self, task, home):
        """The task's id is ComfyUI's prompt id: asked again with it, `run` only waits for the same clip."""
        (home / "graph.json").write_text(json.dumps(graph(task, self.crf)), encoding="utf-8")
        pictures = [x for role in task["pictures"] for x in (f"--{role.split('_')[0]}", str(home / f"{role}.png"))]
        end, whole = time.monotonic() + self.cfg["clip_minutes"] * 60, True
        while True:
            began, wait = time.monotonic(), max(1, (end - time.monotonic()) / 60)
            try:
                made = self.control("run", "--graph", str(home / "graph.json"), "--out", str(home / f"made-{uuid.uuid4().hex[:8]}"),
                                    "--prompt-id", task["id"], "--wait", f"{wait:.1f}", *pictures)["files"]
                return Path(made[0]), time.monotonic() - began if whole else None
            except Failed as e:
                if not GONE.search(str(e)):
                    raise
                # A broken connection is not a lost machine: while it is there it may still be making the clip.
                if self.there():
                    if time.monotonic() > end:
                        raise
                    whole = False  # the next call sees only the rest of the clip
                    time.sleep(RETRY)
                    continue
                # The machine's watcher may have saved it just before the machine went.
                if saved := sorted(self.outputs.glob(f"*/{task['id'][:8]}-*.mp4")):
                    return saved[0], None
                raise Lost(str(e)) from None

    def there(self):
        try:
            return self.machine() is not None
        except Failed:
            return True  # not known: do not have it made twice
