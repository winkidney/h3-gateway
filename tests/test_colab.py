"""The control of the Colab machine: no network, no Colab."""

import argparse
import contextlib
import io
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from h3_gateway import api, config
from h3_gateway.colab import bridge
from h3_gateway.colab import control as c

LICENCE = ["us-", "europe-", "asia-northeast3"]  # what H3's licence leaves out
BUDGET = dict(warn_balance=100, stop_balance=50, max_rate=4.0, idle_minutes=15)


def settings(**colab):
    return c.settings(dict(colab=config.DEFAULTS["colab"] | colab))


class Pure(unittest.TestCase):
    def test_usage(self):
        text = "Current balance: 1,234.50 compute units\nUsage rate: 2.73/hr\nActive assignments: 1\n"
        self.assertEqual(c.parse_usage(text), dict(balance=1234.5, rate=2.73, machines=1))
        with self.assertRaises(ValueError):
            c.parse_usage("Warning: failed")

    def test_sessions(self):
        text = ("[h3] gpu-l4-s-ass1b0-1lt51 | Hardware: L4 | Shape: Standard | Variant: GPU\n"
                "[?] m-s-usc1a0-x | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n")
        self.assertEqual([r["name"] for r in c.parse_sessions(text)], ["h3", "?"])
        self.assertEqual(c.parse_sessions("[colab] No active sessions found on server."), [])

    def test_regions(self):
        for name, region, no in (("gpu-l4-s-ase1b0-3e8", "asia-east1", False),
                                 ("gpu-l4-s-ass1b0-1lt", "asia-southeast1", False),
                                 ("gpu-l4-s-asso1b0-2y", "asia-south1", False),
                                 ("gpu-l4-s-asne3a0-2y", "asia-northeast3", True),
                                 ("gpu-l4-s-euw4c0-29q", "europe-west4", True),
                                 ("gpu-l4-s-usw4a0-3ue", "us-west4", True)):
            self.assertEqual(c.region_of(name), region)
            self.assertEqual(c.region_blocked(region, LICENCE), no, region)
        self.assertIsNone(c.region_of("gpu-l4-s-what-1"))

    def test_frames(self):
        self.assertEqual([api.frames(s) for s in (2, 5, 6, 8)], [56, 124, 158, 192])

    def test_refuse_start(self):
        self.assertIsNone(c.refuse_start(dict(balance=1000), "L4", 3, BUDGET))
        self.assertIn("stop line", c.refuse_start(dict(balance=50), "L4", 1, BUDGET))
        self.assertIn("at most", c.refuse_start(dict(balance=55), "L4", 3, BUDGET))
        self.assertIsNone(c.refuse_start(dict(balance=55), "L4", None, BUDGET))
        self.assertIn("at most", c.refuse_start(dict(balance=51), "L4", None, BUDGET))

    def test_must_stop(self):
        now = 100000.0
        fine = dict(balance=500, rate=2.7, spent_today=5, deadline=now + 999, usage_at=now, started=now - 600,
                    phase="ready", last_busy=now - 60, idle_limit=15, approved=False)
        self.assertIsNone(c.must_stop(fine, now, BUDGET))
        for change, words in ((dict(balance=50), "余量到了停机线"), (dict(rate=9), "每小时扣费超过上限"),
                              (dict(deadline=now), "到了约定时间"),
                              (dict(usage_at=now - 901), "读不到余量，无法监控费用"),
                              (dict(last_busy=now - 901), "闲置太久"),
                              (dict(phase="installing", started=now - 2701), "安装超时")):
            self.assertEqual(c.STOP_WORDS(c.must_stop(fine | change, now, BUDGET)), words)
        self.assertIsNone(c.must_stop(fine | dict(rate=18, approved=True), now, BUDGET))
        self.assertIsNone(c.must_stop(fine | dict(deadline=None, started=now - 10**6), now, BUDGET))
        self.assertIsNone(c.must_stop(fine | dict(last_busy=now - 901, idle_limit=60), now, BUDGET))
        self.assertTrue(c.must_stop(fine | dict(balance=49, approved=True), now, BUDGET))

    def test_reasons(self):
        for text, why in (("[colab] Allocation refused (precondition failed). This can", "refused: too many"), ("HTTP 503 while", "HTTP 503"),
                          ("`colab new` did not answer within 9 s", "timed out")):
            self.assertIn(why, c.why_none(text))

    def test_day(self):
        day = c.add_sample({}, 100, "d1")
        day = c.add_sample(day, 97, "d1")
        day = c.add_sample(day, 1097, "d1")   # the monthly refill
        self.assertEqual(c.add_sample(day, 1095, "d1")["spent"], 5)
        self.assertEqual(c.add_sample(day, 1090, "d2")["spent"], 5)

    def test_graph(self):
        g = c.h3_graph("p", 960, 544, 124, 1, True, 8, first="a.png")
        self.assertEqual(g["guide"]["inputs"]["model"], ["lora", 0])
        self.assertEqual(g["cond"]["inputs"]["first_frame"], ["first_frame", 0])
        for node in g.values():
            for value in node["inputs"].values():
                if isinstance(value, list):
                    self.assertIn(value[0], g)
        self.assertNotIn("lora", c.h3_graph("p", 960, 544, 124, 1, False, 20))

    def test_files(self):
        record = dict(outputs=dict(save=dict(images=[dict(filename="a.mp4", subfolder="", type="output")],
                                             animated=[True]), x=dict(images=[dict(filename="t.png", type="temp")])))
        self.assertEqual([r["filename"] for r in c.files_of(record)], ["a.mp4"])

    def test_shipped_models(self):
        cfg = settings()
        for preset in cfg["presets"].values():
            for model in preset["models"]:
                self.assertRegex(cfg["models"][model]["sha256"], r"^[0-9a-f]{64}$")

    def test_never_makes_a_machine_on_reconnect(self):
        cfg = settings()
        with mock.patch.object(c, "key_of", return_value=Path("/k")), \
                mock.patch.object(c, "cli_python", return_value="/bin/python"):
            command = " ".join(c.master_command(cfg))
        self.assertIn("--colab-internal-mode cmd", command)
        self.assertIn("127.0.0.1:8288:127.0.0.1:8188", command)

    def test_ipv4_comes_first(self):
        rows = [(socket.AF_INET6, 6), (socket.AF_INET, 1), (socket.AF_INET6, 7)]
        with mock.patch.object(bridge, "lookup", return_value=rows):
            self.assertEqual([r[1] for r in bridge.ipv4_first("a", 443)], [1, 6, 7])


