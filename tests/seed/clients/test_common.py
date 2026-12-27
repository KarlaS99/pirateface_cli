"""Unit tests for the shared torrent client abstraction in pirateface.seed.clients."""

import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from pirateface.seed import clients
from pirateface.seed.clients import LoginRefused, QBittorrent, Spill, Transmission
from pirateface.seed.clients.common import InfohashLookup, torrent_ids
from pirateface.seed.user import SeedError

BASE_METHODS = ("has", "add", "update_trackers", "torrents_named")
V2_METHODS = (
    *BASE_METHODS,
    "torrents",
    "trackers",
    "export",
    "find",
    "revive",
    "all_infohashes",
    "add_magnet",
    "add_magnets",
    "add_paused_and_recheck",
    "remove",
    "force_start",
    "add_tracker",
)


class _FakeClient:
    def __init__(self, name, *, present=(), revive_result=False, add_error=None):
        self.name = name
        self.present = set(present)
        self.revive_result = revive_result
        self.add_error = add_error
        self.added = []
        self.revived = []

    def has(self, infohash):
        return infohash in self.present

    def revive(self, infohash):
        self.revived.append(infohash)
        return self.revive_result

    def add(self, data, save_dir):
        if self.add_error:
            raise self.add_error
        self.added.append((data, save_dir))


class ClientAbstractionTests(unittest.TestCase):
    def test_v2_clients_precedence_and_contract(self):
        self.assertEqual(clients.V2_CLIENTS, (QBittorrent, Spill))
        for cls in (Transmission, QBittorrent, Spill):
            with self.subTest(client=cls.__name__):
                self.assertTrue(getattr(cls, "name", ""))
                for method in BASE_METHODS:
                    self.assertTrue(callable(getattr(cls, method, None)), f"{cls.__name__}.{method}")
        for cls in clients.V2_CLIENTS:
            with self.subTest(v2_client=cls.__name__):
                for method in V2_METHODS:
                    self.assertTrue(callable(getattr(cls, method, None)), f"{cls.__name__}.{method}")

    def test_v2_client_selection_and_precedence(self):
        qbt = mock.create_autospec(QBittorrent, instance=True)
        spill = mock.create_autospec(Spill, instance=True)
        tr = mock.create_autospec(Transmission, instance=True)

        with mock.patch.object(clients, "running", return_value=[tr, qbt, spill]):
            self.assertIs(clients.v2_client(), qbt)

        with mock.patch.object(clients, "running", return_value=[tr, spill]):
            self.assertIs(clients.v2_client(), spill)

        with mock.patch.object(clients, "running", return_value=[tr]):
            self.assertIsNone(clients.v2_client())

    def test_v2_client_or_fail_precedence_and_fallback(self):
        qbt = object()
        spill = object()

        with mock.patch.object(clients, "V2_CLIENTS", (lambda: qbt, lambda: spill)):
            self.assertIs(clients.v2_client_or_fail(), qbt)

        def fail_connect():
            raise OSError("unreachable")

        with mock.patch.object(clients, "V2_CLIENTS", (fail_connect, lambda: spill)):
            self.assertIs(clients.v2_client_or_fail(), spill)

        with (
            mock.patch.object(clients, "V2_CLIENTS", (fail_connect, fail_connect)),
            self.assertRaisesRegex(SeedError, "not reachable"),
        ):
            clients.v2_client_or_fail()

    def test_v2_client_or_fail_surfaces_login_refused(self):
        def refused_qbt():
            raise LoginRefused("qBittorrent refused the login")

        def old_spill():
            raise LoginRefused("spill 0.7.6 is too old; upgrade to spill >= 0.8.4")

        def unreachable():
            raise OSError("down")

        # Surfaces qBittorrent refusal when no other v2 client answers.
        with (
            mock.patch.object(clients, "V2_CLIENTS", (refused_qbt, unreachable)),
            self.assertRaisesRegex(SeedError, "qBittorrent refused"),
        ):
            clients.v2_client_or_fail()

        # Surfaces spill refusal (e.g. outdated version) when qBittorrent is unreachable.
        with (
            mock.patch.object(clients, "V2_CLIENTS", (unreachable, old_spill)),
            self.assertRaisesRegex(SeedError, "0.7.6"),
        ):
            clients.v2_client_or_fail()

        # Falls through to spill if qBittorrent refused login but spill is healthy.
        healthy_spill = object()
        with mock.patch.object(clients, "V2_CLIENTS", (refused_qbt, lambda: healthy_spill)):
            self.assertIs(clients.v2_client_or_fail(), healthy_spill)

    def test_running_skips_unreachable_and_prints_login_refused(self):
        spill = object()
        buf = io.StringIO()
        with (
            mock.patch.object(clients, "Transmission", side_effect=OSError("not running")),
            mock.patch.object(clients, "QBittorrent", side_effect=LoginRefused("bad password")),
            mock.patch.object(clients, "Spill", return_value=spill),
            redirect_stdout(buf),
        ):
            found = clients.running()

        self.assertEqual(found, [spill])
        self.assertIn("bad password", buf.getvalue())

    def test_add_respects_prefer_revives_stuck_and_reports_refusals(self):
        class _FakeTr(_FakeClient):
            pass

        class _FakeV2(_FakeClient):
            pass

        tr = _FakeTr("Transmission")
        v2 = _FakeV2("spill")
        with mock.patch.object(clients, "running", return_value=[tr, v2]):
            msg = clients.add(b"data", "/save", "h1", prefer=(_FakeV2,))
        self.assertIn("spill", msg)
        self.assertEqual(v2.added, [(b"data", "/save")])
        self.assertEqual(tr.added, [])

        stuck = _FakeV2("spill", present={"h1"}, revive_result=True)
        with mock.patch.object(clients, "running", return_value=[stuck]):
            msg = clients.add(b"data", "/save", "h1")
        self.assertIn("rechecking", msg)
        self.assertEqual(stuck.revived, ["h1"])

        broken = _FakeV2("spill", add_error=RuntimeError("disk full"))
        with (
            mock.patch.object(clients, "running", return_value=[broken]),
            self.assertRaisesRegex(SeedError, "disk full"),
        ):
            clients.add(b"data", "/save", "h1")

    def test_is_pirateface_matches_site_trackers(self):
        self.assertTrue(clients.is_pirateface(["https://tracker.pirateface.co/announce"]))
        self.assertTrue(clients.is_pirateface(["udp://tracker.pirateface.co:6969/announce"]))
        self.assertFalse(clients.is_pirateface(["https://example.org/announce"]))
        self.assertFalse(clients.is_pirateface([]))


