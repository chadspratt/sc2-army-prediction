from pathlib import Path
import time


RETRY_DELAYS = (0.5, 1, 2, 4)


def rename_with_retry(source: Path, destination: Path) -> None:
    # Windows scanners and indexers can briefly lock newly written folders.
    for delay in RETRY_DELAYS:
        try:
            source.rename(destination)
            return
        except PermissionError:
            time.sleep(delay)
    source.rename(destination)
