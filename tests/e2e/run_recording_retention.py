"""Run recording-worker retention contracts in a disposable, capped image with no production mounts."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", choices=["intel", "nvidia"])
    parser.add_argument("--image")
    parser.add_argument("--output")
    parser.add_argument("--baseline-image")
    args = parser.parse_args()
    image = (
        args.image
        or json.loads((ROOT / args.variant / "app.json").read_text())["image"]
    )
    output = (
        Path(args.output)
        if args.output
        else ROOT / "e2e-artifacts" / ("recording-retention-" + args.variant)
    )
    output.mkdir(parents=True, exist_ok=True)
    for contract in ("recording_retention_contract.py",):
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt",
                "no-new-privileges",
                "--memory=1g",
                "--memory-swap=1g",
                "--cpus=1",
                "--pids-limit=128",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=256m",
                "--tmpfs",
                "/config:rw,noexec,nosuid,size=32m",
                "-e",
                "HF_HOME=/tmp/huggingface",
                "-e",
                "OPENBLAS_NUM_THREADS=1",
                "-e",
                "OMP_NUM_THREADS=1",
                "-v",
                str(ROOT / "tests/e2e") + ":/qualification:ro",
                "--entrypoint",
                "python3",
                image,
                "/qualification/" + contract,
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=180,
        )
        (output / (contract + ".log")).write_text(result.stdout)
        print(result.stdout)
        result.check_returncode()


if __name__ == "__main__":
    main()
