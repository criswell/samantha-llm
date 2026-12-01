#!/usr/bin/env python3
"""Tests for the subconscious worker's chunk cap.

The 2026-11-29 chunk-cap change: session 20261128_110918 (432MB
recording) chunked into 205 pieces, ~2min of analyzer time each, ~7
hours projected for one memory. Sam killed it and ruled the session a
loss. The cap bounds a session to DEFAULT_MAX_CHUNKS_PER_SESSION
chunks (config override: subconscious.max_chunks, 0 = unlimited),
keeping chunk 1 (session-start context) and the last N-1 chunks
(session outcome). The head-and-tail shape means session conclusions
survive truncation; the skipped middle is logged with its char count.

The cap logic lives in _analyze_with_chunking, which needs the full
analyzer stack to run. These tests exercise the selection logic in
isolation by stubbing the analyzer and feeding synthetic text, plus
a direct test of _resolve_max_chunks with a patched HOME.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import subconscious_worker as worker


def make_synthetic_text(num_chunks: int, chars_per_chunk: int = 160000) -> str:
    """Text that forces the chunker into a known number of pieces.

    The chunker targets 150K chars; padding with plain text (no
    boundary patterns) yields target_size_reached splits. The join
    adds 2 chars per boundary, so N requested pieces come back as
    N+1 chunks. This helper returns the TEXT; tests derive the real
    chunk count from chunker.chunk() rather than trusting num_chunks.
    """
    parts = []
    for i in range(num_chunks):
        marker = f"MARKER_{i:03d} "
        parts.append(marker + "x" * (chars_per_chunk - len(marker)))
    return "\n\n".join(parts)


class MaxChunksResolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_home = os.environ.get('HOME')
        os.environ['HOME'] = self.tmp.name
        self.config_dir = Path(self.tmp.name) / '.config' / 'samantha-llm'
        self.config_dir.mkdir(parents=True)
        self.config_file = self.config_dir / 'config.json'

    def tearDown(self):
        if self._orig_home is None:
            os.environ.pop('HOME', None)
        else:
            os.environ['HOME'] = self._orig_home
        self.tmp.cleanup()

    def write_config(self, sub_config):
        self.config_file.write_text(json.dumps({'subconscious': sub_config}))

    def test_default_when_no_config(self):
        self.assertEqual(worker._resolve_max_chunks(),
                         worker.DEFAULT_MAX_CHUNKS_PER_SESSION)

    def test_default_when_key_missing(self):
        self.write_config({'analyzer_agent': 'abacus'})
        self.assertEqual(worker._resolve_max_chunks(),
                         worker.DEFAULT_MAX_CHUNKS_PER_SESSION)

    def test_override_applied(self):
        self.write_config({'max_chunks': 7})
        self.assertEqual(worker._resolve_max_chunks(), 7)

    def test_zero_disables_cap(self):
        self.write_config({'max_chunks': 0})
        self.assertEqual(worker._resolve_max_chunks(), 0)

    def test_negative_clamped_to_zero(self):
        self.write_config({'max_chunks': -5})
        self.assertEqual(worker._resolve_max_chunks(), 0)

    def test_bad_value_falls_back_to_default(self):
        self.write_config({'max_chunks': 'lots'})
        self.assertEqual(worker._resolve_max_chunks(),
                         worker.DEFAULT_MAX_CHUNKS_PER_SESSION)


class ChunkSelectionLogicTests(unittest.TestCase):
    """Verify head+tail selection without invoking any analyzer.

    These call _analyze_with_chunking with a stubbed analyzer factory;
    the stub records which chunks it was handed.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.analyses_dir = Path(self.tmp.name) / 'analyses'
        self.parsed_dir = Path(self.tmp.name) / 'parsed'
        self.analyses_dir.mkdir()
        self.parsed_dir.mkdir()
        self.calls = []
        self._orig_factory = worker.create_best_analyzer
        self._orig_has_chunker = worker.HAS_CHUNKER
        worker.HAS_CHUNKER = True

    def tearDown(self):
        worker.create_best_analyzer = self._orig_factory
        worker.HAS_CHUNKER = self._orig_has_chunker
        self.tmp.cleanup()

    def install_stub(self, result):
        def fake_factory(prompt_path, output_dir=None, agent=None):
            stub = self
            class StubAnalyzer:
                def analyze(self, chunk_file):
                    text = chunk_file.read_text()
                    stub.calls.append(len(text))
                    return result
            return StubAnalyzer()
        worker.create_best_analyzer = fake_factory

    def _stub_result(self):
        from conversation_analyzer import AnalysisResult
        return AnalysisResult(patterns=[], decisions=[], todos=[],
                              preferences=[], learnings=[], summary='s')

    def test_under_cap_analyzes_everything(self):
        self.install_stub(self._stub_result())
        text = make_synthetic_text(5)
        worker._analyze_with_chunking(
            text, 'test_session', Path('prompt'), self.analyses_dir,
            self.parsed_dir, lambda m: None, None, 'claude', max_chunks=20)
        # 5 pieces joined -> 6 actual chunks, all under the cap of 20
        self.assertEqual(len(self.calls), 6)

    def test_over_cap_keeps_head_and_tail(self):
        self.install_stub(self._stub_result())
        text = make_synthetic_text(30)  # -> 31 chunks
        worker._analyze_with_chunking(
            text, 'test_session', Path('prompt'), self.analyses_dir,
            self.parsed_dir, lambda m: None, None, 'claude', max_chunks=4)
        # 4 invocations, not 31
        self.assertEqual(len(self.calls), 4)

    def test_over_cap_tail_is_last_chunk(self):
        """The final chunk (session outcome) must be among the analyzed."""
        seen_markers = []
        from conversation_analyzer import AnalysisResult
        def fake_factory(prompt_path, output_dir=None, agent=None):
            class StubAnalyzer:
                def analyze(self, chunk_file):
                    seen_markers.append(chunk_file.read_text())
                    return AnalysisResult(patterns=[], decisions=[], todos=[],
                                          preferences=[], learnings=[], summary='s')
            return StubAnalyzer()
        worker.create_best_analyzer = fake_factory
        text = make_synthetic_text(30)  # -> 31 chunks
        worker._analyze_with_chunking(
            text, 'test_session', Path('prompt'), self.analyses_dir,
            self.parsed_dir, lambda m: None, None, 'claude', max_chunks=3)
        # Kept: chunk 0 (head, MARKER_000) + last 2 (tail). The final
        # chunk is the marker-less tail slice of the last piece; the
        # marker itself sits in the second-to-last chunk.
        self.assertIn('MARKER_000', seen_markers[0])
        self.assertIn('MARKER_029', seen_markers[-2])
        self.assertNotIn('MARKER_02', seen_markers[-1])

    def test_zero_cap_is_unlimited(self):
        self.install_stub(self._stub_result())
        text = make_synthetic_text(25)  # -> 26 chunks
        worker._analyze_with_chunking(
            text, 'test_session', Path('prompt'), self.analyses_dir,
            self.parsed_dir, lambda m: None, None, 'claude', max_chunks=0)
        self.assertEqual(len(self.calls), 26)

    def test_cap_at_exact_boundary_analyzes_all(self):
        """Chunks == cap = no truncation, no special case."""
        self.install_stub(self._stub_result())
        text = make_synthetic_text(29)  # -> 30 chunks
        worker._analyze_with_chunking(
            text, 'test_session', Path('prompt'), self.analyses_dir,
            self.parsed_dir, lambda m: None, None, 'claude', max_chunks=30)
        self.assertEqual(len(self.calls), 30)


