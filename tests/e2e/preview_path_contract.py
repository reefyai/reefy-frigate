"""Prove the OpenCV filename leak and verify an equivalent bounded preview writer."""

import ast
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import tracemalloc
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, "/opt/frigate")
import cv2
import numpy as np
from frigate.config import RecordQualityEnum
import frigate.output.preview as preview
from frigate.util.image import get_yuv_crop


def original_writer():
    source = Path(preview.__file__).read_text()
    meta = json.loads(
        Path("/opt/reefy-frigate/patches/preview-path-reference.json").read_text()
    )
    assert hashlib.sha256(source.encode()).hexdigest() == meta["after_sha256"]
    for r in reversed(meta["replacements"]):
        assert source.count(r["after"]) == 1
        source = source.replace(r["after"], r["before"])
    assert hashlib.sha256(source.encode()).hexdigest() == meta["before_sha256"]
    cls = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.ClassDef) and n.name == "PreviewRecorder"
    )
    node = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "write_frame_to_cache"
    )
    ns = dict(preview.__dict__)
    exec(
        compile(ast.Module(body=[node], type_ignores=[]), "<pinned-before>", "exec"), ns
    )
    return ns["write_frame_to_cache"]


def recorder(quality):
    result = preview.PreviewRecorder.__new__(preview.PreviewRecorder)
    result.camera_name = "synthetic_preview"
    result.out_height, result.out_width = 180, 320
    result.config = types.SimpleNamespace(
        record=types.SimpleNamespace(preview=types.SimpleNamespace(quality=quality))
    )
    result.channel_dims = dict(
        zip(["y", "u1", "u2", "v1", "v2"], get_yuv_crop((540, 640), (0, 0, 640, 360)))
    )
    return result


class PreviewPathContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.image = np.full((540, 640), 128, np.uint8)
        self.image[:360, :] = np.arange(640, dtype=np.uint8)[None, :]
        self.recorder = recorder(RecordQualityEnum.medium)

    def tearDown(self):
        self.temp.cleanup()

    def test_pinned_baseline_retains_one_filename_reference_per_call(self):
        old = original_writer()
        path = "".join([self.temp.name, "/baseline.webp"])
        old.__globals__["get_cache_image_name"] = lambda *args: path
        before = sys.getrefcount(path)
        for _ in range(100):
            old(self.recorder, 1.0, self.image)
        self.assertEqual(sys.getrefcount(path) - before, 100)

    def test_fixed_writer_does_not_retain_filename_references(self):
        path = "".join([self.temp.name, "/fixed.webp"])
        with patch.object(preview, "get_cache_image_name", lambda *args: path):
            before = sys.getrefcount(path)
            for _ in range(100):
                self.recorder.write_frame_to_cache(1.0, self.image)
            self.assertEqual(sys.getrefcount(path), before)

    def test_webp_bytes_and_decoded_pixels_match_all_qualities(self):
        old = original_writer()
        rng = np.random.default_rng(908)
        for quality in RecordQualityEnum:
            self.recorder.config.record.preview.quality = quality
            for i in range(3):
                frame = rng.integers(0, 256, (540, 640), dtype=np.uint8)
                old_path = self.temp.name + "/old.webp"
                old.__globals__["get_cache_image_name"] = lambda *args: old_path
                old(self.recorder, float(i), frame)
                new_path = self.temp.name + "/new.webp"
                with patch.object(
                    preview, "get_cache_image_name", lambda *args: new_path
                ):
                    self.recorder.write_frame_to_cache(float(i), frame)
                before, after = Path(old_path).read_bytes(), Path(new_path).read_bytes()
                self.assertEqual(before, after)
                decoded = cv2.imdecode(
                    np.frombuffer(after, dtype=np.uint8), cv2.IMREAD_COLOR
                )
                self.assertEqual(decoded.shape, (180, 320, 3))

    def test_failed_encode_is_reported_without_creating_file(self):
        path = self.temp.name + "/failed.webp"
        with (
            patch.object(preview, "get_cache_image_name", lambda *args: path),
            patch.object(preview.cv2, "imencode", return_value=(False, None)),
            patch.object(preview.logger, "error") as error,
        ):
            self.recorder.write_frame_to_cache(1.0, self.image)
            error.assert_called_once()
        self.assertFalse(Path(path).exists())

    def test_failed_file_write_is_reported_without_crashing_output(self):
        path = self.temp.name + "/missing/directory/file.webp"
        with (
            patch.object(preview, "get_cache_image_name", lambda *args: path),
            patch.object(preview.logger, "error") as error,
        ):
            self.recorder.write_frame_to_cache(1.0, self.image)
            error.assert_called_once()

    def test_generated_filename_heap_stays_bounded_with_old_writer_negative_control(
        self,
    ):
        old = original_writer()
        make_path = lambda *args: "".join([self.temp.name, "/generated.webp"])
        old.__globals__["get_cache_image_name"] = make_path

        def retained(writer):
            for _ in range(100):
                writer(self.recorder, 1.0, self.image)
            tracemalloc.start()
            try:
                for _ in range(3000):
                    writer(self.recorder, 1.0, self.image)
                return tracemalloc.get_traced_memory()[0]
            finally:
                tracemalloc.stop()

        with patch.object(preview, "get_cache_image_name", make_path):
            fixed = retained(preview.PreviewRecorder.write_frame_to_cache)
            baseline = retained(old)
        self.assertLess(fixed, 64 * 1024)
        self.assertGreater(baseline, 200 * 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
