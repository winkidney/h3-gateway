"""Pinned files from the first source that delivers them. Another source never means other content."""

import hashlib
import http.client
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request

# Always tried in this order (the user's decision); the next one only when one fails.
MODEL_SOURCES = ("https://modelscope.cn/models", "https://hf-mirror.com", "https://huggingface.co")
# Public mirrors that pass GitHub release files on, tried before GitHub itself, which is slow or blocked in China.
GITHUB_MIRRORS = ("https://edgeone.gh-proxy.com/", "https://hk.gh-proxy.com/")
# A source that was delivering gets this many more tries after a dropped connection.
RETRIES = 2
# A source below this many bytes per second for this many seconds gives way, unless it is the last one.
SLOW_RATE, SLOW_WINDOW = 256 * 1024, 30
BLOCK = 1024**2
SPARE = 1024**3  # disk space that is left alone


class SourceFault(Exception):
    """This source cannot deliver the file; the next one may."""


class TooSlow(SourceFault):
    pass


class WrongContent(SourceFault):
    """All bytes arrived, but they are not the pinned file."""


class FetchFailed(Exception):
    """No source delivered the file."""


def model_urls(item):
    urls = []
    for base in MODEL_SOURCES:
        # ModelScope mirrors the same repositories under its own commit ids, without tags. Size and SHA-256 still
        # decide what is kept, so a changed file there fails and the next source is asked.
        revision, repo = item["revision"], item["repo"]
        if "modelscope" in base:
            revision, repo = "master", item.get("modelscope", repo)  # some owners have another name there
        urls.append(f"{base}/{repo}/resolve/{revision}/{item['file']}")
    return urls


def github_urls(url):
    return [*(mirror + url for mirror in GITHUB_MIRRORS), url]


def host(url):
    return urllib.parse.urlsplit(url).hostname


def digest(path):
    hasher = hashlib.sha256()
    with open(path, "rb") as stream:
        while block := stream.read(8 * BLOCK):
            hasher.update(block)
    return hasher.hexdigest()


def fetch(urls, target, size, sha256, say=print):
    """Download to `target`; returns the host that delivered it. A partial file goes on at the next source."""
    if target.exists():
        if target.stat().st_size == size and digest(target) == sha256:
            return "already here"
        raise FetchFailed(f"{target} is there with other content; move it away first")
    target.parent.mkdir(parents=True, exist_ok=True)
    part, failures = target.with_name(target.name + ".part"), []
    for at, url in enumerate(urls):
        tries, cleaned = 0, False
        while True:
            before = part.stat().st_size if part.exists() else 0
            say(f"{target.name}: {host(url)}" + (f", going on at {before / 1e9:.2f} GB" if before else ""))
            try:
                receive(url, part, size, say, leave_slow=at < len(urls) - 1)
                if digest(part) != sha256:
                    raise WrongContent("wrong SHA-256")
                part.replace(target)
                return host(url)
            except SourceFault as e:
                fault = e
            if isinstance(fault, WrongContent):
                part.unlink(missing_ok=True)
                # The wrong bytes may be an earlier source's: one clean try, however often this one dropped before.
                again = before > 0 and not cleaned
                if again:
                    tries, cleaned = -1, True
            else:
                again = not isinstance(fault, TooSlow) and part.exists() and part.stat().st_size > before
            say(f"{target.name}: {host(url)} failed: {fault}")
            if not again or tries == RETRIES:
                break
            tries += 1
        failures.append(f"{host(url)}: {fault}")
    raise FetchFailed(f"no source delivered {target.name}: " + "; ".join(failures))


def receive(url, part, size, say, leave_slow):
    """Append to `part` until it has `size` bytes. Faults of the source are SourceFault; a full disk is not."""
    have = part.stat().st_size if part.exists() else 0
    if have > size:
        part.unlink()
        have = 0
    if have == size:
        return
    if (free := shutil.disk_usage(part.parent).free) < size - have + SPARE:
        raise FetchFailed(f"{part.parent} has {free / 1e9:.1f} GB free; {(size - have + SPARE) / 1e9:.1f} GB needed")
    # Without a name, hf-mirror and others answer Python's default one with 403.
    headers = {"User-Agent": "h3-gateway"} | ({"Range": f"bytes={have}-"} if have else {})
    try:
        reply = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)
    except urllib.error.HTTPError as e:
        e.close()
        raise SourceFault(f"HTTP {e.code}") from None
    except (OSError, http.client.HTTPException) as e:
        raise SourceFault(str(getattr(e, "reason", e))) from None
    with reply:
        if have and (reply.status != 206 or reply.headers.get("Content-Range") != f"bytes {have}-{size - 1}/{size}"):
            raise SourceFault("it does not go on with a partial file")
        if "text/html" in (reply.headers.get("Content-Type") or ""):
            raise SourceFault("it sent a web page")
        length = reply.headers.get("Content-Length")
        if length and int(length) != size - have:
            raise SourceFault(f"it has another version: {length} bytes instead of {size - have}")
        mark, came, told = time.monotonic(), 0, time.monotonic()
        with open(part, "ab") as out:
            while have < size:
                try:
                    block = reply.read1(BLOCK)
                except (OSError, http.client.HTTPException) as e:
                    raise SourceFault(f"the connection broke: {e}") from None
                if not block:
                    raise SourceFault(f"the connection closed at {have} of {size} bytes")
                if have + len(block) > size:
                    raise SourceFault("it sent more than the file has")
                out.write(block)
                have, came, now = have + len(block), came + len(block), time.monotonic()
                if now - mark >= SLOW_WINDOW:
                    if leave_slow and came < SLOW_RATE * (now - mark):
                        raise TooSlow(f"only {came / (now - mark) / 1024:.0f} KB/s")
                    if now - told >= 60:
                        say(f"{part.stem}: {have / size:.0%}, {came / (now - mark) / 1e6:.1f} MB/s")
                        told = now
                    mark, came = now, 0
