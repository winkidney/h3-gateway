"""This computer's NVIDIA card. It belongs to the user first: a clip starts only while the card is idle."""

import collections
import re
import subprocess
import sys
import time
from pathlib import Path

from .. import files, job
from ..engines.tela import Tela
from .base import Failed, Lost

WINDOW = 10  # seconds the card has to be idle


def memory():
    """Available system memory in MiB."""
    text = Path("/proc/meminfo").read_text(encoding="ascii")
    return int(re.search(r"MemAvailable:\s+(\d+)", text)[1]) // 1024


def card():
    """(free MiB, busy percent) of the first card, or None."""
    done = subprocess.run(["nvidia-smi", "-i", "0", "--query-gpu=memory.free,utilization.gpu", "--format=csv,noheader,nounits"],
                          capture_output=True, text=True, check=False, timeout=20)
    try:
        free, busy = done.stdout.strip().split(", ")
        return int(free), int(busy)
    except ValueError:
        return None


class Local:
    name = "local"

    def __init__(self, cfg, card=card, memory=memory):
        self.cfg, self.crf, self.card, self.memory = cfg["local"], cfg["server"]["crf"], card, memory
        self.tela = Tela(cfg)
        self.trouble = self.tela.problem() if self.cfg["enabled"] else "it is switched off"
        self.seen = collections.deque()
        self.busy_since, self.why, self.checking = None, "", False

    @property
    def key(self):
        return f"local:{self.cfg['model']}"

    def usable(self):
        return not self.trouble and self.tela.ready()

    def look(self):
        """Take one sample. Returns whether a clip may start now; `why` says why not."""
        now, sample = time.monotonic(), self.card()
        self.checking = False
        if sample is None:
            self.why = "the card does not answer"
        else:
            if self.seen and now - self.seen[-1][0] > WINDOW:  # nobody looked for a while
                self.seen.clear()
            self.seen.append((now, sample[1]))
            while self.seen[-1][0] - self.seen[0][0] > WINDOW:
                self.seen.popleft()
            percent = sum(busy for _, busy in self.seen) / len(self.seen)
            if sample[0] < self.cfg["free_vram_mib"]:
                self.why = f"only {sample[0]} MiB of the card's memory is free"
            elif percent > self.cfg["max_gpu_percent"]:
                self.why = f"other programs keep the card {percent:.0f}% busy"
            elif (free := self.memory()) < self.cfg["free_ram_mib"]:
                self.why = f"only {free} MiB of memory is available"
            else:
                self.busy_since = None
                self.checking = now - self.seen[0][0] < WINDOW * 0.7
                self.why = "still checking that the card is idle" if self.checking else ""
                return not self.checking
        if self.busy_since is None:
            self.busy_since = now
        return False

    def busy_for(self):
        return time.monotonic() - self.busy_since if self.busy_since is not None else 0

    # ---------- one clip ----------

    @staticmethod
    def unit(task):
        return f"h3-gateway-{task['id']}-{task['attempts']}"

    def alive(self, task):
        """Whether the unit is there. An answer that cannot be read counts as yes: never start a second one on a guess."""
        done = subprocess.run(["systemctl", "--user", "is-active", self.unit(task)], capture_output=True, text=True, check=False)
        return done.stdout.strip() not in ("inactive", "failed")

    def launch(self, task, folder):
        folder.mkdir(parents=True)
        for role in task["pictures"]:
            (folder / f"{role}.png").hardlink_to(folder.parent / f"{role}.png")
        (folder / "prompt.txt").write_text(task["prompt"], encoding="utf-8")
        argv, env = self.tela.command(task, folder, folder / "video.mp4", self.crf)
        # tela sizes its weight heap from all memory of the computer; this keeps it to what is free now.
        env["H3_HOST_RAM_MB"] = "16384" if self.memory() >= 20000 else "8192"
        limit = self.cfg["clip_minutes"] * 60
        files.write(folder / "job.json", dict(argv=argv, env=env, limit=limit))
        done = subprocess.run(
            ["systemd-run", "--user", "--quiet", "--collect", f"--unit={self.unit(task)}", "--nice=5",
             f"--property=RuntimeMaxSec={limit + 300}", f"--description=H3 clip {task['id']}",
             f"--working-directory={folder}", f"--setenv=PYTHONPATH={Path(job.__file__).parents[1]}",
             sys.executable, "-m", "h3_gateway.job", str(folder)], capture_output=True, text=True, check=False)
        if done.returncode and job.claim(folder):
            raise Failed("could not start tela: " + done.stderr.strip()[-400:])

    def render(self, task, home):
        folder = home / f"attempt-{task['attempts']}"
        if not (folder / "job.json").exists():
            if folder.exists():
                raise Lost("the service stopped while it prepared this clip")
            self.launch(task, folder)
        while (ended := files.read(folder / "exit.json")) is None:
            if not self.alive(task):
                # Taking the claim also stops a unit that systemd would start only now.
                job.claim(folder)
                if (ended := files.read(folder / "exit.json")) is None:
                    raise Lost("tela was stopped before the clip was done")
                break
            time.sleep(1)
        video = folder / "video.mp4"
        if ended["code"] != 0 or not video.is_file() or not video.stat().st_size:
            raise Failed(ended["error"] or f"tela ended with {ended['code']}: {self.last_words(folder)}")
        return video, ended["seconds"]

    @staticmethod
    def last_words(folder):
        try:
            lines = (folder / "tela.log").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return "no log"
        return " ".join(x.strip() for x in lines[-6:] if x.strip())[-600:] or "nothing in its log"
