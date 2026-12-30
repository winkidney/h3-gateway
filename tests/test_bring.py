"""Copying results from a machine whose file interface is made up."""

import base64
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from h3_gateway.colab import bring as b


class Machine:
    def __init__(self, files):
        self.files, self.asked, self.breaks, self.sizes = files, [], 0, {}

    def get(self, url, params, timeout):
        path = url.split("/api/contents/content/ComfyUI/output/")[1]
        self.asked.append(path)
        if self.breaks:
            self.breaks -= 1
            raise ConnectionError("https://secret-token")
        if path in self.files:
            return self.answer(base64.encodebytes(self.files[path]).decode())
        inside = [p.removeprefix(path + "/") for p in self.files if p.startswith(path + "/")]
        if not inside:
            return types.SimpleNamespace(status_code=404)
        return self.answer([dict(name=n, type="directory") for n in sorted({p.split("/")[0] for p in inside if "/" in p})]
                           + [dict(name=p, type="file", size=self.sizes.get(p, len(self.files[f"{path}/{p}"]))) for p in inside if "/" not in p])

    def answer(self, content):
        return types.SimpleNamespace(status_code=200, json=lambda: dict(content=content))


class Bring(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name) / "out"
        self.machine = Machine({"take/frames/0.png": b"\x00\xff" * 500, "take/frames/1.png": b"b", "take/sound.wav": b"c", "other/x": b"d"})
        p = mock.patch.object(b.time, "sleep")
        p.start(), self.addCleanup(p.stop)

    def bring(self, folder="take"):
        return b.bring(b.Files(self.machine.get, types.SimpleNamespace(url="https://a/", token="secret-token")), folder, self.out)

    def test_a_folder_and_again(self):
        self.machine.breaks = 2
        self.assertEqual(self.bring()["files"], 3)
        self.assertEqual({str(p.relative_to(self.out)): p.read_bytes() for p in self.out.rglob("*") if p.is_file()},
                         {k.removeprefix("take/"): v for k, v in self.machine.files.items() if k.startswith("take/")})
        (self.out / "sound.wav").unlink()
        self.machine.asked.clear()
        self.bring()
        self.assertEqual(self.machine.asked, ["take", "take/frames", "take/sound.wav"])

    def test_refused(self):
        for folder, words in (("none", "no such folder"), ("../models", "inside"), ("/etc", "inside"), ("", "inside")):
            with self.assertRaisesRegex(b.Failed, words):
                self.bring(folder)
        self.machine.sizes["sound.wav"] = 99
        with self.assertRaisesRegex(b.Failed, "still being written"):
            self.bring()
        self.machine.breaks = 99
        with self.assertRaises(b.Failed) as seen:
            self.bring()
        self.assertNotIn("secret", str(seen.exception))


if __name__ == "__main__":
    unittest.main()
