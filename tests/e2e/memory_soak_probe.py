"""Observe a synthetic-only Frigate fixture; never point this at production."""

import argparse
import json
from pathlib import Path
import statistics
import time
import urllib.request

import psutil
import pysqlite3


def get_json(path):
    return json.load(urllib.request.urlopen("http://127.0.0.1:5000" + path, timeout=10))


def processes():
    rows = []
    for process in psutil.process_iter():
        if process.pid == psutil.Process().pid:
            continue
        try:
            fields = {}
            for line in (
                Path("/proc", str(process.pid), "smaps_rollup").read_text().splitlines()
            ):
                name, _, value = line.partition(":")
                if name in ("Pss_Anon", "Pss", "Rss", "Swap"):
                    fields[name] = int(value.split()[0]) * 1024
            rows.append(
                {
                    "pid": process.pid,
                    "started": process.create_time(),
                    "name": process.name(),
                    **fields,
                }
            )
        except (OSError, psutil.Error, ValueError):
            continue
    return rows


def seed():
    # All historical paths point at generated fixture names, never real media.
    db = pysqlite3.connect("/config/frigate.db")
    now = time.time()
    with db:
        for offset in range(0, 50000, 500):
            db.executemany(
                "INSERT INTO recordings(id,camera,path,start_time,end_time,duration,"
                "motion,objects,dBFS,segment_size,regions) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        f"soak-{i}",
                        "synthetic_live",
                        f"/synthetic/absent-{i}.mp4",
                        now - (50000 - i) * 10 - 60,
                        now - (50000 - i) * 10 - 50,
                        10.0,
                        1,
                        0,
                        0.0,
                        0.001,
                        0,
                    )
                    for i in range(offset, offset + 500)
                ],
            )
        db.execute(
            "CREATE INDEX IF NOT EXISTS recordings_api_recordings_summary "
            "ON recordings(camera,start_time,duration,motion,objects)"
        )
    # None of these events are eligible for expiry; cleanup must reject them
    # through its indexes instead of repeatedly reading the historical payloads.
    for offset in range(0, 20000, 500):
        with db:
            db.executemany(
                "INSERT INTO event(id,label,sub_label,camera,start_time,end_time,"
                "top_score,score,false_positive,zones,thumbnail,has_clip,has_snapshot,"
                "region,box,area,retain_indefinitely,ratio,plus_id,model_hash,"
                "detector_type,model_type,data) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        f"soak-event-{i}",
                        "person",
                        None,
                        "synthetic_live",
                        now - 100000 - i,
                        now - 99990 - i,
                        1.0,
                        1.0,
                        0,
                        "[]",
                        "",
                        1,
                        0,
                        "[]",
                        "[]",
                        0,
                        0,
                        1.0,
                        "",
                        "",
                        "synthetic",
                        "synthetic",
                        json.dumps(
                            {"max_severity": "alert", "fixture_padding": "x" * 512}
                        ),
                    )
                    for i in range(offset, offset + 500)
                ],
            )
    db.close()
    return now


