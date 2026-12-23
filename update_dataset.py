"""Download new matches and import all available downloaded matches."""

from pathlib import Path
import subprocess
import sys


def main() -> int:
    project_dir = Path(__file__).resolve().parent
    stages = (
        ("Download matches", ["download_latest.py"]),
        ("Import downloaded matches", ["army_dataset.py", "process-downloads"]),
    )
    failed = []
    for label, args in stages:
        print(f"\n{label}", flush=True)
        try:
            result = subprocess.run([sys.executable, *args], cwd=project_dir, check=False)
        except OSError as error:
            print(f"{label} could not start: {error}", file=sys.stderr, flush=True)
            failed.append(label)
            continue
        if result.returncode:
            print(f"{label} failed with exit code {result.returncode}", file=sys.stderr, flush=True)
            failed.append(label)
    if failed:
        print(f"Update failed: {', '.join(failed)}", file=sys.stderr, flush=True)
        return 1
    print("\nDataset update completed.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
