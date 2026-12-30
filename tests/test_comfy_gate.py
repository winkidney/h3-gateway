"""The gate in front of ComfyUI, with a made-up machine: real sockets, no Colab."""

import contextlib
import http.client
import io
import json
import socket
import socketserver
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from h3_gateway import comfy_gate, config, files
from h3_gateway.backends.base import Failed
from h3_gateway.colab import control


class Echo(socketserver.BaseRequestHandler):
    """Sends everything back as it came, after a line of its own."""

    def handle(self):
        self.request.sendall(b"hello\n")
        while block := self.request.recv(65536):
            self.request.sendall(block)


class Gate(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "config.toml"
        self.echo = self.run_server(socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo))
        self.path.write_text(f"[colab]\nenabled = true\nport = {self.echo.server_address[1]}\n"
                             '[comfy]\nenabled = true\nport = 0\npreset = "mine"\ngpus = ["G4", "L4"]\n')
        self.cfg = config.load(self.path)
        self.gate = self.run_server(comfy_gate.server(self.cfg))
        self.cfg["comfy"]["port"] = self.gate.port
        self.machine = self.gate.machine
        self.go, self.calls, self.fails = threading.Event(), [], None
        self.addCleanup(self.go.set)
        self.machine.colab.control = self.control

    def run_server(self, made):
        made.daemon_threads = True
        threading.Thread(target=made.serve_forever, daemon=True).start()
        self.addCleanup(made.server_close), self.addCleanup(made.shutdown)
        return made

    def control(self, *args):
        self.calls.append(args)
        self.go.wait(10)
        if self.fails:
            raise Failed(self.fails)
        self.state("ready")

    def state(self, phase, preset="mine"):
        files.write(self.machine.colab.state, dict(phase=phase, preset=preset, gpu="G4"))

    def ask(self, method="GET", path="/system_stats", body=None, **headers):
        line = http.client.HTTPConnection("127.0.0.1", self.gate.port, timeout=10)
        with contextlib.closing(line):
            line.request(method, path, body=body, headers=headers)
            answer = line.getresponse()
            return answer.status, json.loads(answer.read()), answer.headers

    def until(self, what):
        end = time.monotonic() + 5
        while not what():
            self.assertLess(time.monotonic(), end)
            time.sleep(.01)

    def test_every_byte_goes_through(self):
        self.state("ready")
        head = f"GET /ws?clientId=1 HTTP/1.1\r\nHost: localhost:{self.gate.port}\r\nUpgrade: websocket\r\nX-Odd:  two  spaces\r\n\r\n".encode()
        data = head + bytes(range(256)) * 20000
        with socket.create_connection(("127.0.0.1", self.gate.port), timeout=10) as line:
            def send():
                line.sendall(head[:20]), time.sleep(.05), line.sendall(data[20:]), line.shutdown(socket.SHUT_WR)
            threading.Thread(target=send, daemon=True).start()
            seen = b""
            while block := line.recv(65536):
                seen += block
        self.assertTrue(seen == b"hello\n" + data)
        self.assertEqual(self.calls, [])

    def test_only_work_starts_a_machine(self):
        for method, path in (("GET", "/"), ("GET", "/prompt"), ("GET", "/ws"), ("POST", "/queue"), ("POST", "/interrupt")):
            code, body, headers = self.ask(method, path)
            self.assertEqual((code, body["phase"], headers["Retry-After"]), (503, "off", "15"))
        self.assertEqual(self.calls, [])
        # A big body is read to its end, so that the caller sees the answer.
        code, body, _ = self.ask("POST", "/api/upload/image", b"x" * 5_000_000)
        self.assertEqual((code, body["phase"]), (503, "starting"))
        self.ask("POST", "/prompt", b"{}")
        self.until(lambda: self.calls)
        self.assertEqual(self.calls, [("up", "--who", "comfy", "--preset", "mine", "--gpu", "G4,L4", "--wait-gpu", "30", "--approved")])
        self.state("installing")
        self.assertIn("installing", self.ask()[1]["error"]["message"])
        self.go.set()
        self.until(lambda: self.machine.look()[0] == "ready")

    def test_a_failed_start_is_told_and_not_repeated_at_once(self):
        self.fails = "balance 40 is at or below the stop line 50"
        self.go.set()
        self.ask("POST", "/prompt", b"{}")
        self.until(lambda: self.machine.why and not self.machine.booting)
        code, body, _ = self.ask("POST", "/prompt", b"{}")
        self.assertEqual((code, body["phase"], len(self.calls)), (503, "failed", 1))
        self.assertIn("stop line", body["error"]["message"])
        with self.assertRaisesRegex(Failed, "stop line"):
            comfy_gate.up(self.cfg, mock.Mock())
        self.machine.not_before = 0
        self.ask("POST", "/prompt", b"{}")
        self.until(lambda: len(self.calls) == 2)

    def test_other_work_is_left_alone(self):
        self.state("ready", preset="fl2va")
        code, body, _ = self.ask("POST", "/prompt", b"{}")
        self.assertEqual((code, body["phase"], self.calls), (503, "in_use", []))

    def test_the_tunnel_is_down(self):
        self.state("ready")
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.machine.port = free.getsockname()[1]
            self.assertEqual(self.ask()[1]["phase"], "reconnecting")

    def test_web_pages_are_refused(self):
        self.state("ready")
        for headers in (dict(Host="evil.example"), dict(Origin="https://evil.example"), dict(Origin="null")):
            self.assertEqual(self.ask("POST", "/prompt", b"{}", **headers)[0], 403)
        self.assertEqual(self.calls, [])

    def test_up_waits_until_it_answers(self):
        said = []
        self.go.set()
        with mock.patch.object(comfy_gate, "ask", side_effect=[("off", "off"), ("starting", "a"), ("installing", "b"), ("ready", "c")]) as ask, \
                mock.patch.object(comfy_gate.time, "sleep"):
            comfy_gate.up(self.cfg, said.append)
        self.assertEqual((said, ask.call_args_list[1].args[1:]), (["a", "b", "c"], ("POST", "/prompt")))

    def test_settings(self):
        for text, words in (('[comfy]\nenabled = true', "colab"), ('[comfy]\ngpus = ["B200"]', "comfy.gpus"), ("[comfy]\ngpus = []", "comfy.gpus"),
                            ("[comfy]\nwait_gpu_minutes = -1", "negative")):
            self.path.write_text(text)
            with self.assertRaisesRegex(SystemExit, words):
                config.load(self.path)


class Nodes(unittest.TestCase):
    def test_linked_folders_are_sent_whole(self):
        with tempfile.TemporaryDirectory() as folder:
            top = Path(folder)
            (top / "project").mkdir(), (top / "nodes").mkdir()
            (top / "project/work.py").write_text("x = 1")
            (top / "nodes/__init__.py").touch()
            (top / "nodes/project").symlink_to(top / "project")
            with mock.patch.object(control, "remote_ok") as sent:
                control.send_nodes([top / "nodes"])
            with tarfile.open(fileobj=io.BytesIO(sent.call_args.args[1])) as tar:
                self.assertEqual(tar.extractfile("nodes/project/work.py").read(), b"x = 1")


if __name__ == "__main__":
    unittest.main()
