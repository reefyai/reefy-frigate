"""Regression contracts executed against the actual installed candidate modules."""

import ast, copy, glob, hashlib, json, pathlib, subprocess, sys, threading, time, types, unittest
from unittest.mock import patch

sys.path.insert(0, "/opt/frigate")
import numpy as np
from frigate.track.norfair_tracker import NorfairTracker
from frigate.track.stationary_classifier import StationaryMotionClassifier
from frigate.output.camera import JsmpegCamera
from frigate.detectors import detection_runners as runners
from frigate.embeddings.types import EnrichmentModelTypeEnum

PATCHES = pathlib.Path("/opt/reefy-frigate/patches")


def original(module_name, metadata_name, function, class_name=None):
    import importlib

    module = importlib.import_module(module_name)
    source = pathlib.Path(module.__file__).read_text()
    meta = json.loads((PATCHES / metadata_name).read_text())
    assert hashlib.sha256(source.encode()).hexdigest() == meta["after_sha256"]
    for r in reversed(meta["replacements"]):
        source = source.replace(r["after"], r["before"])
    assert hashlib.sha256(source.encode()).hexdigest() == meta["before_sha256"]
    tree = ast.parse(source)
    if class_name:
        tree = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
        )
    node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == function
    )
    node.decorator_list = []
    ns = dict(module.__dict__)
    exec(
        compile(ast.Module(body=[node], type_ignores=[]), "<pinned-baseline>", "exec"),
        ns,
    )
    return ns[function]


def tracker():
    t = NorfairTracker.__new__(NorfairTracker)
    for k in [
        "tracked_objects",
        "disappeared",
        "track_id_map",
        "positions",
        "stationary_box_history",
    ]:
        setattr(t, k, {})
    t.stationary_classifier = StationaryMotionClassifier()
    t.detect_config = types.SimpleNamespace(
        width=640,
        height=360,
        stationary=types.SimpleNamespace(
            max_frames=types.SimpleNamespace(default=None, objects={})
        ),
    )
    t.get_tracker = lambda label: types.SimpleNamespace(tracked_objects=[])
    return t


def cycle(t, i, remove):
    key = str(i)
    t.register(
        key, {"frame_time": float(i), "box": [10, 10, 100, 100], "label": "person"}
    )
    ident = t.track_id_map[key]
    # Exercise the real classifier's crop creation with generated grayscale data.
    frame = np.full((540, 640), i % 256, np.uint8)
    t.stationary_classifier.ensure_anchor(ident, frame, (10, 10, 100, 100))
    remove(t, ident, key)


