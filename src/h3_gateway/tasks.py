"""The queue. Each task is a folder with task.json, its pictures, and in the end its video; it survives a restart."""

import io
import json
import secrets
import shutil
import sys
import threading
import time
import uuid

from PIL import Image

from . import files


class Tasks:
    def __init__(self, folder):
        self.folder, self.lock, self.rows = folder, threading.RLock(), {}
        folder.mkdir(parents=True, exist_ok=True)
        for path in folder.glob("*/task.json"):
            try:
                task = json.loads(path.read_text(encoding="utf-8"))
                self.rows[task["id"]] = task
            except (OSError, ValueError, KeyError):
                print(f"skipped unreadable {path}", file=sys.stderr, flush=True)

    def path(self, task_id, name=""):
        return self.folder / task_id / name

    def add(self, spec, pictures):
        now = time.time()
        # Seeds start at 1: tela takes 0 as "any".
        task = dict(spec, id=str(uuid.uuid4()), status="queued", created=now, updated=now, started=None, attempts=0,
                    backend=None, error=None, seed=1 + secrets.randbelow(2**32 - 1), pictures=sorted(pictures))
        home = self.path(task["id"])
        home.mkdir()
        try:
            for role, data in pictures.items():
                with Image.open(io.BytesIO(data)) as image:  # one format for every engine, whatever was sent
                    image.convert("RGB").save(home / f"{role}.png")
            with self.lock:
                files.write(home / "task.json", task)
                self.rows[task["id"]] = task
        except BaseException:
            shutil.rmtree(home, ignore_errors=True)
            raise
        return dict(task)

    def change(self, task_id, **values):
        with self.lock:
            task = self.rows[task_id]
            changed = task | values | dict(updated=time.time())
            files.write(self.path(task_id, "task.json"), changed)
            task.update(changed)
            return dict(task)

    def get(self, task_id):
        with self.lock:
            task = self.rows.get(task_id)
            return dict(task) if task else None

    def having(self, *status):
        """Copies, oldest first."""
        with self.lock:
            return sorted((dict(t) for t in self.rows.values() if t["status"] in status), key=lambda t: t["created"])

    def forget_old(self, days):
        with self.lock:
            for task in self.having("succeeded", "failed"):
                if time.time() - task["updated"] > days * 86400:
                    del self.rows[task["id"]]
                    shutil.rmtree(self.path(task["id"]), ignore_errors=True)
