"""Run in the built image; synthetic data only. No service/camera is started."""

import ast
import asyncio
import datetime
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import pysqlite3

sys.modules["sqlite3"] = pysqlite3
sys.path.insert(0, "/opt/frigate")
from playhouse.sqlite_ext import SqliteExtDatabase
from frigate.models import Event, Recordings, Timeline
import frigate.api.record as api
import frigate.events.cleanup as cleanup

PATCHES = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/opt/reefy-frigate/patches")
if len(sys.argv) > 1:
    del sys.argv[1]


def original_function(module, metadata_name, function, class_name=None):
    source = Path(module.__file__).read_text()
    metadata = json.loads((PATCHES / metadata_name).read_text())
    if hashlib.sha256(source.encode()).hexdigest() != metadata["after_sha256"]:
        raise AssertionError("Tests require the exact patched installed source")
    for replacement in reversed(metadata["replacements"]):
        source = source.replace(replacement["after"], replacement["before"])
    if hashlib.sha256(source.encode()).hexdigest() != metadata["before_sha256"]:
        raise AssertionError("Original source reconstruction failed")
    tree = ast.parse(source)
    if class_name:
        tree = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
        )
    node = next(
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == function
    )
    node.decorator_list = []
    namespace = dict(module.__dict__)
    exec(
        compile(
            ast.Module(body=[node], type_ignores=[]), "<qualified-original>", "exec"
        ),
        namespace,
    )
    return namespace[function]


def event_values(
    identifier, camera, end, severity=None, retained=False, snapshot=False
):
    return dict(
        id=identifier,
        label="person",
        sub_label=None,
        camera=camera,
        start_time=end - 10,
        end_time=end,
        top_score=1,
        score=1,
        false_positive=False,
        zones=[],
        thumbnail="",
        has_clip=True,
        has_snapshot=snapshot,
        region={},
        box=[],
        area=0,
        retain_indefinitely=retained,
        ratio=1,
        plus_id="",
        model_hash="",
        detector_type="synthetic",
        model_type="synthetic",
        data={} if severity is None else {"max_severity": severity},
    )


class QueryContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = SqliteExtDatabase(str(Path(self.temp.name) / "fixture.db"))
        self.db.bind([Event, Recordings, Timeline])
        self.db.create_tables([Event, Recordings, Timeline])
        self.db.execute_sql(
            "CREATE INDEX recordings_camera_start_time_end_time ON recordings(camera,start_time,end_time)"
        )
        self.db.execute_sql(
            "CREATE INDEX recordings_api_recordings_summary ON recordings(camera,start_time,duration,motion,objects)"
        )

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def seed_recording(self, ident, camera, start, end, heatmap=None):
        Recordings.create(
            id=ident,
            camera=camera,
            path="/synthetic/" + ident + ".mp4",
            start_time=start,
            end_time=end,
            duration=end - start,
            motion=1,
            objects=0,
            dBFS=0,
            segment_size=0.1,
            regions=0,
            motion_heatmap=heatmap,
        )

    def test_recordings_result_and_serialization_equivalence(self):
        baseline = original_function(api, "recordings-query.json", "recordings")
        cases = [
            ("old", 0, 9),
            ("left", 5, 10),
            ("inside", 12, 18),
            ("right", 20, 25),
            ("spanning", 0, 30),
            ("new", 21, 30),
            ("point", 10, 10),
        ]
        for n, (ident, start, end) in enumerate(cases):
            self.seed_recording(
                ident, "A", start, end, None if n % 2 else [[0, 1], [2, 3]]
            )
            self.seed_recording("other-" + ident, "B", start, end)
        # User-supplied camera/time values remain query parameters.
        self.seed_recording("quoted", "A' OR 1=1 --", 12, 18)
        for camera in ["A", "B", "missing", "A' OR 1=1 --"]:
            for after, before in [
                (10, 20),
                (10, 10),
                (0, 30),
                (40, 50),
                (20, 10),
                (-5, 100),
            ]:
                with self.subTest(camera=camera, after=after, before=before):
                    expected = asyncio.run(baseline(camera, after, before))
                    actual = asyncio.run(api.recordings(camera, after, before))
                    self.assertEqual(json.loads(actual.body), json.loads(expected.body))
                    self.assertEqual(actual.status_code, expected.status_code)
        ids = {
            row["id"]
            for row in json.loads(asyncio.run(api.recordings("A", 10, 20)).body)
        }
        self.assertEqual(ids, {"left", "inside", "right", "spanning", "point"})

    def test_maximum_valid_segment_duration_overlap(self):
        baseline = original_function(api, "recordings-query.json", "recordings")
        for ident, start, end in [
            ("almost-limit", 400.001, 1000),
            ("left-edge", 999, 1000),
            ("inside", 1000, 1010),
            ("too-old", 399.999, 999.998),
        ]:
            self.seed_recording(ident, "A", start, end)
        self.assertEqual(
            json.loads(asyncio.run(baseline("A", 1000, 1010)).body),
            json.loads(asyncio.run(api.recordings("A", 1000, 1010)).body),
        )

    def test_recordings_bounds_historical_start_times_even_with_summary_index(self):
        self.seed_recording("one", "A", 10, 20)
        statements = []
        self.db.connection().set_trace_callback(statements.append)
        asyncio.run(api.recordings("A", 10, 20))
        self.db.connection().set_trace_callback(None)
        query = next(
            sql for sql in statements if sql.lstrip().upper().startswith("SELECT")
        )
        plan = [row[3] for row in self.db.execute_sql("EXPLAIN QUERY PLAN " + query)]
        self.assertTrue(
            any("start_time>?" in p and "start_time<?" in p for p in plan), plan
        )

    def test_recordings_without_covering_index_preserves_results(self):
        baseline = original_function(api, "recordings-query.json", "recordings")
        self.db.execute_sql("DROP INDEX recordings_camera_start_time_end_time")
        self.seed_recording("one", "A", 10, 20, [[1, 2]])
        self.assertEqual(
            json.loads(asyncio.run(baseline("A", 10, 20)).body),
            json.loads(asyncio.run(api.recordings("A", 10, 20)).body),
        )

    def cleanup_config(self):
        ns = types.SimpleNamespace

        def camera(name, alert, detect):
            return ns(
                name=name,
                record=ns(
                    alerts=ns(retain=ns(days=alert)),
                    detections=ns(retain=ns(days=detect)),
                ),
            )

        return ns(
            record=ns(alerts=ns(retain=ns(days=1)), detections=ns(retain=ns(days=2))),
            cameras={"A": camera("A", 1, 2), "B": camera("B", 2, 1)},
        )

    def test_expiration_retention_equivalence_at_boundaries(self):
        baseline = original_function(
            cleanup, "event-cleanup-query.json", "expire_clips", "EventCleanup"
        )
        frozen = datetime.datetime(2026, 11, 28, 12, 0, tzinfo=datetime.timezone.utc)

        class Clock(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return frozen

        rows = []
        for camera in ("A", "B", "removed"):
            for severity in ("alert", "detection", None):
                for retained in (False, True):
                    for age in (
                        0,
                        86400 - 1,
                        86400,
                        86400 + 1,
                        172800 - 1,
                        172800,
                        172800 + 1,
                    ):
                        rows.append(
                            event_values(
                                str(len(rows)),
                                camera,
                                frozen.timestamp() - age,
                                severity,
                                retained,
                            )
                        )

        def run(fn):
            Event.delete().execute()
            Event.insert_many(rows).execute()
            worker = cleanup.EventCleanup(
                self.cleanup_config(), types.SimpleNamespace(), types.SimpleNamespace()
            )
            with (
                patch.dict(
                    fn.__globals__,
                    {
                        "datetime": types.SimpleNamespace(
                            datetime=Clock, timedelta=datetime.timedelta
                        )
                    },
                ),
                patch.object(cleanup.Path, "unlink"),
            ):
                result = fn(worker)
            state = {r.id: r.has_clip for r in Event.select()}
            return sorted(result), state

        self.assertEqual(run(baseline), run(cleanup.EventCleanup.expire_clips))

    def test_cleanup_bound_uses_new_camera_time_index(self):
        self.db.execute_sql(
            "CREATE INDEX event_cleanup_camera_end_time ON event(camera,end_time)"
        )
        worker = cleanup.EventCleanup(
            self.cleanup_config(), types.SimpleNamespace(), types.SimpleNamespace()
        )
        statements = []
        self.db.connection().set_trace_callback(statements.append)
        worker.expire_clips()
        self.db.connection().set_trace_callback(None)
        queries = [
            s
            for s in statements
            if s.lstrip().upper().startswith("SELECT") and "json_extract" in s.lower()
        ]
        self.assertTrue(queries)
        for sql in queries:
            plan = [r[3] for r in self.db.execute_sql("EXPLAIN QUERY PLAN " + sql)]
            self.assertTrue(
                any(
                    "event_cleanup_camera_end_time" in p and "end_time<" in p
                    for p in plan
                ),
                plan,
            )

    def test_media_flags_index_accepts_bound_boolean_parameters(self):
        self.db.execute_sql(
            "CREATE INDEX event_cleanup_media_flags ON event(has_clip,has_snapshot)"
        )
        query = Event.select().where(
            Event.has_clip == False, Event.has_snapshot == False
        )
        sql, args = query.sql()
        plan = [r[3] for r in self.db.execute_sql("EXPLAIN QUERY PLAN " + sql, args)]
        self.assertTrue(any("event_cleanup_media_flags" in p for p in plan), plan)


class StartupIndexContract(unittest.TestCase):
    def test_old_database_upgrade_idempotency_and_baseline_rollback(self):
        import frigate.app as app

        baseline = original_function(
            app, "event-cleanup-indexes.json", "init_database", "FrigateApp"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frigate.db"
            instance = object.__new__(app.FrigateApp)
            instance.config_holder = types.SimpleNamespace(
                config=types.SimpleNamespace(
                    database=types.SimpleNamespace(path=str(path))
                )
            )
            with patch.object(app, "CONFIG_DIR", directory):
                baseline(instance)
                db = SqliteExtDatabase(str(path))
                db.execute_sql("CREATE TABLE synthetic_marker(value TEXT)")
                db.execute_sql("INSERT INTO synthetic_marker VALUES ('preserved')")
                db.close()
                app.FrigateApp.init_database(instance)
                app.FrigateApp.init_database(instance)
                baseline(instance)
            db = SqliteExtDatabase(str(path))
            self.assertEqual(
                db.execute_sql("SELECT value FROM synthetic_marker").fetchall(),
                [("preserved",)],
            )
            self.assertEqual(
                db.execute_sql("PRAGMA integrity_check").fetchone()[0], "ok"
            )
            for name, columns in [
                ("event_cleanup_camera_end_time", ["camera", "end_time"]),
                ("event_cleanup_media_flags", ["has_clip", "has_snapshot"]),
            ]:
                self.assertEqual(
                    [r[2] for r in db.execute_sql("PRAGMA index_info(" + name + ")")],
                    columns,
                )
            db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
