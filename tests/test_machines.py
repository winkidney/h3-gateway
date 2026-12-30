"""Scheduling, every machine, and restarts. Clips run in real systemd user units, or as on the Mac; tela, the Mac's engine
and Colab are made up."""

import json
import os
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

from h3_gateway import api, cli, config, fetch, files, job, scheduler, ssh_setup
from h3_gateway.backends import colab, local, ssh
from h3_gateway.backends.colab import Colab, graph
from h3_gateway.backends.local import Local
from h3_gateway.backends.ssh import Ssh
from h3_gateway.engines.tela import Tela, knots
from h3_gateway.scheduler import ATTEMPTS, Scheduler
from h3_gateway.tasks import Tasks


class Case(unittest.TestCase):
    installed, on = True, ("local",)  # which machines are switched on

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patch in fakes.patched():
            patch.start()
            self.addCleanup(patch.stop)
        self.top = Path(folder.name)
        self.cfg = fakes.setting(self.top, **{n: dict(enabled=n in self.on) for n in config.ORDER})
        self.cfg["ssh"]["host"], self.mac = "mac", fakes.mac(self.cfg, self.top) if "ssh" in self.on else None
        path = mock.patch.dict(os.environ, PATH=f"{self.top}/bin:{os.environ['PATH']}")
        path.start(), self.addCleanup(path.stop)
        self.engine = fakes.install(self.cfg) if self.installed else None
        self.card, self.ram = (9000, 0), 30000
        self.make()

    def make(self):
        self.tasks = Tasks(self.cfg["data"] / "tasks")
        self.local = Local(self.cfg, lambda: self.card, lambda: self.ram)
        self.colab, self.ssh = Colab(self.cfg), Ssh(self.cfg)
        self.scheduler = Scheduler(self.cfg, self.tasks, self.local, self.colab, self.ssh)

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

    def refused(self, **change):
        with self.assertRaises(api.Refuse) as caught:
            self.scheduler.admit(api.parse(request("first_frame", duration=3))[0] | change)
        return caught.exception.code


class Here(Case):
    def test_one_after_the_other(self):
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
        (self.top / "key").touch()
        with self.assertRaisesRegex(fetch.FetchFailed, "not ours"):
            self.local.tela.take_folders()  # the fakes made engine and models without a note
        cli.uninstall(self.cfg, True)
        self.assertTrue((data / "models").exists())
        files.write(data / "installed.json", ["engine", "cache", "../key"])
        cli.uninstall(self.cfg, True)
        self.assertEqual([(data / n).exists() for n in ("engine", "models", "tasks")], [False, True, True])
        self.assertTrue((self.top / "key").exists())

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


class Order(Case):
    on = ("colab", "ssh", "local")

    def setUp(self):
        super().setUp()
        self.go(), (self.mac / "go").touch()

    def made(self, task_id):
        return self.tasks.path(task_id, "video.mp4").read_bytes().split()[0].decode()

    def ready(self, gpu="L4"):
        files.write(self.top / "colab/state.json", dict(running=True, ready=True, phase="ready", preset="fl2va", gpu=gpu, used=0, watched=True))

    def finish(self, *tasks):
        self.until(lambda: all(self.status(t) == "succeeded" for t in tasks))
        return [self.made(t) for t in tasks]

    def test_the_order_is_a_setting(self):
        self.ready()
        self.assertEqual(self.finish(self.add(duration=3)), ["colab"])
        for order, first in ((["local", "colab", "ssh"], "local"), (["ssh", "local", "colab"], "mac")):
            self.cfg["order"] = order
            self.until(lambda: not self.scheduler.jobs, step=False)
            self.make()
            self.assertEqual(self.finish(self.add(duration=3)), [first])

    def test_the_first_clip_waits_for_colab_and_the_next_do_not(self):
        (self.top / "colab/slow").touch()
        first, second, third = (self.add(duration=3) for _ in range(3))
        self.until(lambda: self.status(second) == self.status(third) == "succeeded")
        self.assertEqual((self.status(first), {self.made(second), self.made(third)}), ("queued", {"mac", "local"}))
        (self.top / "colab/slow").unlink()
        self.assertEqual(self.finish(first), ["colab"])
        self.assertEqual(len(self.calls("up")), 1)

    def test_colab_is_passed_over(self):
        for up in ("Colab has no L4 or T4 free now", "not started: balance 50 is at or below the stop line 50", "not signed in to Colab"):
            with self.subTest(up):
                self.trouble(up=[up])
                self.colab.not_before = 0
                self.assertEqual(self.finish(self.add(duration=3)), ["mac"])

    def test_a_long_clip_does_not_go_to_a_t4(self):
        self.ready("T4")
        self.assertEqual(self.finish(self.add(duration=15), self.add(duration=3, resolution="480P")), ["mac", "colab"])

    def test_the_last_one_left(self):
        self.trouble(up=["Colab has no L4 or T4 free now"] * 9)
        (self.mac / "offline").touch()
        self.assertEqual(self.finish(self.add(duration=3)), ["local"])

    def test_refused_only_when_none_can(self):
        (self.top / "colab/balance.json").write_text("40")
        (self.mac / "power").write_text("Battery")
        self.scheduler.admit(api.parse(request("first_frame"))[0])
        self.cfg["local"]["enabled"] = False
        self.make()
        self.assertEqual(self.refused(), 402)
        (self.mac / "power").write_text("AC")
        self.make()
        self.scheduler.admit(api.parse(request("first_frame"))[0])


