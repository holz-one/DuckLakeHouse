"""Models in processes of their own, so that they can't stop the website or take it down with them."""

import json
import subprocess
import threading

from .base import BadRequest


class Busy(RuntimeError):
    pass


class ModelWorker:
    """
    A process that runs models. It answers one request at a time.

    Requests go in on its stdin and answers come out on its stdout, as lines of JSON. It first sends {"ready": true}.
    The last message of an answer has "done" or "error".
    cancel_seconds: how long the process gets to stop an answer nobody wants any more, after {"cancel": true}.
    Without it, the process is ended.
    """

    def __init__(self, command, cancel_seconds=0, **popen_options):
        self._busy = threading.Lock()
        self._cancel_seconds = cancel_seconds
        self._process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8", **popen_options)
        try:
            self._read()
        except RuntimeError:
            self.stop()
            raise

    @property
    def running(self):
        return self._process.poll() is None

    def _read(self):
        line = self._process.stdout.readline()
        if not line:
            self.stop()  # until it has ended completely, the next request would still be given to it
            raise RuntimeError("The model's process stopped. It was unloaded, or the server ran out of memory.")
        message = json.loads(line)
        if "error" in message:
            if message.get("bad_request"):
                raise BadRequest(message["error"], message["bad_request"])
            raise RuntimeError(message["error"])
        return message

    def _write(self, message):
        try:
            self._process.stdin.write(json.dumps(message) + "\n")
            self._process.stdin.flush()
        except (OSError, ValueError):
            pass  # it has stopped, which _read reports

    def _cancel(self):
        """Ends the answer that is being written."""
        if not self._cancel_seconds:
            self.stop()
            return
        self._write({"cancel": True})
        timer = threading.Timer(self._cancel_seconds, self._process.kill)
        timer.start()
        try:
            while "done" not in self._read():
                pass
        except (RuntimeError, ValueError):
            pass
        finally:
            timer.cancel()

    def ask(self, request, wait):
        """Yields the messages of the answer. The last one has "done". Raises Busy after waiting for `wait` seconds."""
        if not self._busy.acquire(timeout=max(0, wait)):
            raise Busy("The model is busy with another request. Try again later.")
        finished = False
        try:
            self._write(request)
            while not finished:
                try:
                    message = self._read()
                except (RuntimeError, ValueError):
                    finished = True
                    raise
                finished = "done" in message
                yield message
        finally:
            if not finished:  # the client left: don't write the rest for nobody
                self._cancel()
            self._busy.release()

    def stop(self):
        self._process.kill()
        self._process.wait()
