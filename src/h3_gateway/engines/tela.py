"""tela on this computer: what to install, and the command that makes one clip."""

import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
from concurrent import futures
from importlib import resources
from pathlib import Path

from .. import fetch, files

FOLDERS = ("engine", "models", "downloads", "cache")
STEPS, SHIFT = 8, 12  # the turbo LoRA's steps, and H3's default video shift


def lock(name):
    return json.loads(resources.files("h3_gateway.data").joinpath(name + ".lock.json").read_text(encoding="utf-8"))


def knots(steps=STEPS, shift=SHIFT):
    """ComfyUI's `simple` schedule, so that this computer and Colab walk the same steps."""
    sigmas = [shift * t / (1 + (shift - 1) * t) for t in (1 - n / steps for n in range(steps))]
    return ",".join(f"{s:.8f}" for s in [*sigmas, 0.0])


class Tela:
    """The pinned engine and weights under `data`. Weights found in `reuse` are read where they are."""

    def __init__(self, cfg):
        self.data, self.cfg = cfg["data"], cfg["local"]
        self.lock, models = lock("tela"), lock("models")
        self.models = {name: models["models"][name] for name in models["sets"][self.cfg["model"]]}
        self.root = self.data / "engine" / f"tela-{self.lock['version']}"
        self.checked, self.writing = self.data / "checked.json", threading.Lock()

    # ---------- what is there ----------

    def engine_ready(self):
        return files.read(self.root / "installed.json", {}).get("sha256") == self.lock["sha256"]

    def own(self, item):
        return self.data / "models" / item["folder"] / Path(item["file"]).name

    def candidates(self, item):
        name = Path(item["file"]).name
        yield self.own(item)
        for root in self.cfg["reuse"]:
            root = Path(root).expanduser()
            yield root / item["folder"] / name
            yield root / "custom" / item["sha256"] / name

    def find(self, item, check=False):
        """A file with the pinned content. Reading 50 GB takes minutes, so a result is kept until the file changes;
        only `check` reads a file that has no result yet."""
        for path in self.candidates(item):
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size != item["size"]:
                continue
            known, mark = files.read(self.checked, {}), [stat.st_size, stat.st_mtime_ns, stat.st_ino]
            row = known.get(str(path), {})
            if row.get("mark") != mark:
                if not check:
                    continue
                row = dict(mark=mark, sha256=fetch.digest(path))
                self.remember(path, row)
            if row["sha256"] == item["sha256"]:
                return path
        return None

    def remember(self, path, row):
        with self.writing:
            files.write(self.checked, files.read(self.checked, {}) | {str(path): row})

    def ready(self):
        return self.engine_ready() and all(self.find(item) for item in self.models.values())

    def problem(self):
        """Why this computer cannot run it, or None."""
        for tool in ("nvidia-smi", "systemd-run", "ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                return f"{tool} is missing"
        # Release builds hold code for RTX 30, 40 and 50 cards only.
        asked = subprocess.run(["nvidia-smi", "-i", "0", "--query-gpu=compute_cap,name", "--format=csv,noheader"],
                               capture_output=True, text=True, check=False)
        try:
            capability, name = asked.stdout.strip().split(", ", 1)
            if float(capability) <= 8.0:
                return f"tela's release does not support {name}"
        except ValueError:
            return "no NVIDIA card answers"
        return None

    # ---------- install ----------

    def plan(self):
        """(what, where, bytes to download) for each part; reads files that were not checked before."""
        rows = [("tela " + self.lock["version"], self.root, 0 if self.engine_ready() else self.lock["size"])]
        with futures.ThreadPoolExecutor(3) as pool:
            places = list(pool.map(lambda item: self.find(item, check=True), self.models.values()))
        for (name, item), found in zip(self.models.items(), places):
            rows.append((name, found or self.own(item), 0 if found else item["size"]))
        return rows

    def take_folders(self):
        """Make our folders and note them. One that is there already is somebody else's: never filled, never deleted."""
        ours, note = self.folders(), self.data / "installed.json"
        for name in FOLDERS:
            if name not in ours:
                if (self.data / name).exists():
                    raise fetch.FetchFailed(f"{self.data / name} is there already and not ours; choose another server.data")
                ours.append(name)
                files.write(note, ours)
                (self.data / name).mkdir()

    def folders(self):
        return files.read(self.data / "installed.json", [])

    def install(self, say=print):
        self.take_folders()
        if not self.engine_ready():
            archive = self.data / "downloads" / "tela-linux-x86_64.tar.gz"
            source = fetch.fetch(fetch.github_urls(self.lock["url"]), archive, self.lock["size"], self.lock["sha256"], say)
            say(f"tela: from {source}")
            self.unpack(archive)
            archive.unlink()
        for name, item in self.models.items():
            if self.find(item, check=True):
                continue
            target = self.own(item)
            source = fetch.fetch(fetch.model_urls(item), target, item["size"], item["sha256"], say)
            stat = target.stat()  # fetch has just checked every byte
            self.remember(target, dict(mark=[stat.st_size, stat.st_mtime_ns, stat.st_ino], sha256=item["sha256"], source=source))
            say(f"{name}: from {source}")

    def unpack(self, archive):
        self.root.parent.mkdir(parents=True, exist_ok=True)
        if self.root.exists():  # an earlier unpack that never got its receipt
            shutil.rmtree(self.root)
        folder = Path(tempfile.mkdtemp(dir=self.root.parent, prefix=".unpack-"))
        try:
            with tarfile.open(archive) as pack:
                pack.extractall(folder, filter="data")
            inside = list(folder.iterdir())
            top = inside[0] if len(inside) == 1 and inside[0].is_dir() else folder
            if not (top / "bin" / "tela").is_file():
                raise fetch.FetchFailed("the tela archive has no bin/tela")
            files.write(top / "installed.json", dict(version=self.lock["version"], sha256=self.lock["sha256"]))
            top.rename(self.root)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    # ---------- one clip ----------

    def command(self, task, folder, out, crf):
        """Arguments and environment for one clip. The prompt goes through a file: tela would read a text that starts
        with @ as the name of one."""
        path = {name: self.find(item) for name, item in self.models.items()}
        if missing := [name for name, found in path.items() if not found]:
            raise RuntimeError(f"weights are missing or were changed: {', '.join(missing)}; run `h3-gateway install`")
        small = "dit-int4" in path
        dit = path["dit-int4" if small else "dit-int8"]
        argv = [self.root / "bin" / "tela", "render", "--models", self.data / "models", "--checkpoint", dit,
                "--text-encoder", path["text-int8"], "--video-vae", path["video-vae"], "--video-vae-decode", path["video-vae"],
                "--audio-vae", path["audio-vae"], "--quant", "dit=w4a8" if small else "dit=int8", "--quant", "text=int8",
                "--quant", "vae-video-dec=int8",
                # A LoRA cannot be folded into 4-bit weights.
                "--lora", f"{path['turbo-lora']}:1.0:{'branch' if small else 'fold'}",
                "--sampler", "res_multistep", "--cfg", "1.0", "--shift", f"{SHIFT}/3", "--knots", knots(),
                "--spark", "on" if self.cfg["spark"] else "off", "--audio", "generate" if task["audio"] else "none",
                "--size", f"{task['width']}x{task['height']}", "--frames", task["frames"], "--seed", task["seed"],
                "--prompt", f"@{folder / 'prompt.txt'}", "--crf", crf, "--metadata", "none", "--preview", "off", "--offline",
                "-o", out]
        for role in task["pictures"]:
            argv += ["--" + role.replace("_", "-"), folder / f"{role}.png"]
        environment = dict(TELA_CACHE=str(self.data / "cache"), TELA_OVERWRITE="1", TELA_OFFLINE="1", NO_COLOR="1",
                           COMFYUI_MODELS="off", HF_HUB_CACHE="off", PATH=os.environ.get("PATH", "/usr/bin"))
        return [str(a) for a in argv], environment