class OnTheMac(Case):
    installed, on = False, ("ssh",)

    def setUp(self):
        super().setUp()
        for name in ("RETRY", "AWAY", "FRESH", "WATCH"):
            change = mock.patch.object(ssh, name, .05)
            change.start(), self.addCleanup(change.stop)
        self.addCleanup(self.until_quiet)
        self.there = self.mac / "home/h3-gateway"

    def until_quiet(self):
        (self.mac / "go").touch(), (self.mac / "offline").unlink(missing_ok=True)
        self.until(lambda: not self.scheduler.jobs, step=False)

    def ran(self):
        return len((self.mac / "runs").read_text().splitlines()) if (self.mac / "runs").exists() else 0

    def test_a_clip(self):
        (self.mac / "go").touch()
        task = self.add(duration=3)
        self.until(lambda: self.status(task) == "succeeded")
        self.assertEqual((self.tasks.path(task, "video.mp4").read_bytes(), self.ran()), (b"mac video", 1))
        self.assertEqual(list((self.there / "tasks").iterdir()), [])

    def test_a_broken_connection_does_not_make_it_twice(self):
        (self.mac / "cut").touch()  # right after the start, before the gateway heard of it
        task = self.add(duration=3)
        self.until(lambda: self.ran() and not (self.mac / "cut").exists())
        (self.mac / "offline").touch()
        (self.mac / "go").touch()
        time.sleep(.5)
        self.assertEqual(self.status(task), "running")
        (self.mac / "offline").unlink()
        self.until(lambda: self.status(task) == "succeeded")
        self.assertEqual((self.tasks.get(task)["attempts"], self.ran()), (1, 1))

    def test_a_restart_of_the_gateway(self):
        task = self.add(duration=3)
        self.until(self.ran)
        with mock.patch.object(self.ssh, "remote", side_effect=ssh.Away("off")):  # the first gateway sees nothing more
            old, before = self.scheduler, self.tasks
            self.make()
            (self.mac / "go").touch()
            self.until(lambda: self.status(task) == "succeeded")
        self.assertEqual(self.ran(), 1)
        old.jobs.clear(), before.rows.clear()

    def test_a_mac_that_was_switched_off(self):
        task = self.add(duration=3)
        self.until(self.ran)
        for line in subprocess.run(["pgrep", "-f", str(self.mac)], capture_output=True, text=True, check=False).stdout.split():
            os.kill(int(line), signal.SIGKILL)
        folder, = (self.there / "tasks").iterdir()
        for line in subprocess.run(["pgrep", "-f", folder.name], capture_output=True, text=True, check=False).stdout.split():
            os.kill(int(line), signal.SIGKILL)
        (self.mac / "go").touch()
        self.until(lambda: self.status(task) == "succeeded")
        self.assertEqual((self.tasks.get(task)["attempts"], self.ran()), (2, 2))

    def test_a_failure_tells_why(self):
        (self.mac / "fail").write_text("out of memory"), (self.mac / "go").touch()
        task = self.add(duration=3)
        self.until(lambda: self.status(task) == "failed")
        self.assertIn("out of memory", self.tasks.get(task)["error"])
        self.assertEqual(self.ran(), 1)

    def test_when_it_takes_no_clip(self):
        task = self.add(duration=3)
        for name, value, words in (("power", "Battery", "battery"), ("free", "5", "of its memory")):
            (self.mac / name).write_text(value)
            self.ssh.until = 0
            self.scheduler.step()
            self.assertEqual((self.status(task), words in self.ssh.why), ("queued", True), self.ssh.why)
            (self.mac / name).unlink()
        (self.there / "tools/version").write_text("old")
        self.ssh.until = 0
        self.assertEqual(self.refused(), 429)
        self.assertIn("ssh install", self.ssh.trouble())

    def test_a_prompt_is_never_a_switch(self):
        (self.mac / "go").touch()
        body = request("first_frame", duration=3)
        body["content"][0]["text"] = "--output=/etc/x $(touch pwned) 'q'"
        task = self.tasks.add(*api.parse(body))["id"]
        with mock.patch.object(self.ssh, "receive", side_effect=lambda *a: ssh.Ssh.receive(self.ssh, *a)) as receive:
            name = f"{task}-1"
            job_file = self.there / "tasks" / name / "job.json"
            (self.mac / "go").unlink()
            self.until(job_file.exists)
            argv = files.read(job_file)["argv"]
            (self.mac / "go").touch()
            self.until(lambda: self.status(task) == "succeeded")
        self.assertEqual((argv[-2:], receive.called), (["--", body["content"][0]["text"]], True))
        self.assertFalse(list(self.mac.rglob("pwned")))

    def test_a_video_that_does_not_come_whole(self):
        (self.mac / "go").touch()
        good, bad = self.add(duration=3), None
        (self.mac / "noise").touch()  # a login script there that prints
        self.until(lambda: self.status(good) == "succeeded")
        with mock.patch.object(ssh.Ssh, "receive", return_value=None):
            bad = self.add(duration=3)
            self.until(lambda: self.status(bad) == "failed")
        self.assertEqual((self.tasks.path(good, "video.mp4").read_bytes(), "whole" in self.tasks.get(bad)["error"]), (b"mac video", True))

    def test_no_clip_while_it_is_being_installed(self):
        self.assertTrue(self.ssh.state()["setup"]["done"])
        (self.there / "setup.json").unlink()
        with mock.patch.object(self.ssh, "offer", return_value="ssh:int8"):  # an answer from a moment ago
            task = self.add(duration=3)
            self.scheduler.step()
            self.until(lambda: self.status(task) == "queued" and not self.scheduler.jobs, step=False)
        self.assertEqual((self.ran(), self.tasks.get(task)["attempts"]), (0, 1))

    def test_uninstall_stops_a_running_setup(self):
        (self.there / "tools/h3_gateway/fetch.py").write_text(
            "import time\nfrom pathlib import Path\nclass FetchFailed(Exception): pass\ndef model_urls(row): return []\n"
            "def fetch(*a):\n    while True: time.sleep(.05); (Path.home() / 'h3-gateway/models').mkdir(parents=True, exist_ok=True)\n")
        lock = self.there / "tools/h3_gateway/mac.lock.json"
        lock.write_text(json.dumps(dict(files=[dict(to="a", size=1, sha256="x")])))
        self.ssh.shell(self.ssh.python("begin"))
        self.assertTrue(self.ssh.remote("state")["setting_up"])
        ssh_setup.uninstall(self.cfg, lambda: None, lambda _: None)
        time.sleep(.3)
        self.assertFalse(self.there.exists())

    def test_uninstall_takes_only_its_own(self):
        other = self.mac / "home/other"
        other.mkdir()
        ssh_setup.uninstall(self.cfg | dict(ssh=self.cfg["ssh"] | dict(folder="other")), lambda: None, lambda _: None)
        self.assertTrue(other.exists())
        ssh_setup.uninstall(self.cfg, lambda: None, lambda _: None)
        self.assertEqual([p.name for p in (self.mac / "home").iterdir()], ["other"])
        self.assertFalse(self.ssh.usable())

    def test_a_folder_that_is_somebody_elses(self):
        (self.there / "installed.json").unlink()
        with self.assertRaisesRegex(SystemExit, "not ours"):
            ssh_setup.install(self.cfg, True, True, lambda _: None)


