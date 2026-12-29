"""Which machine makes which clip. This computer comes first; Colab only when it is clearly sooner or the only one."""

import re
import shutil
import statistics
import threading
import time
import traceback

from . import files
from .api import Refuse
from .backends.base import Failed, Lost

ATTEMPTS = 3
OVERHEAD = {"local": 40, "colab": 60}  # seconds of a clip that do not grow with it
# Seconds per million pixels (width x height x frames) until real clips have been timed. T4 is measured; the others
# are careful guesses.
RATES = {"local:int8": 2.5, "local:int4": 3.5, "colab:T4": 46.0, "colab:L4": 10.0}
BOOT = 300              # Colab: a new machine, installed
SAVE_AGAIN = 10         # seconds until a result that could not be written is written again
MARGIN = 120            # Colab has to be this much sooner
OTHERS = 600            # a card that other programs use is thought to stay so at least this long
CALLER_WAIT = 7200      # callers give up on a clip after two hours


def work(task):
    return task["width"] * task["height"] * task["frames"] / 1e6


class Speed:
    """How long clips take, learned from the last ones on each kind of machine."""

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.rows = files.read(path, {})

    def seconds(self, key, task):
        rows = self.rows.get(key)
        return OVERHEAD[key.split(":")[0]] + work(task) * (statistics.median(rows) if rows else RATES[key])

    def learn(self, key, task, seconds):
        with self.lock:
            rate = (seconds - OVERHEAD[key.split(":")[0]]) / work(task)
            rate = min(max(RATES[key] / 10, rate), 3 * RATES[key])  # one odd clip must not mislead for good
            self.rows = self.rows | {key: [*self.rows.get(key, []), round(rate, 3)][-5:]}
            files.write(self.path, self.rows)