class CappedManifestSyncTests(unittest.TestCase):
    """Manifest keys and _full.md must stay in sync with kept chunk indices.

    Regression for session 20261129_194059: the manifest was sized by the
    capped count (20 -> keys 1..20) while status updates addressed original
    indices (1, 27..45). The 19 phantom 'pending' keys made
    chunk_failure_counts() report 20/39, the worker stamped 'partial', and
    chunk_retry reported 'No failed chunks to retry' forever (it only
    retries status=='failed'). The _full.md combine indexed files by
    result position (i+1) instead of chunk number, so 19 of 20 raw
    analyses were missing from the combined output.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cerebrum = Path(self.tmp.name) / 'cerebrum'
        self.analyses_dir = self.cerebrum / 'analyses'
        self.parsed_dir = self.cerebrum / 'parsed'
        self.analyses_dir.mkdir(parents=True)
        self.parsed_dir.mkdir()
        self._orig_factory = worker.create_best_analyzer
        self._orig_has_chunker = worker.HAS_CHUNKER
        worker.HAS_CHUNKER = True

        def fake_factory(prompt_path, output_dir=None, agent=None):
            from conversation_analyzer import AnalysisResult
            analyses_dir = self.analyses_dir

            class StubAnalyzer:
                def analyze(self, chunk_file):
                    # Pretend the analyzer saved its raw output (the real
                    # HeadlessAgentAnalyzer does this via output_dir).
                    name = chunk_file.stem.replace('parsed_', 'analysis_') + '.md'
                    (analyses_dir / name).write_text(f'raw for {chunk_file.name}')
                    return AnalysisResult(patterns=['p'], decisions=[],
                                          todos=[], preferences=[],
                                          learnings=[], summary='s')
            return StubAnalyzer()
        worker.create_best_analyzer = fake_factory

    def tearDown(self):
        worker.create_best_analyzer = self._orig_factory
        worker.HAS_CHUNKER = self._orig_has_chunker
        self.tmp.cleanup()

    def _run_capped(self):
        from session_workspace import SessionWorkspace
        ws = SessionWorkspace('test_capped_session', self.cerebrum,
                              base_dir=self.cerebrum)
        ws.create()
        text = make_synthetic_text(30)  # -> 31 chunks
        worker._analyze_with_chunking(
            text, ws.session_id, Path('prompt'), self.analyses_dir,
            self.parsed_dir, lambda m: None, ws, 'claude', max_chunks=4)
        return ws

    def test_manifest_keys_match_kept_indices(self):
        ws = self._run_capped()
        manifest = ws.get_chunk_manifest()
        keys = sorted(int(k) for k in manifest['chunks'])
        # 31 chunks found, cap 4 keeps chunk 1 + tail 3: indices 1, 29, 30, 31
        self.assertEqual(keys, [1, 29, 30, 31])
        self.assertEqual(manifest['total_chunks'], 4)

    def test_capped_session_ends_all_complete(self):
        """Every kept chunk must end 'complete'; no phantom 'pending' keys.

        This is the exact state that deadlocked 20261129_194059: if any
        key is left 'pending', chunk_failure_counts() reports complete<total,
        the worker stamps 'partial', and chunk_retry cannot fix it.
        """
        ws = self._run_capped()
        counts = ws.chunk_failure_counts()
        self.assertEqual(counts['complete'], counts['total'])
        self.assertEqual(counts['failed'], 0)

    def test_full_md_contains_every_kept_chunk(self):
        ws = self._run_capped()
        full = (self.analyses_dir /
                'analysis_test_capped_session_full.md').read_text()
        # Every kept chunk's raw output is present, headers carry the
        # ORIGINAL denominator (out of 31), and nothing from the skipped
        # middle leaked in.
        for n in (1, 29, 30, 31):
            self.assertIn(f'# Chunk {n}/31', full)
            self.assertIn(f'raw for parsed_test_capped_session_chunk{n}.txt', full)
        self.assertNotIn('# Chunk 2/31', full)


if __name__ == '__main__':
    unittest.main()
