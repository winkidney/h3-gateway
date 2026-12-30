"""The gateway as a systemd user service: now, and at every sign-in."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

NAME = "h3-gateway"


def unit_path():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user" / f"{NAME}.service"


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, check=False)


def path():
    """Not this shell's: that can hold folders that are gone tomorrow."""
    found = [str(Path(p).parent) for tool in ("colab", "ffmpeg", "nvidia-smi") if (p := shutil.which(tool))]
    return ":".join(dict.fromkeys([str(Path.home() / ".local/bin"), "/usr/local/bin", "/usr/bin", *found]))


def text(cfg):
    def quoted(value):
        return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'
    command = " ".join(map(quoted, (sys.executable, "-m", "h3_gateway.cli", "--config", cfg["path"], "serve")))
    return f"""[Unit]
Description=MiniMax H3 for local programs, on http://127.0.0.1:{cfg['server']['port']}

[Service]
ExecStart={command}
Environment={quoted('PYTHONPATH=' + str(Path(__file__).parents[1])).replace('$$', '$')}
Environment={quoted('PATH=' + path()).replace('$$', '$')}
Restart=on-failure
RestartSec=5
# A Colab machine that is being started is not cut off: that process finishes by itself.
KillMode=process

[Install]
WantedBy=default.target
"""


def install(cfg, say):
    unit_path().parent.mkdir(parents=True, exist_ok=True)
    unit_path().write_text(text(cfg), encoding="utf-8")
    systemctl("daemon-reload")
    for step in ("enable", "restart"):
        if (done := systemctl(step, NAME)).returncode:
            raise SystemExit(f"systemctl {step}: {done.stderr.strip()[-300:]}")
    say(f"running, now and at every sign-in: http://127.0.0.1:{cfg['server']['port']}; log: journalctl --user -u {NAME}")


def uninstall(say):
    systemctl("disable", "--now", NAME)
    unit_path().unlink(missing_ok=True)
    systemctl("daemon-reload")
    say("the service is gone; tasks and videos stay")
