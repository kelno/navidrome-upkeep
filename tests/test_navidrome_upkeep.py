"""Tests against a fake Navidrome and a fake systemctl, on temporary folders. POSIX only, like the script (fcntl)."""

import collections.abc
import dataclasses
import datetime
import errno
import fcntl
import http.server
import json
import os
import pathlib
import shutil
import threading
import time
import urllib.parse

import pytest

import navidrome_upkeep

USERNAME = "user"
MAIN_NAVIDROME_PATH = "/music"
PLAYLIST_ID = "P1"
# The other user's playlists of requests
ASSISTANT = "assistant"
REMOVE_ID = "P2"
RESTORE_ID = "P3"


@dataclasses.dataclass
class FakeState:
    """What the fake Navidrome serves and records."""

    discovery_path: str
    starred: list[str] = dataclasses.field(default_factory=list)
    scanning: bool = False
    # The user's delete playlist, and the other user's playlists, by id
    entries: list[dict[str, object]] = dataclasses.field(default_factory=list)
    requests: dict[str, list[dict[str, object]]] = dataclasses.field(default_factory=lambda: {REMOVE_ID: [], RESTORE_ID: []})
    missing: list[dict[str, object]] = dataclasses.field(default_factory=list)
    # Recorded calls
    scans: list[list[str]] = dataclasses.field(default_factory=list)
    deleted_missing: list[str] = dataclasses.field(default_factory=list)
    unlisted: list[str] = dataclasses.field(default_factory=list)
    calls: int = 0


