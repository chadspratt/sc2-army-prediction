# SC2 Army Prediction

Offline phase of the scouting-to-army prediction pipeline. This project is
independent of BotTato's runtime dependencies and does not change bot behavior.
No StarCraft II installation, GPU, database server, or API credentials are needed.

## Current scope: Protoss

Train a separate model for each enemy race, starting with **Protoss only**.
The current milestone is building and validating the Protoss training dataset;
model training and inference are not implemented yet. Terran and Zerg models
are deferred.

The replay importer retains its shared cross-race catalog and lifecycle handling
so existing datasets remain compatible. That is a storage detail, not a plan to
train one combined model. The first training pipeline will select perspectives
with `enemy_race = 'protoss'` and save a Protoss-specific feature/target catalog.

## Setup and sample import

Replays, input databases, generated datasets, and the virtual environment stay
local and are not included in the repository. Place a matching replay/database
pair in this directory to use the example commands below. The real-sample test
is skipped when that optional pair is absent; the synthetic tests still run.

From this directory in PowerShell:

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -e '.[test]'

& .\.venv\Scripts\python.exe -m army_dataset inspect `
    --replay .\5222344_BotTato_TyrP_LeyLinesAIE_v3.SC2Replay

& .\.venv\Scripts\python.exe -m army_dataset import `
    --replay .\5222344_BotTato_TyrP_LeyLinesAIE_v3.SC2Replay `
    --scouting-db .\match_data.db `
    --observer-player-id 1 `
    --source-match-id 5222344 `
    --output .\training.sqlite3

& .\.venv\Scripts\python.exe -m pytest
```

`--observer-player-id` identifies the bot that **wrote the scouting database**,
not the enemy. Use `inspect` to identify players before importing. In this sample,
player 1 is BotTato (Terran) and player 2 is TyrP (Protoss).
`--source-match-id` is optional provenance; the sample value comes from its
filename, not an authenticated API lookup.

Import further pairs into the same output database. Repeat imports of identical
replay/scouting content and perspective do not duplicate samples. A different
scouting database for an already imported perspective is an error, not a silent
replacement. Use a new output database to rebuild corrected data.

Inputs are read-only. Output cannot be either input file. Errors exit nonzero and
do not commit partial games. The output parent directory must already exist.
Generated databases and sample replays are ignored by this project's gitignore.

## Label definition and alignment

Each sample contains two separate dictionaries:

- **Features:** all unit-count columns exactly as logged in `scouting_{race}`,
  including structures, missing observations represented by the source's zeros,
  and any stale remembered counts. No features are filled from replay truth.
- **Labels:** a dense, fixed catalog of current **completed army and support
  units**, including transports, detectors, queens, and overlords. Workers,
  structures, larvae, eggs, cocoons, and named temporary summons/projectiles are
  excluded. Types absent at that moment have explicit zero counts.

Labels use lower-case SC2 type names. Modes of the same physical unit are
combined: e.g. sieged tank -> `siegetank`, assault viking -> `vikingfighter`,
hellbat -> `hellion`, phasing prism -> `warpprism`, burrowed lurker -> `lurkermp`.
Features are **not** rewritten, so their original schema is preserved. Training
and eventual inference must use the same explicit feature preprocessing.
The output catalog spans all three races so ownership changes can include
captured units without changing shape.

Tracker events are replayed in order, keyed by unit index **and recycle ID**.
Birth creates a completed unit; init/done handles warp-ins and other unfinished
units; type changes handle morphs and modes; deaths remove units. Counts use
current controlling player, including ownership changes, and include units in
transports because loading is not a death event. No final replay unit objects or
future state are used.

BotAI logs `game_loop / 22.4`. The importer recovers that integer loop, tolerating
only floating-point roundoff, then applies all tracker events **at or before**
it. Do not join against a replay parser's rounded `second` field: it can use the
older 16-loop clock. Only Faster-speed standard 1v1 replays with the supported
player-slot mapping are accepted. Missing decoder builds fail explicitly.

Blizzard's `s2protocol` reads the sample without requiring map-cache handles.
The installed protocol modules are loaded with `importlib` because its legacy
`versions` loader imports `imp`, removed in Python 3.12. Dependencies are not
patched, and no approximate protocol-version fallback is used.

## Database layout

- `games`: replay SHA-256 identity, original path, optional source match ID,
  release/build, map, players, duration, decoder version.
- `perspectives`: source scouting SHA-256/path/table, observer/enemy IDs, race,
  ordered feature-column catalog, importer version, import timestamp.
- `samples`: source row/match IDs, exact game loop, original timestamp,
  `scouted_json`, and `actual_json`.
- `dataset_metadata`: fixed target catalog; SQLite `user_version` tracks schema.

Sample identity is `(replay_sha256, observer_player_id, game_loop)`. A logged
`match_id=0` is preserved for audit but is never used as global identity. JSON
objects use sorted keys; construct model vectors by an explicit saved catalog,
not incidental dictionary iteration order.

SQLite can query counts directly:

```sql
SELECT g.source_match_id, s.game_timestamp,
       json_extract(s.scouted_json, '$.stalker') AS scouted_stalkers,
       json_extract(s.actual_json, '$.stalker') AS actual_stalkers
