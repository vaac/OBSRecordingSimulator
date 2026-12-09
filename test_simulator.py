"""Smoke tests against the installed Windows muxer and the real file reader."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

import analyzer
from backend import PACKET_HEADER, discover, muxer_options
from packets import probe


CLI = Path(__file__).with_name("simulate.py")


class ProtocolTests(unittest.TestCase):
    def test_packet_layout_and_muxer_options(self):
        header = PACKET_HEADER.pack(3, -2, 4, 0, 0, True)
        self.assertEqual(len(header), 32)
        self.assertEqual(header[24:], b"\0\0\0\0\1\0\0\0")
        self.assertEqual(muxer_options("write_crc32=0"), {"write_crc32": "0"})
        with self.assertRaises(ValueError):
            muxer_options("reserve_index_space=999999999")


class GrowingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            installation = discover()
        except (OSError, ValueError) as error:
            raise unittest.SkipTest(str(error)) from error
        if not installation["protocol_supported"] or installation["architecture"] != "x64":
            raise unittest.SkipTest("OBS 33.0.3 x64 helper is required")

    def test_concurrent_read_pause_seam_and_finalization(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with (root / "run.log").open("wb") as log:
                process = subprocess.Popen([sys.executable, str(CLI), "generate", "--initial", "12",
                                            "--live-seconds", "30", "--bframes", "2",
                                            "--audio-tracks", "2", "--output-root", str(root)],
                                           stdout=log, stderr=log)
                try:
                    self.wait_for(lambda: list(root.glob("recording-*/manifest.json")))
                    run = next(root.glob("recording-*"))
                    output = run / "recording.mkv"
                    self.wait_for(lambda: self.has_event(run, "live"))
                    self.wait_for(lambda: output.exists() and output.stat().st_size > 700_000)
                    growing = analyzer.analyze(output)
                    self.assertTrue(growing["unknown_segment_size"])
                    self.assertNotIn("cues", growing["elements"])
                    self.assertIsNone(growing["duration_ticks"])
                    self.assertEqual([track["codec_name"] for track in growing["tracks"]], ["h264", "aac", "aac"])
                    self.assertTrue(growing["head_timestamps"][0]["pts_reordered"])
                    (run / "pause").touch()
                    self.wait_for(lambda: self.has_event(run, "paused"))
                    time.sleep(0.15)
                    observed = output.stat().st_size
                    time.sleep(0.4)
                    self.assertEqual(output.stat().st_size, observed)
                    (run / "pause").unlink()
                    self.wait_for(lambda: self.has_event(run, "resumed"))
                    self.wait_for(lambda: output.stat().st_size > observed)
                    (run / "stop").touch()
                    self.assertEqual(process.wait(timeout=15), 0)
                    finalized = analyzer.scan(output)
                    self.assertFalse(finalized["unknown_segment_size"])
                    self.assertIn("cues", finalized["elements"])
                    self.assertGreater(finalized["duration_ticks"], 12_000)
                    self.assertTrue(self.has_event(run, "live"))
                    packets = probe(output, "-show_packets", "-show_entries",
                                    "packet=stream_index,pts_time,dts_time,flags")["packets"]
                    for index, stream in analyzer.timestamp_summary(packets).items():
                        self.assertTrue(stream["dts_monotonic"], index)
                        self.assertLess(stream["first_pts"], 0.15)
                    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(output),
                                    "-map", "0", "-f", "null", "NUL"], check=True, timeout=15)
                finally:
                    if process.poll() is None:
                        for run in root.glob("recording-*"):
                            (run / "stop").touch()
                        try:
                            process.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()

    @staticmethod
    def has_event(run, name):
        log = run / "events.jsonl"
        return log.is_file() and any(json.loads(line).get("event") == name
                                     for line in log.read_text().splitlines() if line.endswith("}"))

    def wait_for(self, predicate):
        deadline = time.monotonic() + 12
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)


if __name__ == "__main__":
    unittest.main()
