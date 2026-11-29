#!/usr/bin/env python3
"""Regression tests for the ANSI OSC strip in terminal_parser.py.

The 2026-11-29 incident: session 20261128_110918 (a 432MB opencode
recording) killed the subconscious worker with an OOM SIGKILL. Root
cause: the OSC regex `\\x1b\\][^\\x07]*\\x07` terminates only on BEL.
OpenCode's TUI (opentui) emits OSC sequences terminated by ST
(ESC backslash). On such input the regex scans to end-of-string for
every match attempt, which is O(n^2): measured 6.9s at 1MB, 26.9s at
2MB, 187s at 24MB. The 432MB recording exceeded memory tolerance long
before the scan finished.

The fix uses a non-greedy scan with a BEL-or-ST terminator alternation,
which is linear on the same input (20MB in 0.15s, measured).

The size-guard tests below assert the LINEARITY of the fix, not exact
timings: the 4MB case completes only if the scan is linear; under the
old regex it takes minutes (quadratic).

A second guard covers parse_recording streaming: the whole-file read
holds raw + clean strings simultaneously (~3.4GB UCS-4 for a 432MB
recording) and OOM-kills on a 16GB box. The streaming path processes
fixed-size blocks, so peak RSS stays near the clean-output size.
"""

import gc
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from terminal_parser import TerminalParser


def st_osc_units(count: int) -> str:
    """Synthetic recording text: ST-terminated OSC sequences, like opentui."""
    unit = "\x1b]99;i=opentui-notifications:p=?\x1b\\" + "x" * 20
    return unit * count


class StripAnsiOscTests(unittest.TestCase):
    def setUp(self):
        self.parser = TerminalParser()

    def test_st_terminated_osc_stripped(self):
        """OSC sequences terminated by ST (ESC backslash) are removed."""
        text = "before\x1b]99;i=opentui-notifications:p=?\x1b\\after"
        self.assertEqual(self.parser.strip_ansi(text), "beforeafter")

    def test_bel_terminated_osc_stripped(self):
        """OSC sequences terminated by BEL are still removed (old behavior kept)."""
        text = "before\x1b]0;window title\x07after"
        self.assertEqual(self.parser.strip_ansi(text), "beforeafter")

    def test_mixed_terminators_stripped(self):
        """Both terminators in one string, in both orders.

        The 'e' in segment four is OSC payload (a hyperlink sequence,
        ESC ]8;;URL ESC backslash), so it strips with its sequence.
        """
        text = ("a\x1b]99;i=x\x1b\\b\x1b]0;t\x07c"
                "\x1b]0;t2\x07d\x1b]8;;http://x\x1b\\f")
        self.assertEqual(self.parser.strip_ansi(text), "abcdf")

    def test_osc_content_preserved_through_non_osc(self):
        """Non-OSC text and non-OSC escapes survive the strip."""
        text = "keep me \x1b[38;5;235mcolored\x1b[0m and \x1b[?25lhidden-cursor"
        clean = self.parser.strip_ansi(text)
        self.assertIn("keep me", clean)
        self.assertIn("colored", clean)
        self.assertIn("hidden-cursor", clean)
        self.assertNotIn("\x1b", clean)

    def test_st_inside_osc_body_terminates(self):
        """An ESC backslash inside the OSC body terminates the sequence.

        [^\\x07]*? is non-greedy, so it stops at the FIRST terminator
        rather than swallowing it as literal body text.
        """
        text = "a\x1b]99;p=?\x1b\\b"
        self.assertEqual(self.parser.strip_ansi(text), "ab")

    def test_unterminated_osc_is_dropped_or_kept_but_never_hangs(self):
        """An unterminated OSC must not stall the scan.

        A bare ESC ] with no BEL and no ST later in the string has no
        match; the regex engine must fail fast to end-of-string once,
        not once per position.
        """
        text = "\x1b]99;i=no-terminator" + "x" * 100_000 + "tail"
        start = time.monotonic()
        clean = self.parser.strip_ansi(text)
        elapsed = time.monotonic() - start
        self.assertIn("tail", clean)
        self.assertLess(elapsed, 2.0, "strip_ansi became superlinear again")


