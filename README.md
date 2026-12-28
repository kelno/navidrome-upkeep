# navidrome-upkeep

*This project is vibe-coded: written by Claude, Anthropic's AI.*

A companion script for [Explo](https://github.com/LumePart/Explo) and [Navidrome](https://www.navidrome.org/). Explo downloads a weekly discovery playlist into a Navidrome library of its own and never deletes anything. This script:

- **keeps what you star**: every few minutes, it moves the discovery tracks you starred to a folder of your main library (a "to sort" folder, say): the star is only the signal;
- **empties the discovery library** before each weekly run, once the starred tracks are safe;
- **deletes from any player** (optional): add a track to a playlist, such as `delete`, and within minutes it moves to a dated trash folder outside your libraries, where it stays 30 days (or what you set) before it's deleted for good.

Written against Navidrome 0.64, with the discovery folder added as a second library. Standard library only: Python 3.13 or later, on Linux (it uses `fcntl` and `systemctl`).

## How it works

Run with its settings file as argument, in one of two modes:

- **weekly** (`navidrome_upkeep.py settings.toml`), just before Explo, for example as the Explo service's `ExecStartPre`: trashes the delete playlist's tracks, keeps the starred ones, empties the discovery folder, rescans, then removes the deleted tracks from Navidrome's missing files. A discovery track that couldn't be trashed, or kept because another file has its place, stays there for the next run. If anything else fails before the discovery folder is emptied, nothing is deleted. Whatever step fails, the service fails too.
- **frequent** (`navidrome_upkeep.py --frequent settings.toml`), every few minutes from a systemd timer: everything but emptying the discovery folder. It does nothing while the weekly service runs, while another run holds the lock, or while Navidrome scans; the next run catches up.

Navidrome only notices a moved file when it rescans. The script rescans only the folders it changed, never a whole library. A track moved between libraries within one scan stays the same track for Navidrome, with its play counts, playlist entries and star.

**Keeping**: the track moves from `<discovery_path>/Weekly-Exploration/x.flac` to `<keep_path>/Weekly-Exploration/x.flac`. A track starred by mistake moves all the same. Navidrome recognises a moved track by its tags: a kept track retagged before the rescan is seen as a new track, and the old one stays in Settings > Missing Files.

**Deleting**: the track moves to `<trash_path>/<date>/<its path on the server>`, for example `<trash_path>/2026-11-20/mnt/music/Artist/Album/x.flac`, and leaves the playlist. One that can't be moved is tried again at each run: until then, its path waits in the pending trash file, named after `pending_scan_file` with `.trash` added, and a frequent run ends as failed, after its other steps, so that whatever watches your services can tell you. A track that is both starred and to delete is deleted. Navidrome then shows it as missing, keeping its stars and play counts. To bring it back, move it back to its old path: the next scan finds it with its history. After `trash_days`, the day's folder is deleted, and only then are its tracks removed from Navidrome's missing files, except those of the discovery library, which the next weekly run removes. This needs Navidrome to keep missing files, which is its default (`Scanner.PurgeMissing = "never"`): with `always`, every scan would forget them at once. Album folders left empty stay where they are.

## Settings

A TOML file. Every key is required, except `delete_playlist` and `trash_path`, which go together, and `delete_playlist_owner`.

```toml
# Navidrome's address
navidrome_url = "http://127.0.0.1:4533"
# Explo's env file: the script logs in with its SYSTEM_USERNAME and SYSTEM_PASSWORD. Stars are per user,
# and that user must be a Navidrome admin (the script lists libraries, starts scans and removes missing files)
login_file = "/srv/explo/env"
# Explo's download folder, added to Navidrome as a library of its own
discovery_path = "/srv/explo/discovery"
# Where starred tracks go: a folder inside the main library
keep_path = "/mnt/music/_to-sort"
# The main library, as this script sees it, and as Navidrome sees it (its path in Navidrome's container, say)
main_library_path = "/mnt/music"
main_library_navidrome_path = "/music"
# How long a run waits for Navidrome's rescan before failing
scan_timeout_minutes = 60
# The systemd service that runs Explo, which the frequent mode waits out
weekly_service = "explo.service"
# Files of the script's own, writable by the user it runs as
lock_file = "/srv/explo/navidrome-upkeep.lock"
pending_scan_file = "/srv/explo/navidrome-upkeep.pending-scan"
# Days a deleted track waits in the trash
trash_days = 30
# Deleting (optional): the playlist, and the trash folder, outside every Navidrome library. The trash is best
# on the same drive as the main library, so that a move is a rename
delete_playlist = "delete"
trash_path = "/mnt/music-trash"
# The Navidrome user that playlist belongs to (optional): without it, the one the script logs in as. To share the
# playlist with an account that isn't an admin, such as an assistant's, make it that account's: Navidrome lets a user
# add tracks to their own playlists only, and an admin to anyone's
delete_playlist_owner = "assistant"
```

Every library other than the main one must be at the same path for the script and for Navidrome. If a library is on a drive that can be unmounted, the services must not run without it (`ConditionPathIsMountPoint=`): a track missing from an empty folder counts as gone, and the script forgets it was to be deleted.

## Development

```sh
uv sync
uv run ruff check
uv run ruff format --check
uv run basedpyright
uv run pytest
```

Why the script is the way it is: the decision records in [`docs/decisions/`](docs/decisions/README.md).

The tests run the script against a fake Navidrome and a fake `systemctl`, on temporary folders, so they need Linux (or WSL). CI runs all of the above on each push.
