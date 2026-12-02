"""Shutdown of the exporter. These tests use the loopback interface only."""

import asyncio
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

import httpx

from infrahub_exporter.config import InfrahubConfig, SidecarSettings
from infrahub_exporter.main import ExporterApp


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_health(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if (
                httpx.get(
                    f"http://127.0.0.1:{port}/", timeout=0.5, trust_env=False
                ).text
                == "OK"
            ):
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise AssertionError(f"exporter did not answer on port {port}")


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_stops_polling_and_listener_when_stop_is_set(self) -> None:
        port = free_port()
        app = ExporterApp(
            settings=SidecarSettings(
                infrahub=InfrahubConfig(token="test"),
                listen_address="127.0.0.1",
                listen_port=port,
            ),
            client=Mock(),
        )
        stop = asyncio.Event()
        run = asyncio.create_task(app.run(stop))

        await asyncio.to_thread(wait_for_health, port)
        stop.set()
        await asyncio.wait_for(run, timeout=10)

        with self.assertRaises(httpx.TransportError):
            httpx.get(f"http://127.0.0.1:{port}/", timeout=0.5, trust_env=False)


class SignalTests(unittest.TestCase):
    def run_until_signal(self, signum: int) -> tuple[int, str]:
        port = free_port()
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yml"
            config.write_text(
                "infrahub:\n"
                "  address: http://127.0.0.1:9\n"
                "  token: placeholder\n"
                "listen_address: 127.0.0.1\n"
                f"listen_port: {port}\n"
            )
            process = subprocess.Popen(
                [sys.executable, "-m", "infrahub_exporter.main", "-c", str(config)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                wait_for_health(port)
                process.send_signal(signum)
                output, _ = process.communicate(timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        return process.returncode, output

    def test_sigterm_stops_cleanly(self) -> None:
        returncode, output = self.run_until_signal(signal.SIGTERM)
        self.assertEqual(returncode, 0, output)
        self.assertIn("Stopped background polling for metrics", output)
        self.assertIn("Server stopped", output)

    def test_sigint_stops_cleanly(self) -> None:
        returncode, output = self.run_until_signal(signal.SIGINT)
        self.assertEqual(returncode, 0, output)
        self.assertIn("Server stopped", output)


class StartupTests(unittest.TestCase):
    def test_unreadable_query_file_stops_the_exporter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yml"
            config.write_text(
                "infrahub:\n"
                "  address: http://127.0.0.1:9\n"
                "  token: placeholder\n"
                "service_discovery:\n"
                "  enabled: true\n"
                "  queries:\n"
                f"    - file_path: {directory}/missing.gql\n"
                "      target_field: address\n"
            )
            result = subprocess.run(
                [sys.executable, "-m", "infrahub_exporter.main", "-c", str(config)],
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Cannot read any discovery query file", result.stdout)
