import random
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import subtitle_timing as timing


class TimingTest(unittest.TestCase):
    def test_fractional_seek_yields_three_thousand_real_samples(self):
        with tempfile.TemporaryFile() as audio:
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                "sine=frequency=100:sample_rate=48000:duration=4",
                "-c:a", "aac", "-f", "matroska", "pipe:1",
            ], stdout=audio, check=True)
            samples = timing.audio_sample(audio.fileno(), 0.416)
            self.assertEqual(len(samples), 3000)
            self.assertGreater(max(samples), 0)
            with self.assertRaises(ValueError):
                timing.audio_sample(audio.fileno(), 1.416)

    def test_audio_probe_rejects_audio_errors_and_short_reads(self):
        with patch.object(timing.subprocess, "run") as run:
            run.return_value.stdout = bytes(6000)
            run.return_value.stderr = b"[h264 @ 0xabc] mmco: unref short failure\n"
            self.assertEqual(len(timing.audio_sample(5, 28)), 3000)
            self.assertIn("aresample=1000,atrim=end_sample=3000", run.call_args.args[0])
            run.return_value.stderr += b"[aac @ 0xabc] invalid data\n"
            with self.assertRaises(ValueError):
                timing.audio_sample(5, 28)
            run.return_value.stderr = b""
            run.return_value.stdout = bytes(5998)
            with self.assertRaises(ValueError):
                timing.audio_sample(5, 28)

    def test_audio_alignment_requires_one_offset_across_episode(self):
        rng = random.Random(42)
        a = [rng.randrange(-5000, 5000) for _ in range(3000)]
        delayed = (a, [0]*12 + a[:-12])
        delay, scores = timing.audio_offset([delayed]*7)
        self.assertEqual(delay, 12)
        self.assertTrue(timing.aligned(scores))
        for bad in (a, list(reversed(a)), [0]*len(a), [0]*55 + a[:-55]):
            with self.assertRaises(ValueError):
                timing.audio_offset([delayed]*6 + [(a, bad)])

    def test_dated_urzila_sibling_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            donor = Path(tmp) / "Urzila.S01E01.1080p.HDTV.H264-DARKFLiX[EZTVx.to].mkv"
            keeper = Path(tmp) / "Urzila (2026) - S01E01 - HDTV-720p - bigilli.mp4"
            self.assertEqual(timing.destination(donor, keeper), keeper.with_suffix(".eng.srt"))
            for wrong in ("2025", "S01E02"):
                with self.assertRaises(ValueError):
                    timing.destination(donor, keeper.with_name(keeper.name.replace(
                        "2026" if wrong == "2025" else "S01E01", wrong)))

    def test_plan_binds_the_reviewed_pair(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(timing, "PinnedPaths") as pins, \
                patch.object(timing, "inspect_cached_receipt") as receipt, \
                patch.object(timing, "inspect_tracks") as tracks:
            pins.return_value.__enter__.return_value.resolve.side_effect = lambda p: p
            paths = [Path(tmp) / ("Show.S08E12." + ext) for ext in ("mkv", "avi")]
            for path in paths:
                path.touch()
            sample = dict(sampled_alignment=True, keeper_delay_ms=40,
                          donor=timing.stat_identity(paths[0], paths[0].stat()),
                          keeper=timing.stat_identity(paths[1], paths[1].stat()))
            receipt.return_value = dict(full_decode="pass", subtitle_streams=[], duration=5000, sha256="keeper")
            digest = timing.hashlib.sha256(b"reviewed").hexdigest()

            def extract(*args, rendered, **kwargs):
                rendered[2] = b"reviewed"
                return [dict(stream_index=2, srt_sha256=digest, cue_text_sha256="text", cue_count=1281,
                             last_cue_start_s=4990, english_word_ratio=.53, thirds=[dict(english_pairs=50)]*3)]

            tracks.side_effect = extract
            plan = timing.recover(paths, sample, [2, digest], False)
            dest = Path(plan["destination"])
            with patch.dict(timing.os.environ, MEDIA_SUBTITLE_TOKEN="wrong"):
                with self.assertRaisesRegex(ValueError, "plan"):
                    timing.recover(paths, sample, [2, digest], True)
            self.assertFalse(dest.exists())
            with patch.dict(timing.os.environ, MEDIA_SUBTITLE_TOKEN=plan["token"]):
                timing.recover(paths, sample, [2, digest], True)
            self.assertEqual(dest.read_bytes(), b"reviewed")

    def test_recovery_requires_same_episode_and_no_existing_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            donor = Path(tmp) / "Other.Way.S08E12.480p.mkv"
            keeper = Path(tmp) / "Other.Way.S08E12.XviD.avi"
            dest = keeper.with_suffix(".eng.srt")
            self.assertEqual(timing.destination(donor, keeper), dest)
            for name in ("Other.Way.S08E11.mkv", "Other.Way.S08E12E13.mkv",
                         "Other.Way.S08E12-E13.mkv", "Other.Show.S08E12.mkv"):
                with self.assertRaises(ValueError):
                    timing.destination(donor.with_name(name), keeper)
            keeper.with_suffix(".en.srt").touch()
            with self.assertRaises(ValueError):
                timing.destination(donor, keeper)

    def test_publication_requires_review_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "episode.eng.srt"
            with self.assertRaises(ValueError):
                timing.publish(dest, b"changed", "bad")
            self.assertFalse(dest.exists())
            payload = b"verified"
            digest = timing.hashlib.sha256(payload).hexdigest()
            timing.publish(dest, payload, digest)
            with self.assertRaises(FileExistsError):
                timing.publish(dest, payload, digest)
            self.assertEqual(dest.read_bytes(), payload)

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
