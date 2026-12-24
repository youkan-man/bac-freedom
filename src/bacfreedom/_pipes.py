"""Local request/reply pipes. No network listener and no shared client lock."""

from __future__ import annotations

import os
import secrets
from contextlib import contextmanager
from multiprocessing.connection import Client, Connection, Listener
from shutil import rmtree
from tempfile import mkdtemp


class Pipes:
    """One atomic notification per request. Each caller owns its two streams."""

    def __init__(self):
        if os.name == "nt":
            self.key = os.urandom(32)
            self.listener = Listener(family="AF_PIPE", authkey=self.key)
            self.address = self.listener.address
            return
        # mkdtemp creates a private directory accessible only to this user.
        self.directory = mkdtemp(prefix="bacfreedom-")
        self.key = b""
        self.address = os.path.join(self.directory, "requests")
        os.mkfifo(self.address, 0o600)
        self.fd = os.open(self.address, os.O_RDWR)

    def accept(self):
        if os.name == "nt":
            return self.listener.accept()
        # One write of 32 bytes is below PIPE_BUF, even for concurrent writers.
        token = os.read(self.fd, 32).decode("ascii")
        if token == "-" * 32:
            return None
        return _streams(self.address + token, server=True)

    def wake(self):
        if os.name == "nt":
            with Client(self.address, authkey=self.key) as conn:
                conn.send(None)
        else:
            os.write(self.fd, b"-" * 32)

    def detach(self):
        if os.name != "nt":
            os.close(self.fd)

    def close(self):
        if os.name == "nt":
            self.listener.close()
        else:
            os.close(self.fd)
            # Retire the whole namespace before walking it. A returning caller
            # may still unlink its FIFOs, or another may be opening the pair.
            # Both use the original path and tolerate it disappearing.
            retired = self.directory + ".closing"
            os.rename(self.directory, retired)
            rmtree(retired)


class _Streams:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.reader.close()
        self.writer.close()

    def send(self, value):
        self.writer.send(value)

    def poll(self):
        return self.reader.poll()

    def recv(self):
        if not self.reader.poll(30):
            raise TimeoutError("BACnet owner did not respond")
        return self.reader.recv()


def _streams(prefix, *, server):
    # The caller opens both endpoints before notifying the listener. Nonblocking
    # open on the server prevents a departing caller from wedging accept().
    incoming, outgoing = ("in", "out") if server else ("out", "in")
    rmode = os.O_RDONLY | os.O_NONBLOCK if server else os.O_RDWR
    wmode = os.O_WRONLY | os.O_NONBLOCK if server else os.O_RDWR
    reader = Connection(os.open(prefix + incoming, rmode), writable=False)
    try:
        writer = Connection(os.open(prefix + outgoing, wmode), readable=False)
    except BaseException:
        reader.close()
        raise
    os.set_blocking(reader.fileno(), True)
    os.set_blocking(writer.fileno(), True)
    return _Streams(reader, writer)


@contextmanager
def connect(address, key):
    if os.name == "nt":
        with Client(address, authkey=key) as connection:
            yield connection
        return
    token = secrets.token_hex(16)
    prefix = address + token
    os.mkfifo(prefix + "in", 0o600)
    try:
        os.mkfifo(prefix + "out", 0o600)
        with _streams(prefix, server=False) as pair:
            fd = os.open(address, os.O_WRONLY | os.O_NONBLOCK)
            try:
                os.write(fd, token.encode("ascii"))
            finally:
                os.close(fd)
            yield pair
    finally:
        for path in (prefix + "in", prefix + "out"):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
