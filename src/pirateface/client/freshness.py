"""Say when a repo's .torrent holds other files than the listing's current revision does.

The infohash check cannot see this: a torrent and magnet built from the same old revision always agree. The
listing's current files (GET /api/models/<repo>) show it without reading any payload. This only warns: what is
downloaded or seeded does not change, and a download does not wait for it (warn_in_background).
"""

import atexit
import contextlib
import threading
import time

from pirateface import ui
from pirateface._internal.skip import is_skipped_path
from pirateface.client import api

SHOWN = 8  # differing files named before "and N more"
EXIT_WAIT = 2  # seconds, in all, that checks still running at exit get to print: as long as a rescue's join

_checks = []


def differences(torrent_files, entry, infohash, revision, listed):
    """One line per file where the torrent differs from the listing's current files.

    torrent_files: {path: size}. entry: the site's /api/torrents answer. revision, listed: what api.current_files()
    returned. A size that differs is certain. A file replaced at the same size shows only in the sha256s: the
    torrent carries none for a whole file, so they come from the entry's manifest, when the entry is for this
    infohash, and only for files the listing has a sha256 for.

    A file the torrent leaves out counts only when the entry names another revision and lists no other quants: a
    torrent per quant leaves the other quants' files out on purpose.
    """
    manifest = {}
    if entry.get("infohash") == infohash:
        manifest = {f.get("path"): f.get("sha256") for f in entry.get("files") or []}
    partial = entry.get("revision") == revision or len(entry.get("quants") or []) > 1
    lines = []
    for path, (size, sha256) in sorted(listed.items()):
        if is_skipped_path(path):
            continue  # never packed, so never a difference
        if path not in torrent_files:
            if not partial:
                lines.append(f"{_shown(path)}  not in the torrent")
        elif torrent_files[path] != size:
            lines.append(f"{_shown(path)}  {torrent_files[path]:,} B in the torrent, {size:,} B listed")
        elif sha256 and manifest.get(path) and manifest[path].lower() != sha256.lower():
            lines.append(f"{_shown(path)}  same size, different sha256")
    return lines


def _shown(text):
    """The site's text as one printable line: it goes to a terminal."""
    return text if text.isprintable() else repr(text)


def warn_if_stale(repo_id, torrent_files, infohash, entry):
    """Print the differences, once per torrent, as one block. Silent when the site gives nothing to compare with:
    a check that only warns never stops a download."""
    if not ui.once(("stale torrent", repo_id, infohash)):
        return
    try:
        current = api.current_files(repo_id)
        if not current:
            return
        revision, listed = current
        lines = differences(torrent_files, entry, infohash, revision, listed)
        if not lines:
            return
        built = str(entry.get("revision") or "")
        built = f" (Pirate Face records the torrent at {_shown(built[:12])})" if built and built != revision else ""
        rows = [("stale", f"{repo_id}  the torrent differs from listed revision {_shown(revision[:12])}{built}")]
        rows += [("", line) for line in lines[:SHOWN]]
        if len(lines) > SHOWN:
            rows.append(("", f"and {len(lines) - SHOWN} more"))
        ui.notes(rows)  # one write: another repo's block or a file line never lands inside it
    except Exception:  # the site's answer is data, not a contract: unreadable means nothing to say
        return


def warn_in_background(repo_id, torrent_files, infohash, entry):
    """warn_if_stale() on a daemon thread, so the download it is about never waits for the site. Pass plain data,
    not a torrent handle. warn_if_stale() never raises, so the thread ends without a traceback."""
    t = threading.Thread(target=warn_if_stale, args=(repo_id, torrent_files, infohash, entry), daemon=True)
    t.start()
    _checks.append(t)


@atexit.register
def _wait_for_checks(timeout=EXIT_WAIT):
    """A short download can end before the site answers: the checks still running get `timeout` seconds in all to
    print, then the process exits without them."""
    end = time.monotonic() + timeout
    with contextlib.suppress(KeyboardInterrupt):  # a second Ctrl-C at exit stops the wait, without a traceback
        for t in _checks:
            t.join(max(0, end - time.monotonic()))
