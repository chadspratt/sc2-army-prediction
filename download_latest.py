"""Download new BotTato matches against Protoss, starting with the latest."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import is_zipfile

from fs_retry import rename_with_retry


ORIGIN = "https://aiarena.net"
BOT_QUERY = """
query FindBot($name: String!, $after: String) {
  viewer { user { username } }
  bots(name: $name, first: 50, after: $after) {
    edges { node { id databaseId name } }
    pageInfo { hasNextPage endCursor }
  }
}
"""
MATCH_QUERY = """
query ProtossMatches(
  $id: ID!, $first: Int!, $after: String, $since: DateTime,
  $until: DateTime, $includeStarted: Boolean!
) {
  node(id: $id) {
    ... on BotType {
      matchParticipations(
        first: $first, after: $after, orderBy: "-id",
        opponentPlaysRace: "P", includeFinished: true,
        includeStarted: $includeStarted, includeQueued: false,
        matchStartedAfter: $since, matchStartedBefore: $until
      ) {
        edges {
          node {
            databaseId
            matchLog
            match {
              databaseId started
              participant1 { databaseId name playsRace { label } }
              participant2 { databaseId name playsRace { label } }
              result { created replayFile }
            }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


class DownloadError(RuntimeError):
    pass


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise DownloadError("Unexpected object in AI Arena response")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise DownloadError("Missing or invalid text in AI Arena response")
    return value


def _id(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise DownloadError("Missing or invalid database ID in AI Arena response")
    return value


def _nodes(connection: dict[str, object]) -> list[dict[str, object]]:
    edges = connection.get("edges")
    if not isinstance(edges, list):
        raise DownloadError("Missing edges in AI Arena response")
    return [_object(_object(edge).get("node")) for edge in edges]


def _next_cursor(connection: dict[str, object], seen: set[str]) -> str | None:
    page = _object(connection.get("pageInfo"))
    if page.get("hasNextPage") is False:
        return None
    if page.get("hasNextPage") is not True:
        raise DownloadError("Missing pagination state in AI Arena response")
    cursor = _text(page.get("endCursor"))
    if cursor in seen:
        raise DownloadError("AI Arena returned a repeated pagination cursor")
    seen.add(cursor)
    return cursor


def _timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise DownloadError("AI Arena returned a timestamp without a time zone")
    return timestamp


def _https_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise DownloadError("Download URL must be HTTPS without embedded credentials")
    return url


def _unsigned_url(url: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


class HTTPSRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _https_url(newurl)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.remove_header("Authorization")
        return redirected


class ArenaClient:
    def __init__(self, token: str):
        if not re.fullmatch(r"[a-fA-F0-9]{40}", token):
            raise DownloadError("API token must contain 40 hexadecimal characters")
        self._token = token
        self._opener = build_opener(HTTPSRedirects())

    def _request(self, url: str, data: bytes | None = None) -> Request:
        request = Request(_https_url(url), data=data, headers={
            "User-Agent": "sc2-army-prediction/0.1",
        })
        if data is not None:
            request.add_header("Content-Type", "application/json")
        parsed = urlsplit(url)
        if parsed.hostname == "aiarena.net" and parsed.port in {None, 443}:
            request.add_unredirected_header("Authorization", f"Token {self._token}")
        return request

    def _open(self, request: Request):
        try:
            return self._opener.open(request, timeout=60)
        except HTTPError as error:
            status = error.code
            error.close()
            raise DownloadError(
                f"HTTP {status} from {request.host}; check token, file availability, and permissions"
            ) from None
        except URLError as error:
            raise DownloadError(f"Network request to {request.host} failed: {error.reason}") from None

    def query(self, query: str, variables: dict[str, object]) -> dict[str, object]:
        body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
        with self._open(self._request(f"{ORIGIN}/graphql/", body)) as response:
            payload = _object(json.load(response))
        if payload.get("errors"):
            errors = payload["errors"]
            if not isinstance(errors, list):
                raise DownloadError("Malformed GraphQL error response")
            messages = "; ".join(_text(_object(error).get("message")) for error in errors)
            raise DownloadError(f"GraphQL: {messages.replace(self._token, '[redacted]')}")
        return _object(payload.get("data"))

    def download(self, url: str, path: Path) -> None:
        with self._open(self._request(url)) as response, path.open("xb") as stream:
            expected = response.headers.get("Content-Length")
            shutil.copyfileobj(response, stream, length=1024 * 1024)
        if expected is not None and path.stat().st_size != int(expected):
            raise DownloadError(f"Incomplete download: {path.name}")


@dataclass(frozen=True)
class Bot:
    global_id: str
    database_id: int
    name: str


@dataclass(frozen=True)
class Match:
    match_id: int
    participation_id: int
    started: str
    completed: str | None
    opponent_id: int
    opponent_name: str
    replay_url: str | None
    logs_available: bool

    @property
    def sort_key(self) -> tuple[datetime, int]:
        return _timestamp(self.started), self.match_id


def find_bot(client: ArenaClient, name: str) -> Bot:
    matches = []
    cursor = None
    seen: set[str] = set()
    while True:
        data = client.query(BOT_QUERY, {"name": name, "after": cursor})
        viewer = data.get("viewer")
        if viewer is None or not _object(viewer).get("user"):
            raise DownloadError("AI Arena did not authenticate the API token")
        connection = _object(data.get("bots"))
        for node in _nodes(connection):
            if _text(node.get("name")).casefold() == name.casefold():
                matches.append(Bot(
                    _text(node.get("id")), _id(node.get("databaseId")), _text(node.get("name")),
                ))
        cursor = _next_cursor(connection, seen)
        if cursor is None:
            break
    if len(matches) != 1:
        raise DownloadError(f"Expected exactly one bot named {name!r}; found {len(matches)}")
    return matches[0]


def _match(node: dict[str, object], bot: Bot) -> Match:
    match = _object(node.get("match"))
    participants = [_object(match.get(key)) for key in ("participant1", "participant2")]
    ours = [p for p in participants if _id(p.get("databaseId")) == bot.database_id]
    opponents = [p for p in participants if _id(p.get("databaseId")) != bot.database_id]
    if len(ours) != 1 or len(opponents) != 1:
        raise DownloadError("Returned match does not contain the requested bot exactly once")
    opponent, = opponents
    if _object(opponent.get("playsRace")).get("label") != "P":
        raise DownloadError("AI Arena returned a non-Protoss opponent")
    result_value = match.get("result")
    result = _object(result_value) if result_value is not None else None
    replay_url = result.get("replayFile") if result is not None else None
    if replay_url is not None and not isinstance(replay_url, str):
        raise DownloadError("Invalid replay URL in AI Arena response")
    logs = node.get("matchLog")
    if logs is not None and not isinstance(logs, str):
        raise DownloadError("Invalid match-log field in AI Arena response")
    return Match(
        _id(match.get("databaseId")), _id(node.get("databaseId")),
        _text(match.get("started")), _text(result.get("created")) if result else None,
        _id(opponent.get("databaseId")), _text(opponent.get("name")),
        replay_url, bool(logs),
    )


def _match_page(
    client: ArenaClient, bot: Bot, first: int, since: str | None,
    cursor: str | None, until: str | None, include_started: bool,
) -> dict[str, object]:
    data = client.query(MATCH_QUERY, {
        "id": bot.global_id, "first": first, "since": since, "after": cursor,
        "until": until, "includeStarted": include_started,
    })
    return _object(_object(data.get("node")).get("matchParticipations"))


def find_latest_match(client: ArenaClient, bot: Bot) -> Match | None:
    seed_nodes = _nodes(_match_page(client, bot, 1, None, None, None, False))
    if not seed_nodes:
        return None
    newest = _match(seed_nodes[0], bot)
    since = newest.started
    cutoff = _timestamp(since)
    cursor = None
    seen: set[str] = set()
    # IDs reflect queue creation, not when a match was played. Check all matches
    # starting since this known candidate to find the newest actual start time.
    while True:
        connection = _match_page(client, bot, 50, since, cursor, None, False)
        for node in _nodes(connection):
            candidate = _match(node, bot)
            if candidate.sort_key[0] < cutoff:
                raise DownloadError("AI Arena did not apply the match start-time filter")
            if candidate.sort_key > newest.sort_key:
                newest = candidate
        cursor = _next_cursor(connection, seen)
        if cursor is None:
            return newest


def find_matches_since(client: ArenaClient, bot: Bot, since: str, until: str) -> list[Match]:
    start, end = _timestamp(since), _timestamp(until)
    if start > end:
        raise DownloadError("Checkpoint is later than the current run time; check the system clock")
    matches: dict[int, Match] = {}
    cursor = None
    seen: set[str] = set()
    while True:
        connection = _match_page(client, bot, 50, since, cursor, until, True)
        for node in _nodes(connection):
            candidate = _match(node, bot)
            if not start <= candidate.sort_key[0] <= end:
                raise DownloadError("AI Arena did not apply the match start-time filters")
            if candidate.match_id in matches:
                raise DownloadError(f"Duplicate match {candidate.match_id} in paginated results")
            matches[candidate.match_id] = candidate
        cursor = _next_cursor(connection, seen)
        if cursor is None:
            return sorted(matches.values(), key=lambda match: match.sort_key)


def download_match(client: ArenaClient, bot: Bot, match: Match, output: Path) -> Path:
    if not match.replay_url:
        raise DownloadError(f"Match {match.match_id} has no replay available")
    if not match.logs_available:
        raise DownloadError(
            f"Match {match.match_id} has no accessible {bot.name} logs; "
            "they may be delayed, removed, or owned by another account"
        )
    output = output.resolve()
    destination = output / str(match.match_id)
    if destination.exists():
        raise DownloadError(f"Destination already exists; refusing to overwrite: {destination}")
    output.mkdir(parents=True, exist_ok=True)
    logs_url = f"{ORIGIN}/api/match-participations/{match.participation_id}/match-log/"
    with TemporaryDirectory(prefix=f".{match.match_id}-", dir=output) as temporary:
        staging = Path(temporary)
        replay = staging / "replay.SC2Replay"
        logs = staging / "BotTato_logs.zip"
        client.download(match.replay_url, replay)
        with replay.open("rb") as stream:
            if stream.read(4) != b"MPQ\x1b":
                raise DownloadError("Replay download is not an SC2 replay")
        client.download(logs_url, logs)
        if not is_zipfile(logs):
            raise DownloadError("Match logs download is not a valid ZIP archive")
        metadata = {
            "match_id": match.match_id, "bot_id": bot.database_id, "bot_name": bot.name,
            "participation_id": match.participation_id,
            "opponent_id": match.opponent_id, "opponent_name": match.opponent_name,
            "opponent_race": "protoss", "started": match.started, "completed": match.completed,
            "replay_file": replay.name, "logs_file": logs.name,
            "replay_source": _unsigned_url(match.replay_url), "logs_source": logs_url,
        }
        (staging / "match.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        rename_with_retry(staging, destination)
    return destination


def _existing_download(output: Path, bot: Bot, match: Match) -> bool:
    destination = output / str(match.match_id)
    if not destination.exists():
        return False
    try:
        metadata = _object(json.loads((destination / "match.json").read_text(encoding="utf-8")))
        if (
            metadata.get("match_id") != match.match_id
            or metadata.get("bot_id") != bot.database_id
            or metadata.get("participation_id") != match.participation_id
            or metadata.get("opponent_race") != "protoss"
        ):
            raise DownloadError("metadata does not match")
        with (destination / "replay.SC2Replay").open("rb") as stream:
            if stream.read(4) != b"MPQ\x1b":
                raise DownloadError("invalid replay header")
        if not is_zipfile(destination / "BotTato_logs.zip"):
            raise DownloadError("invalid logs archive")
    except (OSError, ValueError, UnicodeError, DownloadError) as error:
        raise DownloadError(
            f"Existing match directory {destination} is incomplete or invalid: {error}"
        ) from None
    return True


def _read_state(output: Path, bot: Bot) -> dict[str, object] | None:
    path = output / ".download-state.json"
    try:
        state = _object(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeError) as error:
        raise DownloadError(f"Cannot read downloader checkpoint {path}: {error}") from None
    if state.get("version") != 1 or state.get("bot_id") != bot.database_id:
        raise DownloadError(f"Incompatible downloader checkpoint: {path}")
    since = _timestamp(_text(state.get("since")))
    last_run = _timestamp(_text(state.get("last_run")))
    if since > last_run:
        raise DownloadError("Invalid downloader checkpoint: scan start is after the last run")
    pending = _object(state.get("pending"))
    for match_id, started in pending.items():
        if not match_id.isdecimal() or int(match_id) <= 0:
            raise DownloadError("Invalid pending match ID in downloader checkpoint")
        if _timestamp(_text(started)) < since:
            raise DownloadError("Invalid downloader checkpoint: pending match precedes scan start")
    return state


def _write_state(output: Path, state: dict[str, object]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=".download-state-",
            suffix=".tmp", dir=output, delete=False,
        ) as stream:
            name = stream.name
            json.dump(state, stream, indent=2)
            stream.write("\n")
        os.replace(name, output / ".download-state.json")
    finally:
        if name is not None and os.path.exists(name):
            os.unlink(name)


def download_new_matches(
    client: ArenaClient, bot: Bot, output: Path, run_time: datetime,
    processed: Path = Path("processed"),
) -> dict[str, object]:
    if run_time.tzinfo is None:
        raise DownloadError("Run time must include a time zone")
    run_time = run_time.astimezone(timezone.utc)
    run_started = run_time.isoformat()
    output = output.resolve()
    processed = processed.resolve()
    state = _read_state(output, bot)
    if state is None:
        latest = find_latest_match(client, bot)
        if latest is not None and latest.sort_key[0] > run_time:
            raise DownloadError("Latest match starts in the future; check the system clock")
        initial = {
            "version": 1, "bot_id": bot.database_id,
            "since": latest.started if latest else run_started,
            "last_run": run_started,
            "pending": {str(latest.match_id): latest.started} if latest else {},
        }
        _write_state(output, initial)
        if latest is not None and not (
            _existing_download(output, bot, latest) or _existing_download(processed, bot, latest)
        ):
            download_match(client, bot, latest, output)
            downloaded = [latest.match_id]
        else:
            downloaded = []
        if latest:
            initial["pending"] = {}
            _write_state(output, initial)
        return {"downloaded": downloaded, "pending": [], "first_run": True}

    if run_time < _timestamp(_text(state["last_run"])):
        raise DownloadError("System clock is earlier than the previous run")
    since = _text(state["since"])
    matches = find_matches_since(client, bot, since, run_started)
    previous_pending = _object(state["pending"])
    current_ids = {str(match.match_id) for match in matches}
    pending = {key: _text(value) for key, value in previous_pending.items() if key not in current_ids}
    errors = [f"Pending match {key} was not returned by AI Arena" for key in pending]
    downloaded: list[int] = []
    skipped: list[int] = []
    for match in matches:
        if match.completed is None:
            pending[str(match.match_id)] = match.started
            continue
        try:
            if _existing_download(output, bot, match) or _existing_download(processed, bot, match):
                skipped.append(match.match_id)
            else:
                download_match(client, bot, match, output)
                downloaded.append(match.match_id)
        except (DownloadError, OSError, ValueError, HTTPException) as error:
            pending[str(match.match_id)] = match.started
            errors.append(f"Match {match.match_id}: {error}")
    next_since = min([run_started, *pending.values()], key=_timestamp)
    _write_state(output, {
        "version": 1, "bot_id": bot.database_id, "since": next_since,
        "last_run": run_started, "pending": pending,
    })
    result = {
        "downloaded": downloaded, "skipped": skipped, "pending": sorted(pending),
        "first_run": False,
    }
    if errors:
        raise DownloadError(
            f"Downloaded {len(downloaded)} match(es); retry required: " + "; ".join(errors)
        )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("downloads"),
                        help="Parent directory for the match-ID folder (default: downloads)")
    parser.add_argument("--processed", type=Path, default=Path("processed"),
                        help="Directory containing archived matches (default: processed)")
    args = parser.parse_args()
    token = os.environ.get("AIARENA_API_TOKEN", "").strip()
    if not token:
        token_file = Path(".aiarena-token")
        try:
            token = token_file.read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            parser.exit(2, "Add your API token to .aiarena-token in the current directory "
                        "or set AIARENA_API_TOKEN.\n")
        except (OSError, UnicodeError) as error:
            parser.exit(2, f"Could not read .aiarena-token: {error}\n")
        if not token:
            parser.exit(2, ".aiarena-token is empty; add your API token before running.\n")
    try:
        client = ArenaClient(token)
        bot = find_bot(client, "BotTato")
        result = download_new_matches(client, bot, args.output, datetime.now(timezone.utc), args.processed)
    except (DownloadError, OSError, ValueError, HTTPException) as error:
        parser.exit(2, f"download-latest: {str(error).replace(token, '[redacted]')}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
