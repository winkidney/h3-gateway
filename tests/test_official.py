"""The official Colab API, played by a list of answers: no network, no Colab."""

import types
import unittest
from unittest import mock

from h3_gateway.colab import official as o

KEY = dict(variant="VARIANT_GPU", accelerator="L4", shape="SHAPE_STANDARD")
SPECS = dict(runtimeSpecs=[dict(key=KEY | dict(accelerator="H100"), eligible=False), dict(key=KEY | dict(shape="SHAPE_HIGHMEM"), eligible=True),
                           dict(key=KEY, eligible=True)])
WAITING, DONE = dict(name="operations/1"), dict(name="operations/1", done=True)
NONE = DONE | dict(error=dict(code=9, message="no\ncapacity", details=[dict(reason="NO_RUNTIMES")]))
INFO = dict(url="https://a/", endpoint="gpu-l4-s-ase1b0-1")


class Session:
    """Answers by method and first word of the path. A list is used up one by one; an exception is raised."""

    def __init__(self, **answers):
        self.answers, self.calls = dict(runtimespecs=SPECS, create=WAITING, wait=DONE, get=dict(connectionInfo=INFO), delete={}) | answers, []

    def request(self, method, url, **kw):
        path = url.removeprefix(o.API)
        what = {"POST": "create", "DELETE": "delete"}.get(method) or ("wait" if ":wait" in path else "get" if "/" in path else path)
        self.calls.append((what, path, kw))
        found = self.answers[what]
        found = found.pop(0) if isinstance(found, list) else found
        if isinstance(found, BaseException):
            raise found
        code, body = found if isinstance(found, tuple) else (200, found)
        return types.SimpleNamespace(ok=code < 400, status_code=code, json=lambda: body)

    def did(self):
        return [c[0] for c in self.calls]


class Official(unittest.TestCase):
    def setUp(self):
        for target in ((o.time, "sleep"), (o.signal, "signal"), (o, "print")):
            p = mock.patch.object(*target, create=True)
            p.start(), self.addCleanup(p.stop)

    def test_a_machine(self):
        session = Session(wait=[WAITING, DONE])
        self.assertEqual(o.Api(session, "my-project").new("h3-1", "L4"), INFO)
        self.assertEqual(session.did(), ["runtimespecs", "create", "wait", "wait", "get"])
        sent = session.calls[1][2]
        self.assertEqual((sent["params"]["runtimeId"], sent["json"], sent["headers"]),
                         ("h3-1", dict(runtimeSpec=KEY), {"x-goog-user-project": "my-project"}))
        o.Api(session := Session(), "p").new("h3-1", "L4", high_mem=True)
        self.assertEqual(session.calls[1][2]["json"]["runtimeSpec"]["shape"], "SHAPE_HIGHMEM")

    def test_nothing_stays_after_a_failure(self):
        denied = (403, dict(error=dict(status="PERMISSION_DENIED", message="enable it")))
        for answers, words, did in (
                (dict(wait=NONE), "NO_RUNTIMES: no capacity", ["wait", "delete"]),
                (dict(create=denied), "HTTP 403 PERMISSION_DENIED: enable it", ["create", "delete"]),
                (dict(create=OSError("cut")), "cut", ["create", "delete"]),
                (dict(wait=[KeyboardInterrupt(), WAITING, DONE]), "", ["wait", "wait", "wait", "delete"]),  # only then can it be deleted
                (dict(get=OSError("cut")), "cut", ["wait", "get", "delete"]),
                (dict(wait=NONE, delete=[OSError(), {}]), "NO_RUNTIMES", ["wait", "delete", "delete"])):
            session = Session(**answers)
            with self.assertRaisesRegex(BaseException, words):
                o.Api(session, "p").new("h3-1", "L4")
            self.assertEqual(session.did()[-len(did):], did)
            self.assertEqual(session.calls[-1][1:], ("runtimes/h3-1", session.calls[-1][2]))

    def test_no_answer(self):
        with mock.patch.object(o.time, "monotonic", side_effect=iter(range(0, 10**6, 20))), self.assertRaisesRegex(o.Failed, "timed out"):
            o.Api(session := Session(wait=WAITING), "p").new("h3-1", "L4")
        self.assertEqual(session.did()[-1], "delete")

    def test_a_card_outside_the_plan(self):
        with self.assertRaisesRegex(o.Failed, "rejected accelerator"):
            o.Api(session := Session(), "p").new("h3-1", "H100")
        self.assertEqual(session.did(), ["runtimespecs"])


if __name__ == "__main__":
    unittest.main()