class _LookupFixture(InfohashLookup):
    def __init__(self, entries):
        self.entries = entries
        self.torrents_calls = 0

    def torrents(self):
        self.torrents_calls += 1
        return self.entries


class InfohashLookupTests(unittest.TestCase):
    def _entries(self):
        return [
            {"name": "hybrid", "hash": "AB" * 20, "infohash_v1": "CD" * 20, "infohash_v2": "EF" * 32},
            {"name": "v1-only", "hash": "12" * 20, "infohash_v1": "12" * 20, "infohash_v2": None},
        ]

    def test_torrent_ids_casefolds_the_three_identifiers(self):
        ids = torrent_ids({"hash": "AA" * 20, "infohash_v1": "BB" * 20, "infohash_v2": "CC" * 32, "other": "DD"})
        self.assertEqual(ids, {"aa" * 20, "bb" * 20, "cc" * 32})

    def test_torrent_ids_ignores_none_non_strings_empty_and_all_zero(self):
        self.assertEqual(torrent_ids({"hash": None, "infohash_v1": 123, "infohash_v2": ""}), set())
        self.assertEqual(torrent_ids({"hash": "0" * 40, "infohash_v1": "0" * 40, "infohash_v2": "0" * 64}), set())
        self.assertEqual(torrent_ids({}), set())

    def test_find_matches_hash_v1_and_v2_case_insensitively(self):
        lookup = _LookupFixture(self._entries())
        for candidate in ("ab" * 20, "AB" * 20, "cd" * 20, "CD" * 20, "ef" * 32, "EF" * 32):
            with self.subTest(candidate=candidate):
                found = lookup.find(candidate)
                self.assertIsNotNone(found)
                self.assertEqual(found["name"], "hybrid")

    def test_find_accepts_multiple_candidates(self):
        lookup = _LookupFixture(self._entries())
        found = lookup.find("ff" * 20, "cd" * 20)
        self.assertIsNotNone(found)
        self.assertEqual(found["name"], "hybrid")

    def test_find_skips_torrents_call_when_all_candidates_invalid(self):
        lookup = _LookupFixture(self._entries())
        for args in ((), ("",), ("0" * 40,), ("0" * 64,), (None,), (123,), ("", None, "0" * 40, 456)):
            with self.subTest(args=args):
                self.assertIsNone(lookup.find(*args))
        self.assertEqual(lookup.torrents_calls, 0)

    def test_find_returns_none_on_miss(self):
        lookup = _LookupFixture(self._entries())
        self.assertIsNone(lookup.find("99" * 20))
        self.assertEqual(lookup.torrents_calls, 1)

    def test_has_mirrors_find(self):
        lookup = _LookupFixture(self._entries())
        self.assertTrue(lookup.has("cd" * 20))
        self.assertFalse(lookup.has("99" * 20))
        self.assertFalse(lookup.has("0" * 40))
        self.assertEqual(lookup.has("cd" * 20), lookup.find("cd" * 20) is not None)
        self.assertEqual(lookup.has("99" * 20), lookup.find("99" * 20) is not None)

    def test_all_infohashes_unions_valid_ids_in_one_call(self):
        lookup = _LookupFixture(
            [
                {"hash": "AA" * 20, "infohash_v1": "BB" * 20, "infohash_v2": "0" * 64},
                {"hash": "cc" * 20, "infohash_v1": None, "infohash_v2": "DD" * 32},
                {"hash": 789, "infohash_v1": "", "infohash_v2": "bb" * 20},
            ]
        )
        self.assertEqual(lookup.all_infohashes(), {"aa" * 20, "bb" * 20, "cc" * 20, "dd" * 32})
        self.assertEqual(lookup.torrents_calls, 1)

    def test_all_infohashes_empty_when_client_has_no_torrents(self):
        lookup = _LookupFixture([])
        self.assertEqual(lookup.all_infohashes(), set())
        self.assertEqual(lookup.torrents_calls, 1)

    def test_qbittorrent_and_spill_inherit_infohash_lookup(self):
        for cls in (QBittorrent, Spill):
            with self.subTest(client=cls.__name__):
                self.assertTrue(issubclass(cls, InfohashLookup))


if __name__ == "__main__":
    unittest.main()
