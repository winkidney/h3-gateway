"""One tela run, in a systemd unit of its own, so that it outlives a restart of the gateway.

    python -m h3_gateway.job FOLDER      FOLDER/job.json holds argv, env and limit

started.json is made first and only once: whoever makes it owns the run. exit.json is written last.
"""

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
    if not job or not claim(folder):
        return
    with open(folder / "tela.log", "ab") as log:
        try:
            code = subprocess.run(job["argv"], env=os.environ | job["env"], stdin=subprocess.DEVNULL, stdout=log,
                                  stderr=log, cwd=folder, timeout=job["limit"], check=False).returncode
            error = None
        except subprocess.TimeoutExpired:
            code, error = None, f"stopped after {job['limit'] // 60} minutes"
        except OSError as e:
            code, error = None, str(e)
    files.write(folder / "exit.json", dict(code=code, error=error, seconds=round(time.time() - began, 1)))


if __name__ == "__main__":
    main()
