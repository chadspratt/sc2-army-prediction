"""Pair BotTato scouting snapshots with replay tracker state, without running SC2."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
from importlib.metadata import version
from importlib.util import module_from_spec, spec_from_file_location
import json
import math
from pathlib import Path
from pathlib import PurePosixPath
import re
import shutil
import sqlite3
import struct
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import Iterable, Iterator
from zipfile import BadZipFile, ZipFile

from fs_retry import rename_with_retry


SCHEMA_VERSION = 1
IMPORTER_VERSION = "0.1.0"
LOOPS_PER_SECOND = 22.4
TARGETS_BY_RACE = {
    "terran": (
        "marine reaper marauder ghost hellion widowmine cyclone siegetank thor "
        "vikingfighter medivac liberator raven banshee battlecruiser"
    ).split(),
    "protoss": (
        "zealot stalker sentry adept hightemplar darktemplar archon observer warpprism "
        "immortal colossus disruptor phoenix voidray oracle tempest carrier mothership"
    ).split(),
    "zerg": (
        "overlord overlordtransport overseer queen zergling baneling roach ravager "
        "hydralisk lurkermp mutalisk corruptor swarmhostmp infestor viper ultralisk broodlord"
    ).split(),
}
TARGET_TYPES = tuple(sorted(unit for units in TARGETS_BY_RACE.values() for unit in units))
ALIASES = {
    "helliontank": "hellion",
    "siegetanksieged": "siegetank",
    "widowmineburrowed": "widowmine",
    "thorap": "thor",
    "vikingassault": "vikingfighter",
    "liberatorag": "liberator",
    "observersiegemode": "observer",
    "warpprismphasing": "warpprism",
    "overseersiegemode": "overseer",
    "lurker": "lurkermp",
    "lurkerburrowed": "lurkermp",
    "lurkermpburrowed": "lurkermp",
    "swarmhost": "swarmhostmp",
    "swarmhostburrowedmp": "swarmhostmp",
    **{f"{unit}burrowed": unit for unit in (
        "queen zergling baneling roach ravager hydralisk infestor ultralisk"
    ).split()},
}
NON_ARMY_TYPES = set((
    "scv mule probe drone droneburrowed larva egg "
    "commandcenter commandcenterflying orbitalcommand orbitalcommandflying planetaryfortress "
    "supplydepot supplydepotlowered supplydepotdrop refinery refineryrich "
    "barracks barracksflying factory factoryflying starport starportflying "
    "ghostacademy engineeringbay armory fusioncore bunker missileturret sensortower "
    "techlab reactor barracksreactor barrackstechlab factoryreactor factorytechlab "
    "starportreactor starporttechlab "
    "pylon nexus assimilator assimilatorrich gateway warpgate forge cyberneticscore "
    "roboticsfacility stargate twilightcouncil roboticsbay fleetbeacon templararchive "
    "darkshrine photoncannon shieldbattery "
    "hatchery lair hive extractor extractorrich spawningpool roachwarren hydraliskden "
    "banelingnest infestationpit spire greaterspire lurkerdenmp ultraliskcavern "
    "nydusnetwork evolutionchamber spinecrawler spinecrawleruprooted sporecrawler "
    "sporecrawleruprooted nyduscanal creeptumor creeptumorburrowed creeptumorqueen "
    "banelingcocoon ravagercocoon lurkermpegg broodlordcocoon overlordcocoon "
    "transportoverlordcocoon "
    "adeptphaseshift disruptorphased interceptor broodling locustmp locustmpflying "
    "infestorterran infestorterranburrowed infestorterranegg "
    "changeling changelingzealot changelingmarine changelingmarineshield "
    "changelingzergling changelingzerglingwings autoturret pointdefensedrone "
    "kd8charge parasiticbombdummy forcefield oraclestasistrap "
    "beaconarmy beacondefend beaconattack beaconharass beaconidle beaconauto "
    "beacondetect beaconscout beaconclaim beaconexpand beaconrally beaconcustom1 "
    "beaconcustom2 beaconcustom3 beaconcustom4"
).split())
LIFECYCLE_EVENTS = {
    "SUnitBornEvent", "SUnitInitEvent", "SUnitDoneEvent", "SUnitDiedEvent",
    "SUnitTypeChangeEvent", "SUnitOwnerChangeEvent",
}


@dataclass(frozen=True)
class Player:
    player_id: int
    name: str
    race: str
    team: int


@dataclass(frozen=True)
class Event:
    loop: int
    kind: str
    tag: tuple[int, int]
    unit_type: str | None = None
    controller: int | None = None


@dataclass(frozen=True)
class Replay:
    path: Path
    sha256: str
    base_build: int
    release: str
    duration_loops: int
    map_name: str
    players: tuple[Player, ...]
    events: tuple[Event, ...]
    decoder_version: str


@dataclass(frozen=True)
class ScoutingSample:
    row_id: int
    logged_match_id: int
    timestamp: float
    loop: int
    counts: dict[str, int]


@dataclass
class UnitState:
    unit_type: str
    controller: int
    completed: bool


def _integer(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"Expected an integer, got {value!r}")
    return value


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, str):
        return value
    raise ValueError(f"Expected text, got {value!r}")


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _protocol(build: int) -> ModuleType:
    import s2protocol

    # s2protocol.versions imports the removed 'imp' module on Python 3.12+.
    path = Path(s2protocol.__file__).parent / "versions" / f"protocol{build}.py"
    if not path.is_file():
        raise ValueError(f"Unsupported SC2 base build {build}; update s2protocol")
    spec = spec_from_file_location(f"army_protocol_{build}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load protocol for SC2 base build {build}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_replay(path: Path) -> Replay:
    import mpyq

    path = path.resolve(strict=True)
    with path.open("rb") as stream:
        archive = mpyq.MPQArchive(stream)
        header = _protocol(15405).decode_replay_header(
            archive.header["user_data_header"]["content"]
        )
        build = header["m_version"]["m_baseBuild"]
        protocol = _protocol(build)
        details_data = archive.read_file("replay.details")
        tracker_data = archive.read_file("replay.tracker.events")
        if not details_data or not tracker_data:
            raise ValueError("Replay must contain details and tracker events")
        details = protocol.decode_replay_details(details_data)
        raw_events = list(protocol.decode_replay_tracker_events(tracker_data))

    if details["m_gameSpeed"] != 4:
        raise ValueError("Only Faster-speed replays match BotAI.time's 22.4 loops/second")
    player_details = details["m_playerList"]
    if len(player_details) != 2 or any(p["m_observe"] != 0 for p in player_details):
        raise ValueError("Only standard 1v1 replays without observer slots are supported")
    players = tuple(Player(
        index, _text(player["m_name"]), _text(player["m_race"]).lower(),
        player["m_teamId"],
    ) for index, player in enumerate(player_details, start=1))
    if players[0].team == players[1].team or any(p.race not in TARGETS_BY_RACE for p in players):
        raise ValueError("Expected opposing players with resolved Terran/Protoss/Zerg races")
    setups = [e for e in raw_events if e["_event"].endswith(".SPlayerSetupEvent")]
    if (
        {e["m_playerId"] for e in setups} != {1, 2}
        or any(e["m_slotId"] != e["m_playerId"] - 1 for e in setups)
    ):
        raise ValueError("Unsupported player-slot mapping; cannot safely select the enemy")

    events = []
    for raw in raw_events:
        kind = raw["_event"].rsplit(".", 1)[-1]
        if kind not in LIFECYCLE_EVENTS:
            continue
        events.append(Event(
            _integer(raw["_gameloop"]), kind,
            (_integer(raw["m_unitTagIndex"]), _integer(raw["m_unitTagRecycle"])),
            _text(raw["m_unitTypeName"]).lower() if "m_unitTypeName" in raw else None,
            _integer(raw["m_controlPlayerId"]) if "m_controlPlayerId" in raw else None,
        ))
    if not events:
        raise ValueError("Replay contains no unit lifecycle events")
    release = ".".join(str(header["m_version"][f"m_{key}"]) for key in (
        "major", "minor", "revision", "build",
    ))
    return Replay(
        path, _sha256(path), build, release, header["m_elapsedGameLoops"],
        _text(details["m_title"]), players, tuple(events), version("s2protocol"),
    )


def read_scouting(path: Path, enemy_race: str, duration_loops: int) -> list[ScoutingSample]:
    path = path.resolve(strict=True)
    wal = path.with_name(path.name + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("Scouting DB has a WAL file; close/checkpoint it before importing")
    table = f"scouting_{enemy_race}"
    if enemy_race not in TARGETS_BY_RACE:
        raise ValueError(f"Unsupported enemy race {enemy_race!r}")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if table not in tables:
            raise ValueError(f"Scouting DB has no {table} table")
        for race in TARGETS_BY_RACE:
            other = f"scouting_{race}"
            if other != table and other in tables and db.execute(
                f'SELECT 1 FROM "{other}" LIMIT 1'
            ).fetchone():
                raise ValueError(f"DB also contains {other} rows; supply a single-game DB")
        columns = [row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]
        required = {"id", "match_id", "game_timestamp"}
        features = [column for column in columns if column not in required]
        if not required.issubset(columns) or not features or any(
            not re.fullmatch(r"[a-z][a-z0-9_]*", column) for column in features
        ):
            raise ValueError(f"Invalid scouting schema for {table}")
        rows = db.execute(f'SELECT * FROM "{table}" ORDER BY game_timestamp, id').fetchall()
    if not rows:
        raise ValueError(f"{table} has no samples")
    if len({row["match_id"] for row in rows}) != 1:
        raise ValueError("Scouting table contains multiple match IDs")

    samples = []
    seen_loops: set[int] = set()
    seen_ids: set[int] = set()
    for row in rows:
        timestamp = row["game_timestamp"]
        if (
            not isinstance(timestamp, (int, float))
            or not math.isfinite(timestamp)
            or not 0 <= timestamp <= duration_loops / LOOPS_PER_SECOND
        ):
            raise ValueError(f"Scouting timestamp {timestamp!r} is outside the replay")
        raw_loop = timestamp * LOOPS_PER_SECOND
        loop = round(raw_loop)
        if abs(raw_loop - loop) > 0.00001:
            raise ValueError(f"Timestamp {timestamp} does not align to a game loop")
        row_id = _integer(row["id"])
        if loop in seen_loops or row_id in seen_ids:
            raise ValueError("Duplicate scouting timestamp/row ID; DB may contain several games")
        counts = {column: _integer(row[column]) for column in features}
        if any(count < 0 for count in counts.values()):
            raise ValueError(f"Negative unit count in scouting row {row_id}")
        samples.append(ScoutingSample(
            row_id, _integer(row["match_id"]), float(timestamp), loop, counts,
        ))
        seen_loops.add(loop)
        seen_ids.add(row_id)
    return samples


def reconstruct(
    events: Iterable[Event], loops: Iterable[int], enemy_player_id: int,
) -> Iterator[dict[str, int]]:
    """Yield state after all events at each requested loop, never using future state."""
    units: dict[tuple[int, int], UnitState] = {}
    pending = iter(events)
    event = next(pending, None)
    previous_event_loop = -1
    previous_sample_loop = -1
    for loop in loops:
        if loop < previous_sample_loop:
            raise ValueError("Sample loops must be ordered")
        while event is not None and event.loop <= loop:
            if event.loop < previous_event_loop:
                raise ValueError("Tracker events must be ordered")
            previous_event_loop = event.loop
            kind = event.kind
            if kind in {"SUnitBornEvent", "SUnitInitEvent"}:
                if event.tag in units or event.unit_type is None or event.controller is None:
                    raise ValueError(f"Invalid birth/init event at loop {event.loop}")
                units[event.tag] = UnitState(
                    event.unit_type, event.controller, kind == "SUnitBornEvent",
                )
            elif kind in LIFECYCLE_EVENTS:
                if event.tag not in units:
                    raise ValueError(f"{kind} for unknown unit {event.tag} at loop {event.loop}")
                unit = units[event.tag]
                if kind == "SUnitDiedEvent":
                    del units[event.tag]
                elif kind == "SUnitDoneEvent":
                    unit.completed = True
                elif kind == "SUnitOwnerChangeEvent":
                    if event.controller is None:
                        raise ValueError("Ownership change is missing controller")
                    unit.controller = event.controller
                elif kind == "SUnitTypeChangeEvent":
                    if event.unit_type is None:
                        raise ValueError("Type change is missing unit type")
                    unit.unit_type = event.unit_type
            event = next(pending, None)

        counts = dict.fromkeys(TARGET_TYPES, 0)
        for unit in units.values():
            if unit.controller != enemy_player_id:
                continue
            canonical = ALIASES.get(unit.unit_type, unit.unit_type)
            if canonical not in counts and canonical not in NON_ARMY_TYPES:
                raise ValueError(f"Unclassified enemy type {unit.unit_type!r} at loop {loop}")
            if unit.completed and canonical in counts:
                counts[canonical] += 1
        yield counts
        previous_sample_loop = loop


DDL = (
    """CREATE TABLE dataset_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE games (
        replay_sha256 TEXT PRIMARY KEY, replay_path TEXT NOT NULL,
        source_match_id TEXT, base_build INTEGER NOT NULL, release TEXT NOT NULL,
        duration_loops INTEGER NOT NULL, map_name TEXT NOT NULL,
        players_json TEXT NOT NULL, decoder_version TEXT NOT NULL
    )""",
    """CREATE TABLE perspectives (
        replay_sha256 TEXT NOT NULL REFERENCES games(replay_sha256),
        observer_player_id INTEGER NOT NULL, enemy_player_id INTEGER NOT NULL,
        enemy_race TEXT NOT NULL, scouting_sha256 TEXT NOT NULL,
        scouting_path TEXT NOT NULL, scouting_table TEXT NOT NULL,
        feature_columns_json TEXT NOT NULL, importer_version TEXT NOT NULL,
        imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (replay_sha256, observer_player_id)
    )""",
    """CREATE TABLE samples (
        id INTEGER PRIMARY KEY,
        replay_sha256 TEXT NOT NULL, observer_player_id INTEGER NOT NULL,
        source_row_id INTEGER NOT NULL, logged_match_id INTEGER NOT NULL,
        game_timestamp REAL NOT NULL, game_loop INTEGER NOT NULL,
        scouted_json TEXT NOT NULL, actual_json TEXT NOT NULL,
        FOREIGN KEY (replay_sha256, observer_player_id)
            REFERENCES perspectives(replay_sha256, observer_player_id),
        UNIQUE (replay_sha256, observer_player_id, game_loop)
    )""",
)


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def import_pair(
    replay: Replay, scouting_path: Path, output: Path, observer_player_id: int,
    source_match_id: str | None = None,
    *, replay_source: Path | None = None, scouting_source: str | None = None,
) -> dict[str, object]:
    scouting_path = scouting_path.resolve(strict=True)
    output = output.resolve()
    if output in {scouting_path, replay.path.resolve()}:
        raise ValueError("Output must not overwrite either input")
    if observer_player_id not in {p.player_id for p in replay.players}:
        raise ValueError(f"Observer player {observer_player_id} is not in the replay")
    enemy, = [p for p in replay.players if p.player_id != observer_player_id]
    samples = read_scouting(scouting_path, enemy.race, replay.duration_loops)
    labels = list(reconstruct(replay.events, (s.loop for s in samples), enemy.player_id))
    scouting_sha = _sha256(scouting_path)
    with closing(sqlite3.connect(output)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            schema_version = db.execute("PRAGMA user_version").fetchone()[0]
            if schema_version == 0:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                    raise ValueError("Output is not an army dataset database")
                for statement in DDL:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                db.execute("INSERT INTO dataset_metadata VALUES ('target_types', ?)", (
                    _json(TARGET_TYPES),
                ))
            elif schema_version != SCHEMA_VERSION:
                raise ValueError(f"Unsupported dataset schema version {schema_version}")
            catalog = db.execute(
                "SELECT value FROM dataset_metadata WHERE key='target_types'"
            ).fetchone()
            if catalog is None or catalog[0] != _json(TARGET_TYPES):
                raise ValueError("Output has a different target-unit catalog")
            existing_game = db.execute(
                "SELECT source_match_id FROM games WHERE replay_sha256=?", (replay.sha256,),
            ).fetchone()
            if existing_game and source_match_id is not None:
                if existing_game[0] not in {None, source_match_id}:
                    raise ValueError("Replay already has a different source match ID")
                db.execute("UPDATE games SET source_match_id=? WHERE replay_sha256=?", (
                    source_match_id, replay.sha256,
                ))
            existing = db.execute(
                """SELECT scouting_sha256 FROM perspectives
                WHERE replay_sha256=? AND observer_player_id=?""",
                (replay.sha256, observer_player_id),
            ).fetchone()
            if existing and existing[0] != scouting_sha:
                raise ValueError("This perspective already has different scouting data")
            if existing and replay_source is not None:
                db.execute("UPDATE games SET replay_path=? WHERE replay_sha256=?", (
                    str(replay_source), replay.sha256,
                ))
            if existing and scouting_source is not None:
                db.execute("""UPDATE perspectives SET scouting_path=?
                    WHERE replay_sha256=? AND observer_player_id=?""", (
                    scouting_source, replay.sha256, observer_player_id,
                ))
            if not existing:
                db.execute("INSERT OR IGNORE INTO games VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                    replay.sha256, str(replay_source or replay.path), source_match_id, replay.base_build,
                    replay.release, replay.duration_loops, replay.map_name,
                    _json([asdict(p) for p in replay.players]), replay.decoder_version,
                ))
                db.execute("""INSERT INTO perspectives (
                    replay_sha256, observer_player_id, enemy_player_id, enemy_race,
                    scouting_sha256, scouting_path, scouting_table,
                    feature_columns_json, importer_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                    replay.sha256, observer_player_id, enemy.player_id, enemy.race,
                    scouting_sha, scouting_source or str(scouting_path), f"scouting_{enemy.race}",
                    _json(sorted(samples[0].counts)), IMPORTER_VERSION,
                ))
                db.executemany("""INSERT INTO samples (
                    replay_sha256, observer_player_id, source_row_id, logged_match_id,
                    game_timestamp, game_loop, scouted_json, actual_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (
                    (replay.sha256, observer_player_id, sample.row_id, sample.logged_match_id,
                     sample.timestamp, sample.loop, _json(sample.counts), _json(actual))
                    for sample, actual in zip(samples, labels, strict=True)
                ))
    return {
        "status": "already_imported" if existing else "imported",
        "samples": len(samples), "enemy": asdict(enemy), "output": str(output),
        "first_loop": samples[0].loop, "last_loop": samples[-1].loop,
        "pairing": "user-supplied; race and timestamp range validated, not match identity",
    }


def _process_download(folder: Path, processed: Path, output: Path) -> dict[str, object]:
    from s2protocol.decoders import CorruptedError, TruncatedError

    if folder.is_symlink():
        raise ValueError(f"Match directory must not be a symlink: {folder}")
    destination = processed / folder.name
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"Processed destination already exists: {destination}")
    if output.is_relative_to(folder) or output.is_relative_to(destination):
        raise ValueError("Dataset must not be inside a match directory")

    metadata = json.loads((folder / "match.json").read_text(encoding="utf-8"))
    if not isinstance(metadata, dict):
        raise ValueError("Match metadata must be a JSON object")
    if (
        _integer(metadata.get("match_id")) != int(folder.name)
        or metadata.get("bot_name") != "BotTato"
        or metadata.get("opponent_race") != "protoss"
        or metadata.get("replay_file") != "replay.SC2Replay"
        or metadata.get("logs_file") != "BotTato_logs.zip"
    ):
        raise ValueError("Match metadata does not match the downloaded Protoss game")
    try:
        replay = read_replay(folder / "replay.SC2Replay")
    except (AttributeError, struct.error, CorruptedError, TruncatedError) as error:
        raise ValueError(f"Cannot decode replay: {error}") from error
    observers = [player for player in replay.players if player.name == metadata["bot_name"]]
    if len(observers) != 1:
        raise ValueError("Replay does not contain exactly one BotTato player")
    observer = observers[0]
    enemies = [player for player in replay.players if player.player_id != observer.player_id]
    if len(enemies) != 1 or enemies[0].race != "protoss" or enemies[0].name != metadata.get("opponent_name"):
        raise ValueError("Replay opponent does not match the Protoss match metadata")

    archive_path = folder / "BotTato_logs.zip"
    with ZipFile(archive_path) as archive, TemporaryDirectory(prefix="army-scouting-") as temp:
        entries = [
            entry for entry in archive.infolist()
            if not entry.is_dir()
            and PurePosixPath(entry.filename.replace("\\", "/")).name.lower() == "match_data.db"
        ]
        if len(entries) != 1:
            raise ValueError(f"Expected exactly one match_data.db in logs, found {len(entries)}")
        entry = entries[0]
        if entry.flag_bits & 1:
            raise ValueError("Encrypted scouting databases are not supported")
        wal_name = entry.filename + "-wal"
        if any(item.filename == wal_name and item.file_size for item in archive.infolist()):
            raise ValueError("Scouting DB has a nonempty WAL in the log archive")
        scouting = Path(temp) / "match_data.db"
        with archive.open(entry) as source, scouting.open("xb") as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
        result = import_pair(
            replay, scouting, output, observer.player_id, folder.name,
            replay_source=destination / "replay.SC2Replay",
            scouting_source=f"{destination / 'BotTato_logs.zip'}!/{entry.filename}",
        )
    processed.mkdir(parents=True, exist_ok=True)
    rename_with_retry(folder, destination)
    return {"match_id": folder.name, "status": result["status"], "samples": result["samples"],
            "processed_path": str(destination)}


def process_downloads(downloads: Path, processed: Path, output: Path) -> dict[str, object]:
    downloads = downloads.resolve(strict=True)
    processed = processed.resolve()
    output = output.resolve()
    if not downloads.is_dir():
        raise ValueError(f"Downloads path is not a directory: {downloads}")
    if downloads == processed or downloads.is_relative_to(processed) or processed.is_relative_to(downloads):
        raise ValueError("Downloads and processed directories must not overlap")
    results = []
    errors = []
    for folder in sorted(downloads.iterdir(), key=lambda path: path.name):
        if not folder.name.isdecimal() or not (folder.is_dir() or folder.is_symlink()):
            continue
        try:
            results.append(_process_download(folder, processed, output))
        except (ValueError, OSError, sqlite3.Error, ImportError, BadZipFile, NotImplementedError) as error:
            errors.append({"match_id": folder.name, "error": str(error)})
    return {"processed": results, "errors": errors}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect", help="Show replay players and build")
    inspect.add_argument("--replay", type=Path, required=True)
    ingest = commands.add_parser("import", help="Import one replay and its scouting DB")
    ingest.add_argument("--replay", type=Path, required=True)
    ingest.add_argument("--scouting-db", type=Path, required=True)
    ingest.add_argument("--output", type=Path, required=True)
    ingest.add_argument("--observer-player-id", type=int, required=True,
                        help="Replay player ID of the bot that wrote the scouting DB")
    ingest.add_argument("--source-match-id", help="Optional AI Arena match ID for provenance")
    batch = commands.add_parser("process-downloads", help="Import downloaded matches and archive their folders")
    batch.add_argument("--downloads", type=Path, default=Path("downloads"))
    batch.add_argument("--processed", type=Path, default=Path("processed"))
    batch.add_argument("--output", type=Path, default=Path("training.sqlite3"))
    args = parser.parse_args()
    try:
        if args.command == "process-downloads":
            result = process_downloads(args.downloads, args.processed, args.output)
        elif args.command == "inspect":
            replay = read_replay(args.replay)
            result = {
                "players": [asdict(p) for p in replay.players], "release": replay.release,
                "duration_seconds": replay.duration_loops / LOOPS_PER_SECOND,
                "duration_loops": replay.duration_loops, "map_name": replay.map_name,
                "replay_sha256": replay.sha256,
                "lifecycle_events": dict(Counter(e.kind for e in replay.events)),
            }
        else:
            replay = read_replay(args.replay)
            result = import_pair(
                replay, args.scouting_db, args.output, args.observer_player_id,
                args.source_match_id,
            )
    except (ValueError, OSError, sqlite3.Error, ImportError) as error:
        parser.exit(2, f"army-dataset: {error}\n")
    print(json.dumps(result, indent=2))
    if args.command == "process-downloads" and result["errors"]:
        parser.exit(2)


if __name__ == "__main__":
    main()
