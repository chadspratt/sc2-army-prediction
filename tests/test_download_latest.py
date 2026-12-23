from dataclasses import replace
from datetime import datetime
from io import BytesIO
import json
from zipfile import ZipFile

import pytest

from download_latest import (
    ArenaClient, Bot, DownloadError, HTTPSRedirects, download_match, download_new_matches,
    find_bot, find_latest_match, find_matches_since, main,
)


BOT = Bot("bot-global-id", 759, "BotTato")


def connection(nodes, cursor=None):
    return {
        "edges": [{"node": node} for node in nodes],
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
    }


def match_node(match_id=20, started="2026-12-22T15:00:00+00:00", bot_first=False):
    ours = {"databaseId": 759, "name": "BotTato", "playsRace": {"label": "T"}}
    opponent = {"databaseId": 10, "name": "ProtossBot", "playsRace": {"label": "P"}}
    return {
        "databaseId": match_id + 100,
        "matchLog": f"match-logs/{match_id + 100}",
        "match": {
            "databaseId": match_id, "started": started,
            "participant1": ours if bot_first else opponent,
            "participant2": opponent if bot_first else ours,
            "result": {
                "created": "2026-12-22T17:00:00+00:00",
                "replayFile": "https://storage.example/replay.SC2Replay?signature=temporary",
            },
        },
    }


def match_page(nodes, cursor=None):
    return {"node": {"matchParticipations": connection(nodes, cursor)}}


class FakeClient:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.queries = []
        self.downloads = []
        self.fail_logs = False

    def query(self, query, variables):
        self.queries.append(variables.copy())
        return next(self.responses)

    def download(self, url, path):
        self.downloads.append(url)
        if path.suffix == ".zip":
            if self.fail_logs:
                raise DownloadError("Logs request failed")
            with ZipFile(path, "w") as archive:
                archive.writestr("BotTato/match_data.db", b"sample database")
        else:
            path.write_bytes(b"MPQ\x1btest replay")


def select_match(node=None):
    node = node or match_node()
    return find_latest_match(FakeClient([match_page([node]), match_page([node])]), BOT)


def test_latest_uses_actual_start_time_not_queue_id_or_completion_order_across_pages():
    seed = match_node(100)
    newer = match_node(50, "2026-12-22T16:00:00+00:00", bot_first=True)
    newest = match_node(40, "2026-12-22T16:30:00+00:00")
    client = FakeClient([
        match_page([seed]), match_page([seed, newer], "next-page"), match_page([newest]),
    ])
    result = find_latest_match(client, BOT)
    assert (result.match_id, result.participation_id, result.opponent_name) == (
        40, 140, "ProtossBot",
    )
    assert client.queries == [
        {"id": BOT.global_id, "first": 1, "since": None, "after": None,
         "until": None, "includeStarted": False},
        {"id": BOT.global_id, "first": 50, "since": seed["match"]["started"], "after": None,
         "until": None, "includeStarted": False},
        {"id": BOT.global_id, "first": 50, "since": seed["match"]["started"], "after": "next-page",
         "until": None, "includeStarted": False},
    ]


def test_exact_bot_name_is_resolved_case_insensitively_across_pages():
    responses = [
        {"viewer": {"user": {"username": "owner"}}, "bots": connection([
            {"id": "other", "databaseId": 1, "name": "BotTatoTest"},
        ], "next")},
        {"viewer": {"user": {"username": "owner"}}, "bots": connection([
            {"id": BOT.global_id, "databaseId": BOT.database_id, "name": BOT.name},
        ])},
    ]
    assert find_bot(FakeClient(responses), "Bottato") == BOT


@pytest.mark.parametrize("viewer", [None, {"user": None}])
def test_unauthenticated_graphql_response_is_an_explicit_error(viewer):
    with pytest.raises(DownloadError, match="did not authenticate"):
        find_bot(FakeClient([{"viewer": viewer}]), "BotTato")


def test_missing_match_and_repeated_pagination_are_errors():
    assert find_latest_match(FakeClient([match_page([])]), BOT) is None
    node = match_node()
    client = FakeClient([
        match_page([node]), match_page([node], "same"), match_page([node], "same"),
    ])
    with pytest.raises(DownloadError, match="repeated pagination"):
        find_latest_match(client, BOT)


def test_incorrect_server_race_or_timestamp_filter_is_rejected():
    wrong_race = match_node()
    wrong_race["match"]["participant1"]["playsRace"]["label"] = "Z"
    with pytest.raises(DownloadError, match="non-Protoss"):
        find_latest_match(FakeClient([match_page([wrong_race])]), BOT)
    client = FakeClient([
        match_page([match_node()]),
        match_page([match_node(1, "2026-12-21T15:00:00+00:00")]),
    ])
    with pytest.raises(DownloadError, match="did not apply"):
        find_latest_match(client, BOT)


