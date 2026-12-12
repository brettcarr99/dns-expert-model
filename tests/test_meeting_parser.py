"""Tests for MeetingParser."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

import unittest
from dns_expert.knowledge.parsers.meeting_parser import MeetingParser


class TestMeetingParser(unittest.TestCase):

    def setUp(self):
        self.parser = MeetingParser()
        self.num  = 121
        self.wg   = 'dnsop'
        self.date = '2024-11-04'
        self.url  = 'https://datatracker.ietf.org/meeting/121/materials/minutes-121-dnsop-00'

    # ── Minutes ────────────────────────────────────────────────────────────────

    def test_minutes_splits_on_markdown_headers(self):
        body1 = "Chairs opened the session and reviewed the agenda. " * 3
        body2 = "Presenter gave a detailed update on the draft and open issues. " * 3
        text = (
            f"## Agenda Item 1: Welcome\n\n{body1}\n\n"
            f"## Agenda Item 2: draft-ietf-dnsop-generalized-notify\n\n{body2}\n"
        )
        chunks = self.parser.parse_minutes(text, self.num, self.wg, self.date, self.url)
        self.assertEqual(len(chunks), 2)
        self.assertIn('Agenda Item 1', chunks[0]['section'])
        self.assertIn('draft-ietf-dnsop-generalized-notify', chunks[1]['content'])

    def test_minutes_header_prefix_in_every_chunk(self):
        text = "## Section A\n\n" + "X" * 200 + "\n\n## Section B\n\n" + "Y" * 200
        chunks = self.parser.parse_minutes(text, self.num, self.wg, self.date, self.url)
        for c in chunks:
            self.assertIn('[IETF 121 | DNSOP | Minutes | 2024-11-04]', c['content'])

    def test_minutes_strips_metadata_comment_lines(self):
        body = "A" * 150
        text = f"# date: 2024-11-04\n# url: https://example.com\n\n## Section\n\n{body}"
        chunks = self.parser.parse_minutes(text, self.num, self.wg, self.date, self.url)
        self.assertTrue(len(chunks) >= 1)
        self.assertNotIn('# date:', chunks[0]['content'])

    def test_minutes_fallback_to_paragraph_split(self):
        para = "First paragraph with enough text to be useful for DNS engineers. " * 3
        text = (para + "\n\n") * 4
        chunks = self.parser.parse_minutes(text, self.num, self.wg, self.date, self.url)
        self.assertGreater(len(chunks), 0)

    def test_minutes_short_chunks_skipped(self):
        text = "## Tiny\n\nOK.\n\n## Real Section\n\n" + "Z" * 200
        chunks = self.parser.parse_minutes(text, self.num, self.wg, self.date, self.url)
        for c in chunks:
            self.assertGreaterEqual(len(c['content']), 80)

    # ── Agenda ─────────────────────────────────────────────────────────────────

    def test_agenda_single_chunk(self):
        text = (
            "1. Administrivia (5 min)\n"
            "2. draft-ietf-dnsop-generalized-notify: status update (20 min)\n"
            "3. draft-ietf-dnsop-delegation-mgmt: open issues (25 min)\n"
            "4. Any other business\n"
        )
        chunks = self.parser.parse_agenda(text, self.num, self.wg, self.date, self.url)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]['source_id'], 'meeting/121/dnsop/agenda')

    def test_agenda_too_short_returns_empty(self):
        chunks = self.parser.parse_agenda("OK", self.num, self.wg, self.date, self.url)
        self.assertEqual(chunks, [])

    # ── Transcripts ────────────────────────────────────────────────────────────

    def test_transcript_5min_windows(self):
        # 20 minutes of segments (1 segment every 6 seconds = 10 per minute = 200 total)
        segs = [{'text': f'word {i}', 'start': float(i * 6)} for i in range(200)]
        chunks = self.parser.parse_transcript(segs, 1, self.num, self.wg, self.date,
                                              'https://youtube.com/watch?v=TESTID')
        # 20 minutes / 5-min windows = 4 chunks
        self.assertEqual(len(chunks), 4)

    def test_transcript_timestamp_in_content(self):
        segs = [{'text': f'w{i}', 'start': float(i * 6)} for i in range(200)]
        chunks = self.parser.parse_transcript(segs, 1, self.num, self.wg, self.date,
                                              'https://youtube.com/watch?v=XYZ')
        self.assertIn('t=0:00:00', chunks[0]['content'])
        self.assertIn('t=0:05:00', chunks[1]['content'])

    def test_transcript_youtube_url_with_timestamp(self):
        segs = [{'text': 'DNS discussion', 'start': float(i * 6)} for i in range(200)]
        chunks = self.parser.parse_transcript(segs, 1, self.num, self.wg, self.date,
                                              'https://youtube.com/watch?v=XYZ')
        self.assertIn('XYZ', chunks[0]['url_or_path'])
        # Second chunk should have t= parameter
        self.assertIn('t=300', chunks[1]['url_or_path'])

    def test_transcript_source_id_format(self):
        segs = [{'text': f'w{i}', 'start': float(i * 6)} for i in range(50)]
        chunks = self.parser.parse_transcript(segs, 2, self.num, self.wg, self.date,
                                              'https://youtube.com/watch?v=XYZ')
        self.assertTrue(chunks[0]['source_id'].startswith('meeting/121/dnsop/transcript-2-t'))

    def test_transcript_session_num_in_title(self):
        segs = [{'text': f'w{i}', 'start': float(i * 6)} for i in range(50)]
        chunks = self.parser.parse_transcript(segs, 2, self.num, self.wg, self.date,
                                              'https://youtube.com/watch?v=XYZ')
        self.assertIn('Session 2', chunks[0]['title'])

    def test_transcript_empty_segments(self):
        chunks = self.parser.parse_transcript([], 1, self.num, self.wg, self.date, '')
        self.assertEqual(chunks, [])


if __name__ == '__main__':
    unittest.main()
