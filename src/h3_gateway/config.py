"""Settings: config.toml beside pyproject.toml, or the file named by H3_GATEWAY_CONFIG."""

import os
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ORDER = ["colab", "ssh", "local"]
CARDS = {"T4", "L4", "G4", "A100", "H100"}
DEFAULTS = dict(
    server=dict(port=8289, data="var", auth=False, token_file="", keep_days=7, wait_minutes=90, crf=10),
    colab=dict(enabled=False, gpus=["L4", "T4"], clip_minutes=120, warn_balance=100, stop_balance=50, max_rate=4.0, idle_minutes=15,
               high_mem=["T4"], blocked_regions=[], port=8288, key="~/.ssh/h3_gateway_colab_ed25519", outputs="", project="", presets={}),
    comfy=dict(enabled=False, port=8290, preset="fl2va", gpus=["L4", "T4"], wait_gpu_minutes=30),
    ssh=dict(enabled=False, host="", folder="h3-gateway", free_ram_mib=14336, clip_minutes=120),
    local=dict(enabled=False, model="int8", reuse=["~/Models/shared"], free_vram_mib=4500, max_gpu_percent=30,
               free_ram_mib=8192, clip_minutes=120, spark=False),
)


def load(path=None):
    path = Path(path or os.environ.get("H3_GATEWAY_CONFIG") or ROOT / "config.toml").expanduser().absolute()
    given = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    cfg = dict(path=path, order=given.pop("order", ORDER))
    if not isinstance(cfg["order"], list) or sorted(map(str, cfg["order"])) != sorted(ORDER):
        raise SystemExit(f"{path}: order has to name each of {', '.join(ORDER)} once; `enabled` switches one off")
    for part, defaults in DEFAULTS.items():
        rows = given.pop(part, {})
        if unknown := set(rows) - set(defaults):
            raise SystemExit(f"{path}: unknown setting in [{part}]: {', '.join(sorted(unknown))}")
        for key, value in rows.items():
            if type(value) is not type(defaults[key]):
                raise SystemExit(f"{path}: {part}.{key} has to be a {type(defaults[key]).__name__}")
        cfg[part] = defaults | rows
    if given:
        raise SystemExit(f"{path}: unknown section: {', '.join(sorted(given))}")
    if cfg["local"]["model"] not in ("int8", "int4"):
        raise SystemExit(f"{path}: local.model has to be int8 or int4")
    if not cfg["colab"]["gpus"] or set(cfg["colab"]["gpus"]) - {"L4", "T4"}:
        raise SystemExit(f"{path}: colab.gpus can only be L4 and T4; other cards need the user's approval each time")
    if not cfg["comfy"]["gpus"] or set(map(str, cfg["comfy"]["gpus"])) - CARDS:
        raise SystemExit(f"{path}: comfy.gpus can be {', '.join(sorted(CARDS))}")
    if cfg["comfy"]["enabled"] and not cfg["colab"]["enabled"]:
        raise SystemExit(f"{path}: [comfy] runs on Colab only, so [colab] has to be enabled too")
    if cfg["comfy"]["wait_gpu_minutes"] < 0:
        raise SystemExit(f"{path}: comfy.wait_gpu_minutes cannot be negative")
    if cfg["colab"]["stop_balance"] < 0 or cfg["colab"]["idle_minutes"] < 1:
        raise SystemExit(f"{path}: colab.stop_balance and colab.idle_minutes cannot be switched off")
    if not re.fullmatch(r"([a-z][a-z0-9-]{4,28}[a-z0-9])?", cfg["colab"]["project"]):
        raise SystemExit(f"{path}: colab.project has to be the ID of a Google Cloud project, like my-project-123456")
    host, folder = cfg["ssh"]["host"], cfg["ssh"]["folder"]
    if host and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*", host) or cfg["ssh"]["enabled"] and not host:
        raise SystemExit(f"{path}: ssh.host has to be a name `ssh` knows, like user@name.local")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", folder):  # it is deleted as a whole by `ssh uninstall`
        raise SystemExit(f"{path}: ssh.folder has to be one plain folder name; it lies in the home folder there")
    cfg["data"] = (path.parent / Path(cfg["server"]["data"]).expanduser()).resolve()
    return cfg
