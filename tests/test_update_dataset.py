from pathlib import Path
import shutil
import subprocess
import sys

import update_dataset


def test_parent_runs_both_stages_from_project_directory(monkeypatch, capsys):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(update_dataset.subprocess, "run", run)
    assert update_dataset.main() == 0
    project_dir = Path(update_dataset.__file__).resolve().parent
    assert calls == [
        ([sys.executable, "download_latest.py"], {"cwd": project_dir, "check": False}),
        ([sys.executable, "army_dataset.py", "process-downloads"],
         {"cwd": project_dir, "check": False}),
    ]
    assert "Dataset update completed" in capsys.readouterr().out


def test_parent_runs_import_after_download_failure_and_reports_both(monkeypatch, capsys):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 2)

    monkeypatch.setattr(update_dataset.subprocess, "run", run)
    assert update_dataset.main() == 1
    assert len(calls) == 2
    error = capsys.readouterr().err
    assert "Download matches failed with exit code 2" in error
    assert "Import downloaded matches failed with exit code 2" in error


def test_parent_reports_stage_start_error_but_still_imports(monkeypatch, capsys):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            raise OSError("process unavailable")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(update_dataset.subprocess, "run", run)
    assert update_dataset.main() == 1
    assert len(calls) == 2
    assert "process unavailable" in capsys.readouterr().err


def test_parent_invokes_real_child_processes_in_order_from_any_directory(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    shutil.copyfile(update_dataset.__file__, project / "update_dataset.py")
    (project / "download_latest.py").write_text(
        "from pathlib import Path\n"
        "Path('order.txt').write_text('download\\n')\n"
        "raise SystemExit(2)\n",
        encoding="utf-8",
    )
    (project / "army_dataset.py").write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "assert sys.argv[1:] == ['process-downloads']\n"
        "with Path('order.txt').open('a') as log:\n"
        "    log.write('import\\n')\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(project / "update_dataset.py")],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert (project / "order.txt").read_text() == "download\nimport\n"
    assert "Download matches failed with exit code 2" in result.stderr
