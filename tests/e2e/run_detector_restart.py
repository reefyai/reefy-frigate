"""Run the detector watchdog against a newly created disposable Frigate container."""

import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import time
import urllib.request

CONFIG = """mqtt:
  enabled: false
auth:
  enabled: false
detectors:
  cpu:
    type: cpu
detect:
  enabled: true
cameras:
  synthetic:
    ffmpeg:
      input_args: [-re, -stream_loop, '-1']
      hwaccel_args: []
      inputs:
        - path: /config/input.mp4
          roles: [detect]
    detect:
      width: 640
      height: 360
      fps: 5
    motion:
      improve_contrast: false
      threshold: 12
      contour_area: 8
version: 0.17-0
"""

GENERATE = r"""
import glob, subprocess
ffmpeg = sorted(glob.glob('/usr/lib/ffmpeg/*/bin/ffmpeg'))[-1]
subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
                'color=black:s=640x360:r=5[bg];color=white:s=80x80:r=5[obj];[bg][obj]overlay=x=mod(t*100\,550):y=130', '-t', '10', '-c:v', 'libx264',
                '-pix_fmt', 'yuv420p', '/config/input.mp4'], check=True)
"""

# Only signal the detector in the temporary container. Its input mapping is
# present from frame acquisition until inference completes. Hold it across
# two watchdog ticks, then release it before the 30-second grace period ends.
STALL = """
import os, signal, sys, time
from pathlib import Path
pid = int(sys.argv[1])
proc = Path('/proc') / str(pid)
assert b'frigate.detector:cpu' in (proc / 'cmdline').read_bytes()
deadline = time.monotonic() + 25
while time.monotonic() < deadline:
    if '/dev/shm/synthetic' in (proc / 'maps').read_text():
        os.kill(pid, signal.SIGSTOP)
        time.sleep(.01)
        if '/dev/shm/synthetic' in (proc / 'maps').read_text():
            break
        os.kill(pid, signal.SIGCONT)
    time.sleep(.002)
else:
    raise RuntimeError('no active synthetic frame')
"""


def docker(*args, timeout=100):
    return subprocess.check_output(
        ['docker', *args], text=True, timeout=timeout,
        stderr=subprocess.STDOUT if args[0] == 'logs' else None,
    ).strip()


def sample(url):
    with urllib.request.urlopen(url + '/api/stats', timeout=5) as response:
        stats = json.load(response)
    camera = stats['cameras']['synthetic']
    return dict(uptime=stats['service']['uptime'], worker=camera['pid'], timestamp=stats['service']['last_updated'],
                pid=stats['detectors']['cpu']['pid'], capture=camera['camera_fps'],
                processing=camera['process_fps'], detections=stats['detection_fps'])


def interrupt(cid, pid):
    # Pin the worker in the request while Docker freezes the container.
    # After unpause let the watchdog run first, independent of scheduling.
    docker('exec', cid, 'python3', '-c', STALL, str(pid), timeout=35)
    try:
        docker('pause', cid)
        try:
            time.sleep(21)
        finally:
            docker('unpause', cid)
        time.sleep(2)
    finally:
        docker('exec', cid, 'python3', '-c',
               'import os, signal, sys; os.kill(int(sys.argv[1]), signal.SIGCONT)', str(pid))


def run(image, mode, output):
    output.mkdir(parents=True, exist_ok=True)
    rows = []
    (output / 'image.txt').write_text(docker('image', 'inspect', '-f', '{{.Id}}', image) + '\n')
    with tempfile.TemporaryDirectory() as tmp:
        mount = f'{tmp}:/config'
        Path(tmp, 'config.yml').write_text(CONFIG)
        docker('run', '--rm', '--network=none', '-v', mount, '--entrypoint',
               'python3', image, '-c', GENERATE)
        cid = docker('run', '-d', '--shm-size=256m', '--cpus=3', '--memory=3g',
                     '-p', '127.0.0.1::5000', '-v', mount, image)
        try:
            url = 'http://' + docker('port', cid, '5000/tcp')
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                try:
                    before = sample(url)
                except (OSError, KeyError):
                    time.sleep(2)
                    continue
                # The watchdog sleeps ten seconds before its first ten-second wait.
                if (before['uptime'] >= 25 and before['processing'] >= 3
                        and before['detections'] > 0):
                    break
                time.sleep(2)
            else:
                raise AssertionError('no healthy inference before fault')
            rows.append(before)
            print('before', before, flush=True)
            interrupt(cid, before['pid'])
            released = time.time()
            print('released', released, flush=True)
            deadline = time.monotonic() + 110
            after = []
            while time.monotonic() < deadline:
                time.sleep(2)
                row = sample(url)
                if row['timestamp'] == rows[-1]['timestamp']:
                    continue
                rows.append(row)
                print(row, flush=True)
                if row['timestamp'] >= released + 50:
                    after.append(row)
                    if len(after) == 2:
                        break
            assert len(after) == 2 and all(r['capture'] >= 3 for r in after), rows
            assert all(r['worker'] == before['worker'] for r in after), rows
            assert docker('inspect', '-f', '{{.RestartCount}}', cid) == '0'
            logs = docker('logs', cid)
            assert 'Detection appears to be stuck' in logs, 'watchdog did not fire'
            if mode == 'baseline':
                assert all(r['pid'] != before['pid'] and r['detections'] == 0
                           and r['processing'] < 1 for r in after), rows
            else:
                assert all(r['pid'] == before['pid'] and r['detections'] > 0
                           and r['processing'] >= 3 for r in after), rows
        finally:
            try:
                (output / 'samples.json').write_text(json.dumps(rows, indent=2))
                (output / 'container.log').write_text(docker('logs', cid))
            finally:
                try:
                    docker('stop', '-t', '45', cid)
                finally:
                    docker('rm', '-v', cid)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('variant', choices=('intel', 'nvidia'))
    parser.add_argument('--baseline-image', help='Verify the old failure instead of recovery')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    mode = 'baseline' if args.baseline_image else 'fixed'
    image = args.baseline_image or json.loads((root / args.variant / 'app.json').read_text())['image']
    directory = root / 'e2e-artifacts' / f'detector-{args.variant}-{mode}'
    run(image, mode, directory)