class OnlyColab(Case):
    installed, on = False, ("colab",)

    def test_one_machine(self):
        tasks = [self.add(duration=3) for _ in range(3)]
        self.until(lambda: all(self.status(t) == "succeeded" for t in tasks))
        self.assertEqual((len(self.calls("up")), len(self.calls("run"))), (1, 3))
        run = self.calls("run")[0]
        self.assertEqual(run[run.index("--prompt-id") + 1], tasks[0])
        self.assertTrue({"--first", "--last"} <= set(run))

    def test_refusals(self):
        self.scheduler.admit(api.parse(request("first_frame", duration=3))[0])
        self.assertEqual(self.refused(frames=9000), 400)
        for balance in ("50", "52"):  # an hour above the stop line is wanted for a new machine
            (self.top / "colab/balance.json").write_text(balance)
            self.colab.balance = None
            self.assertEqual(self.refused(), 402)
        self.trouble(usage=["offline"])
        self.colab.balance = None
        self.assertEqual(self.refused(), 429)

    def test_nothing_is_set_up(self):
        self.colab.cfg = self.colab.cfg | dict(enabled=False)
        self.assertEqual(self.refused(), 429)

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
        kept = self.top / f"var/colab/outputs/2026/{task[:8]}-h3.mp4"
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b"saved")
        self.trouble(run=["the machine was stopped before this finished"])
        self.until(lambda: self.status(task) == "succeeded")
        self.assertEqual((self.tasks.path(task, "video.mp4").read_bytes(), kept.read_bytes()), (b"saved", b"saved"))

    def test_no_gpu_free(self):
        self.trouble(up=["Colab has no L4 or T4 free now"] * 9)
        task = self.add(duration=3)
        self.until(lambda: self.colab.why and not self.colab.booting)
        for _ in range(5):
            self.scheduler.step()
        self.assertEqual((self.status(task), len(self.calls("up"))), ("queued", 1))  # it pauses before the next try
        self.tasks.rows[task]["updated"] -= 91 * 60
        self.scheduler.stuck_since -= 91 * 60
        self.colab.not_before = 0  # one more failed start does not begin the count again
        self.scheduler.step()
        self.until(lambda: not self.colab.booting, step=False)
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

    def test_a_live_start_is_waited_for(self):
        """Also one made before this service was restarted."""
        row = dict(running=True, ready=False, starting=True, phase="installing", preset="fl2va", gpu="T4", used=0)
        files.write(self.top / "colab/state.json", row)
        task = self.tasks.get(self.add(duration=3))
        self.assertEqual(self.colab.offer(["colab:T4"]), "wait")
        self.scheduler.step()
        self.assertEqual((self.status(task["id"]), self.calls("up")), ("queued", []))

    def test_a_machine_is_looked_after_without_any_clip(self):
        (self.cfg["data"] / "colab").mkdir(parents=True)
        self.colab.look_after()
        self.assertEqual(self.calls("tidy"), [])  # nothing was ever started
        self.colab.state.touch()
        for row, kept in ((dict(ready=False, starting=False), False), (dict(ready=True, watched=False), True)):
            files.write(self.top / "colab/state.json", dict(running=True, preset="fl2va", gpu="T4", used=0, phase="x") | row)
            self.assertIsNone(self.colab.offer(["colab:T4"]))
            self.trouble(tidy=["could not confirm that the machine stopped"])
            for n in (1, 2):  # a stop that was not confirmed is tried again
                self.colab.next_tidy, before = 0, len(self.calls("tidy"))
                self.colab.look_after()
                self.until(lambda: len(self.calls("tidy")) > before and not self.trouble_left(), step=False)
            self.until(lambda: (self.top / "colab/state.json").exists() == kept, step=False)
        self.until(lambda: self.colab.offer(["colab:T4"]) == "colab:T4", step=False)

    def trouble_left(self):
        return any(files.read(self.top / "colab/fail.json", {"": [1]}).values())

    def test_signed_in_again(self):
        self.trouble(up=["not signed in to Colab"])
        first = self.add(duration=3)
        self.until(lambda: self.status(first) == "failed")
        self.scheduler.admit(api.parse(request("first_frame", duration=3))[0])
        second = self.add(duration=3)
        self.until(lambda: self.status(second) == "succeeded")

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

    on = ("colab", "local")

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
                                      headers={"Content-Type": "application/json"})
        with DIRECT.open(sent, timeout=5) as reply:
            return json.loads(reply.read())

    def test_a_starting_machine_is_still_watched(self):
        self.address(colab=True)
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

    def address(self, colab=False):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        path = self.top / "config.toml"
        path.write_text(path.read_text().replace("port = 0", f"port = {port}")
                        .replace("[colab]\nenabled = true", f"[colab]\nenabled = {str(colab).lower()}"))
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