def make_handler(state: FakeState) -> type[http.server.BaseHTTPRequestHandler]:
    """A request handler serving the parts of Navidrome's API the script uses."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 (the base class's name)
            pass

        def send(self, answer: object) -> None:
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            state.calls += 1
            self.send({"token": "token"})

        def do_DELETE(self) -> None:
            state.calls += 1
            url = urllib.parse.urlparse(self.path)
            ids = urllib.parse.parse_qs(url.query).get("id", [])
            if url.path == f"/api/playlist/{PLAYLIST_ID}/tracks":
                state.unlisted += ids
                state.entries = [entry for entry in state.entries if entry["id"] not in ids]
            elif (playlist_id := url.path.removeprefix("/api/playlist/").removesuffix("/tracks")) in state.requests:
                state.requests[playlist_id] = [entry for entry in state.requests[playlist_id] if entry["id"] not in ids]
            else:
                # Without ids, the real Navidrome would remove every missing track
                assert url.path == "/api/missing", url.path
                assert ids, "DELETE /api/missing without ids"
                state.deleted_missing += ids
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            state.calls += 1
            url = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(url.query)
            answers: dict[str, object] = {
                "/api/library": [{"id": 1, "path": MAIN_NAVIDROME_PATH}, {"id": 2, "path": state.discovery_path}],
                "/api/song": [{"libraryId": 2, "starred": True, "path": path} for path in state.starred],
                "/api/missing": state.missing,
                "/api/playlist": [
                    {"id": "P0", "name": "delete", "ownerName": "someone else"},
                    {"id": PLAYLIST_ID, "name": "delete", "ownerName": USERNAME},
                    {"id": REMOVE_ID, "name": "removes", "ownerName": ASSISTANT},
                    {"id": RESTORE_ID, "name": "restores", "ownerName": ASSISTANT},
                    {"id": "P4", "name": "restores", "ownerName": "someone else"},
                ],
                **{f"/api/playlist/{playlist_id}/tracks": entries for playlist_id, entries in state.requests.items()},
                f"/api/playlist/{PLAYLIST_ID}/tracks": state.entries,
                "/rest/getScanStatus": {"subsonic-response": {"status": "ok", "scanStatus": {"scanning": state.scanning}}},
                "/rest/startScan": {"subsonic-response": {"status": "ok"}},
            }
            if url.path == "/rest/startScan":
                state.scans.append(query.get("target", []))
            if url.path not in answers:
                self.send_response(404)
                self.end_headers()
                return
            self.send(answers[url.path])

    return Handler


@dataclasses.dataclass
class Env:
    """A temporary setup: folders, settings, the fake Navidrome's state and the weekly service's state."""

    root: pathlib.Path
    discovery: pathlib.Path
    main: pathlib.Path
    keep: pathlib.Path
    trash: pathlib.Path
    settings_file: pathlib.Path
    service_state: pathlib.Path
    state: FakeState

    def settings(self) -> navidrome_upkeep.Settings:
        return navidrome_upkeep.Settings.load(self.settings_file)

    def run(self, *, frequent: bool) -> None:
        navidrome_upkeep.upkeep(self.settings(), frequent=frequent)


@pytest.fixture
def env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> collections.abc.Iterator[Env]:
    """Discovery and main libraries with three discovery tracks, a fake Navidrome, a fake systemctl."""
    discovery = tmp_path / "discovery"
    main = tmp_path / "main"
    keep = main / "_to-sort"
    for folder in (discovery / "Weekly", keep):
        folder.mkdir(parents=True)
    for name in "abc":
        (discovery / "Weekly" / f"{name}.flac").write_bytes(name.encode() * 100)
    login = tmp_path / "env"
    login.write_text(f"{navidrome_upkeep.USERNAME_KEY}={USERNAME}\n{navidrome_upkeep.PASSWORD_KEY}=password\n")

    state = FakeState(discovery_path=str(discovery))
    server = http.server.HTTPServer(("127.0.0.1", 0), make_handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    service_state = tmp_path / "service-state"
    service_state.write_text("inactive")
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(f"#!/bin/sh\ncat {service_state}\n")
    systemctl.chmod(0o755)
    monkeypatch.setattr(navidrome_upkeep, "SYSTEMCTL", str(systemctl))
    monkeypatch.setattr(navidrome_upkeep, "SCAN_POLL_SECONDS", 0.01)

    trash = tmp_path / "trash"
    settings_file = tmp_path / "settings.toml"
    settings_file.write_text(
        f'navidrome_url = "http://127.0.0.1:{server.server_port}"\n'
        f'login_file = "{login}"\n'
        f'discovery_path = "{discovery}"\n'
        f'keep_path = "{keep}"\n'
        f'main_library_path = "{main}"\n'
        f'main_library_navidrome_path = "{MAIN_NAVIDROME_PATH}"\n'
        "scan_timeout_minutes = 1\n"
        'weekly_service = "explo.service"\n'
        f'lock_file = "{tmp_path / "lock"}"\n'
        f'pending_scan_file = "{tmp_path / "pending"}"\n'
        "trash_days = 30\n"
        'delete_playlist = "delete"\n'
        f'trash_path = "{trash}"\n'
    )
    yield Env(tmp_path, discovery, main, keep, trash, settings_file, service_state, state)
    server.shutdown()


def test_frequent_waits_out_the_weekly_service(env: Env) -> None:
    env.state.starred = ["Weekly/a.flac"]
    env.service_state.write_text("activating")
    env.run(frequent=True)
    assert (env.discovery / "Weekly/a.flac").exists()
    assert env.state.calls == 0


def test_frequent_waits_out_a_scan(env: Env) -> None:
    env.state.starred = ["Weekly/a.flac"]
    env.state.scanning = True
    env.run(frequent=True)
    assert (env.discovery / "Weekly/a.flac").exists()
    assert not env.state.scans


def test_frequent_gives_up_while_another_run_holds_the_lock(env: Env) -> None:
    env.state.starred = ["Weekly/a.flac"]
    with (env.root / "lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        env.run(frequent=True)
    assert env.state.calls == 0


def test_frequent_keeps_a_starred_track(env: Env) -> None:
    env.state.starred = ["Weekly/a.flac"]
    env.run(frequent=True)
    assert (env.keep / "Weekly/a.flac").read_bytes() == b"a" * 100
    assert not (env.discovery / "Weekly/a.flac").exists()
    assert (env.discovery / "Weekly/b.flac").exists()
    assert env.state.scans == [["2:", "1:_to-sort"]]
    assert not env.state.deleted_missing
    assert not (env.root / "pending").exists()


def test_keeps_a_starred_track_across_drives_that_refuse_modes_and_times(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def rename_across_drives(self: pathlib.Path, target: pathlib.Path) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(target))

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    # An rclone mount whose files belong to root: changing their mode or times is refused
    monkeypatch.setattr(pathlib.Path, "rename", rename_across_drives)
    monkeypatch.setattr(shutil, "copystat", refuse)
    monkeypatch.setattr(shutil, "copymode", refuse)
    env.state.starred = ["Weekly/a.flac"]
    env.run(frequent=True)
    assert (env.keep / "Weekly/a.flac").read_bytes() == b"a" * 100
    assert [file.name for file in (env.keep / "Weekly").iterdir()] == ["a.flac"]
    assert not (env.discovery / "Weekly/a.flac").exists()


def test_frequent_with_nothing_to_do_does_not_scan(env: Env) -> None:
    env.run(frequent=True)
    assert not env.state.scans


def test_a_pending_scan_left_by_a_failed_run_is_done(env: Env) -> None:
    (env.root / "pending").write_text("2:\n2:\n")
    env.run(frequent=True)
    assert env.state.scans == [["2:"]]
    assert not (env.root / "pending").exists()


def test_already_kept_tracks(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    (env.keep / "Weekly").mkdir()
    (env.keep / "Weekly/b.flac").write_bytes(b"x" * 100)
    (env.keep / "Weekly/c.flac").write_bytes(b"x" * 5)
    env.state.starred = ["Weekly/b.flac", "Weekly/c.flac"]
    env.run(frequent=True)
    # Same size: the discovery copy goes
    assert not (env.discovery / "Weekly/b.flac").exists()
    # Another file: both stay, with a warning
    assert (env.discovery / "Weekly/c.flac").exists()
    assert (env.keep / "Weekly/c.flac").read_bytes() == b"x" * 5
    assert "Another file is already at" in caplog.text


def test_a_path_leading_out_of_the_library_stops_before_deleting(env: Env) -> None:
    env.state.starred = ["../../etc/passwd"]
    with pytest.raises(RuntimeError, match="is outside"):
        env.run(frequent=False)
    assert (env.discovery / "Weekly/c.flac").exists()


def test_weekly_empties_discovery_and_removes_its_missing_tracks_only(env: Env) -> None:
    env.state.missing = [{"id": "m1", "libraryId": 2, "path": "x"}, {"id": "m9", "libraryId": 1, "path": "y"}]
    env.run(frequent=False)
    assert list(env.discovery.iterdir()) == []
    assert env.state.scans == [["2:"]]
    assert env.state.deleted_missing == ["m1"]


def test_delete_playlist(env: Env) -> None:
    (env.main / "Artist/Album").mkdir(parents=True)
    (env.main / "Artist/Album/x.flac").write_bytes(b"x" * 10)
    env.state.entries = [
        {"id": "e1", "mediaFileId": "f1", "libraryId": 1, "path": "Artist/Album/x.flac"},
        {"id": "e2", "mediaFileId": "f2", "libraryId": 1, "path": "Artist/Album/gone.flac", "missing": True},
        {"id": "e3", "mediaFileId": "f3", "libraryId": 7, "path": "z.flac"},
    ]
    env.run(frequent=True)
    trashed = env.trash / navidrome_upkeep.today().isoformat() / (env.main / "Artist/Album/x.flac").resolve().relative_to("/")
    assert trashed.read_bytes() == b"x" * 10
    assert not (env.main / "Artist/Album/x.flac").exists()
    # A track already gone is only taken out of the playlist; one of an unknown library stays in it
    assert sorted(env.state.unlisted) == ["e1", "e2"]
    assert [entry["id"] for entry in env.state.entries] == ["e3"]
    assert env.state.scans == [["1:Artist/Album"]]


def test_old_trash_is_deleted_with_its_missing_tracks_only(env: Env) -> None:
    old_day = (navidrome_upkeep.today() - datetime.timedelta(days=31)).isoformat()
    recent_day = navidrome_upkeep.today().isoformat()
    old_file = env.trash / old_day / (env.main / "Old/o.flac").resolve().relative_to("/")
    recent_file = env.trash / recent_day / (env.main / "New/n.flac").resolve().relative_to("/")
    for file in (old_file, recent_file):
        file.parent.mkdir(parents=True)
        file.write_bytes(b"o")
    (env.trash / "notes").mkdir()
    env.state.missing = [
        {"id": "mo", "libraryId": 1, "path": "Old/o.flac"},
        {"id": "mn", "libraryId": 1, "path": "New/n.flac"},
        {"id": "mz", "libraryId": 2, "path": "Old/o.flac"},
    ]
    env.run(frequent=True)
    assert env.state.deleted_missing == ["mo"]
    assert not (env.trash / old_day).exists()
    assert recent_file.exists()
    assert (env.trash / "notes").exists()


def test_trash_inside_a_library_is_refused(env: Env) -> None:
    env.settings_file.write_text(
        env.settings_file.read_text().replace(f'trash_path = "{env.trash}"', f'trash_path = "{env.main / "trash"}"')
    )
    with pytest.raises(RuntimeError, match="outside every Navidrome library"):
        env.run(frequent=True)


def test_delete_playlist_and_trash_go_together(env: Env) -> None:
    env.settings_file.write_text(env.settings_file.read_text().replace('delete_playlist = "delete"\n', ""))
    with pytest.raises(ValueError, match="set both"):
        env.settings()


def test_without_a_delete_playlist_nothing_is_trashed(env: Env) -> None:
    text = env.settings_file.read_text().replace('delete_playlist = "delete"\n', "").replace(f'trash_path = "{env.trash}"\n', "")
    env.settings_file.write_text(text)
    (env.main / "Artist").mkdir()
    (env.main / "Artist/x.flac").write_bytes(b"x")
    env.state.entries = [{"id": "e1", "mediaFileId": "f1", "libraryId": 1, "path": "Artist/x.flac"}]
    env.run(frequent=True)
    assert (env.main / "Artist/x.flac").exists()
    assert not env.state.unlisted


@pytest.fixture
def asked(env: Env) -> Env:
    """The setup with the other user's request playlists turned on."""
    env.settings_file.write_text(
        env.settings_file.read_text() + f'[requests]\nuser = "{ASSISTANT}"\nremove_playlist = "removes"\nrestore_playlist = "restores"\n'
    )
    return env


