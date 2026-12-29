import random
import unittest

import subtitle_timing as timing


class TimingTest(unittest.TestCase):
    def test_offset_must_match_across_cuts(self):
        rng = random.Random(11)
        frames = [rng.choices(range(200), k=64) for _ in range(25)]
        delayed = (frames, frames[-1:] + frames[:-1])
        delay, scores = timing.global_offset([delayed]*7)
        self.assertEqual(delay, 40)
        self.assertTrue(timing.aligned(scores))
        _, scores = timing.global_offset([delayed]*6 + [(frames, frames)])
        self.assertFalse(timing.aligned(scores))

    def test_contrast_change_and_cut(self):
        pixels = random.Random(902).choices(range(100), k=64*36)
        adjusted = [x * 2 + 10 for x in pixels]
        self.assertAlmostEqual(timing.compare([pixels]*5, [adjusted]*5), 1)
        score = timing.compare([pixels]*5, [adjusted]*4 + [pixels[::-1]])
        self.assertFalse(timing.aligned([.98]*6 + [score]))
        self.assertFalse(timing.aligned([.98]*6))
        self.assertTrue(timing.aligned([.98]*7))

    def test_blank_and_short_reads_are_not_matches(self):
        for samples in ([[0]*2304]*5, [[4]*2304]*5, []):
            with self.assertRaises(ValueError):
                timing.compare(samples, samples)


if __name__ == "__main__":
    unittest.main()
