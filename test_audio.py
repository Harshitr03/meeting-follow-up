import shutil
import tempfile
import unittest
from pathlib import Path

import audio
from errors import BotError

RECORDING = Path(__file__).parent / "samples" / "standup-recording.wav"


class PlanTests(unittest.TestCase):
    def test_short_recording_is_one_chunk(self):
        self.assertEqual(audio.plan_chunks(640, [300]), [(0, 640)])

    def test_cuts_at_the_pause_nearest_to_ten_minutes(self):
        self.assertEqual(audio.plan_chunks(1500, [100, 580, 610, 1190]), [(0, 610), (610, 1190), (1190, 1500)])

    def test_cuts_on_time_when_nobody_pauses(self):
        self.assertEqual(audio.plan_chunks(1300, [100]), [(0, 600), (600, 1200), (1200, 1300)])

    def test_an_hour_has_no_gaps_and_no_long_chunks(self):
        chunks = audio.plan_chunks(3600, [seconds + 0.5 for seconds in range(0, 3600, 37)])
        self.assertEqual((chunks[0][0], chunks[-1][1]), (0, 3600))
        self.assertTrue(all(before[1] == after[0] for before, after in zip(chunks, chunks[1:])))
        self.assertLessEqual(max(end - start for start, end in chunks), 645)


class PlaceTests(unittest.TestCase):
    def test_times_move_to_meeting_time(self):
        self.assertEqual(audio.place("[00:05] Priya: Hi\n\n[01:00] Priya: Bye", 3590, 4200, 7),
                         "[59:55] Priya: Hi\n[1:00:50] Priya: Bye")

    def test_generic_speakers_are_kept_apart_between_parts(self):
        self.assertEqual(audio.place("[00:05] Speaker 1: Hi\nSpeaker 2: Speaker 1: is a label", 0, 600, 2),
                         "[00:05] Speaker 1 (part 2): Hi\nSpeaker 2 (part 2): Speaker 1: is a label")
        self.assertEqual(audio.place("[00:05] Speaker 1: Hi", 0, 60, None), "[00:05] Speaker 1: Hi")

    def test_invented_times_stay_inside_the_chunk(self):
        self.assertEqual(audio.place("[59:00] Priya: Hi", 600, 1200, 2), "[20:00] Priya: Hi")


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class FfmpegTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_reads_length_and_pauses_then_cuts(self):
        duration, pauses = audio.normalise(RECORDING, self.folder / "audio.wav")
        self.assertGreater(duration, 5)
        self.assertTrue(pauses and all(0 < pause < duration for pause in pauses))
        audio.cut(self.folder / "audio.wav", self.folder / "part.mp3", 1, 4)
        length, _ = audio.normalise(self.folder / "part.mp3", self.folder / "part.wav")
        self.assertAlmostEqual(length, 3, delta=0.15)

    def test_unreadable_and_playlist_files_are_rejected(self):
        playlist = f"#EXTM3U\n#EXT-X-TARGETDURATION:9\n#EXTINF:9,\n{RECORDING}\n#EXT-X-ENDLIST\n"
        concat = f"ffconcat version 1.0\nfile {RECORDING}\n"
        for content in ("not audio", playlist, concat):
            (self.folder / "upload").write_text(content)
            with self.subTest(content[:12]), self.assertRaises(BotError) as caught:
                audio.normalise(self.folder / "upload", self.folder / "audio.wav")
            self.assertEqual(caught.exception.status, 422)


if __name__ == "__main__":
    unittest.main()
