"""Shared pieces for the user's torrent clients: the refusal error, the Pirate Face tracker regexes, HELP and the
infohash lookup."""

import re
import sys
import urllib.parse
from enum import StrEnum

HELP = (
    "Transmission: its remote access (RPC) must be on (TR_HOST, TR_AUTH=user:pass). "
    "qBittorrent: the Web UI must be on (QBT_URL, QBT_USER, QBT_PASS). "
    "spill: the daemon must be running (SPILL_SOCKET)."
)


class LoginRefused(Exception):
    """The client answered but wouldn't let us in: worth telling the user, unlike a client that isn't running."""


class AlreadyPresent(RuntimeError):
    """The client already holds this torrent. pf did not add it now, and must not remove it."""


class RecheckStatus(StrEnum):
    """Outcome of add_paused_and_recheck: verified and seeding, or removed as incomplete."""

    SEEDING = "seeding"
    INCOMPLETE = "incomplete"


PIRATEFACE = re.compile(r"^(udp|https?)://tracker\.pirateface\.co[:/]")
KEYED = re.compile(r"^https?://tracker\.pirateface\.co:6970/[0-9a-f]+/announce$")


def torrent_ids(torrent):
    """A client entry's non-zero infohashes and torrent ID, casefolded."""
    values = (torrent.get(k) for k in ("hash", "infohash_v1", "infohash_v2"))
    return {v.casefold() for v in values if isinstance(v, str) and v.strip("0")}


class InfohashLookup:
    """Lookups shared by the clients whose torrents() entries carry hash, infohash_v1 and infohash_v2."""

    def find(self, *infohashes):
        """The client's entry matching any infohash or torrent ID, or None."""
        wanted = {h.casefold() for h in infohashes if isinstance(h, str) and h.strip("0")}
        if not wanted:
            return None
        return next((t for t in self.torrents() if wanted & torrent_ids(t)), None)

    def has(self, infohash):
        return self.find(infohash) is not None

    def all_infohashes(self):
        """Every infohash the client holds, casefolded (v1, v2 and torrent ID). One torrents() call for the whole
        client, so `pf index --add` can skip what is already there without a round-trip per magnet."""
        return set().union(*map(torrent_ids, self.torrents()))


def warn_plain_http(url, what):
    """Say once when a torrent client login would cross the network unencrypted: an http:// host
    that is not this machine. https:// works for both clients already; nothing is changed here."""
    split = urllib.parse.urlsplit(url)
    if split.scheme == "http" and (split.hostname or "") not in ("localhost", "127.0.0.1", "::1"):
        print(
            f"[pirateface] {split.hostname} is not this machine, so the {what} login is sent unencrypted; "
            "prefer an https:// host or a tunnel",
            file=sys.stderr,
        )


def is_pirateface(urls):
    return any(PIRATEFACE.match(u) for u in urls)


def tracker_update_loop(torrents, mine, get_urls, mutate):
    """The shared skeleton of the two clients' update_trackers: walk the torrents, and for each Pirate Face
    torrent that lacks `mine`, let mutate(entry, urls) change its trackers; return (added, current, skipped,
    changed) where changed holds the entries whose trackers were updated."""
    added = current = skipped = 0
    changed = []
    for entry in torrents:
        urls = get_urls(entry)
        if not is_pirateface(urls):
            skipped += 1
            continue
        if mine in urls:
            current += 1
            continue
        mutate(entry, urls)
        added += 1
        changed.append(entry)
    return added, current, skipped, changed
