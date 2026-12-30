from pathlib import Path

import pytest

import fs_retry


@pytest.mark.parametrize("failures,succeeds", [(2, True), (100, False)])
def test_rename_retries_locked_folder_a_limited_number_of_times(
    tmp_path, monkeypatch, failures, succeeds,
):
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.mkdir()
    original_rename = Path.rename
    attempts, delays = [], []

    def locked_rename(path, target):
        attempts.append(path)
        if len(attempts) <= failures:
            raise PermissionError("Access is denied")
        return original_rename(path, target)

    monkeypatch.setattr(Path, "rename", locked_rename)
    monkeypatch.setattr(fs_retry.time, "sleep", delays.append)
    if succeeds:
        fs_retry.rename_with_retry(source, destination)
        assert destination.is_dir()
        assert delays == [0.5, 1]
    else:
        with pytest.raises(PermissionError):
            fs_retry.rename_with_retry(source, destination)
        assert source.is_dir()
        assert len(attempts) == len(fs_retry.RETRY_DELAYS) + 1
