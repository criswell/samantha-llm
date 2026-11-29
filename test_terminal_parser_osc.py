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
"""

import re
import sys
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


if __name__ == '__main__':
    unittest.main()
