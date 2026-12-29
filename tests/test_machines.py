"""Scheduling, both machines, and restarts. The clips run in real systemd user units; tela and colabctl.py are made up."""

import json
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

import fakes
from test_api import DIRECT, request

from h3_gateway import api, cli, config, fetch, files, job, scheduler
from h3_gateway.backends import colab, local
from h3_gateway.backends.colab import Colab, graph
from h3_gateway.backends.local import Local
from h3_gateway.engines.tela import Tela, knots
from h3_gateway.scheduler import ATTEMPTS, Scheduler
from h3_gateway.tasks import Tasks


class Case(unittest.TestCase):
    installed, change = True, {}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patch in fakes.patched():
            patch.start()
            self.addCleanup(patch.stop)
        self.top = Path(folder.name)
        self.cfg = fakes.setting(self.top, **self.change)
        self.engine = fakes.install(self.cfg) if self.installed else None
        self.card, self.ram = (9000, 0), 30000
        self.make()

    def make(self):
        self.tasks = Tasks(self.cfg["data"] / "tasks")
        self.local = Local(self.cfg, lambda: self.card, lambda: self.ram)
        self.colab = Colab(self.cfg)
        self.scheduler = Scheduler(self.cfg, self.tasks, self.local, self.colab)

    def add(self, **change):
        return self.tasks.add(*api.parse(request("first_frame", "last_frame", **change)))["id"]

    def until(self, true, step=True):
        end = time.time() + 15
        while not true():
            if step:
                self.scheduler.step()
            time.sleep(.02)
            self.assertLess(time.time(), end, f"took too long: {[(t['status'], t['error']) for t in self.tasks.rows.values()]}")

    def status(self, task_id):
        return self.tasks.get(task_id)["status"]

    def calls(self, command=None):
        path = self.top / "colab/calls"
        rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if command in (None, r[0])]

    def runs(self):
        return (self.engine / "runs").read_text().splitlines() if (self.engine / "runs").exists() else []

    def trouble(self, **reasons):
        (self.top / "colab/fail.json").write_text(json.dumps(reasons))

    def go(self):
        (self.engine / "go").touch()