def trashed(env: Env, track: pathlib.Path, days_ago: int) -> pathlib.Path:
    """Put a file in the trash, as if the track had been trashed that long ago. It holds the number of days."""
    day = navidrome_upkeep.today() - datetime.timedelta(days=days_ago)
    file = env.trash / day.isoformat() / track.resolve().relative_to("/")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(str(days_ago))
    return file


def test_another_user_asks_for_tracks_to_go_and_come_back(asked: Env) -> None:
    env = asked
    (env.main / "x.flac").write_bytes(b"x")
    env.state.requests[REMOVE_ID] = [{"id": "1", "libraryId": 1, "path": "x.flac"}]
    env.run(frequent=True)
    assert not (env.main / "x.flac").exists()
    assert env.state.requests[REMOVE_ID] == []

    env.state.requests[RESTORE_ID] = [{"id": "1", "libraryId": 1, "path": "x.flac"}]
    env.run(frequent=True)
    assert (env.main / "x.flac").read_bytes() == b"x"
    assert env.state.requests[RESTORE_ID] == []
    assert env.state.scans == [["1:."], ["1:."]]


def test_a_track_comes_back_as_last_trashed_even_past_its_delay(asked: Env) -> None:
    env = asked
    recent = trashed(env, env.main / "Artist/x.flac", 3)
    old = trashed(env, env.main / "Artist/x.flac", 20)
    trashed(env, env.main / "Artist/late.flac", 31)
    env.state.requests[RESTORE_ID] = [
        {"id": "1", "libraryId": 1, "path": "Artist/x.flac"},
        {"id": "2", "libraryId": 1, "path": "Artist/late.flac"},
    ]
    env.run(frequent=True)
    assert (env.main / "Artist/x.flac").read_text() == "3"
    assert (env.main / "Artist/late.flac").read_text() == "31"
    assert not recent.exists()
    assert old.exists()


