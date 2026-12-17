"""The stale-torrent warning: a .torrent compared with the listing's current files. No network."""

import unittest
from unittest import mock

from pirateface import ui
from pirateface.client import api, freshness

OLD = "a" * 40
NEW = "b" * 40
INFOHASH = "c" * 40
LISTED = {
    ".gitattributes": (10, None),
    "config.json": (2767, None),
    "generation_config.json": (55, None),
    "model.safetensors": (1000, "1" * 64),
}
CURRENT = {"config.json": 2767, "generation_config.json": 55, "model.safetensors": 1000}


def entry(revision=NEW, sha256="1" * 64, quants=1):
    return {
        "revision": revision,
        "infohash": INFOHASH,
        "files": [{"path": "model.safetensors", "sha256": sha256}],
        "quants": [{}] * quants,
    }


class Warning(unittest.TestCase):
    def warned(self, torrent_files, listing_entry, current=(NEW, LISTED)):
        ui._announced.clear()
        with (
            mock.patch.object(api, "current_files", return_value=current),
            mock.patch.object(ui, "note") as note,
        ):
            freshness.warn_if_stale("org/model", torrent_files, INFOHASH, listing_entry)
        return "\n".join(text for (_, text), _ in note.call_args_list)

    def test_a_torrent_that_matches_the_listing_says_nothing(self):
        self.assertEqual(self.warned(CURRENT, entry()), "")

    def test_a_missing_listed_file_is_named(self):
        files = {p: n for p, n in CURRENT.items() if p != "generation_config.json"}
        out = self.warned(files, entry(OLD))
        self.assertIn(f"listed revision {NEW[:12]} (Pirate Face records the torrent at {OLD[:12]})", out)
        self.assertIn("generation_config.json  not in the torrent", out)
        self.assertNotIn(".gitattributes", out)  # never packed

    def test_a_differing_size_is_named(self):
        out = self.warned(CURRENT | {"config.json": 2679}, entry(OLD))
        self.assertIn("config.json  2,679 B in the torrent, 2,767 B listed", out)

    def test_a_file_replaced_at_the_same_size_shows_in_the_sha256(self):
        out = self.warned(CURRENT, entry(OLD, sha256="2" * 64))
        self.assertIn("model.safetensors  same size, different sha256", out)

    def test_the_manifest_of_another_torrent_is_not_used(self):
        self.assertEqual(self.warned(CURRENT, entry(sha256="2" * 64) | {"infohash": "d" * 40}), "")

    def test_a_quant_torrent_is_not_stale_for_leaving_files_out(self):
        self.assertEqual(self.warned({"model.safetensors": 1000}, entry(OLD, quants=3)), "")

    def test_a_partial_torrent_at_the_listed_revision_is_not_stale(self):
        self.assertEqual(self.warned({"model.safetensors": 1000}, entry(NEW)), "")

    def test_a_long_list_is_cut_short(self):
        listed = {f"f{i:02}": (1, None) for i in range(freshness.SHOWN + 3)}
        self.assertIn("and 3 more", self.warned({}, entry(OLD), (NEW, listed)))

    def test_nothing_to_compare_with_says_nothing(self):
        self.assertEqual(self.warned(CURRENT, entry(OLD), None), "")


class CurrentFiles(unittest.TestCase):
    def answer(self, body):
        with mock.patch("pirateface.client.api.endpoints._get_json", return_value=body):
            return api.current_files("org/model")

    def test_reads_the_revision_and_files(self):
        row = {"revision": NEW, "snapshot": {"files": [{"path": "config.json", "size": 2767, "sha256": None}]}}
        self.assertEqual(self.answer({"modelRow": row}), (NEW, {"config.json": (2767, None)}))

    def test_an_answer_of_another_shape_is_none(self):
        for body in (None, [], {}, {"modelRow": None}, {"modelRow": {"snapshot": {"files": [1]}}}):
            with self.subTest(body=body):
                self.assertIsNone(self.answer(body))


if __name__ == "__main__":
    unittest.main()
