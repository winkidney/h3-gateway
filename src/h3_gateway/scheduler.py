"""Which machine makes which clip: the first in `order` that can take it now, or that is just being started for it."""

import shutil
import statistics
import threading
import time
import traceback

from . import files
from .api import Refuse
from .backends.base import WAIT, Failed, Lost
from .backends.colab import HOPELESS

ATTEMPTS = 3
OVERHEAD = {"local": 40, "colab": 60, "ssh": 120}  # seconds of a clip that do not grow with it
# Seconds per million pixels (width x height x frames) until real clips have been timed. L4 is a careful guess, the
# others are measured.
RATES = {"local:int8": 2.5, "local:int4": 3.5, "colab:T4": 46.0, "colab:L4": 10.0, "ssh:int8": 25.0}
SAVE_AGAIN = 10         # seconds until a result that could not be written is written again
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
    def __init__(self, cfg, tasks, *machines):
        self.cfg, self.tasks = cfg, tasks
        self.by_name = {m.name: m for m in machines}
        self.order = [self.by_name[name] for name in cfg["order"]]
        self.speed, self.lock = Speed(cfg["data"] / "speed.json"), threading.RLock()
        self.jobs = {}  # name of the machine -> task
        self.stuck_since = None  # since when clips wait and no machine could take one
        for task in tasks.having("running"):  # this service was restarted
            self.go(self.by_name[task["backend"]], task, task["key"], again=True)

    # ---------- a new request ----------

    def fits(self, machine, task):
        """The kinds of this machine that can be done before the caller gives up."""
        return [k for k in machine.keys if self.speed.seconds(k, task) <= CALLER_WAIT]

    def admit(self, spec):
        """Raises Refuse when no machine can take it. Whether one is free now does not matter: then the clip waits."""
        refusals = []
        # The quick answers first: a caller waits a minute at most.
        for machine in sorted(self.order, key=lambda m: ("local", "ssh", "colab").index(m.name)):
            if not machine.usable():
                continue
            if not self.fits(machine, spec):
                refusals.append((400, f"invalid params, this clip would take {machine.title} more than two hours; make it shorter or smaller"))
            elif refusal := machine.refuses():
                refusals.append(refusal)
            else:
                return
        if not refusals:
            raise Refuse(429, "no machine is set up; see `h3-gateway status`")
        # One that waiting cannot mend comes first.
        code = next(c for c in (402, 429, 400) if c in [r[0] for r in refusals])
        raise Refuse(code, "; ".join(why for c, why in refusals if c == code))

    # ---------- one round ----------

    def step(self):
        with self.lock:
            waiting = self.tasks.having("queued")
            if not waiting:
                self.stuck_since = None
                return
            offers, taken = {}, set(self.jobs)
            for task in waiting:
                for machine in self.order:
                    if machine.name in taken or not machine.usable() or not (kinds := self.fits(machine, task)):
                        continue
                    if machine.name not in offers:  # asked once a round
                        offers[machine.name] = machine.offer(kinds)
                    offer = offers[machine.name]
                    if offer == WAIT or offer in kinds:
                        taken.add(machine.name)
                        if offer != WAIT:
                            self.start(machine, task, offer)
                        break
            if self.jobs:
                self.stuck_since = None  # the queue moves; how long a clip has waited in it says nothing
                return
            self.stuck_since, limit = self.stuck_since or time.time(), self.cfg["server"]["wait_minutes"] * 60
            if WAIT not in offers.values() and time.time() - self.stuck_since > limit:
                for task in self.tasks.having("queued"):
                    if time.time() - task["updated"] > limit:
                        self.tasks.change(task["id"], status="failed", error=self.reason())
            self.fail_the_hopeless()

    def fail_the_hopeless(self):
        """Clips that only Colab could make, when Colab cannot be used until the user does something about it."""
        for machine in self.order:
            if machine.name == "colab" and machine.usable() and HOPELESS.search(machine.why):
                for task in self.tasks.having("queued"):
                    if not any(m.usable() and self.fits(m, task) for m in self.order if m is not machine):
                        self.tasks.change(task["id"], status="failed", error=machine.why)

    def reason(self):
        parts = [f"{m.title}: {m.why}" for m in self.order if m.usable() and m.why]
        return "; ".join(parts) or "no machine became free in time"

    # ---------- threads ----------

    def start(self, machine, task, key):
        task = self.tasks.change(task["id"], status="running", backend=machine.name, key=key, started=time.time(),
                                 attempts=task["attempts"] + 1)
        self.go(machine, task, key)

    def go(self, machine, task, key, again=False):
        with self.lock:
            self.jobs[machine.name] = task
        threading.Thread(target=self.make, args=(machine, task, key, again), daemon=True).start()

    def make(self, machine, task, key, again):
        home, seconds = self.tasks.path(task["id"]), None
        try:
            if not (home / "video.mp4").exists():  # else the service was killed before it could note the success
                made, seconds = machine.render(task, home)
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
            # What this service was away for is no work of Colab's; the others measure beside the clip.
            if seconds is not None and not (again and machine.name == "colab"):
                self.speed.learn(key, task, seconds)
        except OSError as e:
            print(f"the time of {task['id']} was not noted: {e}", flush=True)
        finally:
            with self.lock:
                self.jobs.pop(machine.name, None)

    def forever(self):
        tidy = 0.0
        while True:
            try:
                self.by_name["colab"].look_after()
                self.step()
                if time.time() > tidy:
                    self.tasks.forget_old(self.cfg["server"]["keep_days"])
                    tidy = time.time() + 3600
            except Exception:
                traceback.print_exc()
            time.sleep(2)
