"""Helpers for tests that run the worker, the API or other commands for real."""

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from kb.worker import run_worker

KB = [sys.executable, "-c", "from kb.cli import app; app()"]


def until(seconds, condition):
    """Wait for a true value and return it; fail after the deadline."""
    deadline = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < deadline, f"not reached within {seconds} s"
        time.sleep(0.05)
    return value


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def environment(settings, **extra):
    """The environment variables that give a command these settings."""
    return {
        "KB_DATABASE_URL": settings.database_url,
        "KB_OPENSEARCH_URL": settings.opensearch_url,
        "KB_INDEX_NAME": settings.index_name,
        "KB_TOKEN_SECRET": settings.token_secret,
        "KB_CONFIG_DIR": str(settings.config_dir),
        "KB_API_PORT": str(settings.api_port),
        **extra,
    }


@contextmanager
def worker(settings, scan_interval=0.3):
    """A worker running in this process. An error in it fails the test at the end."""
    stop = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(run_worker, settings, stop, scan_interval)
        try:
            yield running
        finally:
            stop.set()
        running.result(timeout=30)


@contextmanager
def process(settings, log, *args):
    """A command running as its own process, with its output in the file `log`."""
    env = os.environ | environment(settings)
    with log.open("a") as out, subprocess.Popen([*KB, *args], env=env, stdout=out, stderr=out) as p:
        try:
            yield p
        finally:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(20)
                except subprocess.TimeoutExpired:
                    p.kill()


class Proxy:
    """Forwards one local port to a service, and can go down and come back on the same port."""

    def __init__(self, port):
        self.port = free_port()
        self._target = ("127.0.0.1", port)
        self.start()

    def start(self):
        self._up = True
        self._listener = socket.create_server(("127.0.0.1", self.port))
        self._listener.settimeout(0.05)
        self._sockets, self._pumps = [], []
        self._acceptor = threading.Thread(target=self._accept, daemon=True)
        self._acceptor.start()

    def stop(self):
        self._up = False
        self._acceptor.join()
        self._listener.close()
        self._shut(self._sockets)
        for pump in self._pumps:
            pump.join()
        for s in self._sockets:
            s.close()

    def _accept(self):
        while self._up:
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            client.setblocking(True)
            server = socket.create_connection(self._target)
            self._sockets += [client, server]
            for ends in ((client, server), (server, client)):
                pump = threading.Thread(target=self._pump, args=ends, daemon=True)
                self._pumps.append(pump)
                pump.start()

    def _pump(self, source, sink):
        try:
            while data := source.recv(65536):
                sink.sendall(data)
        except OSError:
            pass
        self._shut([source, sink])

    @staticmethod
    def _shut(sockets):
        for s in sockets:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # already closed by the other side


@contextmanager
def proxied(port):
    proxy = Proxy(port)
    try:
        yield proxy
    finally:
        if proxy._up:
            proxy.stop()
