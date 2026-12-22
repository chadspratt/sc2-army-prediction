from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from army_dataset import (
    Event, Player, Replay, TARGET_TYPES, import_pair, read_replay, read_scouting, reconstruct,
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
