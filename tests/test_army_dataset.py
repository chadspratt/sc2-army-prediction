from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
from zipfile import ZipFile

import pytest

from army_dataset import (
    Event, Player, Replay, TARGET_TYPES, import_pair, process_downloads,
    read_replay, read_scouting, reconstruct,
)


def event(loop, kind, index=1, unit_type=None, controller=None, recycle=1):
    return Event(loop, f"SUnit{kind}Event", (index, recycle), unit_type, controller)


def make_scouting(path, timestamps=(10.0, 20.0)):
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE scouting_protoss (
            id INTEGER PRIMARY KEY, match_id INTEGER, game_timestamp REAL,
            stalker INTEGER, pylon INTEGER
        )""")
        db.executemany("INSERT INTO scouting_protoss VALUES (?, 0, ?, 3, 1)", (
            (index, timestamp) for index, timestamp in enumerate(timestamps, start=1)
        ))
    return path


@pytest.fixture
def pair(tmp_path):
    path = tmp_path / "game.SC2Replay"
    path.write_bytes(b"synthetic replay")
    replay = Replay(
        path, hashlib.sha256(path.read_bytes()).hexdigest(), 75689, "4.10.0.75689",
        500, "Test map", (Player(1, "BotTato", "terran", 0), Player(2, "Enemy", "protoss", 1)),
        (
            event(100, "Born", 1, "stalker", 2),
            event(300, "Init", 2, "stalker", 2),
            event(448, "Done", 2),
        ),
        "test",
    )
    return replay, make_scouting(tmp_path / "scouting.db"), tmp_path / "dataset.db"


def test_snapshots_apply_completion_modes_death_recycle_and_controller_at_exact_loop():
    events = [
        event(0, "Born", 1, "probe", 2),
        event(10, "Born", 2, "siegetank", 2),
        event(20, "Init", 3, "stalker", 2),
        event(30, "Born", 4, "medivac", 2),
        event(40, "Born", 5, "marine", 2),
        event(45, "Born", 6, "broodling", 2),
        event(50, "Done", 3),
        event(60, "TypeChange", 2, "siegetanksieged"),
        event(70, "OwnerChange", 5, controller=1),
        event(80, "Died", 2),
        event(90, "Born", 2, "marine", 2, recycle=2),
        event(100, "OwnerChange", 5, controller=0),
    ]
    snapshots = list(reconstruct(events, [9, 20, 49, 50, 60, 70, 80, 90, 100], 2))
    assert [{unit: count for unit, count in row.items() if count} for row in snapshots] == [
        {},
        {"siegetank": 1},
        {"marine": 1, "medivac": 1, "siegetank": 1},
        {"marine": 1, "medivac": 1, "siegetank": 1, "stalker": 1},
        {"marine": 1, "medivac": 1, "siegetank": 1, "stalker": 1},
        {"medivac": 1, "siegetank": 1, "stalker": 1},
        {"medivac": 1, "stalker": 1},
        {"marine": 1, "medivac": 1, "stalker": 1},
        {"marine": 1, "medivac": 1, "stalker": 1},
    ]
    assert all(set(row) == set(TARGET_TYPES) for row in snapshots)


def test_morphs_count_one_physical_unit_and_exclude_cocoons():
    events = [
        event(0, "Born", unit_type="larva", controller=2),
        event(10, "TypeChange", unit_type="egg"),
        event(20, "TypeChange", unit_type="zergling"),
        event(30, "TypeChange", unit_type="banelingcocoon"),
        event(40, "TypeChange", unit_type="baneling"),
        event(50, "Died"),
    ]
    snapshots = list(reconstruct(events, [0, 10, 20, 30, 40, 50], 2))
    assert [(row["zergling"], row["baneling"]) for row in snapshots] == [
        (0, 0), (0, 0), (1, 0), (0, 0), (0, 1), (0, 0),
    ]


def test_stasis_ward_is_not_counted_as_army():
    events = [event(0, "Born", unit_type="oraclestasistrap", controller=2)]
    snapshot, = reconstruct(events, [0], 2)
    assert not any(snapshot.values())


@pytest.mark.parametrize("events,message", [
    ([event(0, "Done")], "unknown unit"),
    ([event(0, "Born", unit_type="newcombatunit", controller=2)], "Unclassified enemy type"),
    ([event(5, "Born", unit_type="marine", controller=2), event(3, "Died")], "ordered"),
])
def test_bad_tracker_state_is_an_error_not_an_incomplete_label(events, message):
    with pytest.raises(ValueError, match=message):
        list(reconstruct(events, [100], 2))


def test_import_preserves_features_and_provenance_without_clamping_stale_counts(pair):
    replay, scouting, output = pair
    before = scouting.read_bytes()
    summary = import_pair(replay, scouting, output, 1, "5222344")
    assert summary["status"] == "imported"
    assert summary["samples"] == 2
    with sqlite3.connect(output) as db:
        rows = db.execute("""SELECT source_row_id, logged_match_id, game_loop,
            scouted_json, actual_json FROM samples ORDER BY game_loop""").fetchall()
        assert [(row[0], row[1], row[2]) for row in rows] == [(1, 0, 224), (2, 0, 448)]
        assert [json.loads(row[4])["stalker"] for row in rows] == [1, 2]
        assert all(json.loads(row[3]) == {"stalker": 3, "pylon": 1} for row in rows)
        assert all(set(json.loads(row[4])) == set(TARGET_TYPES) for row in rows)
        assert db.execute("SELECT source_match_id, base_build FROM games").fetchone() == (
            "5222344", 75689,
        )
        assert db.execute("""SELECT observer_player_id, enemy_player_id, enemy_race,
            scouting_table FROM perspectives""").fetchone() == (1, 2, "protoss", "scouting_protoss")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert scouting.read_bytes() == before


def test_repeat_import_is_idempotent_but_distinct_games_keep_their_own_samples(pair):
    replay, scouting, output = pair
    import_pair(replay, scouting, output, 1)
    assert import_pair(replay, scouting, output, 1)["status"] == "already_imported"
    another = replace(replay, sha256="another-game")
    assert import_pair(another, scouting, output, 1)["status"] == "imported"
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT COUNT(*) FROM games").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM samples").fetchone() == (4,)


def test_changed_scouting_or_conflicting_match_identity_rolls_back(pair):
    replay, scouting, output = pair
    import_pair(replay, scouting, output, 1)
    with sqlite3.connect(scouting) as db:
        db.execute("UPDATE scouting_protoss SET stalker=4")
    with pytest.raises(ValueError, match="different scouting"):
        import_pair(replay, scouting, output, 1, "123")
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT source_match_id FROM games").fetchone() == (None,)
        assert db.execute("SELECT COUNT(*) FROM samples").fetchone() == (2,)


@pytest.mark.parametrize("timestamp,message", [
    (30, "outside the replay"),
    (-1, "outside the replay"),
    (0.01, "does not align"),
    (float("inf"), "outside the replay"),
    (None, "outside the replay"),
])
def test_invalid_timestamps_are_rejected(tmp_path, timestamp, message):
    scouting = make_scouting(tmp_path / "bad.db", (timestamp,))
    with pytest.raises(ValueError, match=message):
        read_scouting(scouting, "protoss", 500)


def test_duplicate_timestamps_multiple_games_and_wrong_race_are_rejected(pair):
    replay, scouting, output = pair
    with sqlite3.connect(scouting) as db:
        db.execute("UPDATE scouting_protoss SET game_timestamp=10")
    with pytest.raises(ValueError, match="Duplicate scouting timestamp"):
        import_pair(replay, scouting, output, 1)
    with sqlite3.connect(scouting) as db:
        db.execute("UPDATE scouting_protoss SET game_timestamp=20, match_id=99 WHERE id=2")
    with pytest.raises(ValueError, match="multiple match IDs"):
        import_pair(replay, scouting, output, 1)
    with pytest.raises(ValueError, match="no scouting_terran"):
        import_pair(replay, scouting, output, 2)
    assert not output.exists()


@pytest.mark.parametrize("count", [-1, 1.5, None])
def test_invalid_counts_are_rejected(pair, count):
    replay, scouting, output = pair
    with sqlite3.connect(scouting) as db:
        db.execute("UPDATE scouting_protoss SET stalker=?", (count,))
    with pytest.raises(ValueError, match="Negative unit count|Expected an integer"):
        import_pair(replay, scouting, output, 1)
    assert not output.exists()


def test_mixed_race_database_and_output_overwriting_source_are_rejected(pair):
    replay, scouting, output = pair
    with pytest.raises(ValueError, match="must not overwrite"):
        import_pair(replay, scouting, scouting, 1)
    with sqlite3.connect(scouting) as db:
        db.execute("CREATE TABLE scouting_zerg (id INTEGER)")
        db.execute("INSERT INTO scouting_zerg VALUES (1)")
    with pytest.raises(ValueError, match="single-game DB"):
        import_pair(replay, scouting, output, 1)


def test_invalid_tracker_import_does_not_add_a_partial_game(pair):
    replay, scouting, output = pair
    import_pair(replay, scouting, output, 1)
    broken = replace(replay, sha256="broken-game", events=(event(0, "Done"),))
    with pytest.raises(ValueError, match="unknown unit"):
        import_pair(broken, scouting, output, 1)
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT COUNT(*) FROM games").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM samples").fetchone() == (2,)


SAMPLE_DIRECTORY = Path(__file__).resolve().parents[1]
SAMPLE_REPLAY = SAMPLE_DIRECTORY / "5222344_BotTato_TyrP_LeyLinesAIE_v3.SC2Replay"
SAMPLE_SCOUTING = SAMPLE_DIRECTORY / "match_data.db"


@pytest.mark.skipif(
    not SAMPLE_REPLAY.is_file() or not SAMPLE_SCOUTING.is_file(),
    reason="Optional, untracked AI Arena sample pair is not available",
)
def test_real_aiarena_pair_decodes_without_map_cache_and_imports_exact_samples(tmp_path):
    replay = read_replay(SAMPLE_REPLAY)
    assert [(p.player_id, p.name, p.race) for p in replay.players] == [
        (1, "BotTato", "terran"), (2, "TyrP", "protoss"),
    ]
    output = tmp_path / "real.db"
    result = import_pair(replay, SAMPLE_SCOUTING, output, 1)
    assert (result["samples"], result["first_loop"], result["last_loop"]) == (62, 1428, 15096)
    with sqlite3.connect(output) as db:
        final = json.loads(db.execute(
            "SELECT actual_json FROM samples ORDER BY game_loop DESC LIMIT 1"
        ).fetchone()[0])
        assert {unit: count for unit, count in final.items() if count} == {
            "observer": 2, "stalker": 37, "tempest": 10, "warpprism": 1,
        }


def create_download(downloads, match_id, scouting, entries=("match_data.db",)):
    folder = downloads / str(match_id)
    folder.mkdir(parents=True)
    (folder / "replay.SC2Replay").write_bytes(f"replay {match_id}".encode())
    (folder / "match.json").write_text(json.dumps({
        "match_id": match_id, "bot_name": "BotTato", "opponent_name": "Enemy",
        "opponent_race": "protoss", "replay_file": "replay.SC2Replay",
        "logs_file": "BotTato_logs.zip",
    }), encoding="utf-8")
    with ZipFile(folder / "BotTato_logs.zip", "w") as archive:
        for entry in entries:
            archive.write(scouting, entry)
    return folder


def use_synthetic_replays(monkeypatch, replay):
    def read(path):
        return replace(replay, path=path.resolve(), sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    monkeypatch.setattr("army_dataset.read_replay", read)


def test_batch_imports_multiple_matches_and_moves_complete_folders(pair, monkeypatch, tmp_path):
    replay, scouting, output = pair
    use_synthetic_replays(monkeypatch, replay)
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    create_download(downloads, 11, scouting, ("nested/match_data.db",))
    create_download(downloads, 12, scouting)
    (downloads / ".download-state.json").write_text("{}")
    result = process_downloads(downloads, processed, output)
    assert result["errors"] == []
    assert [(item["match_id"], item["samples"]) for item in result["processed"]] == [("11", 2), ("12", 2)]
    assert sorted(path.name for path in downloads.iterdir()) == [".download-state.json"]
    assert (processed / "11" / "replay.SC2Replay").is_file()
    assert (processed / "12" / "BotTato_logs.zip").is_file()
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT COUNT(*) FROM games").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM samples").fetchone() == (4,)
        rows = db.execute("""SELECT games.source_match_id, games.replay_path,
                             perspectives.scouting_path FROM games
                             JOIN perspectives USING (replay_sha256)
                             ORDER BY games.source_match_id""").fetchall()
    assert rows[0] == ("11", str(processed / "11" / "replay.SC2Replay"),
                       f"{processed / '11' / 'BotTato_logs.zip'}!/nested/match_data.db")
    assert Path(rows[0][1]).is_file()
    assert process_downloads(downloads, processed, output) == {"processed": [], "errors": []}


def test_batch_reports_bad_archive_and_continues_other_matches(pair, monkeypatch, tmp_path):
    replay, scouting, output = pair
    use_synthetic_replays(monkeypatch, replay)
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    bad = create_download(downloads, 11, scouting, ("a/match_data.db", "b/match_data.db"))
    create_download(downloads, 12, scouting)
    result = process_downloads(downloads, processed, output)
    assert [item["match_id"] for item in result["processed"]] == ["12"]
    assert result["errors"][0]["match_id"] == "11"
    assert "exactly one" in result["errors"][0]["error"]
    assert bad.exists()
    assert not (processed / "11").exists()
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT source_match_id FROM games").fetchall() == [("12",)]


def test_batch_reports_truncated_replay_and_continues(pair, monkeypatch, tmp_path):
    replay, scouting, output = pair
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    bad = create_download(downloads, 11, scouting)
    (bad / "replay.SC2Replay").write_bytes(b"MPQ\x1b")
    create_download(downloads, 12, scouting)
    def read(path):
        if path.parent.name == "11":
            return read_replay(path)
        return replace(replay, path=path.resolve())
    monkeypatch.setattr("army_dataset.read_replay", read)
    result = process_downloads(downloads, processed, output)
    assert "Cannot decode replay" in result["errors"][0]["error"]
    assert [item["match_id"] for item in result["processed"]] == ["12"]
    assert bad.exists()


@pytest.mark.parametrize("entries,message", [
    (("other.db",), "exactly one"),
    (("match_data.db", "match_data.db-wal"), "nonempty WAL"),
])
def test_batch_rejects_missing_db_or_uncheckpointed_wal(pair, monkeypatch, tmp_path, entries, message):
    replay, scouting, output = pair
    use_synthetic_replays(monkeypatch, replay)
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    folder = create_download(downloads, 11, scouting, entries)
    result = process_downloads(downloads, processed, output)
    assert message in result["errors"][0]["error"]
    assert folder.is_dir()
    assert not output.exists()


def test_batch_extracts_db_without_writing_other_zip_paths(pair, monkeypatch, tmp_path):
    replay, scouting, output = pair
    use_synthetic_replays(monkeypatch, replay)
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    folder = create_download(downloads, 11, scouting, ("../../match_data.db",))
    with ZipFile(folder / "BotTato_logs.zip", "a") as archive:
        archive.writestr("../../escaped.txt", "do not extract")
    result = process_downloads(downloads, processed, output)
    assert result["errors"] == []
    assert not (tmp_path / "escaped.txt").exists()
    assert (processed / "11").exists()


def test_batch_rejects_mismatched_metadata_and_processed_collision(pair, monkeypatch, tmp_path):
    replay, scouting, output = pair
    use_synthetic_replays(monkeypatch, replay)
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    bad = create_download(downloads, 11, scouting)
    metadata = json.loads((bad / "match.json").read_text())
    metadata["opponent_name"] = "Not the replay opponent"
    (bad / "match.json").write_text(json.dumps(metadata))
    create_download(downloads, 12, scouting)
    (processed / "12").mkdir(parents=True)
    result = process_downloads(downloads, processed, output)
    assert len(result["errors"]) == 2
    assert "opponent does not match" in result["errors"][0]["error"]
    assert "already exists" in result["errors"][1]["error"]
    assert (downloads / "11").exists() and (downloads / "12").exists()
    assert not output.exists()


def test_move_failure_leaves_imported_data_and_source_for_idempotent_retry(pair, monkeypatch, tmp_path):
    replay, scouting, output = pair
    use_synthetic_replays(monkeypatch, replay)
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    folder = create_download(downloads, 11, scouting)
    original_rename = Path.rename

    def fail_rename(path, target):
        if path == folder:
            raise OSError("move failed")
        return original_rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_rename)
    first = process_downloads(downloads, processed, output)
    assert "move failed" in first["errors"][0]["error"]
    assert folder.is_dir()
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT COUNT(*) FROM samples").fetchone() == (2,)
    monkeypatch.setattr(Path, "rename", original_rename)
    second = process_downloads(downloads, processed, output)
    assert second["processed"][0]["status"] == "already_imported"
    assert (processed / "11").is_dir() and not folder.exists()
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT COUNT(*) FROM samples").fetchone() == (2,)


def test_existing_manual_import_updates_provenance_after_batch_move(pair, monkeypatch, tmp_path):
    replay, scouting, output = pair
    use_synthetic_replays(monkeypatch, replay)
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    folder = create_download(downloads, 11, scouting)
    downloaded_replay = replace(
        replay, path=folder / "replay.SC2Replay",
        sha256=hashlib.sha256((folder / "replay.SC2Replay").read_bytes()).hexdigest(),
    )
    import_pair(downloaded_replay, scouting, output, 1, "11")
    result = process_downloads(downloads, processed, output)
    assert result["processed"][0]["status"] == "already_imported"
    with sqlite3.connect(output) as db:
        replay_path, scouting_path = db.execute(
            "SELECT replay_path, scouting_path FROM games JOIN perspectives USING (replay_sha256)"
        ).fetchone()
    assert replay_path == str(processed / "11" / "replay.SC2Replay")
    assert scouting_path == f"{processed / '11' / 'BotTato_logs.zip'}!/match_data.db"


def test_batch_rejects_overlapping_directories(tmp_path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    with pytest.raises(ValueError, match="must not overlap"):
        process_downloads(downloads, downloads / "processed", tmp_path / "output.db")


def test_batch_does_not_move_directory_containing_dataset(pair, monkeypatch, tmp_path):
    replay, scouting, _ = pair
    use_synthetic_replays(monkeypatch, replay)
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    folder = create_download(downloads, 11, scouting)
    result = process_downloads(downloads, processed, folder / "training.sqlite3")
    assert "must not be inside a match directory" in result["errors"][0]["error"]
    assert folder.is_dir()
