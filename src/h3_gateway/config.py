"""Settings: config.toml beside pyproject.toml, or the file named by H3_GATEWAY_CONFIG."""

import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULTS = dict(
    server=dict(port=8290, data="var", token_file="", keep_days=7, wait_minutes=90, crf=10),
    local=dict(enabled=True, model="int8", reuse=["~/Models/shared"], free_vram_mib=4500, max_gpu_percent=30,
               free_ram_mib=8192, clip_minutes=120, spark=False),
    colab=dict(enabled=False, tool="", gpus=["L4", "T4"], clip_minutes=120),
)


def load(path=None):
    path = Path(path or os.environ.get("H3_GATEWAY_CONFIG") or ROOT / "config.toml").expanduser().absolute()
    given = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    cfg = {}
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
    if cfg["colab"]["enabled"] and not cfg["colab"]["tool"]:
        raise SystemExit(f"{path}: colab.tool has to name colabctl.py")
    if not cfg["colab"]["gpus"] or set(cfg["colab"]["gpus"]) - {"L4", "T4"}:
        raise SystemExit(f"{path}: colab.gpus can only be L4 and T4; other cards need the user's approval each time")
    cfg["data"] = (path.parent / Path(cfg["server"]["data"]).expanduser()).resolve()
    return cfg
