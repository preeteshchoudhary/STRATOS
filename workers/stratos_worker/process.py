"""Run a fixed argv with bounded output and a deadline for the whole process group."""
from contextvars import ContextVar
import os
import selectors
import signal
import subprocess
import time


cancellation = ContextVar("cancellation", default=lambda: False)


class OperationError(RuntimeError):
    pass


class CommandFailed(OperationError):
    def __init__(self, program, code, output):
        super().__init__(f"{program} failed with exit {code}")
        self.code = code
        self.output = output


def run(argv, *, timeout=60, maximum=1 << 20, env=None, cwd=None, stderr_sink=None):
    output = bytearray()
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env, cwd=cwd, start_new_session=True) as proc:
        try:
            with selectors.DefaultSelector() as streams:
                streams.register(proc.stdout, selectors.EVENT_READ)
                streams.register(proc.stderr, selectors.EVENT_READ)
                while streams.get_map():
                    if cancellation.get()():
                        raise OperationError("operation cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise OperationError("command deadline exceeded")
                    for key, _ in streams.select(min(remaining, 1)):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            streams.unregister(key.fileobj)
                        elif key.fileobj is proc.stdout:
                            output.extend(chunk)
                            if len(output) > maximum:
                                raise OperationError("command output limit exceeded")
                        elif stderr_sink:
                            stderr_sink(chunk)
                        # Tool stderr can contain customer data. Drain without persisting it.
            while proc.poll() is None:
                if cancellation.get()():
                    raise OperationError("operation cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OperationError("command deadline exceeded")
                try:
                    proc.wait(timeout=min(remaining, 0.5))
                except subprocess.TimeoutExpired:
                    continue
            if proc.returncode:
                raise CommandFailed(os.path.basename(argv[0]), proc.returncode, bytes(output))
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise
    return bytes(output)
