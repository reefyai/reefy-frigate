"""Run shutdown and communication contracts in the built candidate image."""

import argparse
import json
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", choices=("intel", "nvidia"))
    args = parser.parse_args()
    image = json.loads((ROOT / args.variant / "app.json").read_text())["image"]
    output = ROOT / "e2e-artifacts" / ("shutdown-" + args.variant)
    output.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            "docker", "run", "--rm", "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--memory=768m",
            "--memory-swap=768m", "--cpus=1", "--pids-limit=128", "--tmpfs", "/tmp:size=64m",
            "-e", "OPENBLAS_NUM_THREADS=1", "-e", "OMP_NUM_THREADS=1",
            "-e", "HF_HOME=/tmp/huggingface", "-v", f"{ROOT / 'tests/e2e'}:/qualification:ro",
            "--entrypoint", "python3", image, "/qualification/shutdown_reliability_contract.py", "-v",
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=120,
    )
    (output / "result.log").write_text(result.stdout)
    print(result.stdout, flush=True)
    result.check_returncode()


if __name__ == "__main__":
    main()