class Here(Case):
    def test_the_idle_card_comes_first(self):
        self.go()
        first, second = self.add(), self.add()
        self.until(lambda: self.status(first) == self.status(second) == "succeeded")
        self.assertEqual(self.tasks.path(first, "video.mp4").read_bytes(), b"local video")
        self.assertEqual((len(self.runs()), self.calls("up"), self.calls("run")), (2, [], []))
        self.until(lambda: self.scheduler.speed.rows.get("local:int8", [])[1:], step=False)

    def test_one_at_a_time(self):
        first, second = self.add(), self.add()
        self.until(lambda: self.runs())
        for _ in range(5):
            self.scheduler.step()
        self.assertEqual((self.status(first), self.status(second), len(self.runs())), ("running", "queued", 1))
        self.go()
        self.until(lambda: self.status(second) == "succeeded")

    def test_a_card_in_use_is_left_alone(self):
        self.go()
        task = self.add()
        for self.card, self.ram, words in (((3000, 0), 30000, "3000 MiB of the card"), ((9000, 90), 30000, "busy"),
                                           ((9000, 0), 4000, "4000 MiB of memory"), (None, 30000, "does not answer")):
            with self.subTest(words):
                self.scheduler.step()
                self.assertEqual((self.status(task), self.runs()), ("queued", []))
                self.assertIn(words, self.local.why)
        self.card = (9000, 0)
        self.until(lambda: self.status(task) == "succeeded")

    def test_a_failed_clip_is_not_repeated(self):
        (self.engine / "fail").write_text("CUDA out of memory")
        self.go()
        task = self.add()
        self.until(lambda: self.status(task) == "failed")
        self.assertIn("out of memory", self.tasks.get(task)["error"])
        self.assertEqual(len(self.runs()), 1)

    def test_a_killed_clip_is_tried_again(self):
        task = self.add()
        for n in range(1, ATTEMPTS + 1):
            self.until(lambda: len(self.runs()) == n)
            subprocess.run(["systemctl", "--user", "stop", self.local.unit(self.tasks.get(task))], check=True)
        self.until(lambda: self.status(task) == "failed", step=False)
        self.assertEqual(self.tasks.get(task)["attempts"], ATTEMPTS)

    def test_a_clip_that_takes_too_long_is_stopped(self):
        self.local.cfg = self.local.cfg | dict(clip_minutes=1 / 60)
        task = self.add()
        self.until(lambda: self.status(task) == "failed")
        self.assertIn("stopped after", self.tasks.get(task)["error"])

    def test_a_job_runs_once(self):
        self.go()
        task = self.add()
        self.until(lambda: self.status(task) == "succeeded")
        folder = self.tasks.path(task, "attempt-1")
        self.assertFalse(job.claim(folder))
        subprocess.run([sys.executable, "-m", "h3_gateway.job", str(folder)], check=True)
        self.assertEqual(len(self.runs()), 1)

    def test_a_long_queue_is_not_failed_between_clips(self):
        with mock.patch.object(local, "WINDOW", 10):  # the card has to be watched for a while before each clip
            task = self.add()
            self.tasks.rows[task]["updated"] -= 100 * 60
            for _ in range(3):
                self.scheduler.step()
            self.assertEqual((self.status(task), self.local.checking), ("queued", True))
            self.scheduler.stuck_since -= 100 * 60  # the last seconds of checking are waited for, whatever came before
            self.scheduler.step()
            self.assertEqual(self.status(task), "queued")

    def test_a_card_that_never_gets_free(self):
        self.card, task = (100, 0), self.add()
        self.tasks.rows[task]["updated"] -= 100 * 60
        self.scheduler.colab.cfg = self.colab.cfg | dict(enabled=False)
        self.scheduler.step()
        self.assertEqual(self.status(task), "queued")  # this service has only just begun to look
        self.scheduler.stuck_since -= 91 * 60
        self.scheduler.step()
        self.assertEqual(self.status(task), "failed")
        self.assertIn("100 MiB", self.tasks.get(task)["error"])

    def test_time_away_is_not_learned(self):
        self.go()
        task = self.add()
        self.scheduler.step()
        self.until(lambda: self.status(task) == "succeeded", step=False)
        self.tasks.path(task, "video.mp4").replace(self.tasks.path(task, "attempt-1/video.mp4"))
        self.tasks.change(task, status="running", started=time.time() - 12 * 3600)
        self.make()
        self.until(lambda: self.status(task) == "succeeded" and not self.scheduler.jobs, step=False)
        self.assertEqual(len(self.scheduler.speed.rows["local:int8"]), 2)
        self.assertLess(max(self.scheduler.speed.rows["local:int8"]), 1)

    def test_one_odd_clip_does_not_mislead(self):
        task = api.parse(request("first_frame", duration=3))[0]
        for seconds in (1, 10**6):
            self.scheduler.speed.rows = {}
            self.scheduler.speed.learn("colab:T4", task, seconds)
            self.assertTrue(4 < self.scheduler.speed.rows["colab:T4"][0] < 140)

    def test_a_video_that_is_there_counts(self):
        task = self.add()
        self.tasks.path(task, "video.mp4").write_bytes(b"done")
        self.tasks.change(task, status="running", backend="local", key="local:int8", started=time.time(), attempts=1)
        self.make()
        self.until(lambda: self.status(task) == "succeeded", step=False)
        self.assertEqual((self.tasks.path(task, "video.mp4").read_bytes(), self.runs()), (b"done", []))

    def test_a_result_waits_for_the_disk(self):
        self.go()
        task, real, left = self.add(), self.tasks.change, [2]

        def change(task_id, **values):
            if values["status"] == "succeeded" and left[0]:
                left[0] -= 1
                raise OSError(28, "disk full")
            return real(task_id, **values)
        with (mock.patch.object(self.tasks, "change", change), mock.patch.object(scheduler, "SAVE_AGAIN", .05),
              mock.patch.object(self.scheduler.speed, "learn", side_effect=OSError(28, "disk full"))):
            self.until(lambda: self.status(task) == "succeeded")

    def test_uninstall_takes_only_its_own(self):
        data = self.cfg["data"]
        with self.assertRaisesRegex(fetch.FetchFailed, "not ours"):
            self.local.tela.take_folders()  # the fakes made engine and models without a note
        cli.uninstall(self.cfg, True)
        self.assertTrue((data / "models").exists())
        files.write(data / "installed.json", ["engine", "cache", "../key"])
        cli.uninstall(self.cfg, True)
        self.assertEqual([(data / n).exists() for n in ("engine", "models", "tasks")], [False, True, True])
        self.assertTrue((self.top / "key").exists())

    def test_a_low_balance_does_not_matter_here(self):
        (self.top / "colab/balance.json").write_text("10")
        self.scheduler.admit(api.parse(request("first_frame"))[0])

    def test_a_prompt_is_never_a_file_name(self):
        body = request("first_frame")
        body["content"][0]["text"] = "@/etc/passwd"
        task = self.tasks.add(*api.parse(body))
        argv, _ = self.local.tela.command(task, self.top, self.top / "v.mp4", 10)
        self.assertEqual(argv[argv.index("--prompt") + 1], f"@{self.top}/prompt.txt")
        self.assertNotIn("@/etc/passwd", argv)

    def test_changed_weights_are_not_used(self):
        self.local.tela.own(self.local.tela.models["dit-int8"]).write_bytes(b"x" * self.local.tela.models["dit-int8"]["size"])
        self.assertFalse(self.local.usable())

    def test_int4_needs_a_branch(self):
        task = self.tasks.get(self.add())
        argv, _ = self.local.tela.command(task, self.top, self.top / "v.mp4", 10)
        self.assertTrue(argv[argv.index("--lora") + 1].endswith(":1.0:fold"))
        cfg = self.cfg | dict(local=self.cfg["local"] | dict(model="int4"))
        tela = Local(cfg).tela
        for item in tela.models.values():
            tela.own(item).write_bytes(Path(item["file"]).name.encode())
            tela.find(item, check=True)
        argv, _ = tela.command(task, self.top, self.top / "v.mp4", 10)
        self.assertTrue(argv[argv.index("--lora") + 1].endswith(":1.0:branch"))
        self.assertIn("dit=w4a8", argv)