class Commands(unittest.TestCase):
    def test_a_request_may_clean_up_when_it_is_broken_off(self):
        with tempfile.TemporaryDirectory() as folder:
            code = ("import signal,sys,time,pathlib\nsignal.signal(signal.SIGTERM, signal.default_int_handler)\n"
                    "try: time.sleep(60)\nexcept KeyboardInterrupt: time.sleep(.3); pathlib.Path(sys.argv[1]).touch()")
            with self.assertRaisesRegex(c.Refused, "did not answer within 1 s"):
                c.run_cli([sys.executable, "-c", code, f"{folder}/clean"], "x", 1)
            self.assertTrue(Path(folder, "clean").exists())


class Fake:
    """A Colab that starts machines from a list of endpoints."""

    def __init__(self, endpoints, balance=1000.0, sticky=False, hardware="L4"):
        self.endpoints, self.balance, self.sticky, self.hardware = list(endpoints), balance, sticky, hardware
        self.running, self.calls = {}, []

    def __call__(self, *args, **kw):
        self.calls.append(args)
        if args[0] == "usage":
            return (f"Current balance: {self.balance:.2f} compute units\nUsage rate: {2.7 * len(self.running):.2f}/hr\n"
                    f"Active assignments: {len(self.running)}")
        if args[0] == "new":
            self.running[args[2]] = self.endpoints.pop(0)
        if args[0] == "sessions":
            return "\n".join(f"[{n}] {e} | Hardware: {self.hardware} | Shape: Standard | Variant: GPU"
                             for n, e in self.running.items()) or "[colab] No active sessions found on server."
        if args[0] == "stop" and not self.sticky:
            if args[2] not in self.running:
                raise c.Refused("not found")
            del self.running[args[2]]
        return ""


