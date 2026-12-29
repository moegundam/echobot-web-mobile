from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]


def test_lip_sync_parameter_targets_are_prepared_once_per_model() -> None:
    subprocess.run(
        ["node", "tests/live_performance.mjs"],
        cwd=ROOT,
        check=True,
        timeout=15,
    )
