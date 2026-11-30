"""Qualify a candidate in disposable capped containers; never touches fleet apps."""

import argparse
import hashlib
import json
import shutil
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]


def docker(*args, timeout=180):
    return subprocess.check_output(
        ["docker", *args], text=True, stderr=subprocess.STDOUT, timeout=timeout
    ).strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", choices=["intel", "nvidia"])
    parser.add_argument("--image")
    parser.add_argument("--baseline-image")
    parser.add_argument("--output")
    parser.add_argument("--recording-only", action="store_true")
    parser.add_argument("--region-grid-migration", action="store_true")
    parser.add_argument("--name-prefix")
    parser.add_argument("--soak-seconds", type=int, default=0)
    parser.add_argument("--warmup-seconds", type=int, default=1800)
    args = parser.parse_args()
    manifest = json.loads((ROOT / args.variant / "app.json").read_text())
    lock = json.loads((ROOT / "upstream-lock.json").read_text())[args.variant]
    image = args.image or manifest["image"]
    baseline = args.baseline_image or lock["image"] + "@" + lock["digest"]
    output = (
        Path(args.output)
        if args.output
        else ROOT / "e2e-artifacts" / ("query-memory-" + args.variant)
    )
    output.mkdir(parents=True, exist_ok=True)
    code = ROOT / "tests/e2e"
    prefix = args.name_prefix or "frigate-query-qualification-" + uuid.uuid4().hex[:10]
    limits = [
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory=2g",
        "--memory-swap=2g",
        "--cpus=2",
        "--pids-limit=512",
    ]
    qualification = [
        "--rm",
        *limits,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=256m",
        "--tmpfs",
        "/config:rw,noexec,nosuid,size=64m",
        "-e",
        "HF_HOME=/tmp/huggingface",
        "-v",
        str(code) + ":/qualification:ro",
    ]
    memory_result = None
    if not args.recording_only:
        lifecycle = docker(
            "run",
            *qualification,
            "--entrypoint",
            "python3",
            image,
            "/qualification/memory_lifecycle_contract.py",
            timeout=210,
        )
        (output / "lifecycle.log").write_text(lifecycle)
        log = docker(
            "run",
            *qualification,
            "--entrypoint",
            "python3",
            image,
            "/qualification/query_memory_contract.py",
            timeout=210,
        )
        (output / "contracts.log").write_text(log)
        measured = docker(
            "run",
            *qualification,
            "--entrypoint",
            "python3",
            image,
            "/qualification/query_memory_measure.py",
            timeout=180,
        )
        (output / "memory.log").write_text(measured + "\n")
        memory_result = json.loads(measured.splitlines()[-1])
        (output / "memory.json").write_text(json.dumps(memory_result, indent=2) + "\n")
    stages = []
    with tempfile.TemporaryDirectory(
        prefix="frigate-query-qualification-", dir=output
    ) as directory:
        data = Path(directory)
        for name in ("config", "media", "models"):
            (data / name).mkdir()
        config = data / "config/config.yml"
        config.write_text("""mqtt: {enabled: false}
auth: {enabled: false}
record:
  enabled: true
  continuous: {days: 1}
  motion: {days: 1}
  alerts: {retain: {days: 7}}
  detections: {retain: {days: 7}}
detect: {enabled: false}
detectors:
  cpu: {type: cpu}
cameras:
  synthetic_live:
    enabled: true
    friendly_name: Preserved synthetic camera
    ffmpeg:
      input_args: [-re, -stream_loop, '-1']
      hwaccel_args: []
      inputs:
        - path: /config/synthetic-input.mp4
          roles: [detect, record]
    detect: {width: 320, height: 180, fps: 5}
version: 0.18-0
""")
        if args.soak_seconds:
            config.write_text(
                config.read_text()
                .replace("continuous: {days: 1}", "continuous: {days: 7}")
                .replace(
                    "detect: {enabled: false}",
                    "detect: {enabled: true}\nmotion: {threshold: 1, contour_area: 1, frame_height: 180, improve_contrast: false}",
                )
            )
        generator = "import glob,subprocess; f=sorted(glob.glob('/usr/lib/ffmpeg/*/bin/ffmpeg'))[-1]; subprocess.run([f,'-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=5','-t','4','-c:v','libx264','-pix_fmt','yuv420p','-y','/config/synthetic-input.mp4'],check=True)"
        if args.soak_seconds:
            # A small moving box on static background lets motion calibrate;
            # a full-frame animated test pattern can keep it calibrating forever.
            generator = "import glob,subprocess; f=sorted(glob.glob('/usr/lib/ffmpeg/*/bin/ffmpeg'))[-1]; subprocess.run([f,'-v','error','-f','lavfi','-i','color=c=0x404040:size=640x360:rate=5','-f','lavfi','-i','color=c=white:size=32x32:rate=5','-filter_complex',\"[0:v][1:v]overlay=x='mod(n*8,600)':y=150\",'-t','12','-c:v','libx264','-pix_fmt','yuv420p','-g','10','-y','/config/synthetic-input.mp4'],check=True)"
            config.write_text(
                config.read_text().replace(
                    "detect: {width: 320, height: 180, fps: 5}",
                    "detect: {width: 640, height: 360, fps: 5}",
                )
            )
        docker(
            "run",
            "--rm",
            *limits,
            "-v",
            str(data / "config") + ":/config",
            "--entrypoint",
            "python3",
            image,
            "-c",
            generator,
        )
        old_media = None
        config_sha = None
        for index, stage_image in enumerate((baseline, image, baseline)):
            if index == 2 and args.region_grid_migration:
                # Restore only synthetic grid rows, with the previous fixture stopped.
                docker(
                    "run",
                    "--rm",
                    *limits,
                    "-v",
                    str(data / "config") + ":/config",
                    "--entrypoint",
                    "python3",
                    baseline,
                    "-c",
                    "import sqlite3,pathlib; c=sqlite3.connect('/config/frigate.db'); c.executescript(pathlib.Path('/config/legacy-regions.sql').read_text())",
                )
            name = prefix + "-" + str(index)
            started = time.time()
            try:
                docker(
                    "run",
                    "-d",
                    "--name",
                    name,
                    *limits,
                    "--cap-add=CHOWN",
                    "--cap-add=SETUID",
                    "--cap-add=SETGID",
                    "--cap-add=FOWNER",
                    "--log-opt",
                    "max-size=5m",
                    "--log-opt",
                    "max-file=1",
                    "--shm-size=256m",
                    "--tmpfs",
                    "/tmp:rw,nosuid,size=256m",
                    "-e",
                    "HF_HOME=/tmp/huggingface",
                    "-v",
                    str(code) + ":/qualification:ro",
                    "-v",
                    str(ROOT / "scripts") + ":/qualification-scripts:ro",
                    "-v",
                    str(data / "config") + ":/config",
                    "-v",
                    str(data / "media") + ":/media/frigate",
                    "-v",
                    str(data / "models") + ":/models",
                    stage_image,
                )
                deadline = time.monotonic() + 150
                while True:
                    try:
                        config_json = json.loads(
                            docker(
                                "exec",
                                name,
                                "python3",
                                "-c",
                                "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:5000/api/config',timeout=3).read().decode())",
                                timeout=8,
                            )
                        )
                        break
                    except Exception:
                        if time.monotonic() > deadline:
                            raise AssertionError("Fixture API failed to start")
                        time.sleep(2)
                assert (
                    config_json["cameras"]["synthetic_live"]["friendly_name"]
                    == "Preserved synthetic camera"
                )
                assert (
                    config_json["cameras"]["synthetic_live"]["record"]["alerts"][
                        "retain"
                    ]["days"]
                    == 7
                )
                if index == 0:
                    docker(
                        "exec",
                        name,
                        "python3",
                        "-c",
                        "import sqlite3; c=sqlite3.connect('/config/frigate.db'); c.execute('CREATE TABLE synthetic_query_marker(value TEXT)'); c.execute(\"INSERT INTO synthetic_query_marker VALUES ('preserved')\"); c.commit()",
                    )
                else:
                    docker(
                        "exec",
                        name,
                        "python3",
                        "-c",
                        "import sqlite3; c=sqlite3.connect('/config/frigate.db'); assert c.execute('SELECT value FROM synthetic_query_marker').fetchone()[0]=='preserved'; assert c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'",
                    )
                if args.region_grid_migration:
                    if index == 0:
                        docker(
                            "exec",
                            name,
                            "python3",
                            "-c",
                            "import sqlite3,json,time,math; c=sqlite3.connect('/config/frigate.db'); g=[[{'sizes':[]} for _ in range(8)] for _ in range(8)]; g[0][0]={'sizes':[.4,.5,.6]*33333,'mean':.5,'std_dev':math.sqrt(2*.1*.1/3),'x':0,'y':0}; c.execute('INSERT INTO regions(camera,grid,last_update) VALUES (?,?,?) ON CONFLICT(camera) DO UPDATE SET grid=excluded.grid,last_update=excluded.last_update',('synthetic_live',json.dumps(g),time.time())); c.commit()",
                        )
                        docker(
                            "exec",
                            name,
                            "python3",
                            "/qualification-scripts/region_grid_backup.py",
                            "/config/frigate.db",
                            "/config/legacy-regions.sql",
                        )
                    elif index == 1:
                        docker(
                            "exec",
                            name,
                            "python3",
                            "-c",
                            "import sqlite3,json; c=sqlite3.connect('/config/frigate.db'); g=json.loads(c.execute('SELECT grid FROM regions WHERE camera=?',('synthetic_live',)).fetchone()[0]); assert g[0][0]['sample_count']==99999; assert all('sizes' not in v for row in g for v in row); assert len(json.dumps(g))<20000",
                        )
                    else:
                        docker(
                            "exec",
                            name,
                            "python3",
                            "-c",
                            "import sqlite3,json; c=sqlite3.connect('/config/frigate.db'); g=json.loads(c.execute('SELECT grid FROM regions WHERE camera=?',('synthetic_live',)).fetchone()[0]); assert len(g[0][0]['sizes'])==99999; assert g[0][0]['mean']==.5",
                        )
                if index == 1:
                    docker(
                        "exec",
                        name,
                        "python3",
                        "-c",
                        "import sqlite3; c=sqlite3.connect('/config/frigate.db'); assert [r[2] for r in c.execute('PRAGMA index_info(event_cleanup_camera_end_time)')]==['camera','end_time']; assert [r[2] for r in c.execute('PRAGMA index_info(event_cleanup_media_flags)')]==['has_clip','has_snapshot']",
                    )
                deadline = time.monotonic() + 90
                fresh = None
                while time.monotonic() < deadline:
                    code_probe = (
                        "import sqlite3,json; c=sqlite3.connect('/config/frigate.db'); print(json.dumps(c.execute(\"SELECT path,start_time,end_time FROM recordings WHERE camera='synthetic_live' AND start_time>? AND end_time-start_time>=2 ORDER BY start_time DESC LIMIT 1\",("
                        + repr(started)
                        + ",)).fetchone()))"
                    )
                    fresh = json.loads(
                        docker("exec", name, "python3", "-c", code_probe)
                    )
                    if fresh:
                        break
                    time.sleep(2)
                assert fresh, "Fixture did not save a fresh recording"
                file = data / "media" / Path(fresh[0]).relative_to("/media/frigate")
                assert file.is_file()
                if old_media:
                    assert (
                        old_media[0].is_file()
                        and hashlib.sha256(old_media[0].read_bytes()).hexdigest()
                        == old_media[1]
                    )
                else:
                    old_media = (file, hashlib.sha256(file.read_bytes()).hexdigest())
                decode = "import glob,subprocess,sys; f=sorted(glob.glob('/usr/lib/ffmpeg/*/bin/ffmpeg'))[-1]; subprocess.run([f,'-v','error','-i',sys.argv[1],'-frames:v','2','-f','null','-'],check=True,timeout=20)"
                docker("exec", name, "python3", "-c", decode, fresh[0])
                probe_api = (
                    "import json,urllib.request,time; r=json.load(urllib.request.urlopen('http://127.0.0.1:5000/api/synthetic_live/recordings?after="
                    + str(started - 1)
                    + "&before='+str(time.time()),timeout=5)); assert r"
                )
                docker("exec", name, "python3", "-c", probe_api)
                current_sha = hashlib.sha256(config.read_bytes()).hexdigest()
                if config_sha:
                    assert current_sha == config_sha, "Fixture config changed"
                else:
                    config_sha = current_sha
                if index == 1 and args.soak_seconds:
                    probe = [
                        "docker",
                        "exec",
                        name,
                        "python3",
                        "/qualification/memory_soak_probe.py",
                        "--seconds",
                        str(args.soak_seconds),
                        "--warmup",
                        str(args.warmup_seconds),
                    ]
                    # The probe sees only generated fixture data; bind tests read-only.
                    with (output / "soak.log").open("w") as logfile:
                        job = subprocess.Popen(
                            probe, stdout=logfile, stderr=subprocess.STDOUT
                        )
                        deadline = time.monotonic() + args.soak_seconds + 180
                        while job.poll() is None:
                            available = (
                                int(
                                    next(
                                        l.split()[1]
                                        for l in Path("/proc/meminfo")
                                        .read_text()
                                        .splitlines()
                                        if l.startswith("MemAvailable:")
                                    )
                                )
                                * 1024
                            )
                            # Bound generated media only; keep the baseline
                            # preservation marker and the latest five minutes.
                            cutoff = time.time() - 300
                            for generated in (data / "media").rglob("*.mp4"):
                                if generated.is_symlink() or generated == old_media[0]:
                                    continue
                                assert generated.resolve().is_relative_to(
                                    (data / "media").resolve()
                                )
                                if generated.stat().st_mtime < cutoff:
                                    generated.unlink()
                            diagnostic_root = output.parent
                            existing = (
                                Path("/mnt/reefy-data/apps")
                                / (
                                    "b4d920a6"
                                    if args.variant == "nvidia"
                                    else "95d42336"
                                )
                                / "config/diagnostics/slow-main-20261128"
                            )
                            diagnostic_bytes = sum(
                                p.stat().st_size
                                for folder in (diagnostic_root, existing)
                                for p in folder.rglob("*")
                                if p.is_file()
                            )
                            if (
                                available < 1024**3
                                or diagnostic_bytes > 256 * 1024**2
                                or time.monotonic() > deadline
                            ):
                                job.terminate()
                                job.wait(timeout=10)
                                raise AssertionError(
                                    "Synthetic soak safety bound reached"
                                )
                            (output / "soak-status.json").write_text(
                                json.dumps(
                                    {
                                        "at": time.time(),
                                        "fixture": name,
                                        "host_available_bytes": available,
                                        "diagnostic_bytes": diagnostic_bytes,
                                    }
                                )
                            )
                            time.sleep(30)
                    assert job.returncode == 0, "Synthetic soak failed; see soak.log"
                    shutil.copyfile(
                        data / "config/memory-soak-result.json",
                        output / "memory-soak-result.json",
                    )
                    shutil.copyfile(
                        data / "config/memory-soak.jsonl", output / "memory-soak.jsonl"
                    )
                state = json.loads(docker("inspect", name))[0]["State"]
                assert not state["OOMKilled"]
                stages.append(
                    {
                        "stage": ["baseline", "candidate", "rollback"][index],
                        "image": stage_image,
                        "fresh_recording_decoded": True,
                        "api_recordings_nonempty": True,
                        "database_and_media_preserved": True,
                        "config_preserved": True,
                    }
                )
                (output / "recording-upgrade.json").write_text(
                    json.dumps(stages, indent=2)
                )
            finally:
                # Preserve scalar trends even if the acceptance or safety gate fails.
                for artifact in ("memory-soak.jsonl", "memory-soak-result.json"):
                    evidence = data / "config" / artifact
                    if evidence.is_file() and not evidence.is_symlink():
                        shutil.copyfile(evidence, output / artifact)
                try:
                    (output / ("stage-" + str(index) + ".log")).write_text(
                        docker("logs", "--tail", "100", name)
                    )
                except Exception:
                    pass
                subprocess.run(
                    ["docker", "rm", "-f", name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
    print(
        json.dumps(
            {
                "variant": args.variant,
                "contracts": "skipped-recording-only"
                if args.recording_only
                else "passed",
                "memory": memory_result,
                "recording_stages": stages,
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