class Elsewhere(Case):
    def test_colab_when_the_card_stays_busy(self):
        self.card = (3000, 100)
        short = self.add(duration=3, resolution="480P")
        self.scheduler.step()
        self.assertEqual((self.calls("up"), self.status(short)), ([], "queued"))  # waiting for the card is sooner than a T4
        self.local.busy_since -= 7200
        self.until(lambda: self.status(short) == "succeeded")
        self.assertEqual(self.tasks.path(short, "video.mp4").read_bytes(), b"colab video")
        self.assertEqual((len(self.calls("up")), self.runs()), (1, []))

    def test_a_long_clip_never_goes_to_a_t4(self):
        self.card = (3000, 100)
        task = self.add(duration=15)
        self.scheduler.step()
        self.local.busy_since -= 90000
        self.until(lambda: self.calls("up") and self.scheduler.booting is None)
        up = self.calls("up")[0]
        self.assertEqual(up[up.index("--gpu") + 1], "L4")
        state = files.read(self.top / "colab/state.json")
        files.write(self.top / "colab/state.json", state | dict(gpu="T4"))
        self.scheduler.jobs.clear()
        self.assertEqual(self.scheduler.gpus_for(self.tasks.get(task)), ["L4"])


class OnlyColab(Case):
    installed = False

    def test_one_machine(self):
        tasks = [self.add(duration=3) for _ in range(3)]
        self.until(lambda: all(self.status(t) == "succeeded" for t in tasks))
        self.assertEqual((len(self.calls("up")), len(self.calls("run"))), (1, 3))
        run = self.calls("run")[0]
        self.assertEqual(run[run.index("--prompt-id") + 1], tasks[0])
        self.assertTrue({"--first", "--last"} <= set(run))

    def test_refusals(self):
        spec = api.parse(request("first_frame", duration=3))[0]
        self.scheduler.admit(spec)
        (self.top / "colab/balance.json").write_text("50")
        self.colab.balance = None
        with self.assertRaises(api.Refuse):
            self.scheduler.admit(spec)
        (self.top / "colab/balance.json").write_text("52")  # colabctl wants an hour above its line for a new machine
        self.colab.balance = None
        for change, code in ((dict(), 402), (dict(frames=9000), 400)):
            with self.assertRaises(api.Refuse) as caught:
                self.scheduler.admit(spec | change)
            self.assertEqual(caught.exception.code, code)
        self.trouble(usage=["offline"])
        self.colab.balance = None
        with self.assertRaises(api.Refuse) as caught:
            self.scheduler.admit(spec)
        self.assertEqual(caught.exception.code, 429)

    def test_nothing_is_set_up(self):
        self.colab.cfg = self.colab.cfg | dict(enabled=False)
        with self.assertRaises(api.Refuse) as caught:
            self.scheduler.admit(api.parse(request("first_frame"))[0])
        self.assertEqual(caught.exception.code, 429)

    def test_a_lost_machine_gives_its_task_back(self):
        self.trouble(run=["the machine was stopped before this finished"])
        task = self.add(duration=3)
        self.until(lambda: self.status(task) == "succeeded")
        self.assertEqual((self.tasks.get(task)["attempts"], len(self.calls("up"))), (2, 2))

    def test_a_broken_connection_is_no_lost_machine(self):
        self.trouble(run=["lost the connection to the machine", "urllib.error.URLError: <urlopen error refused>"])
        task = self.add(duration=3)
        with mock.patch.object(colab, "RETRY", .01):
            self.until(lambda: self.status(task) == "succeeded")
        self.assertEqual((self.tasks.get(task)["attempts"], len(self.calls("up"))), (1, 1))
        self.assertEqual({r[r.index("--prompt-id") + 1] for r in self.calls("run")}, {task})
        self.assertEqual(self.scheduler.speed.rows, {})  # only the last part of it was timed

    def test_the_watcher_saved_it(self):
        task = self.add(duration=3)
        kept = self.top / f"colab/raw/outputs/2026/{task[:8]}-h3.mp4"
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b"saved")
        self.trouble(run=["the machine was stopped before this finished"])
        self.until(lambda: self.status(task) == "succeeded")
        self.assertEqual((self.tasks.path(task, "video.mp4").read_bytes(), kept.read_bytes()), (b"saved", b"saved"))

    def test_no_gpu_free(self):
        self.trouble(up=["Colab has no L4 or T4 free now"] * 9)
        task = self.add(duration=3)
        self.until(lambda: self.colab.why and self.scheduler.booting is None)
        for _ in range(5):
            self.scheduler.step()
        self.assertEqual((self.status(task), len(self.calls("up"))), ("queued", 1))  # it pauses before the next try
        self.tasks.rows[task]["updated"] -= 91 * 60
        self.scheduler.stuck_since -= 91 * 60
        self.colab.not_before = 0  # one more failed start does not begin the count again
        self.scheduler.step()
        self.until(lambda: self.scheduler.booting is None, step=False)
        self.assertEqual(len(self.calls("up")), 2)
        self.scheduler.step()
        self.assertEqual(self.status(task), "failed")
        self.assertIn("no L4 or T4", self.tasks.get(task)["error"])

    def test_the_stop_line_fails_waiting_tasks_at_once(self):
        self.trouble(up=["not started: balance 50 is at or below the stop line 50"])
        tasks = [self.add(duration=3) for _ in range(2)]
        self.until(lambda: all(self.status(t) == "failed" for t in tasks))

    def test_other_work_on_the_machine_is_left_alone(self):
        files.write(self.top / "colab/state.json", dict(running=True, ready=True, phase="ready", preset="ref2va", gpu="L4", used=1))
        task = self.add(duration=3)
        for _ in range(3):
            self.scheduler.step()
        self.assertEqual((self.status(task), self.calls("up"), self.calls("run"), self.calls("down")), ("queued", [], [], []))

    def test_a_machine_that_is_starting_is_not_started_again(self):
        files.write(self.top / "colab/state.json", dict(running=True, ready=False, phase="installing", preset="fl2va", gpu="T4", used=0))
        self.add(duration=3)
        for _ in range(3):
            self.scheduler.step()
        self.until(lambda: self.calls("tidy"))
        self.assertEqual((self.calls("up"), len(self.calls("tidy"))), ([], 1))

    def test_a_restart_asks_for_the_same_clip(self):
        task = self.add(duration=3)
        self.tasks.change(task, status="running", backend="colab", key="colab:T4", started=time.time(), attempts=1)
        self.make()
        self.until(lambda: self.status(task) == "succeeded")
        run, = self.calls("run")
        self.assertEqual((run[run.index("--prompt-id") + 1], self.calls("up")), (task, []))
        self.until(lambda: not self.scheduler.jobs, step=False)
        self.assertEqual(self.scheduler.speed.rows, {})  # nobody measured the time before the restart


