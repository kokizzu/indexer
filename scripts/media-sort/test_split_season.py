import unittest

from split_season import coverage


class SplitTest(unittest.TestCase):
    def test_disjoint_fansub_sets(self):
        specials = [f"[DeadFish] Nozaki-kun - {n:02} - Special [BD][720p][AAC].mp4" for n in (1, 2)]
        episodes = [f"[SubsPlease] Kawaisugi Crisis - {n:02} (480p) [7A78E179].mkv" for n in (1, 2)]
        coverage(specials, "Nozaki-kun Special", 1, 2)
        coverage(episodes, "Kawaisugi Crisis, TOO CUTE CRISIS", 1, 2)
        for files, title, season in (
            (specials, "Nozaki-kun", 1),
            (episodes, "Kawaisugi Crisis", 2),
            (episodes * 2, "Kawaisugi Crisis", 1),
            ([specials[0], "Nozaki-kun.S01E02.mkv"], "Nozaki-kun Special, Nozaki-kun", 1),
        ):
            with self.assertRaises(ValueError):
                coverage(files, title, season, 2)

    def test_cat_tales(self):
        names = ["Ugoku.Neko.Mukashi.Banashi.S01E01.mkv", "Cat.Tales.S01E02.mkv"]
        check = lambda rows: coverage(rows, "Ugoku Neko Mukashi Banashi, Cat Tales", 1, 2)
        check(names)
        for other in ("Cat.Tales.S01E01.mkv", "Cat.Tales.S02E02.mkv",
                      "Another.Show.S01E02.mkv", "Cat.Tales.S01E02-E03.mkv",
                      "Cat.Tales.S01E03.mkv", "Cat.Tales.S01E02.txt"):
            with self.assertRaises(ValueError):
                check([names[0], other])
        with self.assertRaises(ValueError):
            check(names[:1])


if __name__ == "__main__":
    unittest.main()
