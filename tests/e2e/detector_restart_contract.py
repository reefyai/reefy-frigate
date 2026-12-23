"""Exercise the detector restart boundary with a real shared request queue."""

import multiprocessing as mp
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def _reader(requests, results, started, recover=None, polling=None):
    if recover is not None:
        if not recover.wait(10):
            raise RuntimeError("watchdog did not enter its grace period")
        started.value = 0.0
        # Queue.get holds the reader lock while polling. Extend this single
        # wait across the grace period so the kill point is deterministic.
        poll = requests._poll

        def notify(timeout):
            polling.set()
            return poll(timeout)

        requests._poll = notify
    results.send([requests.get(timeout=50), requests.get(timeout=5)])


class DetectorRestart(unittest.TestCase):
    def setUp(self):
        from frigate.object_detection import base

        self.ctx = mp.get_context("forkserver")
        self.requests = self.ctx.Queue()
        self.addCleanup(self.requests.join_thread)
        self.addCleanup(self.requests.close)
        runner = patch.object(base, "DetectorRunner")
        self.runner = runner.start()
        self.addCleanup(runner.stop)
        self.detector = base.ObjectDetectProcess(
            "test", self.requests, [], None, SimpleNamespace(type="cpu"), self.ctx.Event()
        )

    def test_recovered_reader_preserves_queue(self):
        receive, send = self.ctx.Pipe(duplex=False)
        self.addCleanup(receive.close)
        self.addCleanup(send.close)
        started = self.ctx.Value("d", 123.0)
        self.detector.detection_start = started
        recover, polling = self.ctx.Event(), self.ctx.Event()
        args = (self.requests, send, started)
        original = self.ctx.Process(target=_reader, args=(*args, recover, polling))
        replacement = self.ctx.Process(target=_reader, args=args)
        self.runner.return_value = replacement
        self.detector.detect_process = original
        original.start()
        for process in (original, replacement):
            self.addCleanup(self._reap, process)
        join = original.join

        def grace(timeout=None):
            if timeout is not None:
                self.assertEqual(timeout, 30)
                recover.set()
                self.assertTrue(polling.wait(8))
            join(timeout)

        with patch.object(original, "join", side_effect=grace):
            self.detector.start_or_restart()

        expected = ["synthetic-a", "synthetic-b"]
        for request in expected:
            self.requests.put(request)
        self.assertTrue(receive.poll(5), f"queue stalled, old exit={original.exitcode}, "
                        f"pending={self.requests._reader.poll()}")
        self.assertEqual(receive.recv(), expected)
        self.assertIs(self.detector.detect_process, original)
        original.join(5)
        self.assertEqual(original.exitcode, 0)
        self.assertIsNone(replacement.pid)

    @staticmethod
    def _reap(process):
        if process.pid is not None:
            if process.is_alive():
                process.kill()
            process.join(5)
        process.close()

    def test_stuck_inference_still_replaced(self):
        original = Mock(exitcode=None)
        self.detector.detect_process = original
        self.detector.detection_start.value = 123.0
        self.runner.reset_mock()
        self.detector.start_or_restart()
        original.kill.assert_called_once_with()
        self.runner.return_value.start.assert_called_once_with()
        self.assertEqual(self.detector.detection_start.value, 0.0)
        self.assertIs(self.runner.call_args.args[1], self.requests)