class Flow(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = settings()
        self.cfg["machine"].update(gpus=["L4"], blocked_regions=LICENCE)
        self.set_up = mock.Mock()
        for name, value in (("DATA", Path(folder.name)), ("RUNTIME", Path(folder.name)), ("key_of", mock.Mock()), ("start_watch", mock.Mock()),
                            ("set_up", self.set_up), ("unit_active", lambda: True), ("say", mock.Mock()),
                            ("comfy", mock.Mock(side_effect=OSError))):
            p = mock.patch.object(c, name, value)
            p.start(), self.addCleanup(p.stop)
        for target in ("subprocess.run", "time.sleep"):
            p = mock.patch.object(c.subprocess if "sub" in target else c.time, target.split(".")[1])
            p.start(), self.addCleanup(p.stop)
        self.out = io.StringIO()
        quiet = contextlib.redirect_stdout(self.out)
        quiet.__enter__(), self.addCleanup(quiet.__exit__, None, None, None)

    def up(self, fake, **kw):
        args = argparse.Namespace(**(dict(who="a", preset="fl2va", gpu=None, hours=None, idle=None, wait=0, ask=True, take=False, approved=False) | kw))
        with mock.patch.object(c, "colab", fake):
            return c.up(self.cfg, args)

    def test_start_join_and_stop(self):
        fake = Fake(["gpu-l4-s-ase1b0-1"])
        self.assertTrue(self.up(fake)["ready"])
        self.assertTrue(self.up(fake, who="b")["joined"])
        self.assertEqual(sum(x[0] == "new" for x in fake.calls), 1)
        with mock.patch.object(c, "colab", fake):
            with self.assertRaisesRegex(c.Refused, "in use"):
                c.down(self.cfg, False, "x")
            self.assertTrue(c.down(self.cfg, True, "x")["stopped"])
        self.assertEqual(fake.running, {})
        self.assertFalse(c.describe(self.cfg)["running"])

    def test_gives_back_a_blocked_region(self):
        fake = Fake(["gpu-l4-s-usc1a0-1", "gpu-l4-s-ass1a0-3"])
        with self.assertRaisesRegex(c.Refused, "no usable L4 .got: L4 in us-central1"):
            self.up(fake)
        self.assertEqual((fake.running, sum(x[0] == "new" for x in fake.calls)), ({}, 1))  # not asked again

    def test_every_region_allowed(self):
        self.cfg["machine"]["blocked_regions"] = []
        self.assertEqual(self.up(Fake(["gpu-l4-s-usc1a0-1"]))["region"], "us-central1")
        with mock.patch.object(c, "remote", return_value=mock.Mock(stdout=b"")):
            c.zone_check(self.cfg, {})
            self.cfg["machine"]["blocked_regions"] = ["us-"]
            with self.assertRaisesRegex(c.Refused, "which region"):
                c.zone_check(self.cfg, {})

    def test_more_memory_for_a_t4(self):
        fake = Fake(["gpu-t4-s-ase1b0-1"], hardware="T4")
        self.assertEqual(self.up(fake, gpu="T4", approved=True)["gpu"], "T4")
        self.assertIn(("new", "-s", "h3", "--gpu", "T4", "--high-mem"), fake.calls)
        self.assertNotIn("--high-mem", c.new_args(self.cfg, "L4"))

    def test_only_blocked_regions_or_wrong_gpu(self):
        for fake in (Fake(["gpu-l4-s-usc1a0-1"]), Fake(["gpu-l4-s-ase1b0-1"], hardware="T4")):
            with self.assertRaisesRegex(c.Refused, "no usable"):
                self.up(fake)
            self.assertEqual(fake.running, {})
            self.assertIsNone(c.read("state.json", None))

    def test_failed_setup_stops_the_machine(self):
        for error in (c.Refused("setup failed"), KeyboardInterrupt()):
            self.set_up.side_effect = error
            fake = Fake(["gpu-l4-s-ase1b0-1"])
            with self.assertRaises(type(error)):
                self.up(fake)
            self.assertEqual(fake.running, {})

    def test_asks_once(self):
        asked = []

        def busy(*args, **kw):
            if args[0] == "new":
                asked.append(args[4])
                raise c.Refused("Backend returned HTTP 503 while allocating")
            return Fake([])(*args, **kw)
        with self.assertRaisesRegex(c.Refused, "gave no L4 or T4 .L4 HTTP 503, T4 HTTP 503.*https://colab.research"):
            self.up(busy, gpu="L4,T4", approved=True)
        self.assertEqual(asked, ["L4", "T4"])

    def web(self, fake, after=1, **kw):
        """`up` as the user means it: a machine shows up in the list after some looks."""
        looks, adopted = [after], []

        def page(*args, **how):
            self.assertNotEqual(args[0], "new")
            if args[0] == "sessions":
                looks[0] -= 1
                if looks[0] == -1 and fake.endpoints:
                    fake.running["?"] = fake.endpoints.pop(0)
            if args[0] == "stop" and args[2] in fake.running.values() and not fake.sticky:  # by its other name
                fake.running = {n: e for n, e in fake.running.items() if e != args[2]}
                return ""
            return fake(*args, **how)

        def official(cfg, action, endpoint, session, **how):
            adopted.append((action, endpoint, session))
            self.assertEqual(c.read("state.json", None)["endpoint"], endpoint)  # known first: it can be stopped whatever happens
            if self.adopts:
                raise self.adopts
            fake.running[session] = fake.running.pop("?")
        with mock.patch.object(c, "official", official):
            return self.up(page, **dict(ask=False, wait=30) | kw), adopted

    adopts = None

    def test_takes_over_a_machine_from_the_web(self):
        fake = Fake(["gpu-a100-s-usw1b0-1"], hardware="A100")
        self.cfg["machine"]["blocked_regions"] = []
        seen, adopted = self.web(fake, after=3)
        self.assertEqual((seen["gpu"], seen["region"], seen["ready"], seen["idle_limit"]), ("A100", "us-west1", True, 30))
        self.assertEqual(adopted, [("adopt", "gpu-a100-s-usw1b0-1", "h3")])
        self.assertTrue(c.read("state.json", None)["approved"])  # max_rate is not for a card the user chose
        self.assertIn(c.WEB, "".join(str(x) for x in c.say.call_args_list))
        with mock.patch.object(c, "colab", fake):
            self.assertTrue(c.down(self.cfg, True, "x")["stopped"])
        self.assertEqual(fake.running, {})

    def test_a_failure_after_taking_over_deletes_the_machine(self):
        self.cfg["machine"]["blocked_regions"] = []
        for adopts, set_up in ((c.Refused("not listed"), None), (None, c.Refused("setup failed")), (None, KeyboardInterrupt())):
            self.adopts, self.set_up.side_effect = adopts, set_up
            fake = Fake(["gpu-a100-s-usw1b0-1"], hardware="A100")
            with self.assertRaises((c.Refused, KeyboardInterrupt)):
                self.web(fake)
            self.assertEqual((fake.running, c.read("state.json", None)), ({}, None))

    def test_what_is_not_taken_over(self):
        for running, hardware, words in (({}, "A100", "was connected"), ({"?": "m-s-usw1b0-1"}, "CPU", "was connected"),
                                         ({"?": "gpu-a-1", "h3": "gpu-a-2"}, "A100", "2 machines")):
            fake = Fake([], hardware=hardware)
            fake.running = dict(running)
            with self.assertRaisesRegex(c.Refused, words):
                self.web(fake, wait=0)
            self.assertEqual((fake.running, c.read("state.json", None)), (running, None))  # not ours: left alone
        fake = Fake(["gpu-l4-s-ase1b0-1"])
        with self.assertRaisesRegex(c.Refused, "runs already .*--take"):  # perhaps the user's own work
            self.web(fake, after=0)
        self.assertEqual((list(fake.running), c.read("state.json", None)), (["?"], None))
        with self.assertRaisesRegex(c.Refused, "nobody watches it"):
            self.web(Fake(["gpu-a-1"], balance=60, hardware="A100"))
        with self.assertRaisesRegex(c.Refused, "stop line"):
            self.web(Fake(["gpu-a-1"], balance=40, hardware="A100"))
        with self.assertRaisesRegex(c.Refused, "chosen on Colab's page"):
            self.web(Fake([]), gpu="A100")

    def test_one_that_runs_already_only_when_named(self):
        self.assertTrue(self.web(Fake(["gpu-l4-s-ase1b0-1"], balance=60), after=0, take=True)[0]["ready"])

    def test_how_often_the_watcher_asks(self):
        for works, reads, reason in ((True, 6, "闲置太久"), (False, 8, "读不到余量，无法监控费用")):
            clock, asked = [1e9], []

            def usage():
                asked.append(clock[0])
                if not works:
                    raise c.Refused("offline")
                return dict(balance=500, rate=13, machines=1, spent_today=0)
            state = c.new_state(self.cfg, dict(balance=500, spent_today=0), "A100", "fl2va", "a", None, 30, True)
            c.write("state.json", state | dict(phase="ready", endpoint="gpu-a", started=1e9, last_busy=1e9, usage_at=1e9))
            with mock.patch.object(c.time, "time", lambda: clock[0]), mock.patch.object(c.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)), \
                    mock.patch.object(c.subprocess, "Popen"), mock.patch.object(c, "master_command"), mock.patch.object(c, "remote"), \
                    mock.patch.object(c, "colab_path"), mock.patch.object(c, "control_path"), mock.patch.object(c, "usage", usage), \
                    mock.patch.object(c, "ours", return_value=(True, 1)), mock.patch.object(c, "stop_machine") as stop:
                c.watch(self.cfg)
            self.assertEqual(stop.call_args.args[1], reason)
            self.assertIn(len(asked), (reads, reads + 1))

    def test_is_it_still_there(self):
        rows = ("[h3] gpu-a | Hardware: A100 | Shape: Standard | Variant: GPU\n", "[?] m-s | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n",
                "[?] gpu-b | Hardware: T4 | Shape: Standard | Variant: GPU\n")
        for text, machines, expected in ((rows[0], 1, (True, 1)), (rows[0] + rows[1], 2, (True, 1)), (rows[0] + rows[2], 2, (True, 2)),
                                         (rows[1], 1, (False, 1)), ("", 1, (True, 1)), ("", 0, (False, 1))):
            with mock.patch.object(c, "colab", return_value=text):
                self.assertEqual(c.ours(dict(endpoint="gpu-a"), dict(machines=machines)), expected)

    def test_a_failed_look_is_not_the_end(self):
        fake, fails = Fake(["gpu-l4-s-ase1b0-1"]), [c.Refused("`colab sessions` failed: 502"), None]
        real = c.parse_sessions

        def rows(text):
            if fails and (error := fails.pop(0)):
                raise error
            return real(text)
        with mock.patch.object(c, "parse_sessions", rows):
            self.assertEqual(self.web(fake, after=2)[0]["gpu"], "L4")
        with mock.patch.object(c, "colab", side_effect=["", "[?] gpu-b | Hardware: T4 | Shape: x"]), \
                self.assertRaisesRegex(c.Refused, "runs already"):  # an empty list, though one was counted
            c.from_web(self.cfg, 30, False, 1)

    def test_takes_the_first_gpu_that_is_free(self):
        fake = Fake(["gpu-a100-s-ase1b0-1"], hardware="A100")

        def only_a100(*args, **kw):
            if args[0] == "new" and args[4] != "A100":
                raise c.Refused("Backend returned HTTP 503")
            return fake(*args, **kw)
        with self.assertRaisesRegex(c.Refused, "A100, G4 needs"):
            self.up(only_a100, gpu="L4,A100,G4")
        self.assertEqual(self.up(only_a100, gpu="L4,A100,G4", approved=True)["gpu"], "A100")

    def test_default_is_every_allowed_gpu_in_order(self):
        self.cfg["machine"]["gpus"] = ["L4", "T4"]
        for l4_free, asked, got in ((True, ["L4"], "L4"), (False, ["L4", "T4"], "T4")):
            fake, seen = Fake([f"gpu-{got.lower()}-s-ase1b0-1"], hardware=got), []

            def some(*args, **kw):
                if args[0] == "new":
                    seen.append(args[4])
                    if args[4] == "L4" and not l4_free:
                        raise c.Refused("Backend returned HTTP 503")
                return fake(*args, **kw)
            self.assertEqual((self.up(some)["gpu"], seen), (got, asked))
            (c.DATA / "state.json").unlink()

    def test_the_official_api(self):
        self.cfg["machine"].update(project="my-project", gpus=["L4", "T4"])
        fake, asked = Fake(["gpu-t4-s-ase1b0-1"], hardware="T4"), []

        def official(cfg, action, ident, *rest, **kw):
            asked.append((action, ident, *rest))
            self.assertEqual(c.read("state.json", None)["runtime"], ident)  # known before it is asked for
            if "L4" in rest:
                raise c.Refused("`colab api new` failed: Colab API: NO_RUNTIMES: exhausted")
            if action == "new":
                fake("new", "-s", rest[0])
        with mock.patch.object(c, "official", official):
            self.assertEqual(self.up(fake)["gpu"], "T4")
        self.assertEqual([(a[0], *a[2:]) for a in asked], [("new", "h3", "L4"), ("new", "h3", "T4", "high-mem")])
        self.assertNotEqual(asked[0][1], asked[1][1])
        self.assertRegex(asked[0][1], "^h3-[0-9a-f]{16}$")

    def test_a_broken_off_official_request_is_deleted_by_its_name(self):
        self.cfg["machine"]["project"] = "my-project"
        for error, words in ((KeyboardInterrupt(), ""), (c.Refused("Colab API HTTP 429 RESOURCE_EXHAUSTED: quota"), "429"),
                             (c.Refused("Colab API HTTP 403 PERMISSION_DENIED: not enabled"), "403")):
            asked = []

            def official(cfg, action, ident, *rest, **kw):
                asked.append((action, ident))
                if action == "new":
                    raise error
            with mock.patch.object(c, "official", official), self.assertRaisesRegex(type(error), words):
                self.up(Fake([]))
            self.assertEqual(asked, [("new", asked[0][1]), ("delete", asked[0][1])])
            self.assertIsNone(c.read("state.json", None))

    def test_a_start_without_a_machine_is_no_news(self):
        def none(*args, **kw):
            if args[0] == "new":
                raise c.Refused("HTTP 503")
            return Fake([])(*args, **kw)
        with self.assertRaisesRegex(c.Refused, "gave no L4"):
            self.up(none)
        self.assertEqual((c.read("events.json", []), c.read("state.json", None)), ([], None))

    def test_asked_again_it_only_waits(self):
        for queue, posts in (([[0, "id"]], 0), ([], 1)):
            sent = []

            def comfy(cfg, path, body=None, **kw):
                if path == "/prompt":
                    sent.append(body["prompt_id"])
                    return dict(prompt_id=body["prompt_id"])
                if path == "/queue":
                    return dict(queue_running=queue, queue_pending=[])
                return {"id": dict(outputs={}, status={})} if sent or queue else {}
            with mock.patch.object(c, "comfy", comfy):
                self.assertEqual(c.submit(self.cfg, {}, Path("out"), 1, "id")["files"], [])
            self.assertEqual(len(sent), posts)

    def test_a_video_that_is_cut_off(self):
        def comfy(cfg, path, body=None, **kw):
            if path.startswith("/view"):
                raise ConnectionError("cut")
            if path == "/queue":
                return dict(queue_running=[[0, "id"]], queue_pending=[])
            return {"id": dict(outputs=dict(save=dict(images=[dict(filename="a.mp4", type="output")])), status={})}
        with mock.patch.object(c, "comfy", comfy), self.assertRaisesRegex(c.Refused, "lost the connection"):
            c.submit(self.cfg, {}, c.DATA / "out", 1, "id")

    def test_a_start_is_told_from_one_that_died(self):
        self.up(Fake(["gpu-l4-s-ase1b0-1"]))
        c.update(lambda s: s.update(phase="installing"))
        self.assertFalse(c.describe(self.cfg)["starting"])
        with c.locked("up"):
            self.assertTrue(c.describe(self.cfg)["starting"])

    def test_a_failed_request_that_made_a_machine(self):
        fake = Fake([])

        def lost(*args, **kw):
            if args[0] == "new":
                fake.running["?"] = "gpu-l4-s-ase1b0-1"
                raise c.Refused("Backend returned HTTP 503")
            return fake(*args, **kw)
        with self.assertRaisesRegex(c.Refused, "counts a machine"):
            self.up(lost)
        self.assertIn("不是网关启动的", c.read("events.json", [])[-1]["text"])

    def test_probe(self):
        fake = Fake(["gpu-l4-s-ase1b0-1", "gpu-l4-s-usc1a0-1"])

        def some(*args, **kw):
            if args[0] == "new" and args[4] == "H100":
                raise c.Refused("Backend returned HTTP 503")
            return fake(*args, **kw)
        with mock.patch.object(c, "colab", some):
            seen = c.probe(self.cfg, ["L4", "H100", "L4"][:2])
            again = c.probe(self.cfg, ["L4"])
        self.assertEqual((seen["L4"], seen["H100"]), ("free (asia-east1)", "none free"))
        self.assertIn("licence", again["L4"])
        self.assertEqual(fake.running, {})
        self.assertIsNone(c.read("state.json", None))

    def test_approval_and_budget(self):
        for kw, balance, words in ((dict(gpu="H100"), 1000, "approval"),
                                   (dict(gpu="H100", approved=True), 60, "not started"), ({}, 40, "stop line")):
            fake = Fake(["gpu-l4-s-ase1b0-1"], balance=balance)
            with self.assertRaisesRegex(c.Refused, words):
                self.up(fake, **kw)
            self.assertNotIn("new", [x[0] for x in fake.calls])

    def test_someone_elses_machine(self):
        fake = Fake([])
        fake.running["?"] = "gpu-t4-s-ase1b0-9"
        with self.assertRaisesRegex(c.Refused, "did not start"):
            self.up(fake)
        with mock.patch.object(c, "colab", fake):
            self.assertIn("不是网关启动的", c.check(self.cfg)[0])
            self.assertEqual(c.check(self.cfg), [])
        self.assertIn("?", fake.running)

    def test_stop_that_does_not_stop_is_told_once(self):
        fake = Fake(["gpu-l4-s-ase1b0-1"])
        self.up(fake)
        fake.sticky = True
        with mock.patch.object(c, "colab", fake):
            for _ in range(2):
                with self.assertRaisesRegex(c.Refused, "could not confirm"):
                    c.stop_machine(self.cfg, "x")
            self.assertTrue(c.describe(self.cfg)["running"])
            self.assertEqual(sum("没能确认" in x for x in c.check(self.cfg)), 1)

    def test_check_cleans_up_a_dead_start(self):
        fake = Fake(["gpu-l4-s-ase1b0-1"])
        self.up(fake)
        c.update(lambda s: s.update(phase="installing"))
        with mock.patch.object(c, "colab", fake), mock.patch.object(c, "unit_active", lambda: False):
            c.check(self.cfg)
        self.assertEqual(fake.running, {})

    def test_low_balance_is_told_once(self):
        fake = Fake([], balance=90)
        with mock.patch.object(c, "colab", fake):
            self.assertEqual([len(c.check(self.cfg)) for _ in range(2)], [1, 0])

    def test_extend(self):
        fake = Fake(["gpu-l4-s-ase1b0-1"])
        self.up(fake, hours=1)
        with mock.patch.object(c, "colab", fake):
            left = c.extend(self.cfg, argparse.Namespace(hours=2, idle=None))["minutes_left"]
            seen = c.extend(self.cfg, argparse.Namespace(hours=None, idle=5))  # the time limit stays
            self.assertEqual((seen["idle_limit"], seen["minutes_left"]), (5, left))
            seen = c.extend(self.cfg, argparse.Namespace(hours=None, idle=None))
            self.assertEqual((seen["idle_limit"], seen["minutes_left"]), (5, None))
            fake.balance = 51  # less than an hour is left: shorter is always allowed, longer is not
            self.assertIn(c.extend(self.cfg, argparse.Namespace(hours=1, idle=None))["minutes_left"], (59, 60))
            with self.assertRaisesRegex(c.Refused, "not extended"):
                c.extend(self.cfg, argparse.Namespace(hours=2, idle=None))
        with self.assertRaisesRegex(c.Refused, "extend --hours"):
            self.up(fake, hours=2)
        self.assertIn(left, (119, 120))

    def test_limits_of_one_machine(self):
        self.cfg["machine"]["blocked_regions"] = []
        seen = self.web(Fake(["gpu-a100-s-usw1b0-1"], hardware="A100"), hours=3, idle=60)[0]
        self.assertEqual(seen["idle_limit"], 60)
        self.assertIn(seen["minutes_left"], (179, 180))

    def test_no_time_limit_unless_named(self):
        seen = self.up(Fake(["gpu-l4-s-ase1b0-1"]))
        self.assertEqual((seen["minutes_left"], seen["idle_limit"]), (None, 30))
        self.assertEqual(self.up(Fake([]), who="b", idle=40)["idle_limit"], 40)
        self.assertEqual(self.up(Fake([]), who="c")["idle_limit"], 40)

    def test_last_resort_on_the_machine(self):
        """The kernel cell: releases on a stale heartbeat or a passed end, and stays without a time limit."""
        for end, age, released in (("inf", 0, False), ("inf", 1801, True), ("1.0", 0, True)):
            with tempfile.TemporaryDirectory() as folder:
                beat, gone, turns = Path(folder) / "beat", mock.Mock(), [0]

                def sleep(_):
                    turns[0] += 1
                    if turns[0] > 2:
                        raise StopIteration
                    os.utime(beat, (time.time() - age,) * 2)
                code = c.KERNEL.format(deadline=end, stale=1800).replace("/content/.heartbeat", str(beat))
                code = code.replace("from google.colab import runtime", "").replace("time.sleep", "sleep")
                with self.assertRaises(StopIteration):
                    exec(code, dict(runtime=gone, sleep=sleep))
                self.assertEqual(gone.unassign.called, released, (end, age))


if __name__ == "__main__":
    unittest.main()
