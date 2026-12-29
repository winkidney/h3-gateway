"""One Colab machine, only ever through colabctl.py: it holds the balance limits, watches the
machine and stops it when idle. This file never talks to Colab itself."""

import json
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from pathlib import Path

from .base import Failed, Lost

WHO = "h3-gateway"
BOOT_PAUSE = 60      # after a failed start
REFUSED_PAUSE = 600  # after the stop line, or while Colab allows no machine
RETRY = 20           # between tries to reach a machine that is still there
HOUR = {"T4": 2.2, "L4": 2.8}  # units; colabctl starts nothing without an hour's worth above the stop line
GONE = re.compile(r"no machine is ready|was stopped|lost the connection|URLError|urlopen error|Connection|timed out|RemoteDisconnected")


def graph(task, crf):
    """The official text / first frame / first-last frame workflow for ComfyUI. colabctl adds the pictures and the text encoder's name."""
    nodes = {
        "unet": ("UNETLoader", dict(unet_name="minimax_h3_fl2va_pruned_int8_convrot.safetensors", weight_dtype="default")),
        "lora": ("LoraLoaderModelOnly", dict(model=["unet", 0], strength_model=1.0,
                                             lora_name="minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors")),
        "clip": ("CLIPLoader", dict(clip_name="", type="minimax", device="default")),
        "vae": ("VAELoader", dict(vae_name="minimax_h3_video_vae_int8_convrot.safetensors")),
        "cond": ("MiniMaxH3ImageToVideo", dict(clip=["clip", 0], vae=["vae", 0], prompt=task["prompt"], width=task["width"],
                                               height=task["height"], length=task["frames"])),
        "guide": ("BasicGuider", dict(model=["lora", 0], conditioning=["cond", 0])),
        "sampler": ("KSamplerSelect", dict(sampler_name="res_multistep")),
        "sigmas": ("BasicScheduler", dict(model=["lora", 0], scheduler="simple", steps=8, denoise=1.0)),
        "noise": ("RandomNoise", dict(noise_seed=task["seed"])),
        "sample": ("SamplerCustomAdvanced", dict(noise=["noise", 0], guider=["guide", 0], sampler=["sampler", 0],
                                                 sigmas=["sigmas", 0], latent_image=["cond", 1])),
        "images": ("VAEDecode", dict(samples=["sample", 0], vae=["vae", 0])),
        "video": ("CreateVideo", dict(images=["images", 0], fps=24.0)),
        "save": ("SaveVideo", {"video": ["video", 0], "filename_prefix": WHO, "format": "mp4", "format.codec": "h264",
                               "format.codec.encoding": "re-encode", "format.codec.encoding.crf": crf}),
    }
    if task["audio"]:
        nodes["avae"] = ("VAELoader", dict(vae_name="minimax_h3_audio_vae_fp32.safetensors"))
        nodes["sound"] = ("VAEDecodeAudio", dict(samples=["sample", 0], vae=["avae", 0]))
        nodes["video"][1]["audio"] = ["sound", 0]
    return {key: dict(class_type=kind, inputs=inputs) for key, (kind, inputs) in nodes.items()}


class Colab:
    name = "colab"

    def __init__(self, cfg):
        self.cfg, self.crf = cfg["colab"], cfg["server"]["crf"]
        self.tool = Path(self.cfg["tool"]).expanduser()
        self.home = self.tool.parent.parent
        self.not_before, self.why = 0.0, ""
        self.balance_at, self.balance = 0.0, None

    def control(self, *args):
        """colabctl.py in a process of its own, which finishes even when this service is killed. It writes to files and
        not to pipes: with nobody reading, its next message would end it, between starting a machine and watching it."""
        with tempfile.TemporaryFile("w+") as out, tempfile.TemporaryFile("w+") as err:
            code = subprocess.run([sys.executable, str(self.tool), "--slot", "1", *args, "--json"], stdout=out, stderr=err,
                                  stdin=subprocess.DEVNULL, start_new_session=True, check=False).returncode
            out.seek(0), err.seek(0)
            if code:
                lines = [x for x in err.read().splitlines() if x.strip()]
                raise Failed(lines[-1][:600] if lines else f"colabctl ended with {code}")
            return json.loads(out.read().strip().splitlines()[-1])

    def settings(self):
        """colabctl's own settings; this service only reads them."""
        path = next(p for p in (self.home / "config.toml", self.home / "config.example.toml") if p.is_file())
        return tomllib.loads(path.read_text(encoding="utf-8"))

    def usable(self):
        return self.cfg["enabled"] and self.tool.is_file()

    def machine(self):
        """What runs now, or None."""
        state = self.control("status")
        return state if state["running"] else None

    def low_balance(self):
        """Why the balance allows no machine, or None. Asked at most once a minute; raises Failed when it cannot be read."""
        if self.balance is None or time.monotonic() - self.balance_at > 60:
            self.balance, self.balance_at = self.control("usage")["balance"], time.monotonic()
        stop = self.settings()["budget"]["stop_balance"]
        machine = self.machine()
        need = 0 if machine and machine["ready"] else max(HOUR[g] for g in self.cfg["gpus"])
        if self.balance <= stop + need:
            return f"insufficient balance: {self.balance:.0f} Colab units are left and it stops at {stop}"
        return None

    def boot(self, gpus):
        try:
            self.control("up", "--who", WHO, "--preset", "fl2va", "--gpu", ",".join(gpus))
            self.why, self.not_before = "", 0.0
        except Failed as e:
            self.why = str(e)
            known = re.search(r"stop line|units and only|not signed in|CLI is missing|too many machines|did not start", self.why)
            self.not_before = time.time() + (REFUSED_PAUSE if known else BOOT_PAUSE)
            raise

    def render(self, task, home):
        """The task's id is ComfyUI's prompt id: asked again with it, colabctl only waits for the same clip."""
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
                outputs = self.home / Path(self.settings()["machine"]["outputs"]).expanduser()
                if saved := sorted(outputs.glob(f"*/{task['id'][:8]}-*.mp4")):
                    return saved[0], None
                raise Lost(str(e)) from None

    def there(self):
        try:
            return self.machine() is not None
        except Failed:
            return True  # not known: do not have it made twice
