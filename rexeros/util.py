"""Shared helpers: errors, input checks, subprocesses and background tasks."""
import asyncio
import collections
import contextlib
import itertools
import json
import os
import re
import tempfile
import time

DATA_DIR = "/var/lib/rexeros"
CONF_DIR = "/etc/rexeros"
BRIDGE = "vmbr0"


class ApiError(Exception):
    """An error whose message is safe and useful to show in the dashboard."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


NAME_RE = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
ISO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,150}\.(?:iso|img)", re.I)


def check_name(value):
    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        raise ApiError("Use only letters, numbers and dashes in the name (63 characters at most).")
    return value


def check_iso(value):
    if not isinstance(value, str) or not ISO_RE.fullmatch(value) or ".." in value:
        raise ApiError("The file name must end in .iso or .img and have no spaces or slashes.")
    return value


def check_int(body, key, low, high, default=None):
    value = body.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(f"{key} must be a whole number.")
    if not low <= value <= high:
        raise ApiError(f"{key} must be between {low} and {high}.")
    return value


def check_choice(value, choices, what):
    if value not in choices:
        raise ApiError(f"{what} must be one of: {', '.join(choices)}.")
    return value


async def run(*argv, stdin=None, timeout=60, check=True):
    """Run a program without a shell. Returns (exit code, output)."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    data = stdin.encode() if isinstance(stdin, str) else stdin
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ApiError(f"{argv[0]} did not finish within {timeout} seconds.", 504) from None
    except asyncio.CancelledError:
        proc.kill()
        raise
    text = out.decode(errors="replace")
    if check and proc.returncode:
        raise ApiError(f"{argv[0]} failed: {text.strip()[-600:] or proc.returncode}", 500)
    return proc.returncode, text


async def pipe(source, target, timeout=24 * 3600):
    """Run two programs, the output of the first going into the second."""
    read, write = os.pipe()
    with tempfile.TemporaryFile() as errors:
        try:
            first = await asyncio.create_subprocess_exec(*source, stdin=asyncio.subprocess.DEVNULL, stdout=write, stderr=errors)
            second = await asyncio.create_subprocess_exec(*target, stdin=read, stdout=errors, stderr=errors)
        finally:
            os.close(read)
            os.close(write)
        try:
            codes = await asyncio.wait_for(asyncio.gather(first.wait(), second.wait()), timeout)
        except BaseException:
            for proc in (first, second):
                if proc.returncode is None:
                    proc.kill()
            raise
        if any(codes):
            errors.seek(0)
            raise ApiError(f"Copying failed: {errors.read().decode(errors='replace').strip()[-600:] or codes}", 500)


def clean_text(text):
    """Without the colour codes of terminals."""
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)


class Task:
    _ids = itertools.count(1)

    def __init__(self, title):
        self.id = next(self._ids)
        self.title = title
        self.state = "running"
        self.progress = None
        self.log = collections.deque(maxlen=200)
        self.started = time.time()
        self.ended = None

    def say(self, line):
        for part in str(line).splitlines():
            self.log.append(part[:500])

    def public(self):
        return {
            "id": self.id, "title": self.title, "state": self.state,
            "progress": self.progress, "log": list(self.log)[-30:],
            "started": self.started, "ended": self.ended,
        }


class Tasks:
    """Long jobs the dashboard can follow. History is kept in memory only."""

    def __init__(self):
        self.items = collections.deque(maxlen=50)
        self._running = set()

    def start(self, title, func, *args):
        task = Task(title)
        self.items.appendleft(task)

        async def runner():
            try:
                await func(task, *args)
                task.state = "ok"
            except ApiError as err:
                task.say(err.message)
                task.state = "error"
            except asyncio.CancelledError:
                task.state = "error"
                raise
            except Exception as err:  # shown to the admin, who owns this server
                task.say(f"Unexpected error: {err!r}")
                task.state = "error"
            finally:
                task.ended = time.time()

        job = asyncio.get_running_loop().create_task(runner())
        self._running.add(job)
        job.add_done_callback(self._running.discard)
        return task

    def public(self):
        return [t.public() for t in self.items]


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default


def save_json(path, data):
    """Replace a settings file in one step, readable by root only."""
    fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(path + ".new", path)


class Busy:
    """Keeps two long jobs from working on the same guest."""

    def __init__(self):
        self.jobs = {}

    def check(self, number):
        if number in self.jobs:
            raise ApiError(f"Wait until this is finished: {self.jobs[number]}.", 409)

    @contextlib.contextmanager
    def hold(self, number, what):
        self.check(number)
        self.jobs[number] = what
        try:
            yield
        finally:
            del self.jobs[number]
