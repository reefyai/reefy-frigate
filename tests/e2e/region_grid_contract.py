"""Qualify bounded learned grids against installed code and synthetic SQLite/IPC."""

import ast
import copy
import hashlib
import json
import math
import multiprocessing as mp
from pathlib import Path
import pickle
import random
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

import pysqlite3

sys.modules["sqlite3"] = pysqlite3
sys.path.insert(0, "/opt/frigate")
import numpy as np
from playhouse.sqlite_ext import SqliteExtDatabase
from frigate.models import Event, Regions, Timeline
import frigate.util.object as regions
import frigate.api.media as media
from frigate.comms.dispatcher import Dispatcher
import frigate.comms.inter_process as ipc
from frigate.const import REQUEST_REGION_GRID

PATCHES = Path("/opt/reefy-frigate/patches")


def original(module, metadata_name, function):
    source = Path(module.__file__).read_text()
    metadata = json.loads((PATCHES / metadata_name).read_text())
    assert hashlib.sha256(source.encode()).hexdigest() == metadata["after_sha256"]
    for replacement in reversed(metadata["replacements"]):
        assert source.count(replacement["after"]) == 1
        source = source.replace(replacement["after"], replacement["before"])
    assert hashlib.sha256(source.encode()).hexdigest() == metadata["before_sha256"]
    node = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.FunctionDef) and n.name == function
    )
    node.decorator_list = []
    ns = dict(module.__dict__)
    exec(
        compile(ast.Module(body=[node], type_ignores=[]), "<pinned-before>", "exec"), ns
    )
    return ns[function]


def legacy_grid(seed=17):
    rng = random.Random(seed)
    grid = []
    for x in range(8):
        row = []
        for y in range(8):
            values = [
                rng.uniform(0.1, 1) for _ in range(rng.choice([0, 1, 2, 25, 300]))
            ]
            cell = {"sizes": values}
            if values:
                cell.update(
                    x=x, y=y, mean=float(np.mean(values)), std_dev=float(np.std(values))
                )
            row.append(cell)
        grid.append(row)
    return grid


def event_values(identifier, camera, start):
    return dict(
        id=identifier,
        label="person",
        sub_label=None,
        camera=camera,
        start_time=start,
        end_time=start + 10,
        top_score=1,
        score=1,
        false_positive=False,
        zones=[],
        thumbnail="",
        has_clip=True,
        has_snapshot=True,
        region={},
        box=[],
        area=0,
        retain_indefinitely=False,
        ratio=1,
        plus_id="",
        model_hash="",
        detector_type="synthetic",
        model_type="synthetic",
        data={},
    )


def ipc_client(endpoint, result):
    ipc.SOCKET_REP_REQ = endpoint
    requestor = ipc.InterProcessRequestor()
    try:
        sizes = []
        counts = []
        for _ in range(50):
            grid = requestor.send_data(REQUEST_REGION_GRID, "synthetic")
            sizes.append(len(json.dumps(grid)))
            counts.append(
                sum(regions.region_sample_count(c) for row in grid for c in row)
            )
            regions.get_startup_regions((360, 640), 320, grid)
            regions.get_region_from_grid((360, 640), [10, 20, 50, 60], 320, grid)
        result.send({"bytes": max(sizes), "counts": counts})
    finally:
        requestor.stop()
        result.close()


class RegionGridContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = SqliteExtDatabase(str(Path(self.temp.name) / "synthetic.db"))
        self.db.bind([Event, Timeline, Regions])
        self.db.create_tables([Event, Timeline, Regions])
        self.detect = types.SimpleNamespace(width=640, height=360)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def assert_compact(self, grid):
        self.assertEqual((len(grid), len(grid[0])), (8, 8))
        for row in grid:
            for cell in row:
                self.assertNotIn("sizes", cell)
                self.assertEqual(
                    set(cell), {"sample_count", "mean", "std_dev", "m2", "x", "y"}
                )
        self.assertLess(len(json.dumps(grid)), 20000)

    def seed_region(self, grid, watermark=0):
        Regions.insert(
            camera="synthetic", grid=grid, last_update=watermark
        ).on_conflict_replace().execute()

    def seed_event(self, i, start, source="tracked_object", false_positive=False):
        event = event_values(str(i), "synthetic", start)
        event["false_positive"] = false_positive
        Event.insert(event).execute()
        Timeline.insert(
            timestamp=start,
            camera="synthetic",
            source=source,
            source_id=str(i),
            class_type="visible",
            data={"box": [0.1, 0.2, 0.2, 0.3]},
        ).execute()

    def test_migration_preserves_all_populations_without_mutating_legacy_input(self):
        old = legacy_grid()
        before = copy.deepcopy(old)
        compact = regions.compact_regions_grid(old)
        self.assert_compact(compact)
        self.assertEqual(old, before)
        for x in range(8):
            for y in range(8):
                a, b = old[x][y], compact[x][y]
                self.assertEqual(regions.region_sample_count(b), len(a["sizes"]))
                if a["sizes"]:
                    self.assertEqual(b["mean"], a["mean"])
                    self.assertEqual(b["std_dev"], a["std_dev"])
                    self.assertAlmostEqual(
                        b["m2"],
                        sum((v - b["mean"]) ** 2 for v in a["sizes"]),
                        places=10,
                    )
        self.assertEqual(regions.compact_regions_grid(compact), compact)

    def test_online_updates_match_full_history_population_statistics(self):
        rng = random.Random(912)
        old = legacy_grid()
        compact = regions.compact_regions_grid(old)
        for i in range(100000):
            x, y = i % 8, (i // 8) % 8
            value = rng.uniform(0.1, 1.0)
            old[x][y]["sizes"].append(value)
            regions.update_region_size(compact[x][y], value)
        self.assert_compact(compact)
        for x in range(8):
            for y in range(8):
                values, cell = old[x][y]["sizes"], compact[x][y]
                self.assertEqual(cell["sample_count"], len(values))
                self.assertTrue(
                    math.isclose(cell["mean"], float(np.mean(values)), abs_tol=1e-12)
                )
                self.assertTrue(
                    math.isclose(cell["std_dev"], float(np.std(values)), abs_tol=1e-12)
                )
        self.assertEqual(pickle.loads(pickle.dumps(compact)), compact)

    def test_thirty_thousand_regions_and_startup_rankings_are_unchanged(self):
        old_region = original(
            regions, "region-grid-statistics.json", "get_region_from_grid"
        )
        old_startup = original(
            regions, "region-grid-statistics.json", "get_startup_regions"
        )
        rng = random.Random(927)
        for seed in range(40):
            grid = legacy_grid(seed)
            compact = regions.compact_regions_grid(grid)
            for shape in [(360, 640), (720, 1280), (1080, 1920)]:
                self.assertEqual(
                    old_startup(shape, 320, grid),
                    regions.get_startup_regions(shape, 320, compact),
                )
                for _ in range(250):
                    x, y = rng.uniform(0, shape[1] - 40), rng.uniform(0, shape[0] - 40)
                    box = [
                        x,
                        y,
                        rng.uniform(x + 1, shape[1]),
                        rng.uniform(y + 1, shape[0]),
                    ]
                    self.assertEqual(
                        old_region(shape, box, 320, grid),
                        regions.get_region_from_grid(shape, box, 320, compact),
                    )

    def test_population_updates_remain_bounded_as_history_grows(self):
        import tracemalloc

        cell = regions.create_empty_regions_grid()[0][0]
        for i in range(1000):
            regions.update_region_size(cell, (i % 1000) / 1000)
        tracemalloc.start()
        try:
            for i in range(500000):
                regions.update_region_size(cell, (i % 1000) / 1000)
            current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(cell["sample_count"], 501000)
        self.assertLess(current, 64 * 1024)
        self.assertLess(peak, 1024 * 1024)

        # The same input through the previous raw-history representation grows.
        samples = []
        tracemalloc.start()
        try:
            for i in range(500000):
                samples.append((i % 1000) / 1000)
            baseline_current, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertGreater(baseline_current, 8 * 1024 * 1024)

    def test_quiet_camera_migrates_once_without_advancing_watermark(self):
        old = legacy_grid()
        self.seed_region(old, 123.5)
        result = regions.get_camera_regions_grid("synthetic", self.detect, 320)
        self.assert_compact(result)
        row = Regions.get_by_id("synthetic")
        self.assertEqual(row.grid, result)
        self.assertEqual(row.last_update, 123.5)
        with patch.object(
            regions, "save_regions_grid", wraps=regions.save_regions_grid
        ) as save:
            self.assertEqual(
                regions.get_camera_regions_grid("synthetic", self.detect, 320), result
            )
            save.assert_not_called()

    def test_daily_refresh_preserves_filters_and_accumulates_without_raw_samples(self):
        old = legacy_grid()
        count = sum(len(c["sizes"]) for row in old for c in row)
        self.seed_region(old, 100)
        for i in range(30):
            self.seed_event(i, 101 + i)
        self.seed_event("old", 99)
        self.seed_event("fp", 102, false_positive=True)
        self.seed_event("audio", 102, source="audio")
        result = regions.get_camera_regions_grid("synthetic", self.detect, 320)
        self.assertEqual(
            sum(regions.region_sample_count(c) for row in result for c in row),
            count + 30,
        )
        self.assert_compact(result)
        saved = Regions.get_by_id("synthetic")
        self.assertGreater(saved.last_update, 130)
        self.assertEqual(
            regions.get_camera_regions_grid("synthetic", self.detect, 320), result
        )

    def test_failed_atomic_migration_preserves_original_row_and_watermark(self):
        old = legacy_grid()
        self.seed_region(old, 123.5)
        self.db.execute_sql(
            "CREATE TRIGGER reject_migration BEFORE UPDATE ON regions BEGIN SELECT RAISE(ABORT,'fixture_failure'); END"
        )
        with self.assertRaises(Exception):
            regions.get_camera_regions_grid("synthetic", self.detect, 320)
        self.assertEqual(Regions.get_by_id("synthetic").grid, old)
        self.assertEqual(Regions.get_by_id("synthetic").last_update, 123.5)
        self.db.execute_sql("DROP TRIGGER reject_migration")
        self.assert_compact(
            regions.get_camera_regions_grid("synthetic", self.detect, 320)
        )

    def test_actual_grid_overlay_is_byte_identical_and_clear_still_resets_learning(
        self,
    ):
        grid = legacy_grid()
        self.seed_region(grid)
        camera = types.SimpleNamespace(
            detect=self.detect, ffmpeg=types.SimpleNamespace(retry_interval=10)
        )
        frame_processor = types.SimpleNamespace(
            get_current_frame=lambda *a: np.full((360, 640, 3), 100, np.uint8),
            get_current_frame_time=lambda *a: time.time(),
        )
        request = types.SimpleNamespace(
            app=types.SimpleNamespace(
                frigate_config=types.SimpleNamespace(cameras={"synthetic": camera}),
                detected_frames_processor=frame_processor,
            )
        )
        old_overlay = original(media, "region-grid-overlay.json", "grid_snapshot")
        before = old_overlay(request, "synthetic")
        compact = regions.get_camera_regions_grid("synthetic", self.detect, 320)
        after = media.grid_snapshot(request, "synthetic")
        self.assertEqual(before.body, after.body)
        self.assertEqual(after.media_type, "image/jpeg")
        self.assertEqual(media.clear_region_grid(request, "synthetic").status_code, 200)
        cleared = Regions.get_by_id("synthetic")
        self.assertEqual(
            sum(regions.region_sample_count(c) for row in cleared.grid for c in row), 0
        )
        self.assertGreater(cleared.last_update, 0)
        self.assertEqual(regions.get_startup_regions((360, 640), 320, cleared.grid), [])

    def test_million_sample_history_is_bounded_across_real_camera_ipc_refreshes(self):
        grid = legacy_grid()
        samples = [float(i % 1000) / 1000 for i in range(1000000)]
        grid[0][0] = {
            "sizes": samples,
            "mean": float(np.mean(samples)),
            "std_dev": float(np.std(samples)),
            "x": 0,
            "y": 0,
        }
        expected = sum(len(c["sizes"]) for row in grid for c in row)
        self.seed_region(grid, 100)
        old_get = original(
            regions, "region-grid-statistics.json", "get_camera_regions_grid"
        )
        legacy = old_get("synthetic", self.detect, 320)
        self.assertGreater(len(json.dumps(legacy)), 6000000)
        del legacy, samples, grid
        old_endpoint = ipc.SOCKET_REP_REQ
        endpoint = "ipc://" + self.temp.name + "/camera-ipc"
        ipc.SOCKET_REP_REQ = endpoint
        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.config = types.SimpleNamespace(
            cameras={"synthetic": types.SimpleNamespace(detect=self.detect)},
            model=types.SimpleNamespace(width=320, height=320),
        )
        server = ipc.InterProcessCommunicator()
        server.subscribe(dispatcher._receive)
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe(duplex=False)
        worker = ctx.Process(target=ipc_client, args=(endpoint, child))
        try:
            worker.start()
            child.close()
            self.assertTrue(parent.poll(45), "bounded IPC child timed out")
            result = parent.recv()
            worker.join(10)
            self.assertEqual(worker.exitcode, 0)
            self.assertEqual(result["counts"], [expected] * 50)
            self.assertLess(result["bytes"], 20000)
            self.assert_compact(Regions.get_by_id("synthetic").grid)
        finally:
            if worker.is_alive():
                worker.terminate()
                worker.join(5)
            parent.close()
            server.stop()
            ipc.SOCKET_REP_REQ = old_endpoint


if __name__ == "__main__":
    unittest.main(verbosity=2)