def test_download_keeps_correct_replay_and_our_logs_together_without_signed_credentials(tmp_path):
    match = select_match()
    client = FakeClient([])
    destination = download_match(client, BOT, match, tmp_path)
    assert sorted(path.name for path in destination.iterdir()) == [
        "BotTato_logs.zip", "match.json", "replay.SC2Replay",
    ]
    metadata = json.loads((destination / "match.json").read_text())
    assert metadata["match_id"] == 20
    assert metadata["bot_id"] == 759
    assert metadata["opponent_race"] == "protoss"
    assert metadata["replay_source"] == "https://storage.example/replay.SC2Replay"
    assert "signature" not in (destination / "match.json").read_text()
    assert client.downloads == [
        match.replay_url, "https://aiarena.net/api/match-participations/120/match-log/",
    ]
    with ZipFile(destination / "BotTato_logs.zip") as archive:
        assert archive.read("BotTato/match_data.db") == b"sample database"


def test_failed_second_download_leaves_no_partial_pair_or_staging_files(tmp_path):
    client = FakeClient([])
    client.fail_logs = True
    with pytest.raises(DownloadError, match="Logs request failed"):
        download_match(client, BOT, select_match(), tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("field,value,message", [
    ("replay_url", None, "has no replay"),
    ("logs_available", False, "no accessible"),
])
def test_latest_match_with_missing_files_does_not_fall_back_to_an_older_game(
    tmp_path, field, value, message,
):
    match = replace(select_match(), **{field: value})
    client = FakeClient([])
    with pytest.raises(DownloadError, match=message):
        download_match(client, BOT, match, tmp_path)
    assert client.downloads == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("bad_file", ["replay.SC2Replay", "BotTato_logs.zip"])
def test_html_or_corrupt_file_responses_are_rejected_and_cleaned_up(tmp_path, bad_file):
    client = FakeClient([])
    original_download = client.download

    def download(url, path):
        if path.name == bad_file:
            path.write_bytes(b"<html>Please log in</html>")
        else:
            original_download(url, path)

    client.download = download
    with pytest.raises(DownloadError, match="not an SC2 replay|not a valid ZIP"):
        download_match(client, BOT, select_match(), tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_existing_download_is_never_overwritten(tmp_path):
    destination = tmp_path / "20"
    destination.mkdir()
    sentinel = destination / "keep.txt"
    sentinel.write_text("existing data")
    with pytest.raises(DownloadError, match="refusing to overwrite"):
        download_match(FakeClient([]), BOT, select_match(), tmp_path)
    assert sentinel.read_text() == "existing data"


def test_token_is_only_attached_to_aiarena_and_is_removed_on_storage_redirects():
    token = "1" * 40
    client = ArenaClient(token)
    api = client._request("https://aiarena.net/api/match-participations/120/match-log/")
    storage = client._request("https://storage.example/replay?signature=test")
    assert api.get_header("Authorization") == f"Token {token}"
    assert not storage.has_header("Authorization")
    redirected = HTTPSRedirects().redirect_request(
        api, None, 302, "Found", {}, "https://storage.example/logs?signature=test",
    )
    assert not redirected.has_header("Authorization")
    with pytest.raises(DownloadError, match="HTTPS"):
        HTTPSRedirects().redirect_request(api, None, 302, "Found", {}, "http://storage.example/logs")
    with pytest.raises(DownloadError, match="HTTPS"):
        client._request("https://aiarena.net@storage.example/replay")


class Response(BytesIO):
    def __init__(self, data, length=None):
        super().__init__(data)
        self.headers = {} if length is None else {"Content-Length": str(length)}


def test_graphql_partial_errors_are_not_accepted_and_token_is_redacted(monkeypatch):
    token = "1" * 40
    client = ArenaClient(token)
    payload = json.dumps({"data": {"bots": {}}, "errors": [{"message": f"Invalid {token}"}]})
    monkeypatch.setattr(client, "_open", lambda request: Response(payload.encode()))
    with pytest.raises(DownloadError, match=r"\[redacted\]") as failure:
        client.query("query {}", {})
    assert token not in str(failure.value)


def test_truncated_download_is_reported(monkeypatch, tmp_path):
    client = ArenaClient("1" * 40)
    monkeypatch.setattr(client, "_open", lambda request: Response(b"short", length=100))
    with pytest.raises(DownloadError, match="Incomplete download"):
        client.download("https://storage.example/replay", tmp_path / "replay")


def test_missing_token_file_and_environment_fail_before_network_access(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIARENA_API_TOKEN", raising=False)
    monkeypatch.setattr("sys.argv", ["download_latest"])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2
    assert "Add your API token to .aiarena-token" in capsys.readouterr().err


def test_empty_token_file_fails_before_network_access(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIARENA_API_TOKEN", raising=False)
    (tmp_path / ".aiarena-token").write_text(" \n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["download_latest"])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2
    assert ".aiarena-token is empty" in capsys.readouterr().err


@pytest.mark.parametrize("env_token", [None, "2" * 40])
def test_token_file_and_environment_precedence(monkeypatch, tmp_path, env_token):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".aiarena-token").write_text("\ufeff" + "1" * 40 + "\n", encoding="utf-8")
    if env_token is None:
        monkeypatch.delenv("AIARENA_API_TOKEN", raising=False)
    else:
        monkeypatch.setenv("AIARENA_API_TOKEN", env_token)
    received = []
    monkeypatch.setattr("download_latest.ArenaClient", lambda token: received.append(token))
    monkeypatch.setattr("download_latest.find_bot", lambda client, name: BOT)
    monkeypatch.setattr("download_latest.download_new_matches", lambda *args: {})
    monkeypatch.setattr("sys.argv", ["download_latest"])
    main()
    assert received == [env_token or "1" * 40]


def test_invalid_token_file_does_not_expose_contents(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIARENA_API_TOKEN", raising=False)
    (tmp_path / ".aiarena-token").write_text("invalid-secret", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["download_latest"])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2
    error = capsys.readouterr().err
    assert "40 hexadecimal characters" in error
    assert "invalid-secret" not in error


def time(value):
    return datetime.fromisoformat(value)


def read_state(output):
    return json.loads((output / ".download-state.json").read_text())


def test_first_run_downloads_only_latest_and_establishes_checkpoint(tmp_path):
    seed = match_node(100)
    latest = match_node(50, "2026-12-22T16:00:00+00:00")
    client = FakeClient([match_page([seed]), match_page([seed, latest])])
    result = download_new_matches(client, BOT, tmp_path, time("2026-12-22T17:00:00+00:00"))
    assert result == {"downloaded": [50], "pending": [], "first_run": True}
    assert not (tmp_path / "100").exists()
    assert (tmp_path / "50" / "replay.SC2Replay").exists()
    assert read_state(tmp_path) == {
        "version": 1, "bot_id": 759, "since": "2026-12-22T16:00:00+00:00",
        "last_run": "2026-12-22T17:00:00+00:00", "pending": {},
    }


def test_subsequent_runs_collect_all_pages_skip_downloaded_and_retry_in_progress(tmp_path):
    first = match_node(20, "2026-12-22T15:00:00+00:00")
    download_new_matches(FakeClient([match_page([first]), match_page([first])]), BOT, tmp_path,
                         time("2026-12-22T16:00:00+00:00"))
    later = match_node(22, "2026-12-22T16:15:00+00:00")
    earlier = match_node(21, "2026-12-22T16:05:00+00:00")
    unfinished = match_node(23, "2026-12-22T16:20:00+00:00")
    unfinished["match"]["result"] = None
    client = FakeClient([match_page([later, unfinished], "next"), match_page([earlier, first])])
    result = download_new_matches(client, BOT, tmp_path, time("2026-12-22T16:30:00+00:00"))
    assert result["downloaded"] == [21, 22]
    assert result["skipped"] == [20]
    assert result["pending"] == ["23"]
    assert read_state(tmp_path)["since"] == unfinished["match"]["started"]
    assert client.queries[0]["includeStarted"] is True
    assert client.queries[0]["until"] == "2026-12-22T16:30:00+00:00"
    assert client.queries[1]["after"] == "next"

    finished = match_node(23, "2026-12-22T16:20:00+00:00")
    retry = FakeClient([match_page([finished])])
    result = download_new_matches(retry, BOT, tmp_path, time("2026-12-22T17:00:00+00:00"))
    assert result["downloaded"] == [23]
    assert result["pending"] == []
    assert retry.queries[0]["since"] == "2026-12-22T16:20:00+00:00"
    assert read_state(tmp_path)["since"] == "2026-12-22T17:00:00+00:00"


def test_missing_log_does_not_block_other_downloads_and_is_retried(tmp_path):
    first = match_node(20)
    download_new_matches(FakeClient([match_page([first]), match_page([first])]), BOT, tmp_path,
                         time("2026-12-22T15:30:00+00:00"))
    missing = match_node(21, "2026-12-22T15:40:00+00:00")
    missing["matchLog"] = ""
    available = match_node(22, "2026-12-22T15:50:00+00:00")
    with pytest.raises(DownloadError, match="no accessible"):
        download_new_matches(FakeClient([match_page([first, missing, available])]), BOT, tmp_path,
                             time("2026-12-22T16:00:00+00:00"))
    assert (tmp_path / "22").exists()
    assert read_state(tmp_path)["pending"] == {"21": missing["match"]["started"]}
    retry = match_node(21, "2026-12-22T15:40:00+00:00")
    result = download_new_matches(FakeClient([match_page([retry, available])]), BOT, tmp_path,
                                  time("2026-12-22T16:10:00+00:00"))
    assert result["downloaded"] == [21]
    assert result["skipped"] == [22]


def test_first_run_failure_keeps_checkpoint_to_retry_even_if_newer_match_appears(tmp_path):
    latest = match_node(20)
    failing = FakeClient([match_page([latest]), match_page([latest])])
    failing.fail_logs = True
    with pytest.raises(DownloadError, match="Logs request failed"):
        download_new_matches(failing, BOT, tmp_path, time("2026-12-22T15:30:00+00:00"))
    assert read_state(tmp_path)["pending"] == {"20": latest["match"]["started"]}
    newer = match_node(21, "2026-12-22T15:40:00+00:00")
    result = download_new_matches(FakeClient([match_page([newer, latest])]), BOT, tmp_path,
                                  time("2026-12-22T16:00:00+00:00"))
    assert result["downloaded"] == [20, 21]


def test_missing_pending_match_and_invalid_existing_folder_are_reported(tmp_path):
    first = match_node(20)
    download_new_matches(FakeClient([match_page([first]), match_page([first])]), BOT, tmp_path,
                         time("2026-12-22T15:30:00+00:00"))
    unfinished = match_node(21, "2026-12-22T15:40:00+00:00")
    unfinished["match"]["result"] = None
    download_new_matches(FakeClient([match_page([unfinished, first])]), BOT, tmp_path,
                         time("2026-12-22T16:00:00+00:00"))
    (tmp_path / "22").mkdir()
    later = match_node(22, "2026-12-22T16:10:00+00:00")
    with pytest.raises(DownloadError, match="Pending match 21 was not returned"):
        download_new_matches(FakeClient([match_page([later])]), BOT, tmp_path,
                             time("2026-12-22T16:30:00+00:00"))
    assert set(read_state(tmp_path)["pending"]) == {"21", "22"}
    assert not (tmp_path / "22" / "replay.SC2Replay").exists()


def test_empty_first_run_initializes_checkpoint_and_later_run_downloads(tmp_path):
    now = time("2026-12-22T15:00:00+00:00")
    result = download_new_matches(FakeClient([match_page([])]), BOT, tmp_path, now)
    assert result["downloaded"] == []
    assert read_state(tmp_path)["since"] == now.isoformat()
    later = match_node(21, "2026-12-22T15:40:00+00:00")
    result = download_new_matches(FakeClient([match_page([later])]), BOT, tmp_path,
                                  time("2026-12-22T16:00:00+00:00"))
    assert result["downloaded"] == [21]


def test_downloader_skips_a_match_already_moved_to_processed(tmp_path):
    downloads, processed = tmp_path / "downloads", tmp_path / "processed"
    first = match_node(20)
    download_new_matches(
        FakeClient([match_page([first]), match_page([first])]), BOT, downloads,
        time("2026-12-22T15:30:00+00:00"), processed,
    )
    processed.mkdir()
    (downloads / "20").rename(processed / "20")
    client = FakeClient([match_page([first])])
    result = download_new_matches(
        client, BOT, downloads, time("2026-12-22T16:00:00+00:00"), processed,
    )
    assert result["skipped"] == [20]
    assert result["downloaded"] == []
    assert client.downloads == []
    assert not (downloads / "20").exists()


def test_invalid_checkpoint_and_clock_regression_do_not_advance(tmp_path):
    first = match_node(20)
    download_new_matches(FakeClient([match_page([first]), match_page([first])]), BOT, tmp_path,
                         time("2026-12-22T15:30:00+00:00"))
    before = (tmp_path / ".download-state.json").read_bytes()
    with pytest.raises(DownloadError, match="System clock"):
        download_new_matches(FakeClient([]), BOT, tmp_path, time("2026-12-22T15:20:00+00:00"))
    assert (tmp_path / ".download-state.json").read_bytes() == before
    (tmp_path / ".download-state.json").write_text("{invalid")
    with pytest.raises(DownloadError, match="Cannot read downloader checkpoint"):
        download_new_matches(FakeClient([]), BOT, tmp_path, time("2026-12-22T16:00:00+00:00"))


def test_windowed_query_rejects_repeated_cursor_and_out_of_window_matches():
    since, until = "2026-12-22T15:00:00+00:00", "2026-12-22T17:00:00+00:00"
    node = match_node()
    with pytest.raises(DownloadError, match="repeated pagination"):
        find_matches_since(FakeClient([match_page([node], "same"), match_page([], "same")]),
                           BOT, since, until)
    with pytest.raises(DownloadError, match="start-time filters"):
        find_matches_since(FakeClient([match_page([match_node(1, "2026-12-21T15:00:00+00:00")])]),
                           BOT, since, until)
