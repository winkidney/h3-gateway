"""Asks Google's official Colab API for a machine. Runs in the Python of the Colab CLI, for its sign-in and sessions.

The CLI's own `new` uses an older interface that breaks off after 30 seconds, which is too short for most cards, and may
leave a machine behind that nobody knows of. Here every machine has an id that was chosen before it was asked for, so it
can be deleted whatever happens. Once made, it is noted as a session of the CLI, whose `ssh`, `exec` and `stop` go on.

    official.py PROJECT new ID SESSION GPU [high-mem]
    official.py PROJECT delete ID
    official.py "" adopt ENDPOINT SESSION      a machine that runs already, by its name in the CLI's list; needs no project
The last line on stderr says why something failed.
"""

import signal
import sys
import time
import uuid

API = "https://colaboratory.googleapis.com/v1beta/"
WAIT = 300      # for one card
SETTLE = 90     # a request that was broken off may still make its machine; it can be deleted only then


class Failed(Exception):
    pass


class Api:
    def __init__(self, session, project):
        self.session, self.project = session, project

    def call(self, method, path, timeout=60, **kw):
        answer = self.session.request(method, API + path, headers={"x-goog-user-project": self.project}, timeout=timeout, **kw)
        try:
            body = answer.json()
        except ValueError:
            body = {}
        if not answer.ok:
            error = body.get("error", {})
            raise Failed(f"Colab API HTTP {answer.status_code} {error.get('status', '')}: {' '.join(error.get('message', '').split())[:400]}")
        return body

    def key(self, gpu, high_mem):
        """The kind of machine to ask for, as the API lists it."""
        rows = [r["key"] for r in self.call("GET", "runtimespecs").get("runtimeSpecs", [])
                if r.get("eligible") and r["key"].get("accelerator") == gpu]
        if not rows:
            raise Failed(f"rejected accelerator: this account may not use {gpu}")
        wanted = "SHAPE_HIGHMEM" if high_mem else "SHAPE_STANDARD"
        return next((k for k in rows if k.get("shape") == wanted), rows[0])

    def finish(self, operation, seconds):
        end = time.monotonic() + seconds
        while not operation.get("done"):
            if time.monotonic() > end:
                raise Failed(f"Colab API timed out: no answer within {seconds} s")
            began = time.monotonic()
            operation = self.call("GET", operation["name"] + ":wait", params={"timeout": "30s"})
            if not operation.get("done") and time.monotonic() - began < 5:
                time.sleep(5)  # it may answer at once
        return operation

    def delete(self, ident):
        self.call("DELETE", f"runtimes/{ident}", params={"allowMissing": "true"})

    def new(self, ident, gpu, high_mem=False):
        """Makes the machine and returns how to reach it. After any failure there is none."""
        key, operation = self.key(gpu, high_mem), None
        try:
            operation = self.call("POST", "runtimes", params={"runtimeId": ident, "requestId": str(uuid.uuid4())}, json={"runtimeSpec": key})
            operation = self.finish(operation, WAIT)
            if error := operation.get("error"):
                reasons = [d["reason"] for d in error.get("details", []) if d.get("reason")]
                raise Failed(f"Colab API: {', '.join(reasons) or 'refused'}: {' '.join(error.get('message', '').split())[:300]}")
            return self.call("GET", f"runtimes/{ident}")["connectionInfo"]
        except BaseException:
            self.clean(ident, operation)
            raise

    def clean(self, ident, operation):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if operation and not operation.get("done"):
                self.finish(operation, SETTLE)
        except Exception as e:
            print(f"while waiting for the request to end: {e}", file=sys.stderr)
        for _ in range(3):
            try:
                return self.delete(ident)
            except Exception as e:
                print(f"could not delete {ident}: {e}", file=sys.stderr)
                time.sleep(5)


def note_session(state, name, info):
    """`stop` and `ssh` need the machine's other name, which the CLI's own list tells; the address is the same in both."""
    from colab_cli.state import SessionState
    for _ in range(10):
        for row in state.client.list_assignments():
            way = row.runtime_proxy_info
            if row.endpoint == info.get("endpoint") or way and way.url.rstrip("/") == info.get("url", "").rstrip("/"):
                state.store.add(SessionState(name=name, token=way.token, url=way.url, endpoint=row.endpoint, token_expires_at=way.expires_at(),
                                             variant="GPU", accelerator=row.accelerator.value, machine_shape=row.machine_shape.name))
                return
        time.sleep(3)
    raise Failed("the machine is there, but the Colab CLI does not list it")


def main(project, action, ident, *rest):
    from colab_cli.common import state
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    if action == "adopt":
        return note_session(state, rest[0], dict(endpoint=ident))
    api = Api(state.client.session, project)
    if action == "delete":
        return api.delete(ident)
    name, gpu, *more = rest
    info = api.new(ident, gpu, "high-mem" in more)
    try:
        note_session(state, name, info)
    except BaseException:
        api.clean(ident, None)
        raise


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (Exception, KeyboardInterrupt) as problem:
        text = str(problem) or type(problem).__name__
        print("Colab API timed out" if "Timeout" in type(problem).__name__ else text if isinstance(problem, Failed) else f"{type(problem).__name__}: {text}",
              file=sys.stderr)
        sys.exit(1)
