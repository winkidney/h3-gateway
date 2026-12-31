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

from h3_gateway import cli, comfy_gate, config, files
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
                             '[comfy]\nenabled = true\nport = 0\npreset = "mine"\n')
        self.cfg = config.load(self.path)
        self.gate = self.run_server(comfy_gate.server(self.cfg))
        self.cfg["comfy"]["port"] = self.gate.port
        self.machine = self.gate.machine
        self.machine.colab.control = mock.Mock(side_effect=AssertionError("no request may start a machine"))

    def run_server(self, made):
        made.daemon_threads = True
        threading.Thread(target=made.serve_forever, daemon=True).start()
        self.addCleanup(made.server_close), self.addCleanup(made.shutdown)
        return made

    def state(self, phase, preset="mine"):
        files.write(self.machine.colab.state, dict(phase=phase, preset=preset, gpu="G4"))

    def ask(self, method="GET", path="/system_stats", body=None, **headers):
        line = http.client.HTTPConnection("127.0.0.1", self.gate.port, timeout=10)
        with contextlib.closing(line):
            line.request(method, path, body=body, headers=headers)
            answer = line.getresponse()
            return answer.status, json.loads(answer.read()), answer.headers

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

    def test_nothing_starts_a_machine(self):
        for method, path, body in (("GET", "/", None), ("GET", "/ws", None), ("POST", "/queue", b"{}"), ("POST", "/prompt", b"{}"),
                                   ("POST", "/api/upload/image", b"x" * 5_000_000)):  # read to its end, so that the caller sees the answer
            code, told, headers = self.ask(method, path, body)
            self.assertEqual((code, told["phase"], headers["Retry-After"]), (503, "off", "15"))
            self.assertIn("connect one at https://colab.research.google.com/", told["error"]["message"])
        self.state("installing")
        self.assertIn("installing", self.ask()[1]["error"]["message"])
        self.state("ready")
        self.assertEqual(self.machine.look()[0], "ready")

    def test_other_work_is_left_alone(self):
        self.state("ready", preset="fl2va")
        code, body, _ = self.ask("POST", "/prompt", b"{}")
        self.assertEqual((code, body["phase"]), (503, "in_use"))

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

    def test_up_takes_over_a_machine_and_waits(self):
        said, start = [], mock.Mock()
        with mock.patch.object(comfy_gate, "ask", side_effect=[("off", "off"), ("installing", "b"), ("ready", "c")]), \
                mock.patch.object(comfy_gate.time, "sleep"):
            comfy_gate.up(self.cfg, said.append, start)
        self.assertEqual((said, start.call_count), (["b", "c"], 1))
        with mock.patch.object(comfy_gate, "ask", side_effect=Failed("nothing answers")), self.assertRaises(Failed):
            comfy_gate.up(self.cfg, said.append, start)  # the gateway is off: no units for nothing
        self.assertEqual(start.call_count, 1)

    def test_the_command_names_its_preset(self):
        with mock.patch.object(comfy_gate, "up", lambda cfg, say, start: start()), mock.patch.object(control, "main") as run:
            cli.main(["--config", str(self.path), "comfy", "up"])
        args = run.call_args.args[1]
        self.assertEqual((args.action, args.who, args.preset, args.ask), ("up", "comfy", "mine", False))
        self.assertEqual((args.hours, args.idle), (None, None))

    def test_limits_go_along(self):
        with mock.patch.object(comfy_gate, "up", lambda cfg, say, start: start()), mock.patch.object(control, "main") as run, \
                mock.patch.object(comfy_gate, "ask", side_effect=[("off", ""), ("ready", "")]):
            command = ["--config", str(self.path), "comfy", "up", "--take", "--hours", "3", "--idle", "60"]
            cli.main(command)
            self.assertEqual((run.call_args.args[1].hours, run.call_args.args[1].idle, run.call_args.args[1].take), (3, 60, True))
            with self.assertRaisesRegex(SystemExit, "colab extend"):
                cli.main(command)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.main([*command[:-1], "0"])

    def test_settings(self):
        for text, words in (('[comfy]\nenabled = true', "colab"), ('[comfy]\ngpus = ["G4"]', "unknown"), ("[comfy]\nwait_gpu_minutes = 1", "unknown")):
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
