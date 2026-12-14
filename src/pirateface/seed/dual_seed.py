"""pf seed --dual-seed: add the Packing Standard v1.1 torrent alongside your 1.0 torrent, keeping both active.

The 1.1 twin (info.name = <org>--<repo>@<commit_12>) is fetched directly from Pirate Face by the 1.0 torrent's
v1 infohash so piece length, pad convention, and dotfile filtering match the site's 1.1 torrent byte for byte
without re-hashing locally. Both hybrid 1.0 and v1-only 1.0 torrents are covered.

No data is copied: for multi-file 1.0 torrents, <save_path>/<new_name> is a same-filesystem directory symlink
to the 1.0 folder (on Windows, an NTFS junction point via mklink /J, which needs no admin rights). For
single-file v1-only 1.0 torrents, <save_path>/<new_name>/ holds a link to the single file. The 1.1 twin is
added paused, rechecked against the existing bytes, and started only on 100% verification; the 1.0 torrent is
never removed."""

import contextlib
import os
import re
import subprocess
from pathlib import Path

from pirateface import ui
from pirateface._internal.files import size_matches
from pirateface._internal.folders import packing_name, repo_folder
from pirateface.client import api, torrent
from pirateface.config import API
from pirateface.seed import clients, package, user
from pirateface.seed.upgrade.models import _qbittorrent
from pirateface.seed.user import SeedError