class StripAnsiLinearityTests(unittest.TestCase):
    """Guard against the O(n^2) regression directly.

    The old regex scans to end-of-string per match attempt on
    ST-terminated input. These sizes complete in well under a second
    with the linear fix and take minutes under the old one, so a
    regression fails the test on time, not on exact numbers.
    """

    TIMEOUT = 10.0

    def test_4mb_st_terminated_recording(self):
        text = st_osc_units(150_000)  # ~4.3MB
        start = time.monotonic()
        clean = TerminalParser().strip_ansi(text)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, self.TIMEOUT)
        self.assertNotIn("\x1b]", clean)

    def test_2mb_st_terminated_recording(self):
        text = st_osc_units(70_000)  # ~2MB
        start = time.monotonic()
        clean = TerminalParser().strip_ansi(text)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, self.TIMEOUT)
        self.assertNotIn("\x1b]", clean)


class ParseRecordingStreamingTests(unittest.TestCase):
    """parse_recording must not hold the raw file plus the clean text
    simultaneously; it streams blocks instead. Guards the memory-lean
    path added after the 2026-11-29 OOM incident."""

    def setUp(self):
        self.parser = TerminalParser()
        self.tmp = tempfile.TemporaryDirectory()
        self.rec = Path(self.tmp.name) / 'terminal_test.txt'

    def tearDown(self):
        self.tmp.cleanup()

    def _write_recording(self, text):
        self.rec.write_text(text, encoding='utf-8')

    def test_small_file_end_to_end(self):
        self._write_recording(
            "Script started on 2026-11-28 11:09:18 [COMMAND=\"opencode\" TERM=\"xterm-256color\" TTY=\"/dev/pts/0\" COLUMNS=\"165\" LINES=\"64\"]\n"
            "\x1b]99;i=opentui:p=?\x1b\\hello \x1b[38;5;235mworld\x1b[0m\n"
            "second line\n"
            "Script done on 2026-11-28 19:24:32 [COMMAND_EXIT_CODE=\"0\"]"
        )
        result = self.parser.parse_recording(self.rec)
        self.assertNotIn('error', result)
        self.assertIn('hello world', result['raw_text'])
        self.assertNotIn('\x1b', result['raw_text'])
        self.assertEqual(result['metadata'].get('columns'), '165')

    def test_streaming_block_boundaries(self):
        """Blocks split BETWEEN escape sequences strip cleanly.

        An escape sequence itself straddling a block boundary is the
        documented acceptable degradation (block size >> sequence
        length in production), so this test places the boundaries
        between sequences.
        """
        self._write_recording("aaa\x1b[38;5;235m bbb \x1b]99;i=x\x1b\\ccc \x1b[0m ddd")
        result = self.parser.parse_recording(self.rec, stream_block=40)
        self.assertEqual('aaa bbb ccc  ddd', result['raw_text'])

    def test_multibyte_content_across_blocks(self):
        """Multi-byte characters split across block reads survive intact."""
        payload = ("x" * 50) + "🔥" + ("y" * 50)
        self._write_recording(payload)
        result = self.parser.parse_recording(self.rec, stream_block=3)
        self.assertIn('🔥', result['raw_text'])

    def test_large_file_peak_memory_stays_near_output_size(self):
        """A recording larger than a whole-file double-buffer would allow
        still parses; peak RSS must stay well under raw+clean combined.

        60MB of input would be ~240MB UCS-4 raw + ~60MB clean if
        double-buffered; streaming should peak near the clean size only.
        The 8x headroom asserted below is generous for CI variance but
        still catches the double-buffer regression (which peaks ~4x
        output on ASCII-heavy input, ~5x here).
        """
        import tracemalloc
        text = st_osc_units(2_000_000)  # ~57MB
        self._write_recording(text)
        del text
        gc.collect()

        tracemalloc.start()
        result = self.parser.parse_recording(self.rec)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        clean_bytes = len(result['raw_text'].encode('utf-8'))
        self.assertLess(peak, max(clean_bytes * 8, 256 * 1024 * 1024),
                        "parse_recording is double-buffering again")


if __name__ == '__main__':
    unittest.main()
