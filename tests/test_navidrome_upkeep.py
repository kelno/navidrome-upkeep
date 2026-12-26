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
import typing
import urllib.parse

import pytest

import navidrome_upkeep

USERNAME = "user"
MAIN_NAVIDROME_PATH = "/music"
PLAYLIST_ID = "P1"


@dataclasses.dataclass
class FakeState:
    """What the fake Navidrome serves and records."""

    discovery_path: str
    starred: list[str] = dataclasses.field(default_factory=list)
    # The starred tracks it has as missing, whether or not they are on disk
    starred_missing: list[str] = dataclasses.field(default_factory=list)
    # The main library's tracks it knows
    known: list[str] = dataclasses.field(default_factory=list)
    scanning: bool = False
    # The error of its last scan, none after one that worked
    scan_error: str = ""
    entries: list[dict[str, object]] = dataclasses.field(default_factory=list)
    missing: list[dict[str, object]] = dataclasses.field(default_factory=list)
    # Recorded calls
    scans: list[list[str]] = dataclasses.field(default_factory=list)
    # What a scan finds, called with its targets
    on_scan: collections.abc.Callable[[list[str]], None] = lambda _targets: None
    deleted_missing: list[str] = dataclasses.field(default_factory=list)
    unlisted: list[str] = dataclasses.field(default_factory=list)
    calls: int = 0
    # The ones it has without the user's star, and whether it fails to look for one
    known_unstarred: list[str] = dataclasses.field(default_factory=list)
    failing_search: bool = False
    # How many removals of missing entries fail, as when a scan still holds the database
    failing_removals: int = 0


def find_songs(state: FakeState, query: dict[str, list[str]]) -> list[dict[str, object]]:
    """The main library's tracks by the start of their path, or the discovery library's starred ones."""
    if query["library_id"] == ["1"]:
        return [
            {"libraryId": 1, "path": path, "starred": path not in state.known_unstarred}
            for path in state.known + state.known_unstarred
            if path.startswith(query["path"][0])
        ]
    return [
        {"libraryId": 2, "starred": True, "path": path, "missing": path in state.starred_missing}
        for path in state.starred
        if "missing" not in query or query["missing"] == [str(path in state.starred_missing).lower()]
    ]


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
            else:
                # Without ids, the real Navidrome would remove every missing track
                assert url.path == "/api/missing", url.path
                assert ids, "DELETE /api/missing without ids"
                if state.failing_removals:
                    state.failing_removals -= 1
                    self.send_response(500)
                    self.end_headers()
                    return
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
                "/api/song": find_songs(state, query) if url.path == "/api/song" else [],
                "/api/missing": state.missing,
                "/api/playlist": [
                    {"id": "P0", "name": "delete", "ownerName": "someone else"},
                    {"id": PLAYLIST_ID, "name": "delete", "ownerName": USERNAME},
                ],
                f"/api/playlist/{PLAYLIST_ID}/tracks": state.entries,
                "/rest/getScanStatus": {
                    "subsonic-response": {"status": "ok", "scanStatus": {"scanning": state.scanning, "error": state.scan_error}}
                },
                "/rest/startScan": {"subsonic-response": {"status": "ok"}},
            }
            if url.path == "/rest/startScan":
                state.scans.append(query.get("target", []))
                state.on_scan(state.scans[-1])
            if url.path not in answers or (state.failing_search and "path" in query):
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
    env.state.known = ["_to-sort/Weekly/a.flac"]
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
    # Before and after emptying it
    assert env.state.scans == [["2:"], ["2:"]]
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


def trashed(env: Env, track: pathlib.Path, days_ago: int) -> pathlib.Path:
    """Put a file in the trash, as if the track had been trashed that long ago. It holds the number of days."""
    day = navidrome_upkeep.today() - datetime.timedelta(days=days_ago)
    file = env.trash / day.isoformat() / track.resolve().relative_to("/")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(str(days_ago))
    return file


def entry(path: str, *, library: int = 1) -> dict[str, object]:
    """An entry of the delete playlist, alone in it."""
    return {"id": "1", "mediaFileId": "S", "libraryId": library, "path": path}


