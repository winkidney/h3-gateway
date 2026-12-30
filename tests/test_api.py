"""Requests and answers over real HTTP, with a scheduler that only takes or refuses."""

import base64
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

from h3_gateway import api
from h3_gateway.tasks import Tasks

KEY = "h3-test-key-0123456789"
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def png(width=768, height=768, cut=None):
    out = io.BytesIO()
    Image.effect_noise((width, height), 50).save(out, "PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()[:cut]).decode()


def request(*roles, size=(768, 768), **change):
    return dict(model="MiniMax-H3", resolution="768P", duration=5, ratio="adaptive", generate_audio=False,
                content=[dict(type="text", text="a boat")] + [
                    dict(type="image_url", image_url=dict(url=png(*size)), role=r) for r in roles]) | change


class Requests(unittest.TestCase):
    def test_taken(self):
        spec, pictures = api.parse(request("first_frame", "last_frame", size=(640, 512)))
        self.assertEqual((spec["width"], spec["height"], spec["seconds"], spec["frames"], spec["audio"]), (640, 512, 5, 124, False))
        self.assertEqual(set(pictures), {"first_frame", "last_frame"})
        spec, _ = api.parse(request(ratio="16:9", resolution="480P"))
        self.assertEqual((spec["width"], spec["height"]), (864, 480))
        self.assertEqual(api.canvas("768P", "adaptive", (3000, 2000)), (1152, 768))
        self.assertEqual([api.frames(s) for s in (3, 5, 15)], [73, 124, 362])

    def test_refused_by_name(self):
        text = [dict(type="text", text="p")]

        def image(value):
            return request(content=[*text, dict(type="image_url", image_url=value)])
        for body, words in (([], "object"), (request(model="MiniMax-H3-Lite", ratio="1:1"), "model"),
                            (request(resolution="2K"), "resolution"), (request(resolution=["768P"]), "resolution"),
                            (request("first_frame", duration=2), "duration"), (request("first_frame", duration=16), "duration"),
                            (request("first_frame", duration=True), "duration"), (request("first_frame", duration=5.0), "duration"),
                            (request(), "ratio"), (request(ratio=["1:1"]), "ratio"),
                            (request("first_frame", "first_frame"), "more than one"),
                            (request("reference_image"), "only text"), (request("first_frame", callback_url="http://x"), "callback_url"),
                            (request(content=[dict(type="text", text=" ")]), "non-empty"),
                            (request(content=[dict(type="text", text="x" * 7001)]), "longer"), (request(content="p"), "non-empty"),
                            (request(content=[dict(type="text", text="\ud800")], ratio="1:1"), "valid text"),
                            (image(dict(url="http://a/b.png")), "inline"), (image("x"), "inline"), (image(None), "inline"),
                            (image(dict(url="data:image/png;base64,AAAA")), "read"), (image(dict(url=png(cut=9000))), "read"),
                            (request("first_frame", size=(1000, 200)), "ratio of")):
            with self.subTest(words), self.assertRaisesRegex(api.Refuse, words) as caught:
                api.parse(body)
            self.assertEqual(caught.exception.code, 400)


class Http(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tasks, self.refusal = Tasks(Path(folder.name) / "tasks"), None
        self.server = api.server(0, self.tasks, self, KEY)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close), self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def admit(self, spec):
        if self.refusal:
            raise self.refusal

    def ask(self, path, body=None, key=KEY, **headers):
        sent = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"} | headers)
        try:
            with DIRECT.open(sent, timeout=5) as reply:
                data = reply.read()
                return reply.status, json.loads(data) if "json" in reply.headers["Content-Type"] else data
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_a_clip_from_request_to_video(self):
        code, made = self.ask("/v2/video_generation", request("first_frame", "last_frame"))
        self.assertEqual((code, set(made)), (200, {"task_id"}))
        where, home = "/v2/query/video_generation/" + made["task_id"], self.tasks.path(made["task_id"])
        self.assertEqual({p.name for p in home.iterdir()}, {"task.json", "first_frame.png", "last_frame.png"})
        self.assertEqual(self.ask(where)[1]["task"]["status"], "queued")
        self.assertEqual(self.ask(f"/files/{made['task_id']}.mp4")[0], 404)
        (home / "video.mp4").write_bytes(b"video" * 100)
        self.tasks.change(made["task_id"], status="succeeded")
        task = self.ask(where)[1]["task"]
        self.assertTrue(task["content"]["url"].startswith(self.base + "/files/"))
        self.assertEqual(self.ask(task["content"]["url"][len(self.base):], key="none"), (200, b"video" * 100))
        self.tasks.change(made["task_id"], status="failed", error="why")
        self.assertEqual(self.ask(where)[1]["task"]["error"]["message"], "why")

    def test_refusals(self):
        body = request("first_frame")
        self.assertEqual(self.ask("/v2/video_generation", body, key="wrong")[0], 401)
        self.assertEqual(self.ask("/v2/query/video_generation/x", key="wrong")[0], 401)
        self.assertEqual(self.ask("/v2/video_generation", body, Host="evil.example")[0], 400)
        self.assertEqual(self.ask("/v2/video_generation", request("first_frame", duration=2))[1]["error"]["type"], "bad_request_error")
        self.assertEqual(self.ask("/v2/query/video_generation/none")[0], 404)
        self.assertEqual(self.ask("/files/../../api-token")[0], 404)
        self.refusal = api.Refuse(402, "insufficient balance")
        code, told = self.ask("/v2/video_generation", body)
        self.assertEqual((code, told["error"]["type"]), (402, "insufficient_balance_error"))
        self.assertEqual(self.tasks.rows, {})

    def test_no_key_by_default(self):
        self.server.token = None
        for key in ("anything", ""):
            code, made = self.ask("/v2/video_generation", request("first_frame"), key=key)
            self.assertEqual((code, self.ask("/v2/query/video_generation/" + made["task_id"], key=key)[0]), (200, 200))

    def test_web_pages_cannot_start_clips(self):
        self.server.token = None
        body = request("first_frame")
        self.assertEqual(self.ask("/v2/video_generation", body, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.ask("/v2/video_generation", body, Origin="null")[0], 403)
        self.assertEqual(self.ask("/v2/video_generation", body, **{"Content-Type": "text/plain"})[0], 400)
        self.assertEqual(self.tasks.rows, {})

    def test_a_refusal_reaches_a_caller_that_still_sends(self):
        big = dict(prompt="x" * 6_000_000)
        for _ in range(5):
            self.assertEqual(self.ask("/v2/video_generation", big, key="wrong")[0], 401)
            self.assertEqual(self.ask("/other", big)[0], 404)
        self.assertEqual(self.ask("/v2/video_generation", dict(prompt="x" * 65 * 1024**2))[0], 413)

    def test_nothing_queued_is_never_a_5xx(self):
        body = request("first_frame")
        with mock.patch("h3_gateway.files.write", side_effect=OSError(28, "disk full")):
            self.assertEqual(self.ask("/v2/video_generation", body)[0], 429)
        self.assertEqual((self.tasks.rows, list(self.tasks.folder.iterdir())), ({}, []))
        self.refusal = StopIteration()
        self.assertEqual(self.ask("/v2/video_generation", body)[0], 429)
        with mock.patch.object(Image, "open", side_effect=RuntimeError("bad AVIF")):
            self.assertEqual(self.ask("/v2/video_generation", body)[0], 400)

    def test_only_this_computer(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