class Scheduler:
    def __init__(self, cfg, tasks, local, colab):
        self.cfg, self.tasks, self.local, self.colab = cfg, tasks, local, colab
        self.speed, self.lock = Speed(cfg["data"] / "speed.json"), threading.RLock()
        self.jobs, self.booting, self.next_tidy = {}, None, 0.0  # jobs: backend name -> (task, key, since)
        self.stuck_since = None  # since when clips wait and no machine could take one
        for task in tasks.having("running"):  # this service was restarted
            self.go(local if task["backend"] == "local" else colab, task, task["key"], task["started"], again=True)

    # ---------- a new request ----------

    def gpus_for(self, task):
        """Colab cards that can be done before the caller gives up."""
        return [g for g in self.cfg["colab"]["gpus"] if self.speed.seconds(f"colab:{g}", task) <= CALLER_WAIT]

    def admit(self, spec):
        """Raises Refuse when no machine can take it."""
        if self.local.usable():
            return
        if not self.colab.usable():
            raise Refuse(429, "no machine is set up: run `h3-gateway install`, or switch Colab on")
        if not self.gpus_for(spec):
            raise Refuse(400, "invalid params, this clip would take Colab more than two hours; make it shorter or smaller")
        try:
            why = self.colab.low_balance()
        except Failed as e:
            raise Refuse(429, f"the Colab balance cannot be read now, so nothing is started: {e}") from None
        if why:
            raise Refuse(402, why)

    # ---------- one round ----------

    def step(self):
        with self.lock:
            waiting = self.tasks.having("queued")
            if not waiting:
                self.stuck_since = None
                return
            local_wait, colab_wait, machine = self.local_wait(), None, None
            if self.colab.usable():
                colab_wait, machine = self.colab_wait()
            for task in waiting:
                here = there = None
                if local_wait is not None:
                    here = local_wait + self.speed.seconds(self.local.key, task)
                gpus = self.gpus_for(task) if colab_wait is not None else []
                if machine:
                    gpus = [machine["gpu"]] if machine["gpu"] in gpus else []
                if gpus:
                    there = colab_wait + max(self.speed.seconds(f"colab:{g}", task) for g in gpus)
                if there is not None and (here is None or there + MARGIN < here):
                    if machine and not colab_wait:
                        self.start(self.colab, task, f"colab:{machine['gpu']}")
                    elif not machine and self.booting is None:
                        self.boot(gpus)
                    colab_wait = there
                elif here is not None:
                    if not local_wait:
                        self.start(self.local, task, self.local.key)
                    local_wait = here
            if self.jobs:
                self.stuck_since = None  # the queue moves; how long a clip has waited in it says nothing
                return
            self.stuck_since, limit = self.stuck_since or time.time(), self.cfg["server"]["wait_minutes"] * 60
            trying = self.booting is not None or (local_wait is not None and self.local.checking)
            if not trying and time.time() - self.stuck_since > limit:
                for task in self.tasks.having("queued"):
                    if time.time() - task["updated"] > limit:
                        self.tasks.change(task["id"], status="failed", error=self.reason())

    def reason(self):
        parts = [f"{name}: {why}" for name, why in (("this computer", self.local.trouble or self.local.why), ("Colab", self.colab.why)) if why]
        return "; ".join(parts) or "no machine became free in time"

    def left(self, name):
        task, key, since = self.jobs[name]
        return max(30, self.speed.seconds(key, task) - (time.time() - since))

    def local_wait(self):
        """Seconds until this computer can start a clip: 0 is now, None is never."""
        if not self.local.usable():
            return None
        if "local" in self.jobs:
            return self.left("local")
        # A card that has been busy for an hour is not expected to be free in a minute.
        return 0 if self.local.look() else max(OTHERS, self.local.busy_for()) if self.local.busy_since is not None else 5

    def colab_wait(self):
        """The same for Colab, and the machine that is ready."""
        try:
            machine = self.colab.machine()
        except Failed as e:
            self.colab.why = str(e)
            return None, None
        if machine and machine["ready"]:
            if machine["preset"] != "fl2va":  # somebody's other work; it is left alone
                self.colab.why = f"the machine runs {machine['preset']} for others"
                return None, None
            return (self.left("colab") if "colab" in self.jobs else 0), machine
        if machine and self.booting is None:
            # A start this service did not make, or made before it was restarted. `tidy` leaves a live one alone.
            if time.time() >= self.next_tidy:
                self.next_tidy = time.time() + 30
                threading.Thread(target=self.tidy, daemon=True).start()
            return None, None
        if self.booting is not None:
            return max(30, BOOT - (time.time() - self.booting)), None
        return (BOOT, None) if time.time() >= self.colab.not_before and "colab" not in self.jobs else (None, None)

    # ---------- threads ----------

    def tidy(self):
        try:
            self.colab.control("tidy")
        except Failed as e:
            self.colab.why = str(e)

    def boot(self, gpus):
        self.booting = time.time()

        def run():
            try:
                self.colab.boot(gpus)
                self.stuck_since = None
            except Failed as e:
                print(f"Colab did not start: {e}", flush=True)
                if re.search(r"stop line|units and only|not signed in|CLI is missing", str(e)) and not self.local.usable():
                    for task in self.tasks.having("queued"):
                        self.tasks.change(task["id"], status="failed", error=str(e))
            except Exception:
                traceback.print_exc()
                self.colab.not_before = time.time() + 600
            finally:
                self.booting = None
        threading.Thread(target=run, daemon=True).start()

    def start(self, backend, task, key):
        now = time.time()
        task = self.tasks.change(task["id"], status="running", backend=backend.name, key=key, started=now, attempts=task["attempts"] + 1)
        self.go(backend, task, key, now)

    def go(self, backend, task, key, since, again=False):
        with self.lock:
            self.jobs[backend.name] = (task, key, since)
        threading.Thread(target=self.make, args=(backend, task, key, again), daemon=True).start()

    def make(self, backend, task, key, again):
        home, seconds = self.tasks.path(task["id"]), None
        try:
            if not (home / "video.mp4").exists():  # else the service was killed before it could note the success
                made, seconds = backend.render(task, home)
                if made.is_relative_to(home):
                    made.replace(home / "video.mp4")
                else:  # somebody else's folder
                    shutil.copyfile(made, home / "video.part")
                    (home / "video.part").replace(home / "video.mp4")
            result = dict(status="succeeded")
        except Lost as e:
            result = dict(status="queued", backend=None) if task["attempts"] < ATTEMPTS else dict(status="failed", error=str(e))
        except Failed as e:
            result = dict(status="failed", error=str(e))
        except Exception:
            traceback.print_exc()
            result = dict(status="failed", error="internal error; see the service's log")
        try:
            while True:
                try:
                    self.tasks.change(task["id"], **result)
                    break
                except OSError as e:  # a full disk; the result must not be lost
                    print(f"{task['id']}: cannot be saved: {e}", flush=True)
                    time.sleep(SAVE_AGAIN)
            # What this service was away for is no work of Colab's; tela's time is measured beside it.
            if seconds is not None and not (again and backend is self.colab):
                self.speed.learn(key, task, seconds)
        except OSError as e:
            print(f"the time of {task['id']} was not noted: {e}", flush=True)
        finally:
            with self.lock:
                self.jobs.pop(backend.name, None)

    def forever(self):
        tidy = 0.0
        while True:
            try:
                self.step()
                if time.time() > tidy:
                    self.tasks.forget_old(self.cfg["server"]["keep_days"])
                    tidy = time.time() + 3600
            except Exception:
                traceback.print_exc()
            time.sleep(2)