def rename_across_drives(self: pathlib.Path, target: pathlib.Path) -> None:
    raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(target))


def test_a_track_trashed_again_keeps_its_missing_entry(env: Env) -> None:
    old = trashed(env, env.main / "x.flac", 31)
    recent = trashed(env, env.main / "x.flac", 3)
    env.state.missing = [{"id": "X", "libraryId": 1, "path": "x.flac"}]
    env.run(frequent=True)
    assert not old.exists()
    assert recent.exists()
    assert env.state.deleted_missing == []


def test_a_track_both_starred_and_to_delete_is_trashed(env: Env) -> None:
    env.state.starred = ["Weekly/a.flac"]
    env.state.entries = [entry("Weekly/a.flac", library=2)]
    env.run(frequent=True)
    day_folder = env.trash / navidrome_upkeep.today().isoformat()
    assert (day_folder / (env.discovery / "Weekly/a.flac").resolve().relative_to("/")).read_bytes() == b"a" * 100
    assert not (env.discovery / "Weekly/a.flac").exists()
    assert not (env.keep / "Weekly/a.flac").exists()


def test_a_track_renamed_since_the_last_scan_stays_in_the_playlist_until_a_rescan(env: Env) -> None:
    env.state.entries = [entry("moved.flac")]
    env.run(frequent=True)
    assert env.state.entries
    assert env.state.scans == [["1:."]]
    # The rescan found it under its new name
    (env.main / "renamed.flac").write_bytes(b"x")
    env.state.entries = [entry("renamed.flac")]
    env.run(frequent=True)
    assert not (env.main / "renamed.flac").exists()
    # Or not at all
    env.state.entries = [{**entry("moved.flac"), "missing": True}]
    env.run(frequent=True)
    assert env.state.entries == []


