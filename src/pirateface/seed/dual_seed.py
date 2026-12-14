"""pf seed --dual-seed: add the v1.1 torrent alongside your v1 torrent, keeping both active.

The 1.1 twin (info.name = <org>--<repo>@<commit_12>, built with the same hybrid builder as pf submit, so
it has the site's file order, piece length and pad convention) reuses the 1.0 torrent's same-bytes
through a same-filesystem directory symlink (<save_path>/<new_name> -> <old_name>), so nothing is copied
and the 1.1 recheck verifies the existing local bytes. The .torrent bytes come from one seam so they can
swap to the site's v1.1 .torrent endpoint once the server serves them.

On Windows the directory symlink is a junction point (the same link, no admin rights). The 1.0 torrent is
never removed; the 1.1 twin is added paused and rechecked, then started only when the recheck passes."""

from pathlib import Path

from pirateface import ui
from pirateface._internal.folders import packing_name
from pirateface.client import api
from pirateface.config import API
from pirateface.seed import clients, hybrid, package, user
from pirateface.seed.upgrade.models import _qbittorrent
from pirateface.seed.upgrade.plan import complete_copy, listed_v1
from pirateface.seed.user import SeedError


def _v11_torrent_bytes(repo, revision, folder, files, trackers):
    """The v1.1 .torrent bytes for repo: same files, order, piece length and pads as the 1.0 torrent,
    under the v1.1 name. One seam: this is the one function to swap to the site's v1.1 .torrent
    endpoint once the server serves it."""
    sums = {}
    sources = hybrid.from_folder(folder, [p.split("/") for p, _, _ in files])
    total = sum(size for _, size, _ in files)
    data, _v1, _v2 = hybrid.build_from(
        packing_name(repo, revision), sources, trackers, hybrid.piece_length(total), sums
    )
    return data


def _symlink_root(save_path, name, old_name):
    """A same-filesystem directory link <save_path>/<name> -> <old_name>, so the 1.1 recheck verifies the
    1.0's bytes without a copy. On Windows this is a junction point, which needs no admin rights.
    Raises SeedError when the link cannot be made."""
    link = save_path / name
    try:
        link.symlink_to(old_name, target_is_directory=True)
        return link
    except OSError as e:
        raise SeedError(f"could not link {link} to {old_name}: {e}") from e


def _derive_repo(repo, infohash):
    """The repo id of the v1 torrent in the client, or None when the site will not say."""
    if repo:
        return repo
    status = api.torrent_status(infohash, timeout=15)
    repo = status.get("repo") if isinstance(status, dict) else None
    return repo if isinstance(repo, str) and "/" in repo else None


def _targets(qbt, key, repo, mine):
    """(label, repo, infohash) pairs to dual-seed: one repo, every torrent this account submitted, or
    every v1-only Pirate Face torrent in the client."""
    if mine:
        rows = api.my_torrents(key)
        if rows is None:
            raise SeedError(f"could not list your torrents from {API} (key rejected or site down)")
        return [
            (row["repo"], row["repo"], row.get("infohash")) for row in rows if isinstance(row, dict) and row.get("repo")
        ]
    if repo:
        return [(repo, repo, None)]
    found = []
    for t in qbt.torrents():
        if t.get("infohash_v2"):
            continue  # already hybrid
        try:
            trackers = qbt.trackers(t["hash"], timeout=5)
        except Exception:  # noqa: S112 - one torrent's tracker call must not stop the scan
            continue
        if clients.is_pirateface(trackers):
            found.append((t.get("name") or t["hash"], None, t["hash"]))
    return found


def dual_seed_one(qbt, key, repo, infohash=None, dry_run=False):
    """Add the 1.1 twin of one v1 torrent, keeping the 1.0 active. Returns a dict for the caller's report.
    Nothing is added, symlinked or downloaded when dry_run is set; the plan is printed and the same checks
    that would gate the add are run."""
    repo = _derive_repo(repo, infohash)
    label = repo or infohash
    if not repo:
        raise SeedError(f"{label}: could not find its repo on the site (is it listed?)")
    listed = listed_v1(repo, infohash)
    if not listed:
        print(f"    {repo} is already hybrid; nothing to dual-seed")
        return None
    old, name, v1 = listed
    entry, folder, files = complete_copy(qbt, repo, old, v1, name)
    listing = api.listed(repo)
    if not listing:
        raise SeedError(f"{repo}: the site's listing could not be read (no listed commit to name the 1.1 torrent)")
    revision = listing["commit"]
    new_name = packing_name(repo, revision)
    save_dir = Path(entry["save_path"])
    trackers = api.trackers(key)

    def plan(what):
        print(f"    {repo}: {what}")

    if qbt.torrents_named(new_name):
        plan(f"1.1 already in {qbt.name}: {new_name}")
        return {"skipped": "already", "repo": repo}

    if dry_run:
        plan(f"keep v1 {name} ({v1}) active")
        plan(f"would link {save_dir / new_name} -> {name} (same bytes, no copy)")
        plan(f"would add the v1.1 torrent {new_name} (recheck, then seed)")
        return {"dry_run": True, "repo": repo}

    data = _v11_torrent_bytes(repo, revision, folder, files, trackers)
    info = package.info(data)
    if info[0] != new_name:
        raise SeedError(f"{repo}: the built 1.1 torrent is named {info[0]!r}, not {new_name!r}")
    new_v1 = info[1]
    symlink = _symlink_root(save_dir, new_name, name)
    try:
        status = qbt.add_paused_and_recheck(data, save_dir, new_v1)
    except RuntimeError as e:
        symlink.unlink()
        raise SeedError(f"{repo}: {e}") from e
    if status.value != "seeding":
        symlink.unlink()
        raise SeedError(
            f"{repo}: the 1.1 torrent failed its recheck against the linked bytes, and was left out; the v1 torrent is untouched"
        )
    return {"repo": repo, "new_name": new_name, "new_v1": new_v1}


def run(repo=None, mine=False, dry_run=False):
    """Dual-seed one repo (or --mine, or the whole client). Every failure is recorded and reported, so one
    bad torrent does not stop the others. Safe to rerun: torrents whose 1.1 twin is already in the client
    are skipped."""
    qbt = _qbittorrent()
    key = user.load_key()
    targets = _targets(qbt, key, repo, mine)
    what = "your listed v1 torrents" if mine else (repo if repo else "your v1 torrents")
    print(f"==> Dual-seeding {what} with their v1.1 twins ({len(targets)} found)")
    if not targets:
        print("    Nothing to dual-seed.")
        return
    done, already, problems = [], [], []
    for label, r, infohash in targets:
        try:
            result = dual_seed_one(qbt, key, r, infohash, dry_run=dry_run)
        except SeedError as e:
            problems.append(f"{label}: {e}")
            continue
        except Exception as e:  # one client error must not stop the rest of the batch
            problems.append(f"{label}: {e}")
            continue
        if not result:
            pass  # already hybrid: not a problem, reported inline
        elif result.get("dry_run"):
            done.append(result)
        elif result.get("skipped") == "already":
            already.append(result)
        else:
            done.append(result)
    rows = [
        (
            "model",
            f"{len(done)} dual-seeded, {len(already)} already dual-seeded" if not dry_run else f"{len(done)} planned",
        )
    ]
    if problems:
        rows.append(("problem", str(len(problems))))
    if done or already or problems:
        ui.layer_block(rows, None if done or problems else "pf seed --dual-seed")
    if problems:
        print("    Could not dual-seed:")
        for line in problems[:20]:
            print(f"      {line}")
        if len(problems) > 20:
            print(f"      ... and {len(problems) - 20} more")
