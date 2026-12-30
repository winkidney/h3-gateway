"""A Mac over SSH, with the user's own ~/.ssh/config and keys. It opens no port and runs nothing between clips: every
question is one ssh command, and a clip is a process of its own there, which goes on when the connection breaks."""

import hashlib
import io
import json
import shlex
import subprocess
import tarfile
import threading
import time
from importlib import resources
from pathlib import Path

from .. import files
from .base import Failed, Lost

TOOLS = ("__init__.py", "fetch.py", "files.py", "job.py", "mac.py")
RETRY = 15           # seconds between tries to reach it while it makes a clip
FRESH, AWAY = 20, 60  # seconds an answer about the Mac is good for; longer when it did not answer
WATCH = 25           # one `look` waits this long for the end of a clip


class Away(Failed):
    """No connection now."""


def lock():
    return json.loads(resources.files("h3_gateway.data").joinpath("mac.lock.json").read_text(encoding="utf-8"))


def tools():
    """What `ssh install` puts on the Mac under tools/h3_gateway, by name."""
    package = Path(__file__).parents[1]
    return ({name: (package / name).read_bytes() for name in TOOLS}
            | {name: (package / "data" / name).read_bytes() for name in ("mac.lock.json", "mac-requirements.txt")})


def version():
    digest = hashlib.sha256()
    for name, data in sorted(tools().items()):
        digest.update(f"{name} {len(data)}\n".encode() + data)
    return digest.hexdigest()[:16]


def pack(rows):
    """A tar of name -> bytes."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in rows.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


class Ssh:
    name, title, keys = "ssh", "the Mac", ["ssh:int8"]

    def __init__(self, cfg):
        self.cfg, self.crf, self.why = cfg["ssh"], cfg["server"]["crf"], ""
        self.note, self.version, self.asking = cfg["data"] / "ssh.json", version(), threading.Lock()
        self.seen, self.until = None, 0.0  # the last answer to `state`, or an Away

    # ---------- the connection ----------

    def shell(self, script, data=None, timeout=60, out=subprocess.PIPE):
        """Run a POSIX shell script in the home folder there; returns its output."""
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
                self.cfg["host"], "exec /bin/sh -c " + shlex.quote(script)]
        given = dict(input=data) if data is not None else dict(stdin=subprocess.DEVNULL)
        try:
            done = subprocess.run(argv, stdout=out, stderr=subprocess.PIPE, timeout=timeout, check=False, **given)
        except subprocess.TimeoutExpired:
            raise Away(f"{self.cfg['host']} did not answer within {timeout} s") from None
        if done.returncode:
            said = done.stderr.decode(errors="replace").strip().splitlines() or [f"exit status {done.returncode}"]
            # 255 is ssh's own: no connection, no key, or a host key that changed. Below 0, ssh was killed.
            raise (Away if done.returncode == 255 or done.returncode < 0 else Failed)(f"{self.cfg['host']}: {said[-1][:500]}")
        return done.stdout

    def python(self, *args):
        """The command line for mac.py there."""
        top = f'"$HOME"/{self.cfg["folder"]}'
        return f"cd {top} && PYTHONPATH=tools exec venv/bin/python -m h3_gateway.mac {shlex.join(map(str, args))}"

    def remote(self, *args, data=None, timeout=60):
        try:
            return json.loads(self.shell(self.python(*args), data, timeout).decode().strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise Failed(f"{self.cfg['host']} gave an answer that cannot be read; run `h3-gateway ssh install` again") from None

    # ---------- what it can do ----------

    def usable(self):
        note = files.read(self.note, {})
        return self.cfg["enabled"] and (note.get("host"), note.get("folder")) == (self.cfg["host"], self.cfg["folder"])

    def state(self):
        """What the Mac tells about itself, asked at most every 20 seconds. Raises Failed."""
        with self.asking:
            if time.monotonic() >= self.until:
                try:
                    self.seen, self.until = self.remote("state", timeout=25), 0
                    self.until = time.monotonic() + FRESH
                except Failed as e:
                    self.seen, self.until = e, time.monotonic() + AWAY
            if isinstance(self.seen, Failed):
                raise type(self.seen)(str(self.seen))
            return self.seen

    def trouble(self):
        """Why it takes no clips until somebody does something about it, or None."""
        try:
            state = self.state()
        except Failed as e:
            return str(e)
        if state["version"] != self.version or not state["setup"]["done"]:
            return "its installation is not complete or not up to date; run `h3-gateway ssh install`"
        if not state["ac"]:
            return "it runs on battery"
        return None

    def refuses(self):
        why = self.trouble()
        return (429, f"the Mac takes no clips now: {why}") if why else None

    def offer(self, kinds):
        if why := self.trouble():
            self.why = why
        elif self.seen["busy"]:
            self.why = "it still makes another clip"
        elif self.seen["free_ram_mib"] < self.cfg["free_ram_mib"]:
            self.why = f"only {self.seen['free_ram_mib']} MiB of its memory is available"
        elif self.seen["free_disk"] < 5e9:
            self.why = "its disk is full"
        else:
            self.why = ""
            return self.keys[0]
        return None

    # ---------- one clip ----------

    def render(self, task, home):
        """Asks what became of this attempt before it does anything, so that no clip is made twice."""
        name, limit = f"{task['id']}-{task['attempts']}", self.cfg["clip_minutes"] * 60
        broken, given_up = 0, time.monotonic() + limit + 1800  # only counts while the Mac does not answer
        try:
            while True:
                try:
                    seen = self.remote("look", name, WATCH, timeout=WATCH + 60)
                    if seen["state"] == "new":
                        told = dict({k: task[k] for k in ("prompt", "width", "height", "frames", "seed", "audio", "pictures")},
                                    crf=self.crf, limit=limit)
                        rows = {"task.json": json.dumps(told).encode()} | {f"{r}.png": (home / f"{r}.png").read_bytes() for r in task["pictures"]}
                        if why := self.remote("start", name, data=pack(rows), timeout=180)["refused"]:
                            raise Lost(f"the Mac did not start the clip: {why}")
                    elif seen["state"] == "lost":
                        raise Lost("the Mac stopped before the clip was done")
                    elif seen["state"] == "done":
                        if not seen["video"]:
                            raise Failed(seen["error"] or f"the engine ended with {seen['code']}: {seen['log']}")
                        if made := self.receive(name, seen["video"], home):
                            return made, seen["seconds"]
                        broken += 1
                        if broken == 5:
                            raise Failed("the video never came whole from the Mac")
                        time.sleep(RETRY)
                    given_up = time.monotonic() + limit + 1800
                except Away as e:
                    if time.monotonic() > given_up:
                        raise Failed(f"the Mac was away too long: {e}") from None
                    time.sleep(RETRY)
        finally:
            self.until = 0  # it is no longer busy

    def receive(self, name, video, home):
        """The video, or None when it did not come whole."""
        part = home / "made.part"
        with open(part, "wb") as out:
            self.shell(self.python("video", name), timeout=900, out=out)
        data = part.read_bytes()[-video["size"]:]  # a login script there may have printed something first
        if hashlib.sha256(data).hexdigest() != video["sha256"]:
            return None
        part.write_bytes(data)
        try:
            self.remote("forget", name)
        except Failed:
            pass  # it forgets old ones by itself
        return part
