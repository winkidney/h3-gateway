"""One run of an engine, in a process of its own, so that it outlives a restart of the gateway. Used on the Mac too.

    python -m h3_gateway.job FOLDER      FOLDER/job.json holds argv, env and limit

started.json is made first and only once: whoever makes it owns the run. exit.json is written last.
"""

import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

from . import files


def claim(folder):
    """True for the first caller only."""
    try:
        os.close(os.open(folder / "started.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        return True
    except FileExistsError:
        return False


def main():
    folder = Path(sys.argv[1])
    job, began = files.read(folder / "job.json"), time.time()
    if not job:
        return
    # Held as long as this process or the engine lives; without systemd it is how others see that.
    alive = open(folder / "alive.lock", "a")
    try:
        fcntl.flock(alive, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    if not claim(folder):
        return
    with open(folder / "engine.log", "ab") as log:
        try:
            code = subprocess.run(job["argv"], env=os.environ | job["env"], stdin=subprocess.DEVNULL, stdout=log,
                                  stderr=log, cwd=folder, pass_fds=(alive.fileno(),), timeout=job["limit"], check=False).returncode
            error = None
        except subprocess.TimeoutExpired:
            code, error = None, f"stopped after {job['limit'] // 60} minutes"
        except OSError as e:
            code, error = None, str(e)
    files.write(folder / "exit.json", dict(code=code, error=error, seconds=round(time.time() - began, 1)))


if __name__ == "__main__":
    main()