FROM samples AS s
JOIN games AS g USING (replay_sha256)
ORDER BY g.replay_sha256, s.game_loop;
```

Keep the original replay and log archive as immutable source data. SQLite is
enough for the initial single-writer dataset; consider MariaDB only when shared
access or concurrent ingestion justifies it.

## Important limits of the current data

- Pairing is supplied by the caller. Race, timestamps, row uniqueness, counts,
  and schemas are validated, but these checks **cannot prove** that a log and
  replay are from the same match. Automated downloads should provide this link.
- Supply a **single-game** scouting database. Multiple populated race tables,
  multiple match IDs, duplicate timestamps, and timestamps beyond the replay
  are rejected. Mixed same-race games with indistinguishable metadata cannot
  always be detected; the collector must preserve per-match files.
- The bot currently logs visible plus recently remembered units, excludes
  workers in its counting helper, and skips empty observations. Existing worker
  zeros do not mean the enemy has no workers. Empty frames cannot be recovered
  from these logs and are not synthesized. This creates sampling bias.
- Remembered scouted counts can exceed the current living count. Labels are
  **not** clamped to observations. Later inference must not treat remembered
  observations as hard lower bounds.
- Hallucinations can share ordinary unit type names; tracker types alone do not
  reliably distinguish them. Those labels can include hallucinated units.
  Exact exclusion requires further replay/engine validation; the supplied sample
  has not been engine-verified for hallucinations.
- Unknown enemy-owned unit types fail rather than silently disappear from
  labels. Extend the explicit target/alias/exclusion catalog and version the
  dataset before supporting other mods or new types. Validate morph behavior
  against more Zerg replays before treating those labels as production-ready.
- Paths and hashes are audit information, not cryptographic proof that a source
  was produced by the claimed bot.

## Next phases

1. **Validate more Protoss games:** manually inspect a few replay times and add
   more Protoss pairs, especially warp-ins, archon merges, loaded units, and
   hallucinations. Defer Terran and Zerg model work.
   Add match metadata and zero-observation logging in a separate bot change.
2. **Collector:** authenticate via an environment variable, never a committed
   token. AI Arena's public source exposes `/api/matches/` with a `bot` filter,
   `/api/results/`, and
   `/api/match-participations/{id}/match-log/` with download permission checks.
   Verify deployed response fields and replay URLs using authorized access
   before implementation; an unauthenticated request returned HTTP 403 here.
   Follow pagination, retain a per-match download/import manifest, retry delayed
   logs/results, download atomically, and extract only the intended SQLite file.
   Do not rely solely on a maximum match ID: older matches can finish later.
3. **Protoss training:** first compare observed-count and time-only baselines
   against a small tree-based count regressor for Protoss enemies. Include game time
   as a feature. Preserve original feature schema and use only information
   available to the bot. Split by whole replay identity, with a later chronological
   holdout and ideally opponent-held-out evaluation. Never randomly split rows:
   neighboring snapshots leak game state into validation. Report per-type MAE,
   army-supply error, and errors by time/scouting coverage; weight games so long
   matches do not dominate. Keep predictions nonnegative. One game verifies the
   pipeline, not predictive quality.
4. **Artifact and inference:** save feature/target catalogs, preprocessing,
   patch/schema versions, held-out metrics, and model together. Prefer a compact
   export rather than adding the training stack to the bot. Reject incompatible
   artifacts explicitly.
5. **Bot integration:** start in shadow mode with no tactical effect. Run on a
   bounded cadence, log inference latency/predictions, and preserve the current
   heuristic when the model is unavailable. Activate tactical use only after
   held-out and live shadow measurements show an improvement.