def test_a_track_twice_in_the_playlist_is_trashed_once(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    (env.main / "x.flac").write_bytes(b"x")
    env.state.entries = [entry("x.flac"), {**entry("x.flac"), "id": "2"}]
    env.run(frequent=True)
    assert not (env.main / "x.flac").exists()
    assert env.state.entries == []
    assert "Couldn't trash" not in caplog.text


def test_a_copy_cut_short_leaves_the_track_and_the_rest_goes_on(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    (env.main / "x.flac").write_bytes(b"x")
    env.state.entries = [entry("x.flac")]

    def copy_nothing(_source: pathlib.Path, target: pathlib.Path) -> None:
        target.write_bytes(b"")

    monkeypatch.setattr(pathlib.Path, "rename", rename_across_drives)
    monkeypatch.setattr(shutil, "copyfile", copy_nothing)
    env.run(frequent=False)
    assert (env.main / "x.flac").exists()
    assert env.state.entries
    # The weekly run got to its end
    assert list(env.discovery.iterdir()) == []


def test_a_track_with_the_longest_name_is_kept_across_drives(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    name = "é" * 125 + ".flac"
    (env.discovery / "Weekly" / name).write_bytes(b"long")
    env.state.starred = [f"Weekly/{name}"]
    monkeypatch.setattr(pathlib.Path, "rename", rename_across_drives)
    env.run(frequent=True)
    assert (env.keep / "Weekly" / name).read_bytes() == b"long"


@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("starred", [True, False])
def test_the_weekly_run_spares_a_discovery_track_it_could_not_trash(
    env: Env, monkeypatch: pytest.MonkeyPatch, *, full: bool, starred: bool
) -> None:
    env.state.entries = [entry("Weekly/a.flac", library=2)]
    if starred:
        # Even with a copy already kept, which would make the discovery one go
        env.state.starred = ["Weekly/a.flac"]
        (env.keep / "Weekly").mkdir()
        (env.keep / "Weekly/a.flac").write_bytes(b"a" * 100)

    def copy_nothing(_source: pathlib.Path, target: pathlib.Path) -> None:
        target.write_bytes(b"")
        if full:
            raise OSError(errno.ENOSPC, "No space left", str(target))

    with monkeypatch.context() as patched:
        patched.setattr(pathlib.Path, "rename", rename_across_drives)
        patched.setattr(shutil, "copyfile", copy_nothing)
        env.run(frequent=False)
    assert [file.name for file in env.discovery.rglob("*") if file.is_file()] == ["a.flac"]
    assert env.state.entries
    env.run(frequent=False)
    day_folder = env.trash / navidrome_upkeep.today().isoformat()
    assert (day_folder / (env.discovery / "Weekly/a.flac").resolve().relative_to("/")).read_bytes() == b"a" * 100
    assert list(env.discovery.iterdir()) == []


def test_the_weekly_run_spares_a_discovery_track_already_in_todays_trash(env: Env) -> None:
    earlier = trashed(env, env.discovery / "Weekly/a.flac", 0)
    env.state.entries = [entry("Weekly/a.flac", library=2)]
    env.run(frequent=False)
    assert (env.discovery / "Weekly/a.flac").exists()
    assert earlier.exists()


def test_the_weekly_run_spares_a_starred_track_whose_place_is_taken(env: Env) -> None:
    (env.keep / "Weekly").mkdir()
    (env.keep / "Weekly/a.flac").write_bytes(b"other")
    env.state.starred = ["Weekly/a.flac"]
    env.run(frequent=False)
    assert (env.discovery / "Weekly/a.flac").read_bytes() == b"a" * 100
    assert (env.keep / "Weekly/a.flac").read_bytes() == b"other"
    assert not (env.discovery / "Weekly/b.flac").exists()


def fail_to_stat(monkeypatch: pytest.MonkeyPatch, broken: pathlib.Path) -> None:
    """Make a folder, and all it holds, answer with an I/O error."""
    real_stat, real_scandir, real_listdir = os.stat, os.scandir, os.listdir

    def check(path: object) -> None:
        if isinstance(path, str | os.PathLike) and pathlib.Path(os.fsdecode(path)).is_relative_to(broken):
            raise OSError(errno.EIO, "drive down", str(path))

    def stat(path: str, *args: typing.Any, **kwargs: typing.Any) -> object:
        check(path)
        return real_stat(path, *args, **kwargs)

    def scandir(path: str = ".") -> object:
        check(path)
        return real_scandir(path)

    def listdir(path: str = ".") -> object:
        check(path)
        return real_listdir(path)

    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "listdir", listdir)


@pytest.mark.parametrize("broken", ["", "3", "3/deep"])
def test_a_trash_that_cannot_be_read_removes_no_missing_entry(env: Env, monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    old = trashed(env, env.main / "Artist/x.flac", 31)
    recent = trashed(env, env.main / "Artist/x.flac", 3)
    env.state.missing = [{"id": "X", "libraryId": 1, "path": "Artist/x.flac"}]
    day_folder = env.trash / (navidrome_upkeep.today() - datetime.timedelta(days=3)).isoformat()
    with monkeypatch.context() as patched:
        fail_to_stat(patched, {"": env.trash, "3": day_folder, "3/deep": recent.parent}[broken])
        with pytest.raises(OSError, match="drive down"):
            env.run(frequent=True)
    assert env.state.deleted_missing == []
    assert old.exists()


def test_a_library_that_cannot_be_read_drops_no_track_from_the_playlist(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    (env.main / "Artist").mkdir()
    (env.main / "Artist/x.flac").write_bytes(b"x")
    env.state.entries = [entry("Artist/x.flac")]
    with monkeypatch.context() as patched:
        fail_to_stat(patched, env.main / "Artist")
        with pytest.raises(OSError, match="drive down"):
            env.run(frequent=True)
    assert env.state.entries
    assert not env.state.scans


@pytest.mark.parametrize("starred", [True, False])
def test_a_place_that_cannot_be_read_once_is_not_taken_for_a_free_one(env: Env, monkeypatch: pytest.MonkeyPatch, *, starred: bool) -> None:
    if starred:
        taken = env.keep / "Weekly/a.flac"
        taken.parent.mkdir()
        taken.write_bytes(b"0")
        env.state.starred = ["Weekly/a.flac"]
    else:
        taken = trashed(env, env.discovery / "Weekly/a.flac", 0)
        env.state.entries = [entry("Weekly/a.flac", library=2)]
    real_stat = os.stat
    failures = [OSError(errno.EIO, "drive down")]

    def stat(path: str, *args: typing.Any, **kwargs: typing.Any) -> object:
        if failures and str(path) == str(taken.resolve()) and kwargs.get("follow_symlinks", True):
            raise failures.pop()
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    with pytest.raises(OSError, match="drive down"):
        env.run(frequent=False)
    assert taken.read_bytes() == b"0"
    assert (env.discovery / "Weekly/a.flac").exists()


@pytest.mark.parametrize("frequent", [True, False])
def test_a_starred_track_navidrome_wrongly_has_as_missing_is_kept(env: Env, *, frequent: bool) -> None:
    env.state.starred = env.state.starred_missing = ["Weekly/a.flac"]
    env.run(frequent=frequent)
    assert (env.keep / "Weekly/a.flac").read_bytes() == b"a" * 100


def test_a_starred_track_gone_for_good_is_not_warned_about(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    env.state.starred = env.state.starred_missing = ["Weekly/gone.flac"]
    env.run(frequent=True)
    assert "Starred but not on disk" not in caplog.text


@pytest.mark.parametrize("star", ["Weekly/b.flac", "Weekly/deep/d.flac"])
def test_a_track_starred_while_the_weekly_run_moves_others_is_spared(env: Env, monkeypatch: pytest.MonkeyPatch, star: str) -> None:
    (env.discovery / "Weekly/deep").mkdir()
    (env.discovery / "Weekly/deep/d.flac").write_bytes(b"d")
    env.state.starred = ["Weekly/a.flac"]
    real_move = navidrome_upkeep.move_file

    def move_while_the_user_stars(source: pathlib.Path, target: pathlib.Path) -> None:
        real_move(source, target)
        env.state.starred = ["Weekly/a.flac", star]

    monkeypatch.setattr(navidrome_upkeep, "move_file", move_while_the_user_stars)
    env.run(frequent=False)
    assert [file for file in env.discovery.rglob("*") if file.is_file()] == [env.discovery / star]
    env.run(frequent=True)
    assert (env.keep / star).exists()


@pytest.mark.parametrize("starred", [True, False])
def test_the_weekly_run_finds_a_discovery_track_renamed_since_the_last_scan(env: Env, *, starred: bool) -> None:
    (env.discovery / "Weekly/a.flac").rename(env.discovery / "Weekly/renamed.flac")

    def find_the_new_name(_targets: list[str]) -> None:
        if starred:
            env.state.starred = ["Weekly/renamed.flac"]
        elif env.state.entries:
            env.state.entries = [entry("Weekly/renamed.flac", library=2)]

    if starred:
        env.state.starred = ["Weekly/a.flac"]
    else:
        env.state.entries = [entry("Weekly/a.flac", library=2)]
    env.state.on_scan = find_the_new_name
    env.run(frequent=False)
    day_folder = env.trash / navidrome_upkeep.today().isoformat()
    kept, in_trash = env.keep / "Weekly/renamed.flac", day_folder / (env.discovery / "Weekly/renamed.flac").resolve().relative_to("/")
    assert (kept if starred else in_trash).read_bytes() == b"a" * 100


def test_a_scan_that_failed_is_done_again_by_the_next_run(env: Env) -> None:
    env.state.starred = ["Weekly/a.flac"]
    env.state.known = ["_to-sort/Weekly/a.flac"]
    env.state.scan_error = "database is locked"
    with pytest.raises(RuntimeError, match="database is locked"):
        env.run(frequent=True)
    env.state.starred = []
    env.state.scan_error = ""
    env.run(frequent=True)
    assert env.state.scans == [["2:", "1:_to-sort"]] * (navidrome_upkeep.ATTEMPTS + 1)


def test_an_older_failed_scan_does_not_stop_a_run(env: Env) -> None:
    env.state.starred = ["Weekly/a.flac"]
    env.state.scan_error = "database is locked"

    def work(_targets: list[str]) -> None:
        env.state.scan_error = ""

    env.state.on_scan = work
    env.state.known = ["_to-sort/Weekly/a.flac"]
    env.run(frequent=True)
    assert not (env.root / "pending").exists()


def test_a_missing_entry_whose_file_is_there_stays(env: Env) -> None:
    # Moved to the keep folder, but Navidrome couldn't read that folder in its last scan: this entry holds the star
    (env.keep / "Weekly").mkdir()
    (env.keep / "Weekly/kept.flac").write_bytes(b"k")
    # Still in the discovery folder after the weekly run, where another file has its place in the keep folder
    (env.keep / "Weekly/a.flac").write_bytes(b"other")
    env.state.starred = env.state.starred_missing = ["Weekly/a.flac"]
    env.state.missing = [{"id": name, "libraryId": 2, "path": f"Weekly/{name}.flac"} for name in ("kept", "a", "b")]
    env.run(frequent=False)
    assert env.state.deleted_missing == ["b"]


def test_a_trashed_track_copied_back_keeps_its_entry_once_the_trash_is_deleted(env: Env) -> None:
    old = trashed(env, env.main / "x.flac", 31)
    (env.main / "x.flac").write_bytes(b"x")
    env.state.missing = [{"id": "X", "libraryId": 1, "path": "x.flac"}]
    env.run(frequent=True)
    assert not old.exists()
    assert env.state.deleted_missing == []


def test_a_playlist_edited_while_its_tracks_move_loses_only_the_trashed_ones(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("x", "y", "z"):
        (env.main / f"{name}.flac").write_bytes(b"x")

    def numbered(*names: str) -> list[dict[str, object]]:
        """The playlist's entries, whose ids are their places in it, as in Navidrome."""
        return [{"id": str(place), "mediaFileId": name, "libraryId": 1, "path": f"{name}.flac"} for place, name in enumerate(names, 1)]

    env.state.entries = numbered("x", "y")
    real_move = navidrome_upkeep.move_file

    def move_while_the_user_edits(source: pathlib.Path, target: pathlib.Path) -> None:
        real_move(source, target)
        env.state.entries = numbered("z", "y")

    monkeypatch.setattr(navidrome_upkeep, "move_file", move_while_the_user_edits)
    env.run(frequent=True)
    assert [entry["mediaFileId"] for entry in env.state.entries] == ["z"]
    assert (env.main / "z.flac").exists()


@pytest.mark.parametrize("frequent", [True, False])
def test_a_kept_track_its_scan_missed_is_scanned_again(env: Env, *, frequent: bool) -> None:
    env.state.starred = ["Weekly/a.flac"]
    # Navidrome saw it go, but couldn't read the keep folder, and only logged that
    env.state.missing = [{"id": "a", "libraryId": 2, "path": "Weekly/a.flac"}]
    env.run(frequent=frequent)
    assert env.state.deleted_missing == []
    env.state.starred = []
    env.state.scans = []
    env.run(frequent=True)
    assert env.state.scans == [["2:", "1:_to-sort"]]
    # Each weekly run has another go, rather than every frequent one
    env.run(frequent=True)
    assert len(env.state.scans) == 1
    env.run(frequent=False)
    env.run(frequent=True)
    assert env.state.scans[1:] == [["2:"], ["2:"], ["2:", "1:_to-sort"]]


def test_a_second_download_of_a_kept_track_loses_its_missing_entry(env: Env) -> None:
    (env.keep / "Weekly").mkdir()
    (env.keep / "Weekly/a.flac").write_bytes(b"a" * 100)
    env.state.known = ["_to-sort/Weekly/a.flac"]
    env.state.missing = [{"id": "again", "libraryId": 2, "path": "Weekly/a.flac"}]
    env.run(frequent=False)
    assert env.state.deleted_missing == ["again"]


def test_a_removal_of_missing_entries_that_fails_once_does_not_fail_the_run(env: Env) -> None:
    env.state.missing = [{"id": "b", "libraryId": 2, "path": "Weekly/b.flac"}]
    env.state.failing_removals = 1
    env.run(frequent=False)
    assert env.state.deleted_missing == ["b"]


def test_a_scan_that_fails_once_does_not_fail_the_run(env: Env) -> None:
    errors = ["", "database is locked"]

    def work(_targets: list[str]) -> None:
        env.state.scan_error = errors.pop() if errors else ""

    env.state.on_scan = work
    env.run(frequent=False)
    assert list(env.discovery.iterdir()) == []


def test_a_pending_scan_of_a_library_navidrome_no_longer_has_is_dropped(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    (env.root / "pending").write_text("9:\n1:Artist\n")
    env.run(frequent=True)
    assert env.state.scans == [["1:Artist"]]
    assert "9:" in caplog.text
    (env.root / "pending").write_text("9:\n")
    env.run(frequent=True)
    assert len(env.state.scans) == 1
    assert not (env.root / "pending").exists()


def test_a_keep_folder_that_cannot_be_read_spares_the_missing_entry(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.state.missing = [{"id": "b", "libraryId": 2, "path": "Weekly/b.flac"}]
    (env.keep / "Weekly").mkdir()
    with monkeypatch.context() as patched:
        fail_to_stat(patched, env.keep / "Weekly")
        env.run(frequent=False)
    assert env.state.deleted_missing == []


def test_removing_the_entry_of_a_starred_track_is_told(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    env.state.missing = [{"id": "s", "libraryId": 2, "path": "Weekly/vanished.flac", "starred": True}]
    env.run(frequent=False)
    assert env.state.deleted_missing == ["s"]
    assert "Weekly/vanished.flac" in caplog.text


def test_two_tracks_of_one_file_both_leave_the_playlist(env: Env) -> None:
    (env.main / "x.flac").write_bytes(b"x")
    (env.main / "link.flac").symlink_to(env.main / "x.flac")
    env.state.entries = [entry("x.flac"), {**entry("link.flac"), "id": "2", "mediaFileId": "L"}]
    env.run(frequent=True)
    assert env.state.entries == []


def test_a_pending_scan_navidrome_cannot_read_never_blocks_the_runs(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    # A folder's name may hold what only looks like a line end, or a true one, and a killed run may leave a line half written
    (env.root / "pending").write_text("1:One\u2028folder\n1:Two\nfolders\n1")
    env.run(frequent=True)
    assert env.state.scans == [["1:One\u2028folder", "1:Two"]]
    assert "folders" in caplog.text
    assert not (env.root / "pending").exists()


def test_pending_scans_that_cannot_be_read_once_stop_the_weekly_run(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    pending = env.root / "pending"
    pending.write_text("2:\n")
    with monkeypatch.context() as patched:
        fail_to_stat(patched, pending)
        with pytest.raises(OSError, match="drive down"):
            env.run(frequent=False)
    assert (env.discovery / "Weekly/a.flac").exists()


def test_a_pending_line_cut_short_does_not_spoil_the_next_ones(env: Env) -> None:
    (env.root / "pending").write_text("2")
    env.run(frequent=False)
    # Before and after emptying the discovery folder
    assert env.state.scans == [["2:"], ["2:"]]


@pytest.mark.parametrize("failing", [True, False])
@pytest.mark.parametrize("frequent", [True, False])
def test_a_kept_track_is_scanned_again_when_its_star_is_not_found_on_it(env: Env, *, frequent: bool, failing: bool) -> None:
    env.state.starred = ["Weekly/a.flac"]
    # Seen as a new track, by a scan of the main library only, or not known, since Navidrome didn't answer
    env.state.known_unstarred = ["_to-sort/Weekly/a.flac"]
    env.state.failing_search = failing
    env.run(frequent=frequent)
    env.state.starred, env.state.scans = [], []
    env.run(frequent=True)
    assert env.state.scans == [["2:", "1:_to-sort"]]


def test_a_track_whose_move_was_cut_before_its_end_is_checked_too(env: Env) -> None:
    (env.keep / "Weekly").mkdir()
    (env.keep / "Weekly/a.flac").write_bytes(b"a" * 100)
    env.state.starred = ["Weekly/a.flac"]
    env.run(frequent=True)
    env.state.starred, env.state.scans = [], []
    env.run(frequent=True)
    assert env.state.scans == [["2:", "1:_to-sort"]]


def test_a_pending_line_of_any_characters_is_read(env: Env) -> None:
    # A carriage return in a folder's name, and a line cut in the middle of a character
    (env.root / "pending").write_bytes("1:One\rTwo\n1:Café".encode()[:-1])
    env.run(frequent=True)
    assert env.state.scans == [["1:One\rTwo", "1:Caf\ufffd"]]
