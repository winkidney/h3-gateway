"""ComfyUI's own address on this computer, whether its Colab machine runs or not.

While the machine is ready, a connection is handed through byte for byte: pages, uploads, results, the websocket and the
routes of custom nodes all work as on ComfyUI itself. Without a machine the answer is 503 and says why, and a prompt or
an upload starts one. Looking never does: only work may cost units. No other machine ever stands in.
"""

import http.client
import io
import json
import re
import socket
import socketserver
import threading
import time
import traceback

from . import files
from .backends.base import Failed
from .backends.colab import Colab

WHO = "comfy"
MAX_HEAD = 64 * 1024
BLOCK = 256 * 1024
DRAIN, DRAIN_SECONDS = 256 * 1024**2, 20  # how much of a refused body is read, so that the caller gets to see the answer
STARTS = re.compile(r"(/api)?/(prompt|upload/[a-z]+)")
PAUSE = 60  # after a start that failed
WORDS = dict(connecting="connecting to the machine", installing="installing ComfyUI and the models")


class Machine:
    """The Colab machine as the gate sees it, and the start of one."""

    def __init__(self, cfg):
        self.cfg, self.colab, self.lock = cfg["comfy"], Colab(cfg), threading.Lock()
        self.port = cfg["colab"]["port"]
        self.booting, self.why, self.not_before = False, "", 0.0

    def look(self):
        """(phase, words); the phase is `ready` when connections can go through. Read from the file: this runs for
        every connection."""
        state = files.read(self.colab.state, None)
        if state and state["preset"] != self.cfg["preset"]:
            return "in_use", f"the Colab machine runs {state['preset']} for other work; it stops by itself when idle"
        if state and state["phase"] != "allocating":
            return state["phase"], f"{WORDS.get(state['phase'], state['phase'])} ({state['gpu']})"
        if state or self.booting:
            return "starting", f"asking Colab for {' or '.join(self.cfg['gpus'])}, up to {self.cfg['wait_gpu_minutes']} minutes"
        if self.why:
            return "failed", f"the last start failed: {self.why}"
        return "off", "no machine runs; a prompt or an upload starts one"

    def start(self):
        with self.lock:
            if self.booting or time.monotonic() < self.not_before or self.look()[0] not in ("off", "failed"):
                return
            self.booting, self.why = True, ""
        threading.Thread(target=self.boot, daemon=True).start()

    def boot(self):
        try:
            # Naming a card in [comfy] gpus is the user's approval of it; the balance limits hold all the same.
            self.colab.control("up", "--who", WHO, "--preset", self.cfg["preset"], "--gpu", ",".join(self.cfg["gpus"]),
                               "--wait-gpu", str(self.cfg["wait_gpu_minutes"]), "--approved")
        except Exception as e:
            self.why = str(e) if isinstance(e, Failed) else "internal error; see the service's log"
            self.not_before = time.monotonic() + PAUSE
            print(f"ComfyUI on Colab did not start: {e}", flush=True)
            if not isinstance(e, Failed):
                traceback.print_exc()
        finally:
            self.booting = False


def copy(source, target):
    """Until one side ends; the other then hears of it."""
    try:
        while block := source.recv(BLOCK):
            target.sendall(block)
    except OSError:
        for side in (source, target):
            close(side, socket.SHUT_RDWR)
    close(target, socket.SHUT_WR)