def test_tracks_that_cannot_come_back_leave_the_playlist_with_a_reason(asked: Env, caplog: pytest.LogCaptureFixture) -> None:
    env = asked
    (env.main / "taken.flac").write_bytes(b"new")
    kept = trashed(env, env.main / "taken.flac", 1)
    env.state.requests[RESTORE_ID] = [
        {"id": "1", "libraryId": 1, "path": "taken.flac"},
        {"id": "2", "libraryId": 1, "path": "gone.flac"},
    ]
    env.run(frequent=True)
    assert (env.main / "taken.flac").read_bytes() == b"new"
    assert kept.exists()
    assert env.state.requests[RESTORE_ID] == []
    assert "a file is at its old path" in caplog.text
    assert "no longer in the trash" in caplog.text


def test_a_restore_whose_move_fails_waits_for_the_next_run(asked: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = asked
    trashed(env, env.main / "x.flac", 1)
    env.state.requests[RESTORE_ID] = [{"id": "1", "libraryId": 1, "path": "x.flac"}]

    def fail(source: pathlib.Path, target: pathlib.Path) -> None:
        raise OSError(errno.EIO, "drive down", str(source), str(target))

    with monkeypatch.context() as patched:
        patched.setattr(navidrome_upkeep, "move_file", fail)
        env.run(frequent=True)
    assert env.state.requests[RESTORE_ID]
    env.run(frequent=True)
    assert (env.main / "x.flac").exists()


def test_request_playlists_count_only_when_set(env: Env) -> None:
    (env.main / "x.flac").write_bytes(b"x")
    env.state.requests[REMOVE_ID] = [{"id": "1", "libraryId": 1, "path": "x.flac"}]
    env.run(frequent=True)
    assert (env.main / "x.flac").exists()


def test_requests_need_the_trash(asked: Env) -> None:
    text = asked.settings_file.read_text().replace('delete_playlist = "delete"\n', "").replace(f'trash_path = "{asked.trash}"\n', "")
    asked.settings_file.write_text(text)
    with pytest.raises(ValueError, match="needs delete_playlist"):
        asked.settings()


def entry(path: str, *, library: int = 1, song: str = "S") -> dict[str, object]:
    """An entry of a request playlist, alone in it."""
    return {"id": "1", "mediaFileId": song, "libraryId": library, "path": path}


def fail_to_move(source: pathlib.Path, target: pathlib.Path) -> None:
    raise OSError(errno.EIO, "drive down", str(source), str(target))


def test_an_undo_holds_when_its_removal_could_not_be_done(asked: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = asked
    (env.main / "x.flac").write_bytes(b"x")
    env.state.requests = {REMOVE_ID: [entry("x.flac")], RESTORE_ID: [entry("x.flac")]}
    with monkeypatch.context() as patched:
        patched.setattr(navidrome_upkeep, "move_file", fail_to_move)
        env.run(frequent=True)
    env.run(frequent=True)
    assert (env.main / "x.flac").exists()
    assert env.state.requests == {REMOVE_ID: [], RESTORE_ID: []}


def test_an_undo_holds_over_the_owners_delete_playlist_and_todays_trash(asked: Env) -> None:
    env = asked
    (env.main / "x.flac").write_bytes(b"new")
    earlier = trashed(env, env.main / "x.flac", 0)
    env.state.entries = [entry("x.flac")]
    env.state.requests[RESTORE_ID] = [entry("x.flac")]
    env.run(frequent=True)
    assert (env.main / "x.flac").read_bytes() == b"new"
    assert earlier.exists()
    assert env.state.entries == []
    assert env.state.requests[RESTORE_ID] == []


def test_an_undo_holds_after_a_run_that_stopped_before_clearing_the_playlist(asked: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = asked
    (env.main / "x.flac").write_bytes(b"x")
    env.state.requests[REMOVE_ID] = [entry("x.flac")]

    def fail(_navidrome: object, _playlist_id: str, entry_ids: list[str]) -> None:
        if entry_ids:
            raise OSError(errno.ECONNREFUSED, "Navidrome is down")

    with monkeypatch.context() as patched:
        patched.setattr(navidrome_upkeep, "take_out", fail)
        with pytest.raises(OSError, match="Navidrome is down"):
            env.run(frequent=True)
    env.state.requests[RESTORE_ID] = [entry("x.flac")]
    for _ in range(3):
        env.run(frequent=True)
        assert (env.main / "x.flac").exists()
    assert env.state.requests == {REMOVE_ID: [], RESTORE_ID: []}


@pytest.mark.parametrize("content", ["", "null", "[1]"])
def test_an_unreadable_record_stops_nothing(asked: Env, content: str) -> None:
    env = asked
    trashed(env, env.main / "y.flac", 0)
    day_folder = env.trash / navidrome_upkeep.today().isoformat()
    (day_folder / navidrome_upkeep.TRASH_RECORD).write_text(content)
    (env.main / "x.flac").write_bytes(b"x")
    env.state.requests = {REMOVE_ID: [entry("x.flac")], RESTORE_ID: [entry("y.flac", song="Y")]}
    env.run(frequent=False)
    assert (env.main / "y.flac").exists()
    assert not (env.main / "x.flac").exists()
    assert (day_folder / f"{navidrome_upkeep.TRASH_RECORD}.unreadable").read_text() == content
    assert list(navidrome_upkeep.read_trash_record(day_folder).values()) == ["S"]


def test_a_track_twice_in_a_playlist_is_trashed_once(asked: Env, caplog: pytest.LogCaptureFixture) -> None:
    env = asked
    (env.main / "x.flac").write_bytes(b"x")
    env.state.requests[REMOVE_ID] = [entry("x.flac"), {**entry("x.flac"), "id": "2"}]
    env.run(frequent=True)
    assert not (env.main / "x.flac").exists()
    assert env.state.requests[REMOVE_ID] == []
    assert "Couldn't trash" not in caplog.text


@pytest.mark.parametrize("frequent", [True, False])
def test_a_discovery_track_comes_back_in_the_keep_folder(asked: Env, *, frequent: bool) -> None:
    env = asked
    trashed(env, env.discovery / "Weekly/z.flac", 3)
    env.state.requests[RESTORE_ID] = [entry("Weekly/z.flac", library=2)]
    env.run(frequent=frequent)
    assert (env.keep / "Weekly/z.flac").read_text() == "3"
    # In one scan with the library it left, so that Navidrome knows it as the same track
    assert {"2:Weekly", "1:_to-sort/Weekly"} <= set(env.state.scans[0])


def test_the_weekly_run_keeps_the_missing_entries_of_trashed_tracks(asked: Env) -> None:
    env = asked
    trashed(env, env.discovery / "Weekly/z.flac", 3)
    env.state.missing = [{"id": "Z", "libraryId": 2, "path": "Weekly/z.flac"}, {"id": "Y", "libraryId": 2, "path": "Weekly/y.flac"}]
    env.run(frequent=False)
    assert env.state.deleted_missing == ["Y"]


def test_a_track_trashed_again_keeps_its_missing_entry(asked: Env) -> None:
    env = asked
    old = trashed(env, env.main / "x.flac", 31)
    recent = trashed(env, env.main / "x.flac", 3)
    env.state.missing = [{"id": "X", "libraryId": 1, "path": "x.flac"}]
    env.run(frequent=True)
    assert not old.exists()
    assert recent.exists()
    assert env.state.deleted_missing == []


def test_old_trash_waits_for_a_restore_that_failed(asked: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = asked
    file = trashed(env, env.main / "x.flac", 31)
    env.state.requests[RESTORE_ID] = [entry("x.flac")]
    with monkeypatch.context() as patched:
        patched.setattr(navidrome_upkeep, "move_file", fail_to_move)
        env.run(frequent=True)
    assert file.exists()
    env.run(frequent=True)
    assert (env.main / "x.flac").read_text() == "31"
    assert not file.exists()


def test_a_track_comes_back_though_its_id_went_to_a_better_copy(asked: Env) -> None:
    env = asked
    (env.main / "x.mp3").write_bytes(b"mp3")
    env.state.requests[REMOVE_ID] = [entry("x.mp3")]
    env.run(frequent=True)
    # Navidrome gave the trashed track's id to the copy fetched since
    (env.keep / "x.flac").write_bytes(b"flac")
    env.state.requests[RESTORE_ID] = [entry("_to-sort/x.flac")]
    env.run(frequent=True)
    assert (env.main / "x.mp3").read_bytes() == b"mp3"
    assert (env.keep / "x.flac").read_bytes() == b"flac"
    assert env.state.requests[RESTORE_ID] == []


def test_undoing_the_removal_of_the_better_copy_leaves_the_first_one_in_the_trash(asked: Env) -> None:
    env = asked
    (env.main / "x.mp3").write_bytes(b"mp3")
    env.state.requests[REMOVE_ID] = [entry("x.mp3")]
    env.run(frequent=True)
    (env.keep / "x.flac").write_bytes(b"flac")
    env.state.requests = {REMOVE_ID: [entry("_to-sort/x.flac")], RESTORE_ID: [entry("_to-sort/x.flac")]}
    env.run(frequent=True)
    assert (env.keep / "x.flac").exists()
    assert not (env.main / "x.mp3").exists()
    # Then removed for good and asked back: the copy trashed last comes back
    env.state.requests[REMOVE_ID] = [entry("_to-sort/x.flac")]
    env.run(frequent=True)
    env.state.requests[RESTORE_ID] = [entry("_to-sort/x.flac")]
    env.run(frequent=True)
    assert (env.keep / "x.flac").exists()
    assert not (env.main / "x.mp3").exists()


def test_a_track_both_starred_and_asked_to_go_is_trashed(asked: Env) -> None:
    env = asked
    env.state.starred = ["Weekly/a.flac"]
    env.state.requests[REMOVE_ID] = [entry("Weekly/a.flac", library=2)]
    env.run(frequent=True)
    assert not (env.discovery / "Weekly/a.flac").exists()
    assert not (env.keep / "Weekly/a.flac").exists()


def test_a_track_moved_since_the_last_scan_stays_asked_for(asked: Env) -> None:
    env = asked
    env.state.requests[REMOVE_ID] = [entry("moved.flac")]
    env.run(frequent=True)
    assert env.state.requests[REMOVE_ID]
    # So that the next run knows where it went
    assert env.state.scans == [["1:."]]
    env.state.requests[REMOVE_ID] = [{**entry("moved.flac"), "missing": True}]
    env.run(frequent=True)
    assert env.state.requests[REMOVE_ID] == []


@pytest.fixture
def downloads(env: Env) -> pathlib.Path:
    """The import folder, turned on in the settings, with one finished album."""
    folder = env.root / "downloads/Requested"
    (folder / "Album").mkdir(parents=True)
    (folder / "Album/1.flac").write_bytes(b"one")
    env.settings_file.write_text(env.settings_file.read_text() + f'import_path = "{folder}"\n')
    return folder


def test_downloads_go_to_the_keep_folder(env: Env, downloads: pathlib.Path) -> None:
    (env.root / "downloads/by-hand.flac").write_bytes(b"other")
    env.run(frequent=True)
    assert (env.keep / "Requested/Album/1.flac").read_bytes() == b"one"
    assert not (downloads / "Album/1.flac").exists()
    assert (env.root / "downloads/by-hand.flac").exists()
    assert env.state.scans == [["1:_to-sort"]]


def test_a_download_never_overwrites_another_file(env: Env, downloads: pathlib.Path) -> None:
    landed = env.keep / "Requested/Album"
    landed.mkdir(parents=True)
    (landed / "1.flac").write_bytes(b"different")
    (landed / "2.flac").write_bytes(b"two")
    (downloads / "Album/2.flac").write_bytes(b"two")
    env.run(frequent=True)
    assert (landed / "1.flac").read_bytes() == b"different"
    assert (landed / "1 (2).flac").read_bytes() == b"one"
    assert sorted(file.name for file in landed.iterdir()) == ["1 (2).flac", "1.flac", "2.flac"]
    assert not list(downloads.rglob("*.flac"))


def test_empty_download_folders_go_once_old(env: Env, downloads: pathlib.Path) -> None:
    env.run(frequent=True)
    # Just emptied: slskd may be about to move a file in
    assert (downloads / "Album").exists()
    old = time.time() - 3600
    os.utime(downloads / "Album", (old, old))
    env.run(frequent=True)
    assert not (downloads / "Album").exists()
    assert downloads.exists()


def test_no_download_yet_is_no_error(env: Env, downloads: pathlib.Path) -> None:
    shutil.rmtree(downloads)
    env.run(frequent=True)
    assert not env.state.scans


def test_an_import_folder_inside_a_library_is_refused(env: Env, downloads: pathlib.Path) -> None:
    env.settings_file.write_text(env.settings_file.read_text().replace(f'"{downloads}"', f'"{env.main / "in"}"'))
    with pytest.raises(RuntimeError, match="must be outside every Navidrome library"):
        env.run(frequent=True)


def test_a_download_of_the_same_size_is_not_taken_for_the_same_file(env: Env, downloads: pathlib.Path) -> None:
    landed = env.keep / "Requested/Album"
    landed.mkdir(parents=True)
    (landed / "1.flac").write_bytes(b"two")
    env.run(frequent=True)
    assert (landed / "1 (2).flac").read_bytes() == b"one"
    assert not (downloads / "Album/1.flac").exists()


def test_a_copy_cut_short_leaves_the_download_and_the_rest_goes_on(
    asked: Env, downloads: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = asked
    # The requests table must come last in the file
    lines = env.settings_file.read_text().splitlines(keepends=True)
    env.settings_file.write_text("".join([lines[-1], *lines[:-1]]))
    (env.main / "x.flac").write_bytes(b"x")
    env.state.requests[REMOVE_ID] = [entry("x.flac")]
    rename = pathlib.Path.rename

    def rename_across_drives(self: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
        if self.is_relative_to(downloads):
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(target))
        return rename(self, target)

    def copy_nothing(_source: pathlib.Path, target: pathlib.Path) -> None:
        target.write_bytes(b"")

    monkeypatch.setattr(pathlib.Path, "rename", rename_across_drives)
    monkeypatch.setattr(shutil, "copyfile", copy_nothing)
    env.run(frequent=False)
    assert (downloads / "Album/1.flac").read_bytes() == b"one"
    assert not (env.keep / "Requested/Album/1.flac").exists()
    assert not (env.main / "x.flac").exists()
    # The weekly run got to its end
    assert list(env.discovery.iterdir()) == []


def test_a_download_with_the_longest_name_lands_across_drives(env: Env, downloads: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name = "é" * 125 + ".flac"
    (downloads / name).write_bytes(b"long")

    def rename_across_drives(self: pathlib.Path, target: pathlib.Path) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(target))

    monkeypatch.setattr(pathlib.Path, "rename", rename_across_drives)
    env.run(frequent=True)
    assert (env.keep / "Requested" / name).read_bytes() == b"long"