class Contracts(unittest.TestCase):
    def test_expired_objects_leave_no_history_or_classifier_state(self):
        t = tracker()
        for i in range(1000):
            cycle(t, i, NorfairTracker.deregister)
        for key in [
            "tracked_objects",
            "disappeared",
            "track_id_map",
            "positions",
            "stationary_box_history",
        ]:
            self.assertEqual(len(getattr(t, key)), 0, key)
        for key in [
            "anchor_crops",
            "anchor_boxes",
            "changed_counts",
            "shift_histories",
        ]:
            self.assertEqual(len(getattr(t.stationary_classifier, key)), 0, key)

    def test_pinned_baseline_reproduces_retention(self):
        t = tracker()
        old = original(
            "frigate.track.norfair_tracker",
            "tracker-lifecycle.json",
            "deregister",
            "NorfairTracker",
        )
        for i in range(100):
            cycle(t, i, old)
        self.assertEqual(len(t.tracked_objects), 0)
        self.assertEqual(len(t.positions), 100)
        self.assertEqual(len(t.stationary_box_history), 100)
        self.assertEqual(len(t.stationary_classifier.anchor_crops), 100)

    def test_expiration_preserves_other_active_track_and_reused_id(self):
        t = tracker()
        for i in (1, 2):
            t.register(
                str(i),
                {"frame_time": float(i), "box": [1, 2, 30, 40], "label": "person"},
            )
        keep = t.track_id_map["2"]
        before = copy.deepcopy(t.positions[keep])
        ident = t.track_id_map["1"]
        t.deregister(ident, "1")
        self.assertEqual(t.positions[keep], before)
        self.assertIn(keep, t.tracked_objects)
        t.register("1", {"frame_time": 3.0, "box": [10, 20, 50, 60], "label": "person"})
        self.assertIn(t.track_id_map["1"], t.positions)

    def test_classifier_active_reset_reanchor_and_clear(self):
        c = StationaryMotionClassifier()
        frame = np.zeros((540, 640), np.uint8)
        c.ensure_anchor("x", frame, (1, 1, 40, 40))
        c.on_active("x")
        self.assertNotIn("x", c.anchor_crops)
        c.ensure_anchor("x", frame, (2, 2, 45, 45))
        self.assertEqual(c.anchor_boxes["x"], (2, 2, 45, 45))
        c.discard("x")
        c.discard("x")
        self.assertEqual(c.shift_histories, {})
        c.ensure_anchor("y", frame, (1, 1, 40, 40))
        c.clear()
        self.assertTrue(
            all(
                not getattr(c, k)
                for k in [
                    "anchor_crops",
                    "anchor_boxes",
                    "changed_counts",
                    "shift_histories",
                ]
            )
        )

    def test_cpu_enrichment_arena_scope_and_existing_jina_graph_levels(self):
        old = original(
            "frigate.detectors.detection_runners",
            "cpu-enrichment-arena.json",
            "get_ort_session_options",
        )
        for model in [None, "rfdetr", *[x.value for x in EnrichmentModelTypeEnum]]:
            for cpu in (False, True):
                before = old(model)
                after = runners.get_ort_session_options(model, cpu=cpu)
                if cpu and model in {x.value for x in EnrichmentModelTypeEnum}:
                    self.assertFalse(after.enable_cpu_mem_arena)
                    if before:
                        self.assertEqual(
                            after.graph_optimization_level,
                            before.graph_optimization_level,
                        )
                elif before is None:
                    self.assertIsNone(after)
                else:
                    self.assertEqual(
                        after.enable_cpu_mem_arena, before.enable_cpu_mem_arena
                    )
                    self.assertEqual(
                        after.graph_optimization_level, before.graph_optimization_level
                    )

    def test_stalled_broadcaster_retains_ownership_without_duplicate_encoders(self):
        ffmpeg = sorted(glob.glob("/usr/lib/ffmpeg/*/bin/ffmpeg"))[-1]
        cfg = types.SimpleNamespace(
            name="synthetic",
            detect=types.SimpleNamespace(fps=5),
            frame_shape=(180, 320),
            ffmpeg=types.SimpleNamespace(ffmpeg_path=ffmpeg),
            live=types.SimpleNamespace(height=180, quality=8),
        )
        event = threading.Event()
        server = types.SimpleNamespace(
            manager=types.SimpleNamespace(lock=threading.Lock(), websockets={})
        )
        camera = JsmpegCamera(cfg, types.SimpleNamespace(), event, server)
        frame = np.full((270, 320), 128, np.uint8).tobytes()
        try:
            camera.write_frame(frame)
            converter, broadcaster = camera.converter, camera.broadcaster
            # Model a client socket send that has not returned by join's deadline.
            with (
                patch.object(broadcaster, "join"),
                patch.object(broadcaster, "is_alive", return_value=True),
            ):
                self.assertFalse(camera.stop())
                self.assertIs(camera.converter, converter)
                self.assertIsNotNone(converter.process.poll())
                camera.write_frame(frame)
                self.assertIs(camera.converter, converter)
            self.assertTrue(camera.stop())
            self.assertIsNone(camera.converter)
        finally:
            event.set()
            camera.stop()

    def test_live_encoder_lazy_idle_and_reconnect_with_real_ffmpeg(self):
        ffmpeg = sorted(glob.glob("/usr/lib/ffmpeg/*/bin/ffmpeg"))[-1]
        cfg = types.SimpleNamespace(
            name="synthetic",
            detect=types.SimpleNamespace(fps=5),
            frame_shape=(180, 320),
            ffmpeg=types.SimpleNamespace(ffmpeg_path=ffmpeg),
            live=types.SimpleNamespace(height=180, quality=8),
        )
        event = threading.Event()
        manager = types.SimpleNamespace(lock=threading.Lock(), websockets={})
        server = types.SimpleNamespace(manager=manager)

        class Client:
            terminated = False
            environ = {"PATH_INFO": "/synthetic"}

            def __init__(self):
                self.data = bytearray()

            def send(self, buf, binary=False):
                if len(self.data) < 2 * 1024**2:
                    self.data.extend(buf)

        client = Client()
        manager.websockets["test"] = client
        camera = JsmpegCamera(cfg, types.SimpleNamespace(), event, server)
        self.assertIsNone(camera.converter)
        access = patch("frigate.output.camera.ws_has_camera_access", return_value=True)
        access.start()
        frame = np.full((270, 320), 128, np.uint8).tobytes()
        pids = []
        try:
            for iteration in range(3):
                camera.write_frame(frame)
                process = camera.converter.process
                pids.append(process.pid)
                client.data.clear()
                for _ in range(60):
                    camera.write_frame(frame)
                    time.sleep(0.025)
                deadline = time.monotonic() + 3
                while not client.data and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertGreater(
                    len(client.data), 0, "Viewer received no encoded data"
                )
                self.assertIsNone(process.poll())
                camera.expire_idle(camera.last_write + camera.IDLE_SECONDS + 0.01)
                self.assertIsNone(camera.converter)
                self.assertIsNotNone(process.poll())
                subprocess.run(
                    [
                        ffmpeg,
                        "-v",
                        "error",
                        "-i",
                        "pipe:",
                        "-frames:v",
                        "1",
                        "-f",
                        "null",
                        "-",
                    ],
                    input=bytes(client.data),
                    check=True,
                    timeout=10,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
            self.assertEqual(len(set(pids)), 3)
            camera.write_frame(frame)
            event.set()
            camera.stop()
            self.assertIsNone(camera.converter)
            camera.write_frame(frame)
            self.assertIsNone(camera.converter)
        finally:
            event.set()
            camera.stop()
            access.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
