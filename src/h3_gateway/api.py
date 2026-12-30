"""The paths and answers of MiniMax's own V2 video API, on 127.0.0.1 only.

POST /v2/video_generation answers at once with a task_id; GET /v2/query/video_generation/<task_id> tells its state and,
when it is done, the address of the video. Text, a first frame, and first and last frames.
"""

import base64
import hmac
import http.server
import io
import json
import os
import re
import shutil
import sys
import time
import traceback
import uuid

from PIL import Image

MODEL = "MiniMax-H3"
MAX_BODY = 64 * 1024**2
DRAIN, DRAIN_SECONDS = 256 * 1024**2, 20  # how much of a refused body is read, so that the caller gets to see the answer
MAX_PROMPT = 7000
SECONDS = range(3, 16)  # MiniMax starts at 4
SHORT_SIDE = {"480P": 480, "768P": 768}
RATIOS = {"21:9": 21 / 9, "16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1, "3:4": 3 / 4, "9:16": 9 / 16}
KINDS = {400: "bad_request_error", 401: "authorized_error", 402: "insufficient_balance_error", 404: "not_found_error",
         403: "authorized_error", 413: "bad_request_error", 429: "rate_limit_error", 500: "server_error"}


class Refuse(Exception):
    """The request is not taken. Always 4xx: callers read 5xx as "it may be running"."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def picture(url):
    """The bytes and size of an inline picture."""
    found = re.match(r"data:image/[a-z0-9.+-]+;base64,", url[:80]) if isinstance(url, str) else None
    if not found:
        raise Refuse(400, "invalid params, a picture has to be sent inline as data:image/<format>;base64,…")
    try:
        data = base64.b64decode(url[found.end():], validate=True)
        with Image.open(io.BytesIO(data)) as image:
            size = image.size
            if all(64 <= side <= 5760 for side in size):
                image.load()  # every pixel, so that a cut-off file is refused here and not while the task is saved
    except Exception:  # Pillow's decoders raise nearly anything on damaged files
        raise Refuse(400, "invalid params, a picture could not be read") from None
    if not all(64 <= side <= 5760 for side in size) or not 0.4 <= size[0] / size[1] <= 2.5:
        raise Refuse(400, "invalid params, a picture needs sides of 64 to 5760 pixels and a ratio of 0.4 to 2.5")
    return data, size


def canvas(resolution, ratio, size=None):
    """Width and height of the clip. A picture that is already small enough keeps its own size."""
    short = SHORT_SIDE[resolution]
    if size:
        scale = min(1, short / min(size))
        width, height = size[0] * scale, size[1] * scale
    else:
        width, height = (short * RATIOS[ratio], short) if RATIOS[ratio] >= 1 else (short, short / RATIOS[ratio])
    return max(32, round(width / 32) * 32), max(32, round(height / 32) * 32)


def frames(seconds):
    """H3 makes 17k+5 frames at 24 fps."""
    n = max(5, round(seconds * 24))
    return n + (5 - n % 17) % 17


def parse(body):
    """Check a request. Returns what to render, and the pictures by role. Nothing is ignored silently."""
    if not isinstance(body, dict):
        raise Refuse(400, "invalid params, the body has to be a JSON object")
    if body.get("model") != MODEL:
        raise Refuse(400, f"invalid params, this service only has the model {MODEL}")
    for key in ("callback_url", "extra"):
        if body.get(key):
            raise Refuse(400, f"invalid params, {key} is not supported here")
    resolution, seconds, ratio = body.get("resolution"), body.get("duration"), body.get("ratio", "adaptive")
    if not isinstance(resolution, str) or resolution not in SHORT_SIDE:
        raise Refuse(400, f"invalid params, resolution has to be {' or '.join(SHORT_SIDE)}")
    if type(seconds) is not int or seconds not in SECONDS:
        raise Refuse(400, f"invalid params, duration has to be {SECONDS[0]} to {SECONDS[-1]} whole seconds")
    if body.get("response_format", "task") not in ("task", "flat"):
        raise Refuse(400, "invalid params, response_format has to be task or flat")
    audio = body.get("generate_audio", True)
    if type(audio) is not bool:
        raise Refuse(400, "invalid params, generate_audio has to be true or false")
    texts, pictures, content = [], {}, body.get("content")
    for item in content if isinstance(content, list) else []:
        kind = item.get("type") if isinstance(item, dict) else None
        if kind == "text" and isinstance(item.get("text"), str):
            texts.append(item["text"])
        elif kind == "image_url" and item.get("role") in (None, "first_frame", "last_frame"):
            role, image = item.get("role") or "first_frame", item.get("image_url")
            if role in pictures:
                raise Refuse(400, f"invalid params, more than one {role}")
            pictures[role] = picture(image.get("url") if isinstance(image, dict) else None)
        else:
            raise Refuse(400, "invalid params, only text and a first_frame and last_frame picture are supported here")
    prompt = "\n".join(texts)
    if not prompt.strip():
        raise Refuse(400, "invalid params, content must include a non-empty text item (prompt is required)")
    if len(prompt) > MAX_PROMPT:
        raise Refuse(400, f"invalid params, the prompt is longer than {MAX_PROMPT} characters")
    try:
        prompt.encode()
    except UnicodeEncodeError:
        raise Refuse(400, "invalid params, the prompt is not valid text") from None
    if not pictures and (not isinstance(ratio, str) or ratio not in RATIOS):
        raise Refuse(400, "invalid params, ratio is required without a picture: " + ", ".join(RATIOS))
    first = pictures.get("first_frame") or pictures.get("last_frame")
    width, height = canvas(resolution, ratio, first and first[1])
    spec = dict(prompt=prompt, seconds=seconds, frames=frames(seconds), resolution=resolution,
                ratio="adaptive" if pictures else ratio, width=width, height=height, audio=audio,
                flat=body.get("response_format") == "flat")
    return spec, {role: data for role, (data, _) in pictures.items()}


def answer(task, base):
    """A task as MiniMax's query endpoint tells it."""
    shown = dict(id=task["id"], model=MODEL, status=task["status"], created_at=int(task["created"]),
                 updated_at=int(task["updated"]), resolution=task["resolution"], duration=task["seconds"],
                 ratio=task["ratio"], task_type="generation", modality="video")
    if task["status"] == "succeeded":
        shown |= dict(content=dict(url=f"{base}/files/{task['id']}.mp4"),
                      usage=dict(total_seconds=task["seconds"], input_seconds=0, output_seconds=task["seconds"]))
    if task["status"] == "failed":
        shown["error"] = dict(code="1000", message=task["error"])
    return shown if task["flat"] else dict(task=shown)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, form, *args):
        if self.command != "GET":
            print(self.command, self.path, args[1] if len(args) > 1 else "", file=sys.stderr, flush=True)

    def out(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if code >= 400:
            self.send_header("Connection", "close")  # the body may not have been read
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def drain(self):
        """Closing while the caller still sends would reset the connection, and the refusal would be lost."""
        left = min(self.unread, DRAIN)
        self.unread, end = 0, time.monotonic() + DRAIN_SECONDS
        while left > 0 and time.monotonic() < end:
            block = self.rfile.read1(min(left, 1024**2))
            if not block:
                break
            left -= len(block)

    def refuse(self, code, message):
        self.drain()
        self.out(code, dict(type="error", error=dict(type=KINDS.get(code, "server_error"), message=message, http_code=str(code)),
                            request_id=uuid.uuid4().hex))

    def handled(self, work):
        size = self.headers.get("Content-Length", "")
        self.unread = int(size) if re.fullmatch(r"[0-9]{1,15}", size) else 0
        try:
            # A web page that points its own name at this computer sends that name.
            if self.headers.get("Host") not in self.server.hosts:
                raise Refuse(400, "this service only answers on 127.0.0.1")
            work()
        except Refuse as e:
            self.refuse(e.code, str(e))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception:
            traceback.print_exc()
            self.refuse(500, "internal error")

    def signed(self):
        """Without a key set up, whatever is sent as one is fine: programs that insist on a key can send any text."""
        if self.server.token is None:
            return
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), b"Bearer " + self.server.token.encode()):
            raise Refuse(401, "login fail: send this service's key as Authorization: Bearer <key>")

    def do_POST(self):
        self.handled(self.create)

    def do_GET(self):
        self.handled(self.look)

    def create(self):
        self.signed()
        if self.path != "/v2/video_generation":
            raise Refuse(404, "no such path")
        # A web page the user has open may send here without being able to read the answer; a clip costs units all the
        # same. A page's request names its origin, and cannot have this content type without asking first.
        if self.headers.get("Origin") not in (None, *(f"http://{host}" for host in self.server.hosts)):
            raise Refuse(403, "web pages cannot use this service")
        if self.headers.get_content_type() != "application/json":
            raise Refuse(400, "invalid params, send the body as Content-Type: application/json")
        size = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,12}", size) or int(size) > MAX_BODY:
            raise Refuse(413, "invalid params, the body needs a length of at most 64 MB")
        data, self.unread = self.rfile.read(int(size)), 0
        try:
            body = json.loads(data)
        except (ValueError, RecursionError):
            raise Refuse(400, "invalid params, the body is not JSON") from None
        try:
            spec, pictures = parse(body)
            self.server.scheduler.admit(spec)
            task = self.server.tasks.add(spec, pictures)
        except Refuse:
            raise
        except Exception as e:  # a full disk, for one. Nothing is queued, and a 5xx would leave the caller in doubt.
            traceback.print_exc()
            raise Refuse(429, f"nothing was started, the service has a problem: {type(e).__name__}") from None
        self.out(200, dict(task_id=task["id"]))

    def look(self):
        if self.path == "/health":
            return self.out(200, dict(ok=True))
        if found := re.fullmatch(r"/files/([0-9a-f-]{36})\.mp4", self.path):
            return self.video(found[1])  # like MiniMax's signed addresses: the id is the secret
        self.signed()
        found = re.fullmatch(r"/v2/query/video_generation/([^/?]+)", self.path)
        task = found and self.server.tasks.get(found[1])
        if not task:
            raise Refuse(404, "invalid task_id" if found else "no such path")
        self.out(200, answer(task, f"http://{self.headers['Host']}"))

    def video(self, task_id):
        task = self.server.tasks.get(task_id)
        if not task or task["status"] != "succeeded":
            raise Refuse(404, "no such video")
        try:
            stream = open(self.server.tasks.path(task_id, "video.mp4"), "rb")
        except FileNotFoundError:
            raise Refuse(404, "no such video") from None
        with stream:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
            self.end_headers()
            shutil.copyfileobj(stream, self.wfile)


def server(port, tasks, scheduler, token=None):
    """`token` is the key callers have to send; None asks for none."""
    made = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    made.daemon_threads = True
    made.tasks, made.scheduler, made.token = tasks, scheduler, token
    made.hosts = {f"{name}:{made.server_port}" for name in ("127.0.0.1", "localhost")}
    return made