def analyze(samples, warmup):
    eligible = [s for s in samples if s["elapsed"] >= warmup]
    assert len(eligible) >= 4, "Insufficient post-warmup coverage"
    first, last = (
        eligible[: min(30, len(eligible) // 3)],
        eligible[-min(30, len(eligible) // 3) :],
    )
    # Track each lifetime independently. A replacement invalidates comparison.
    common = {(p["pid"], p["started"]) for p in eligible[0]["processes"]}
    for sample in eligible:
        common &= {(p["pid"], p["started"]) for p in sample["processes"]}
    results = []
    failures = []

    def tracked_roles(sample):
        groups = {}
        for process in sample["processes"]:
            name = process["name"]
            if name.startswith("frigate") or (
                name.startswith("python") and process["Pss_Anon"] >= 16 * 1024**2
            ):
                groups.setdefault(name, set()).add((process["pid"], process["started"]))
        return groups

    initial_roles = tracked_roles(eligible[0])
    replaced_roles = set()
    for sample in eligible:
        current_roles = tracked_roles(sample)
        for name in initial_roles.keys() | current_roles.keys():
            if initial_roles.get(name) != current_roles.get(name):
                replaced_roles.add(name)
    replaced_roles = sorted(replaced_roles)
    for identity in sorted(common):
        series = [
            (
                s["elapsed"],
                next(p for p in s["processes"] if (p["pid"], p["started"]) == identity),
            )
            for s in eligible
        ]
        label = series[-1][1]["name"]
        if not (label.startswith("frigate") or label.startswith("python")):
            continue

        def median(window):
            return statistics.median(
                next(
                    p["Pss_Anon"]
                    for p in s["processes"]
                    if (p["pid"], p["started"]) == identity
                )
                for s in window
            )

        delta = (median(last) - median(first)) / 1024**2
        xs = [t / 3600 for t, _ in series]
        ys = [p["Pss_Anon"] / 1024**2 for _, p in series]
        mean_x, mean_y = statistics.mean(xs), statistics.mean(ys)
        denominator = sum((x - mean_x) ** 2 for x in xs)
        slope = (
            sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denominator
            if denominator
            else 0
        )
        result = {
            "pid": identity[0],
            "started": identity[1],
            "name": label,
            "median_growth_mib": round(delta, 3),
            "slope_mib_per_hour": round(slope, 3),
        }
        results.append(result)
        # This is a declared synthetic-workload acceptance gate, not a universal leak proof.
        if delta > 16 or slope > 2:
            failures.append(result)
    assert results, "No persistent Frigate process lifetimes measured"
    return {
        "post_warmup_seconds": eligible[-1]["elapsed"] - eligible[0]["elapsed"],
        "processes": results,
        "memory_gate_passed": not failures and not replaced_roles,
        "replaced_process_roles": replaced_roles,
        "memory_gate_failures": failures,
        "criteria": "Per persistent Frigate/Python process: median growth <=16MiB and fitted slope <=2MiB/h after warmup",
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=10800)
    parser.add_argument("--warmup", type=int, default=1800)
    args = parser.parse_args()
    assert args.seconds >= args.warmup + 120
    config = get_json("/api/config")
    assert set(config["cameras"]) == {"synthetic_live"}, "Fixture-only guard failed"
    assert (
        config["cameras"]["synthetic_live"]["ffmpeg"]["inputs"][0]["path"]
        == "/config/synthetic-input.mp4"
    )
    from memory_lifecycle_contract import tracker, cycle, NorfairTracker

    lifecycle_tracker = tracker()
    expired_objects = 0
    db_epoch = seed()
    out = Path("/config/memory-soak.jsonl")
    started = time.monotonic()
    samples = []
    db = pysqlite3.connect("file:/config/frigate.db?mode=ro", uri=True)
    while True:
        elapsed = time.monotonic() - started
        for _ in range(200):
            cycle(lifecycle_tracker, expired_objects, NorfairTracker.deregister)
            expired_objects += 1
        for field in ("tracked_objects", "positions", "stationary_box_history"):
            assert not getattr(lifecycle_tracker, field), (
                "Synthetic expired track retained"
            )
        for field in (
            "anchor_crops",
            "anchor_boxes",
            "changed_counts",
            "shift_histories",
        ):
            assert not getattr(lifecycle_tracker.stationary_classifier, field), (
                "Synthetic classifier state retained"
            )
        stats = get_json("/api/stats")
        camera = stats["cameras"]["synthetic_live"]
        recording = db.execute(
            "SELECT end_time,path FROM recordings WHERE camera='synthetic_live' "
            "AND id NOT LIKE 'soak-%' ORDER BY start_time DESC LIMIT 1"
        ).fetchone()
        assert camera["camera_fps"] > 0, "Synthetic capture stopped"
        if elapsed >= 120:
            assert camera["process_fps"] > 0, "Synthetic processing stopped"
            assert camera["detection_fps"] > 0, "Synthetic CPU detection stopped"
        assert (
            recording
            and time.time() - recording[0] < 90
            and Path(recording[1]).is_file()
        ), "Synthetic recording stopped"
        # Alternate a historical hour and the latest hour to exercise the bounded query.
        after = time.time() - 3600 if len(samples) % 2 else db_epoch - 400000
        response = get_json(
            f"/api/synthetic_live/recordings?after={after}&before={after + 3600}"
        )
        assert response, "Synthetic recording range unexpectedly empty"
        sample = {
            "at": time.time(),
            "elapsed": round(elapsed, 3),
            "uptime": stats["service"]["uptime"],
            "camera_fps": camera["camera_fps"],
            "process_fps": camera["process_fps"],
            "detection_fps": camera["detection_fps"],
            "expired_synthetic_objects": expired_objects,
            "recording_age_seconds": round(time.time() - recording[0], 3),
            "query_rows": len(response),
            "processes": processes(),
        }
        samples.append(sample)
        with out.open("a") as f:
            f.write(json.dumps(sample) + "\n")
        if elapsed >= args.seconds:
            break
        time.sleep(min(30, args.seconds - elapsed))
    result = analyze(samples, args.warmup)
    result.update(
        {
            "elapsed_seconds": samples[-1]["elapsed"],
            "samples": len(samples),
            "recording_health_passed": True,
            "fixture_only": True,
            "scope": "Synthetic CPU fixture. Does not qualify production GPU/NPU, LPR accuracy or actual camera workload.",
        }
    )
    Path("/config/memory-soak-result.json").write_text(
        json.dumps(result, indent=2) + "\n"
    )
    print(json.dumps(result), flush=True)
    assert result["memory_gate_passed"], result["memory_gate_failures"]


if __name__ == "__main__":
    main()
