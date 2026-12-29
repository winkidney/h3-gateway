"""fetch.py against sources on this computer that fail in every way real ones do."""

import hashlib
import http.server
import random
import tempfile
import threading
import unittest
from pathlib import Path

from h3_gateway import fetch

DATA = random.Random(1).randbytes(300_000)
SHA = hashlib.sha256(DATA).hexdigest()


class Source(http.server.BaseHTTPRequestHandler):
    """The first part of the path says how it behaves."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        kind = self.path.split("/")[1]
        start = int(self.headers.get("Range", "bytes=0-")[6:-1])
        self.server.asked.append((kind, start))
        if kind.isdecimal():
            return self.send_error(int(kind))
        data, status = DATA[start:], 206 if start else 200
        if kind == "other":
            data = bytes(len(data))
        if kind == "norange":
            data, status = DATA, 200
        self.send_response(status)
        self.send_header("Content-Type", "text/html" if kind == "page" else "application/octet-stream")
        self.send_header("Content-Length", str(len(data) + (5 if kind == "longer" else 0)))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{len(DATA) - 1}/{len(DATA)}")
        self.end_headers()
        self.wfile.write(data[:100_000] if kind == "breaks" else data[:0] if kind == "empty" else data)


class Fetch(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Source)
        self.server.asked = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close), self.addCleanup(self.server.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.target = Path(folder.name) / "models" / "w.safetensors"
        self.part = self.target.with_name("w.safetensors.part")

    def get(self, *kinds):
        urls = [f"http://127.0.0.1:{self.server.server_port}/{k}/w" for k in kinds]
        return fetch.fetch(urls, self.target, len(DATA), SHA, lambda text: None)

    def test_the_first_that_delivers(self):
        self.get("good", "404")
        self.assertEqual((self.target.read_bytes(), self.server.asked), (DATA, [("good", 0)]))
        self.assertFalse(self.part.exists())
        self.assertEqual(self.get("404"), "already here")

    def test_faults_move_on(self):
        for kind in ("404", "502", "page", "longer", "other", "empty"):
            with self.subTest(kind):
                self.target.unlink(missing_ok=True)
                self.server.asked.clear()
                self.get(kind, "good")
                self.assertEqual(self.target.read_bytes(), DATA)
                self.assertEqual(self.server.asked, [(kind, 0), ("good", 0)])

    def test_a_partial_file_goes_on_elsewhere(self):
        self.get("breaks", "good")
        self.assertEqual(self.target.read_bytes(), DATA)
        self.assertEqual(self.server.asked, [("breaks", 0), ("breaks", 100_000), ("breaks", 200_000)])
        self.target.unlink()
        self.server.asked.clear()
        self.part.write_bytes(DATA[:50_000])
        self.get("404", "norange", "good")
        self.assertEqual(self.target.read_bytes(), DATA)
        self.assertEqual(self.server.asked, [("404", 50_000), ("norange", 50_000), ("good", 50_000)])

    def test_wrong_bytes_of_an_earlier_source_get_a_clean_try(self):
        self.part.parent.mkdir()
        self.part.write_bytes(b"x" * 1000)
        self.get("good")
        self.assertEqual((self.target.read_bytes(), self.server.asked), (DATA, [("good", 1000), ("good", 0)]))

    def test_the_clean_try_does_not_count_drops(self):
        self.part.parent.mkdir()
        self.part.write_bytes(b"x" * 1000)
        self.get("breaks")  # the only source: three parts with the wrong start, then all three again
        self.assertEqual((self.target.read_bytes(), self.server.asked[-3:]),
                         (DATA, [("breaks", 0), ("breaks", 100_000), ("breaks", 200_000)]))

    def test_all_fail_and_each_is_named(self):
        with self.assertRaises(fetch.FetchFailed) as caught:
            self.get("404", "502", "other")
        for words in ("HTTP 404", "HTTP 502", "wrong SHA-256"):
            self.assertIn(words, str(caught.exception))
        self.assertFalse(self.target.exists())

    def test_a_file_with_other_content_is_never_replaced(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"mine")
        with self.assertRaises(fetch.FetchFailed):
            self.get("good")
        self.assertEqual(self.target.read_bytes(), b"mine")

    def test_the_order_of_sources(self):
        urls = fetch.model_urls(dict(repo="a/b", revision="abc", file="c/d.safetensors"))
        self.assertEqual(urls, ["https://modelscope.cn/models/a/b/resolve/master/c/d.safetensors",
                                "https://hf-mirror.com/a/b/resolve/abc/c/d.safetensors",
                                "https://huggingface.co/a/b/resolve/abc/c/d.safetensors"])


if __name__ == "__main__":
    unittest.main()
