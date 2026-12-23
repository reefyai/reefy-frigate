"""Verify installed shutdown and message handling with synthetic subprocesses."""

import hashlib
import json
import logging
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import tracemalloc
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, "/opt/frigate")

from detector_restart_contract import DetectorRestart  # noqa: F401
from frigate.comms import inter_process
from frigate.comms import ws
from frigate.comms.dispatcher import Dispatcher
from frigate.util import ffmpeg
from frigate.video.ffmpeg import CameraWatchdog


LOGGER = logging.getLogger(__name__)
MIB = 1024**2
PRODUCER = """
import os, signal, sys

count = int(sys.argv[1])
signal.signal(signal.SIGTERM, lambda *_: None)
os.write(2, b'ready\\n')
chunk = b'0' * 4096
while count != 0:
    os.write(1, chunk)
    if count > 0:
        count -= 1
"""


def original_stop():
    source = Path(ffmpeg.__file__).read_text()
    metadata = json.loads(
        Path("/opt/reefy-frigate/patches/bounded-ffmpeg-stdout.json").read_text()
    )
    assert hashlib.sha256(source.encode()).hexdigest() == metadata["after_sha256"]
    for change in reversed(metadata["replacements"]):
        assert source.count(change["after"]) == 1
        source = source.replace(change["after"], change["before"])
    assert hashlib.sha256(source.encode()).hexdigest() == metadata["before_sha256"]
    namespace = dict(vars(ffmpeg))
    exec(compile(source, "<verified upstream FFmpeg helper>", "exec"), namespace)
    return namespace["stop_ffmpeg"]


class FFmpegStopTests(unittest.TestCase):
    def run_producer(self, stop, size, expected):
        proc = subprocess.Popen(
            [sys.executable, "-c", PRODUCER, str(size // 4096 if size > 0 else -1)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            self.assertEqual(proc.stderr.readline(), b"ready\n")
            tracemalloc.start()
            try:
                stop(proc, LOGGER)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(proc.poll(), expected)
            return peak
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()

    def test_stopped_reader_discards_large_raw_stdout(self):
        old_peak = self.run_producer(original_stop(), 48 * MIB, 0)
        new_peak = self.run_producer(ffmpeg.stop_ffmpeg, 48 * MIB, 0)
        self.assertGreater(old_peak, 48 * MIB)
        self.assertLess(new_peak, 2 * MIB)
        print(json.dumps({"original_peak_bytes": old_peak, "fixed_peak_bytes": new_peak}))

    def test_stalled_producer_is_reaped_on_deadline(self):
        drain = ffmpeg._discard_stdout_until_exit
        with patch.object(ffmpeg, "_discard_stdout_until_exit", side_effect=lambda proc, timeout: drain(proc, 0.4)):
            peak = self.run_producer(ffmpeg.stop_ffmpeg, -1, -signal.SIGKILL)
        self.assertLess(peak, 2 * MIB)

    def test_active_reader_keeps_sole_ownership_of_stdout(self):
        proc = Mock()
        capture = Mock()
        capture.is_alive.return_value = True
        watchdog = Mock(capture_thread=capture, ffmpeg_detect_process=proc, ffmpeg_other_processes=[])
        with patch("frigate.video.ffmpeg.stop_ffmpeg") as stop:
            CameraWatchdog.stop_all_ffmpeg(watchdog)
        capture.join.assert_called_once_with(timeout=5)
        proc.terminate.assert_called_once_with()
        proc.wait.assert_called_once_with(timeout=30)
        stop.assert_not_called()


class MessageHandlingTests(unittest.TestCase):
    def test_failed_handler_replies_and_the_next_request_succeeds(self):
        def handle(topic, data):
            if topic == "synthetic/fails":
                raise RuntimeError("synthetic handler failure")
            return data

        with tempfile.TemporaryDirectory() as directory, patch.object(
            inter_process, "SOCKET_REP_REQ", f"ipc://{directory}/comms"
        ):
            server = inter_process.InterProcessCommunicator()
            client = inter_process.InterProcessRequestor()
            client.socket.setsockopt(inter_process.zmq.RCVTIMEO, 3000)
            server.subscribe(handle)
            try:
                self.assertEqual(client.send_data("synthetic/fails", []), [])
                self.assertEqual(client.send_data("synthetic/next", {"ok": True}), {"ok": True})
                self.assertTrue(server.reader_thread.is_alive())
            finally:
                client.stop()
                server.stop()

    def test_bad_publisher_does_not_block_other_communicators(self):
        broken, healthy = Mock(), Mock()
        broken.publish.side_effect = RuntimeError("synthetic publisher failure")
        Dispatcher.publish(Mock(comms=[broken, healthy]), "synthetic/topic", "value", True)
        healthy.publish.assert_called_once_with("synthetic/topic", "value", True)

    def test_disconnected_client_isolated_in_writer_thread(self):
        sock = Mock()
        client = ws.WebSocket(sock=sock)
        entered, disconnect = threading.Event(), threading.Event()

        def write(*_):
            entered.set()
            if not disconnect.wait(timeout=3):
                raise AssertionError("publisher waited on the client")
            raise RuntimeError("Cannot send on a terminated websocket")

        with patch.object(ws.WebSocket_, "send", side_effect=write):
            client.opened()
            try:
                client.send("first")
                self.assertTrue(entered.wait(timeout=2))
                client.send("second")
                self.assertFalse(disconnect.is_set())
                self.assertTrue(client._writer.is_alive())
            finally:
                disconnect.set()
                client._writer.join(timeout=4)
            self.assertFalse(client._writer.is_alive())
            sock.shutdown.assert_called_once_with(ws.socket.SHUT_RDWR)


if __name__ == "__main__":
    unittest.main()
