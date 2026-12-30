"""One Colab machine, through `h3-gateway colab`: that holds the balance limits, watches the machine and stops it when
idle. This file never talks to Colab itself."""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from pathlib import Path

from ..colab.control import OFFICIAL_PAUSE, h3_graph
from .base import WAIT, Failed, Lost

WHO = "h3-gateway"
BOOT_PAUSE = 60      # after a failed start
REFUSED_PAUSE = 600  # after the stop line, or while Colab allows no machine
TIDY_PAUSE = 60      # between looks after a machine that is there
RETRY = 20           # between tries to reach a machine that is still there
HOUR = {"T4": 2.2, "L4": 2.8}  # units; nothing starts without an hour's worth above the stop line
HOPELESS = re.compile(r"stop line|units and only|not signed in|CLI is missing")  # until the user does something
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
        self.keys = [f"colab:{gpu}" for gpu in self.cfg["gpus"]]
        self.booting, self.not_before, self.next_tidy, self.why = False, 0.0, 0.0, ""
        self.balance_at, self.balance = 0.0, None

    def control(self, *args):
        """In a process of its own, which finishes even when this service is killed. It writes to files and not to
        pipes: with nobody reading, its next message would end it, between starting a machine and watching it."""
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
        stop, need = self.cfg["stop_balance"], 0 if machine and machine["ready"] else max(HOUR[g] for g in self.cfg["gpus"])
        if self.balance <= stop + need:
            return 402, f"insufficient balance: {self.balance:.0f} Colab units are left and it stops at {stop}"
        if HOPELESS.search(self.why):  # that is over: signed in again, or new units
            self.why, self.not_before = "", 0.0
        return None

    # ---------- the machine ----------

    def offer(self, kinds):
        if self.booting:
            return WAIT
        try:
            machine = self.machine()
        except Failed as e:
            self.why = str(e)
            return None
        if not machine:
            if time.time() < self.not_before:
                return None
            self.booting = True
            threading.Thread(target=self.boot, args=([k.split(":")[1] for k in kinds],), daemon=True).start()
            return WAIT
        if machine["preset"] != "fl2va":  # somebody's other work; it is left alone
            self.why = f"the machine runs {machine['preset']} for others"
            return None
        if not machine["ready"]:
            if machine["starting"]:  # by this service before it was restarted, or by hand
                return WAIT
            self.why = "a start was broken off; the machine is being stopped"
            return None
        if not machine["watched"]:
            self.why = "nobody watched the machine; that is being mended"
            return None
        self.why = ""
        return f"colab:{machine['gpu']}"

    def look_after(self):
        """Called all the time, whether clips wait or not: a machine that nobody watches costs units. `tidy` stops one
        whose start died, tries again when a stop was not confirmed, and starts the watcher of one that lost it."""
        if self.booting or time.time() < self.next_tidy or not self.state.exists():
            return
        self.next_tidy = time.time() + TIDY_PAUSE
        threading.Thread(target=self.tidy, daemon=True).start()

    def tidy(self):
        try:
            self.control("tidy")
        except Failed as e:
            self.why = str(e)
            print(f"Colab: {e}", flush=True)

    def boot(self, gpus):
        try:
            self.control("up", "--who", WHO, "--preset", "fl2va", "--gpu", ",".join(gpus))
            self.why, self.not_before = "", 0.0
        except Failed as e:
            print(f"Colab did not start: {e}", flush=True)
            self.why = str(e)
            known = re.search(r"stop line|units and only|not signed in|CLI is missing|too many machines|did not start", self.why)
            self.not_before = time.time() + (REFUSED_PAUSE if known else OFFICIAL_PAUSE if self.cfg["project"] else BOOT_PAUSE)
        except Exception:
            traceback.print_exc()
            self.why, self.not_before = "internal error; see the service's log", time.time() + REFUSED_PAUSE
        finally:
            self.booting = False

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
