"""Deadline-bounded inference in a disposable local process using a socket pair."""
import json
import multiprocessing
import socket
import struct
from threading import Lock
from time import monotonic

from ..budget import BudgetExceeded
from ..fingerprint import to_jsonable

FRAME_LIMIT = 4 * 1024 * 1024


def remaining(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError("local inference deadline")
    return left


def send(endpoint, value, deadline=None):
    raw = json.dumps(to_jsonable(value), ensure_ascii=False).encode("utf-8")
    if len(raw) > FRAME_LIMIT:
        raise ValueError("IPC frame exceeds the configured limit")
    endpoint.settimeout(remaining(deadline) if deadline is not None else None)
    endpoint.sendall(struct.pack("!I", len(raw)) + raw)


def receive(endpoint, deadline=None):
    def read(size):
        data = bytearray()
        while len(data) < size:
            endpoint.settimeout(remaining(deadline) if deadline is not None else None)
            part = endpoint.recv(size - len(data))
            if not part:
                raise EOFError("local inference worker disconnected")
            data.extend(part)
        return data

    size, = struct.unpack("!I", read(4))
    if size > FRAME_LIMIT:
        raise ValueError("invalid IPC frame size")
    result = json.loads(read(size))
    if deadline is not None:
        remaining(deadline)
    return result


def _serve(endpoint, factory):
    with endpoint:
        try:
            handle = factory()
            send(endpoint, {"ready": True})
            while True:
                job = receive(endpoint)
                send(endpoint, handle(job))
        except (EOFError, BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            # Report a failed worker without serializing model errors or request content.
            raise SystemExit(1) from None


class LocalWorker:
    """Spawn a picklable factory once. Its callable handles one JSON job at a time."""

    def __init__(self, factory, *, startup_timeout_seconds=360):
        if not callable(factory) or startup_timeout_seconds <= 0:
            raise ValueError("a callable factory and positive startup timeout are required")
        self.factory = factory
        self.startup_timeout_seconds = startup_timeout_seconds
        self.process = None
        self.endpoint = None
        self._slot = Lock()

    def __enter__(self):
        if self.process is not None:
            raise RuntimeError("local inference worker instances can only be started once")
        self.endpoint, child = socket.socketpair()
        self.process = multiprocessing.get_context("spawn").Process(
            target=_serve, args=(child, self.factory),
        )
        try:
            with child:
                self.process.start()
            ready = receive(self.endpoint, monotonic() + self.startup_timeout_seconds)
            if ready != {"ready": True}:
                raise RuntimeError("invalid local inference startup response")
        except Exception as exc:
            self.close()
            raise RuntimeError(f"local inference startup failed ({type(exc).__name__})") from None
        except BaseException:
            self.close()
            raise
        return self

    def _stop(self):
        if self.endpoint is not None:
            self.endpoint.close()
            self.endpoint = None
        if self.process is not None and self.process.pid is not None and self.process.is_alive():
            self.process.kill()

    def close(self):
        with self._slot:
            self._stop()
            if self.process is not None and self.process.pid is not None:
                self.process.join(timeout=2)

    def __exit__(self, *_):
        self.close()

    def call(self, job, *, deadline):
        if not self._slot.acquire(blocking=False):
            raise RuntimeError("local inference worker is already handling a request")
        try:
            if self.endpoint is None:
                raise RuntimeError("local inference worker stopped")
            try:
                send(self.endpoint, job, deadline)
                return receive(self.endpoint, deadline)
            except TimeoutError:
                self._stop()
                raise BudgetExceeded("local_inference_deadline") from None
            except (OSError, EOFError, ValueError):
                self._stop()
                raise RuntimeError("local_inference_worker_failure") from None
        finally:
            self._slot.release()