_V11_SUFFIX = re.compile(r"@[0-9a-f]{12}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)


def _is_v11_name(name):
    """True when a torrent root name already ends in the Packing Standard v1.1 @<commit_12> suffix."""
    return isinstance(name, str) and bool(_V11_SUFFIX.search(name))


def _v1_hash(entry):
    """The 40-char v1 infohash of a qBittorrent entry, or None for a v2-only torrent (e.g. a per-file swarm)."""
    if entry.get("infohash_v2"):
        return entry.get("infohash_v1") or None
    return entry.get("infohash_v1") or entry.get("hash") or None


def _is_junction(path):
    return getattr(os.path, "isjunction", None) is not None and os.path.isjunction(path)


def _is_link(path):
    return path.is_symlink() or _is_junction(path)


def _remove_dir_link(link):
    if os.name == "nt" and _is_junction(link):
        with contextlib.suppress(OSError):
            link.rmdir()
    else:
        with contextlib.suppress(OSError):
            link.unlink(missing_ok=True)


def _v11_infohash(status):
    """Extract the 40-char v1 infohash of the 1.1 twin from GET /api/torrents/<old_v1>, or None.

    Backend contract (Step 2/3): GET /api/torrents/<old_v1> returns a 1.1 twin infohash in
    `v11Infohash` (or `v11_infohash`), or via `supersededBy` once cut over. Callers always verify
    that the downloaded .torrent's info.name is `<org>--<repo>@<commit_12>`, so a 1.0 supersededBy
    is never mistaken for a 1.1 twin."""
    if not isinstance(status, dict):
        return None
    for field in ("v11Infohash", "v11_infohash", "supersededBy"):
        value = status.get(field)
        if isinstance(value, str) and _HEX40.fullmatch(value):
            return value.lower()
    return None


def _expected_v11_name_ok(repo, new_name, status):
    """True when new_name matches Packing Standard v1.1 (<org>--<repo>@<commit_12>) for repo."""
    revision = status.get("revision") if isinstance(status, dict) else None
    if isinstance(revision, str) and _HEX40.fullmatch(revision):
        return new_name == packing_name(repo, revision)
    prefix = f"{repo_folder(repo)}@" if "/" in repo else f"{repo}@"
    return new_name.startswith(prefix) and len(new_name) == len(prefix) + 12 and _is_v11_name(new_name)


def _v11_torrent_bytes(repo, old_v1, status, trackers):
    """Fetch the authoritative v1.1 .torrent from Pirate Face for old_v1, with this account's trackers.

    One seam for the server v1.1 mapping: resolves the twin infohash from GET /api/torrents/<old_v1>,
    downloads /api/torrents/<new_v1>.torrent, and validates its info.name and infohash."""
    twin_v1 = _v11_infohash(status)
    if not twin_v1 or twin_v1 == old_v1.lower():
        raise SeedError(f"{repo}: the site has not published a v1.1 twin for {old_v1} yet")
    raw = api.download(f"/api/torrents/{twin_v1}.torrent")
    if not raw:
        raise SeedError(f"{repo}: could not download the v1.1 .torrent ({twin_v1}) from {API}")
    try:
        new_name, new_v1, _new_v2, _single = package.info(raw)
    except RuntimeError as e:
        raise SeedError(f"{repo}: downloaded v1.1 .torrent ({twin_v1}) could not be read: {e}") from e
    if new_v1.lower() == old_v1.lower():
        raise SeedError(f"{repo}: the site's v1.1 .torrent has the same infohash as 1.0 ({old_v1})")
    if new_v1.lower() != twin_v1:
        raise SeedError(f"{repo}: downloaded v1.1 .torrent has infohash {new_v1}, expected {twin_v1}")
    if not _expected_v11_name_ok(repo, new_name, status):
        raise SeedError(f"{repo}: the site's mapped .torrent ({new_name!r}) is not a v1.1 twin yet")
    return package.with_trackers(raw, trackers), new_name, new_v1


def _source_root(entry, save_dir, old_v1):
    """The on-disk root (folder or single file) of the 1.0 torrent in qBittorrent."""
    content_path = entry.get("content_path")
    if content_path:
        path = Path(content_path)
        if path.exists():
            return path
    name = entry.get("name")
    if name:
        path = save_dir / name
        if path.exists():
            return path
    old = api.download(f"/api/torrents/{old_v1}.torrent")
    if old:
        old_name = package.info(old)[0]
        path = save_dir / old_name
        if path.exists():
            return path
    raise SeedError(f"could not locate the 1.0 files on disk under {save_dir}")


def _verify_on_disk(repo, source_path, files):
    """Confirm every file named by the 1.1 .torrent exists on disk at source_path with matching size."""
    if source_path.is_file():
        if len(files) != 1:
            raise SeedError(f"{repo}: 1.0 is a single file ({source_path}), but the 1.1 .torrent lists {len(files)}")
        if not size_matches(source_path, files[0][1]):
            raise SeedError(f"{source_path} is missing or has the wrong size")
        return
    if not source_path.is_dir():
        raise SeedError(f"{source_path} does not exist on disk")
    for rel, size, _ in files:
        if not size_matches(source_path / rel, size):
            raise SeedError(f"{source_path / rel} is missing or has the wrong size")


class _CollisionError(Exception):
    """<save_dir>/<new_name> is already linked to a different folder in the same save_dir (multi-quant collision)."""


def _create_dir_link(link, source_path, save_dir):
    """Create a directory symlink (POSIX) or NTFS junction point (Windows) at link -> source_path."""
    if os.name == "nt":
        link_abs = str(link.resolve(strict=False))
        target_abs = str(source_path.resolve(strict=True))
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", link_abs, target_abs],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"mklink exited {proc.returncode}"
            raise SeedError(f"could not create junction {link} -> {target_abs}: {detail}")
        return
    target = source_path.name if source_path.parent == save_dir else str(source_path.resolve(strict=True))
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as e:
        raise SeedError(f"could not link {link} to {target}: {e}") from e


def _prepare_dir_link(save_dir, new_name, source_path, *, dry_run):
    """Validate or create <save_dir>/<new_name> -> source_path. Returns a rollback callable (no-op if reused)."""
    link = save_dir / new_name
    target_real = source_path.resolve(strict=True)
    save_real = save_dir.resolve(strict=True)
    if link.exists() or _is_link(link):
        if _is_link(link):
            try:
                resolved = link.resolve(strict=True)
            except OSError:
                raise SeedError(f"{link} already exists as a broken link; remove it first") from None
            if resolved == target_real:
                return lambda: None  # safe reuse; never unlink a link we did not create
            if resolved.is_dir() and resolved.parent == save_real:
                raise _CollisionError(
                    f"{link} is already linked to {resolved.name} (another torrent/quant in {save_dir}); "
                    "move one quant to its own folder to dual-seed both"
                )
            raise SeedError(f"{link} already links to {resolved}, not {source_path}; remove it first")
        raise SeedError(f"{link} already exists and is not a link to {source_path}; remove or move it first")
    if dry_run:
        return lambda: None
    _create_dir_link(link, source_path, save_dir)
    return lambda: _remove_dir_link(link)


def _prepare_single_file_link(save_dir, new_name, source_path, rel, *, dry_run):
    """Validate or create <save_dir>/<new_name>/<rel> -> source_path for a single-file 1.0 torrent."""
    root = save_dir / new_name
    file_link = root / rel
    target_real = source_path.resolve(strict=True)
    save_real = save_dir.resolve(strict=True)
    if _is_link(root):
        try:
            resolved = root.resolve(strict=True)
        except OSError:
            raise SeedError(f"{root} already exists as a broken link; remove it first") from None
        if resolved.is_dir() and resolved.parent == save_real:
            raise _CollisionError(
                f"{root} is already linked to {resolved.name} (another torrent/quant in {save_dir}); "
                "move one quant to its own folder to dual-seed both"
            )
        raise SeedError(f"{root} already exists as a link to {resolved}; remove it first")
    if root.exists() and not root.is_dir():
        raise SeedError(f"{root} already exists as a file; remove or move it first")
    if file_link.exists() or _is_link(file_link):
        try:
            same = file_link.resolve(strict=True) == target_real or file_link.samefile(target_real)
        except OSError:
            same = False
        if same:
            return lambda: None
        raise SeedError(f"{file_link} already exists and does not point to {source_path}; remove it first")
    if dry_run:
        return lambda: None
    dir_created = not root.exists()
    file_link.parent.mkdir(parents=True, exist_ok=True)
    package.link(target_real, file_link)

    def cleanup():
        with contextlib.suppress(OSError):
            file_link.unlink(missing_ok=True)
        if dir_created:
            parent = file_link.parent
            while parent != save_dir:
                with contextlib.suppress(OSError):
                    parent.rmdir()
                parent = parent.parent

    return cleanup


def _prepare_link(save_dir, new_name, source_path, files, *, dry_run):
    if source_path.is_file():
        return _prepare_single_file_link(save_dir, new_name, source_path, files[0][0], dry_run=dry_run)
    return _prepare_dir_link(save_dir, new_name, source_path, dry_run=dry_run)


def _repo_from_status(status):
    repo = status.get("repo") if isinstance(status, dict) else None
    return repo if isinstance(repo, str) and "/" in repo else None


def _client_v10_torrents(qbt):
    """(entry, old_v1) for every non-v1.1 Pirate Face torrent in qBittorrent (both hybrid 1.0 and v1-only 1.0)."""
    found = []
    for t in qbt.torrents():
        content_name = Path(t["content_path"]).name if t.get("content_path") else None
        if _is_v11_name(t.get("name")) or _is_v11_name(content_name):
            continue
        old_v1 = _v1_hash(t)
        if not old_v1:
            continue  # v2-only torrent (e.g. a per-file swarm)
        try:
            trackers = qbt.trackers(t["hash"], timeout=5)
        except Exception:  # noqa: S112 - one torrent's tracker call must not stop the scan
            continue
        if clients.is_pirateface(trackers):
            found.append((t, old_v1.lower()))
    return found


def _targets_for_repo(qbt, repo):
    """Find every Packing 1.0 torrent of repo currently in qBittorrent (handles pre- and post-cutover and quants)."""
    candidates = _client_v10_torrents(qbt)
    leaf = repo.split("/", 1)[1]
    folder_name = repo_folder(repo)
    likely = [(t, h) for t, h in candidates if t.get("name") in (leaf, folder_name)]
    others = [(t, h) for t, h in candidates if t.get("name") not in (leaf, folder_name)]

    def match(pool):
        matched, seen = [], set()
        for _t, old_v1 in pool:
            if old_v1 in seen:
                continue
            seen.add(old_v1)
            status = api.torrent_status(old_v1, timeout=15)
            if _repo_from_status(status) == repo:
                matched.append((repo, repo, old_v1, status))
        return matched

    matched = match(likely) or match(others)
    if not matched:
        raise SeedError(f"{qbt.name} has no Packing 1.0 torrent for {repo}")
    return matched


def _targets(qbt, key, repo, mine):
    """(label, repo, old_v1, status) tuples to dual-seed."""
    if mine:
        rows = api.my_torrents(key)
        if rows is None:
            raise SeedError(f"could not list your torrents from {API} (key rejected or site down)")
        return [
            (row["repo"], row["repo"], row["infohash"].lower(), None)
            for row in rows
            if isinstance(row, dict) and row.get("repo") and isinstance(row.get("infohash"), str)
        ]
    if repo:
        return _targets_for_repo(qbt, repo)
    return [(t.get("name") or old_v1, None, old_v1, None) for t, old_v1 in _client_v10_torrents(qbt)]


def dual_seed_one(qbt, key, repo, old_v1, status=None, dry_run=False):
    """Add the v1.1 twin of one Packing 1.0 torrent, keeping the 1.0 torrent active.

    Returns a dict for the caller's summary. Nothing is linked or added when dry_run is set, while
    every validation (completeness, server v1.1 mapping, file sizes, link collisions) still runs."""
    if status is None:
        status = api.torrent_status(old_v1, timeout=15)
    repo = repo or _repo_from_status(status)
    if not repo:
        raise SeedError(f"{old_v1}: could not find its repo on {API} (is it listed?)")

    def plan(what):
        print(f"    {repo}: {what}")

    # Fast-skip when the server explicitly advertises a distinct v1.1 infohash already in the client.
    explicit_v11 = (status.get("v11Infohash") or status.get("v11_infohash")) if isinstance(status, dict) else None
    if (
        isinstance(explicit_v11, str)
        and _HEX40.fullmatch(explicit_v11)
        and explicit_v11.lower() != old_v1.lower()
        and qbt.has(explicit_v11.lower())
    ):
        plan(f"1.1 already in {qbt.name}: {explicit_v11.lower()}")
        return {"skipped": "already", "repo": repo}

    entry = qbt.find(old_v1)
    if not entry or entry.get("progress") != 1:
        raise SeedError(f"{qbt.name} must hold {repo}'s 1.0 torrent complete. Run pf seed {repo}, let it finish, rerun")

    trackers = api.trackers(key)
    data, new_name, new_v1 = _v11_torrent_bytes(repo, old_v1, status, trackers)

    if qbt.has(new_v1):
        plan(f"1.1 already in {qbt.name}: {new_name} ({new_v1})")
        return {"skipped": "already", "repo": repo}

    try:
        files = torrent.files_in(data)
    except torrent.Unsafe as e:
        raise SeedError(f"{repo}'s v1.1 .torrent lists paths pf won't write: {e}") from e

    save_dir = Path(entry["save_path"])
    source_path = _source_root(entry, save_dir, old_v1)
    _verify_on_disk(repo, source_path, files)

    try:
        cleanup = _prepare_link(save_dir, new_name, source_path, files, dry_run=dry_run)
    except _CollisionError as e:
        plan(f"skipped ({e})")
        return {"skipped": "collision", "repo": repo}

    if dry_run:
        plan(f"keep 1.0 {source_path.name} ({old_v1}) active")
        if source_path.is_file():
            plan(f"would link {save_dir / new_name / files[0][0]} -> {source_path.name} (same bytes, no copy)")
        else:
            plan(f"would link {save_dir / new_name} -> {source_path.name} (same bytes, no copy)")
        plan(f"would add the v1.1 torrent {new_name} ({new_v1}) (recheck, then seed)")
        return {"dry_run": True, "repo": repo}

    try:
        recheck = qbt.add_paused_and_recheck(data, save_dir, new_v1)
    except BaseException as e:
        cleanup()
        if isinstance(e, RuntimeError):
            raise SeedError(f"{repo}: {e}") from e
        raise
    if recheck.value != "seeding":
        cleanup()
        raise SeedError(
            f"{repo}: the 1.1 torrent failed its recheck against the linked bytes, and was left out; "
            "the 1.0 torrent is untouched"
        )
    return {"repo": repo, "new_name": new_name, "new_v1": new_v1}


def run(repo=None, mine=False, dry_run=False):
    """Dual-seed one repo (or --mine, or the whole client). Every failure is recorded and reported, so one
    bad torrent does not stop the others. Safe to rerun: torrents whose 1.1 twin is already in the client
    are skipped by infohash."""
    qbt = _qbittorrent()
    key = user.load_key()
    targets = _targets(qbt, key, repo, mine)
    what = "your listed v1-only torrents" if mine else (repo if repo else "your Packing 1.0 torrents")
    print(f"==> Dual-seeding {what} with their v1.1 twins ({len(targets)} found)")
    if mine:
        print(
            "    Note: --mine lists only your v1-only submissions from the site; "
            "omit --mine to scan every Packing 1.0 torrent (including hybrid 1.0) in qBittorrent."
        )
    if not targets:
        print("    Nothing to dual-seed.")
        return
    done, already, collisions, problems = [], [], [], []
    for label, r, old_v1, status in targets:
        try:
            result = dual_seed_one(qbt, key, r, old_v1, status=status, dry_run=dry_run)
        except SeedError as e:
            problems.append(f"{label}: {e}")
            continue
        except Exception as e:  # one client error must not stop the rest of the batch
            problems.append(f"{label}: {e}")
            continue
        if result.get("dry_run"):
            done.append(result)
        elif result.get("skipped") == "already":
            already.append(result)
        elif result.get("skipped") == "collision":
            collisions.append(result)
        else:
            done.append(result)
    summary = (
        f"{len(done)} planned, {len(already)} already dual-seeded"
        if dry_run
        else f"{len(done)} dual-seeded, {len(already)} already dual-seeded"
    )
    if collisions:
        summary += f", {len(collisions)} skipped (collision)"
    rows = [("model", summary)]
    if problems:
        rows.append(("problem", str(len(problems))))
    nxt = None
    if dry_run and done:
        cmd = "pf seed --dual-seed"
        if repo:
            cmd += f" {repo}"
        elif mine:
            cmd += " --mine"
        nxt = cmd
    if done or already or collisions or problems:
        ui.layer_block(rows, nxt)
    if problems:
        print("    Could not dual-seed:")
        for line in problems[:20]:
            print(f"      {line}")
        if len(problems) > 20:
            print(f"      ... and {len(problems) - 20} more")
