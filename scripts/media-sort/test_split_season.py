import unittest

from split_season import coverage


class SplitTest(unittest.TestCase):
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