class Restart(Case):
    """The gateway as a process of its own, killed without a chance to tidy up."""

    def serve(self):
        self.gateway = subprocess.Popen([sys.executable, str(Path(fakes.__file__)), str(self.top / "config.toml")],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(self.gateway.stdout.close), self.addCleanup(self.gateway.wait), self.addCleanup(self.gateway.kill)
        for _ in range(100):
            try:
                return DIRECT.open(self.base + "/health", timeout=1).close()
            except OSError:
                time.sleep(.1)
        raise AssertionError("the gateway did not start")

    def ask(self, path, body=None):
        sent = urllib.request.Request(self.base + path, data=body and json.dumps(body).encode(),
                                      headers={"Authorization": "Bearer h3-test-key-0123456789"})
        with DIRECT.open(sent, timeout=5) as reply:
            return json.loads(reply.read())

    def test_a_starting_machine_is_still_watched(self):
        self.address()
        files.write(self.cfg["data"] / "installed.json", ["engine"])
        (self.engine / "installed.json").unlink()  # only Colab is left
        (self.top / "colab/slow").touch()
        self.serve()
        self.ask("/v2/video_generation", request("first_frame", duration=3))
        self.until(lambda: self.calls("up"), step=False)
        self.gateway.kill()
        self.gateway.wait()
        (self.top / "colab/slow").unlink()
        self.until(lambda: (self.top / "colab/watched").exists(), step=False)

    def test_unread_weights_are_checked_at_the_start(self):
        self.address()
        (self.cfg["data"] / "checked.json").unlink()
        self.go()
        self.serve()
        task = self.ask("/v2/video_generation", request("first_frame", duration=3))["task_id"]
        self.until(lambda: self.ask("/v2/query/video_generation/" + task)["task"]["status"] == "succeeded", step=False)
        self.assertEqual((len(self.runs()), self.calls("up")), (1, []))

    def test_the_port_opens_after_the_reading(self):
        port = config.load(self.address())["server"]["port"]
        (self.cfg["data"] / "checked.json").unlink()

        def plan(tela):
            with socket.socket() as caller:
                self.assertNotEqual(caller.connect_ex(("127.0.0.1", port)), 0)
            raise SystemExit("read")
        with mock.patch.object(Tela, "plan", plan), self.assertRaisesRegex(SystemExit, "read"):
            cli.serve(config.load(self.top / "config.toml"))

    def address(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        path = self.top / "config.toml"
        path.write_text(path.read_text().replace("port = 0", f"port = {port}"))
        self.base = f"http://127.0.0.1:{port}"
        return path

    def test_a_clip_survives(self):
        path = self.address()
        self.serve()
        task = self.ask("/v2/video_generation", request("first_frame"))["task_id"]
        self.until(lambda: self.runs(), step=False)
        self.gateway.send_signal(signal.SIGKILL)
        self.gateway.wait()
        self.serve()
        second = subprocess.run([sys.executable, str(Path(fakes.__file__)), str(path)], capture_output=True, text=True, check=False)
        self.assertIn("another h3-gateway", second.stderr)
        where = "/v2/query/video_generation/" + task
        self.assertEqual(self.ask(where)["task"]["status"], "running")
        self.go()
        self.until(lambda: self.ask(where)["task"]["status"] == "succeeded", step=False)
        self.assertEqual(len(self.runs()), 1)


class Small(unittest.TestCase):
    def test_both_engines_walk_the_same_steps(self):
        self.assertEqual(knots(4), "1.00000000,0.97297297,0.92307692,0.80000000,0.00000000")

    def test_graph(self):
        task = dict(prompt="p", width=768, height=768, frames=73, seed=1, audio=False)
        made = graph(task, 10)
        self.assertEqual({"sound", "avae"} & set(made), set())
        self.assertNotIn("audio", made["video"]["inputs"])
        self.assertEqual(made["save"]["inputs"]["format.codec.encoding.crf"], 10)
        self.assertEqual(graph(task | dict(audio=True), 10)["video"]["inputs"]["audio"], ["sound", 0])


if __name__ == "__main__":
    unittest.main()
