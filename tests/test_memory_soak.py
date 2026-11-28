"""Check that synthetic soak analysis detects leaks and process resets."""

import ast
from pathlib import Path
import statistics
import unittest

ROOT = Path(__file__).resolve().parents[1]
source = (ROOT / "tests/e2e/memory_soak_probe.py").read_text()
node = next(
    n
    for n in ast.parse(source).body
    if isinstance(n, ast.FunctionDef) and n.name == "analyze"
)
namespace = {"statistics": statistics}
exec(
    compile(ast.Module(body=[node], type_ignores=[]), "<soak-analysis>", "exec"),
    namespace,
)
analyze = namespace["analyze"]


def samples(slope=0):
    rows = []
    for minute in range(0, 181):
        rows.append(
            {
                "elapsed": minute * 60,
                "processes": [
                    {
                        "pid": 10,
                        "started": 100,
                        "name": "python3",
                        "Pss_Anon": int((100 + slope * minute / 60) * 1024**2),
                    },
                    {
                        "pid": 20,
                        "started": 100,
                        "name": "frigate.process",
                        "Pss_Anon": 30 * 1024**2,
                    },
                ],
            }
        )
    return rows


class SoakAnalysis(unittest.TestCase):
    def test_steady_heap_passes(self):
        self.assertTrue(analyze(samples(0.1), 1800)["memory_gate_passed"])

    def test_slow_growth_fails_even_below_median_budget(self):
        result = analyze(samples(4), 1800)
        self.assertFalse(result["memory_gate_passed"])
        self.assertAlmostEqual(
            result["processes"][0]["slope_mib_per_hour"], 4, places=2
        )

    def test_restart_does_not_count_as_memory_improvement(self):
        rows = samples()
        for row in rows[90:]:
            row["processes"][0].update(pid=11, started=1000, Pss_Anon=20 * 1024**2)
        result = analyze(rows, 1800)
        self.assertFalse(result["memory_gate_passed"])
        self.assertIn("python3", result["replaced_process_roles"])

    def test_missing_camera_worker_fails(self):
        rows = samples()
        rows[100]["processes"].pop()
        result = analyze(rows, 1800)
        self.assertFalse(result["memory_gate_passed"])
        self.assertIn("frigate.process", result["replaced_process_roles"])

    def test_insufficient_coverage_is_rejected(self):
        with self.assertRaisesRegex(AssertionError, "Insufficient"):
            analyze(samples()[:10], 1800)
