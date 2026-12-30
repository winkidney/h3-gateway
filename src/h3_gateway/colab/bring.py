"""Copies a folder of ComfyUI's results here. Runs in the Python of the Colab CLI, for its sign-in.

There is one SSH connection to a machine, and it carries a few kilobytes per round trip: minutes for one clip's pictures
from another continent. This takes the file interface the CLI itself uses, several files at a time.

    bring.py SESSION FOLDER OUT      FOLDER lies in ComfyUI's output folder
"""

import base64
import concurrent.futures as futures
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote

ROOT = "content/ComfyUI/output"
WAYS = 8


class Failed(Exception):
    pass


class Files:
    def __init__(self, get, session):
        self.get, self.session = get, session

    def ask(self, path, **params):
        for attempt in range(4):
            try:
                answer = self.get(f"{self.session.url.rstrip('/')}/api/contents/{quote(path)}", timeout=(20, 120),
                                  params=dict(params, authuser="0", **{"colab-runtime-proxy-token": self.session.token}))
                if answer.status_code == 404:
                    raise Failed(f"no such folder or file on the machine: {path.removeprefix(ROOT + '/')}")
                if answer.status_code == 200:
                    return answer.json()
                why = f"HTTP {answer.status_code}"
            except (OSError, ValueError) as e:  # what `requests` raises are OSErrors; their text holds the token
                why = type(e).__name__
            time.sleep(2 * attempt + 1)
        raise Failed(f"could not read {path.removeprefix(ROOT + '/')}: {why}")

    def walk(self, path):
        for row in self.ask(path)["content"]:
            name = row["name"]
            if row["type"] == "directory":
                yield from self.walk(f"{path}/{name}")
            else:
                yield f"{path}/{name}", row.get("size")

    def save(self, path, size, target):
        if size is not None and target.is_file() and target.stat().st_size == size:
            return 0  # from an earlier, broken-off run
        data = base64.b64decode(self.ask(path, content=1, type="file", format="base64")["content"])
        if size is not None and len(data) != size:
            raise Failed(f"{path.removeprefix(ROOT + '/')} is still being written")
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        part.write_bytes(data)
        part.replace(target)
        return len(data)


def bring(files, folder, out):
    parts = Path(folder).parts
    if not parts or ".." in parts or Path(folder).is_absolute():
        raise Failed("name a folder inside ComfyUI's output folder")
    top, out = f"{ROOT}/{'/'.join(parts)}", Path(out).resolve()
    began, rows = time.monotonic(), []
    for path, size in files.walk(top):
        target = (out / path.removeprefix(top + "/")).resolve()
        if not target.is_relative_to(out):
            raise Failed(f"a strange file name on the machine: {path!r}")
        rows.append((path, size, target))
    with futures.ThreadPoolExecutor(WAYS) as pool:
        jobs = [pool.submit(files.save, *row) for row in rows]
        try:
            got = sum(job.result() for job in jobs)
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return dict(files=len(rows), megabytes=round(got / 1e6, 1), seconds=round(time.monotonic() - began), out=str(out))


if __name__ == "__main__":
    import requests
    from bridge import prefer_ipv4  # lies beside this file
    from colab_cli.common import state
    prefer_ipv4()
    try:
        print(json.dumps(bring(Files(requests.get, state.get_session(sys.argv[1])), *sys.argv[2:4])))
    except Failed as e:
        print(e, file=sys.stderr)
        sys.exit(1)