def close(side, how):
    try:
        side.shutdown(how)
    except OSError:
        pass  # it is closed already


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(60)
            self.serve()
        except OSError:
            pass  # the caller went away

    def serve(self):
        head = b""
        while b"\r\n\r\n" not in head:
            block = self.request.recv(BLOCK)
            if not block:
                return None
            head += block
            if b"\r\n\r\n" not in head and len(head) > MAX_HEAD:
                return self.refuse(431, "too_large", "the request's headers are too long")
        first, _, rest = head.partition(b"\r\n")
        try:
            method, path, _ = first.decode("ascii").split(" ")
            headers = http.client.parse_headers(io.BytesIO(rest))
        except (ValueError, http.client.HTTPException):
            return self.refuse(400, "bad_request", "this is not HTTP")
        size = headers.get("Content-Length", "")
        sent = len(head) - head.index(b"\r\n\r\n") - 4
        self.unread = int(size) - sent if re.fullmatch(r"[0-9]{1,15}", size) and "Expect" not in headers else 0
        # A web page the user has open could otherwise start a machine, or read results by pointing its own name here.
        # Later requests on the same connection are not seen here; ComfyUI itself refuses a foreign Origin.
        hosts = self.server.hosts
        if headers.get("Host") not in hosts or headers.get("Origin") not in (None, *(f"http://{h}" for h in hosts)):
            return self.refuse(403, "forbidden", "this service is for programs on this computer, on 127.0.0.1")
        machine = self.server.machine
        phase, words = machine.look()
        if phase == "ready":
            try:
                upstream = socket.create_connection(("127.0.0.1", machine.port), timeout=10)
            except OSError:
                return self.refuse(503, "reconnecting", "the connection to the machine is being restored", 5)
            return self.through(upstream, head)
        if method == "POST" and STARTS.fullmatch(path.split("?")[0]):
            machine.start()
            phase, words = machine.look()
        return self.refuse(503, phase, words + ("" if phase in ("off", "failed", "in_use") else "; send this again when it is ready"), 15)

    def through(self, upstream, head):
        with upstream:
            for side in (self.request, upstream):
                side.settimeout(None)  # a quiet websocket is fine
                side.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                side.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            upstream.sendall(head)
            back = threading.Thread(target=copy, args=(upstream, self.request), daemon=True)
            back.start()
            copy(self.request, upstream)
            back.join()

    def refuse(self, code, kind, message, again=None):
        end, left = time.monotonic() + DRAIN_SECONDS, min(getattr(self, "unread", 0), DRAIN)
        while left > 0 and time.monotonic() < end:  # closing while the caller still sends would lose the answer
            block = self.request.recv(min(left, BLOCK))
            if not block:
                break
            left -= len(block)
        # `error` has the shape of ComfyUI's own refusals, so that its page and clients show the words.
        body = json.dumps(dict(error=dict(type=kind, message=message, details="", extra_info={}), node_errors={}, phase=kind)).encode()
        lines = [f"HTTP/1.1 {code} {http.client.responses[code]}", "Content-Type: application/json", f"Content-Length: {len(body)}",
                 "Cache-Control: no-store", "Connection: close", *([f"Retry-After: {again}"] if again else [])]
        self.request.sendall("\r\n".join(lines).encode() + b"\r\n\r\n" + body)
        close(self.request, socket.SHUT_WR)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True
    request_queue_size = 64


def server(cfg, machine=None):
    made = Server(("127.0.0.1", cfg["comfy"]["port"]), Handler)
    made.port = made.server_address[1]
    made.machine = machine or Machine(cfg)
    made.hosts = {f"{name}:{made.port}" for name in ("127.0.0.1", "localhost")}
    return made


# ---------- the commands ----------

def ask(cfg, method="GET", path="/system_stats"):
    """(phase, words) from the running gate."""
    line = http.client.HTTPConnection("127.0.0.1", cfg["comfy"]["port"], timeout=60)
    try:
        line.request(method, path, body=b"{}" if method == "POST" else None, headers={"Content-Type": "application/json"})
        answer = line.getresponse()
        body = answer.read()
        if answer.status != 503:
            return "ready", f"ComfyUI answers on http://127.0.0.1:{cfg['comfy']['port']}"
        told = json.loads(body)
        return told["phase"], told["error"]["message"]
    except (OSError, http.client.HTTPException) as e:
        raise Failed(f"nothing answers on port {cfg['comfy']['port']} ({e}); is the gateway running, and [comfy] enabled?") from None
    finally:
        line.close()


def up(cfg, say):
    """Start the machine and wait. The service does the work: ending this command does not end the start."""
    phase, words = ask(cfg)
    if phase in ("off", "failed"):
        phase, words = ask(cfg, "POST", "/prompt")
    told = None
    while phase != "ready":
        if phase in ("off", "failed", "in_use"):
            raise Failed(words)
        if words != told:
            say(words)
            told = words
        time.sleep(5)
        phase, words = ask(cfg)
    say(words)
