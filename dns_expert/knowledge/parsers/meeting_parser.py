"""IETF Meeting Materials Parser.

Parses IETF meeting documents into DB-ready chunks:
  - Minutes:    split on section headers (~800-char chunks)
  - Agendas:    single chunk (usually short)
  - Slides:     split on slide boundaries
  - Transcripts: 5-minute time windows with 30-second overlap

Each chunk carries a header prefix:
  [IETF 121 | DNSOP | Minutes | 2024-11-04]
"""

import re
from typing import Any, Dict, List


TRANSCRIPT_WINDOW_SECS  = 300   # 5 minutes per chunk
TRANSCRIPT_OVERLAP_SECS = 30    # 30-second overlap between chunks
MIN_CHUNK_CHARS         = 80    # discard chunks shorter than this


def _fmt_seconds(secs: float) -> str:
    """Format seconds as H:MM:SS."""
    h = int(secs) // 3600
    m = (int(secs) % 3600) // 60
    s = int(secs) % 60
    return f"{h}:{m:02d}:{s:02d}"


class MeetingParser:

    # ── Shared helpers ─────────────────────────────────────────────────────────

    def _header(self, meeting_num: int, wg: str, material_type: str, date: str) -> str:
        return (
            f"[IETF {meeting_num} | {wg.upper()} | {material_type.title()} | {date}]\n\n"
        )

    def _chunk(self, meeting_num: int, wg: str, material_type: str, date: str,
               url: str, source_id: str, section: str, body: str) -> Dict[str, Any]:
        content = self._header(meeting_num, wg, material_type, date) + body
        return {
            "source_type": "meeting",
            "source_id":   source_id,
            "title":       f"IETF {meeting_num} {wg.upper()} — {material_type.title()}",
            "section":     section,
            "vendor":      None,
            "date":        date,
            "url_or_path": url,
            "content":     content,
        }

    # ── Minutes ────────────────────────────────────────────────────────────────

    def parse_minutes(self, text: str, meeting_num: int, wg: str,
                      date: str, url: str) -> List[Dict[str, Any]]:
        """Split minutes on section headers. Falls back to paragraph splits."""
        source_id_base = f"meeting/{meeting_num}/{wg}/minutes"

        # Strip leading metadata comment lines (# date: ..., # url: ...)
        lines = text.splitlines()
        body_lines = [l for l in lines if not l.startswith("# date:") and not l.startswith("# url:")]
        text = "\n".join(body_lines)

        sections = self._split_on_headers(text)
        if len(sections) <= 1:
            # No headers — split into paragraphs
            sections = self._split_paragraphs(text, max_chars=1500)

        chunks = []
        for idx, (heading, body) in enumerate(sections):
            body = body.strip()
            if len(body) < MIN_CHUNK_CHARS:
                continue
            source_id = f"{source_id_base}-s{idx}"
            section   = heading.strip() if heading else f"Part {idx + 1}"
            chunks.append(self._chunk(meeting_num, wg, "Minutes", date, url,
                                      source_id, section, f"{heading}\n\n{body}".strip()))
        return chunks

    # ── Agenda ─────────────────────────────────────────────────────────────────

    def parse_agenda(self, text: str, meeting_num: int, wg: str,
                     date: str, url: str) -> List[Dict[str, Any]]:
        """Agenda is usually short — one chunk."""
        # Strip metadata lines
        lines = [l for l in text.splitlines()
                 if not l.startswith("# date:") and not l.startswith("# url:")]
        body = "\n".join(lines).strip()
        if len(body) < MIN_CHUNK_CHARS:
            return []
        source_id = f"meeting/{meeting_num}/{wg}/agenda"
        return [self._chunk(meeting_num, wg, "Agenda", date, url,
                            source_id, "Session Agenda", body)]

    # ── Slides ─────────────────────────────────────────────────────────────────

    def parse_slides(self, text: str, slide_name: str, meeting_num: int,
                     wg: str, date: str, url: str) -> List[Dict[str, Any]]:
        """Split on slide boundaries (blank line + capitalised short line)."""
        # Strip metadata lines
        lines = [l for l in text.splitlines()
                 if not l.startswith("# date:") and not l.startswith("# url:")]
        text = "\n".join(lines)

        # Split on slide-title pattern: short capitalised line after blank line
        slide_pattern = re.compile(
            r'\n{2,}(?=[A-Z][^\n]{3,80}\n)',
        )
        raw_slides = slide_pattern.split(text)
        if len(raw_slides) <= 1:
            # Fallback: paragraph split
            raw_slides = [b for b in re.split(r'\n{3,}', text) if b.strip()]

        chunks = []
        source_id_base = f"meeting/{meeting_num}/{wg}/{slide_name}"
        for idx, slide_text in enumerate(raw_slides):
            slide_text = slide_text.strip()
            if len(slide_text) < MIN_CHUNK_CHARS:
                continue
            # First line is the slide title
            first_line = slide_text.splitlines()[0].strip() if slide_text else f"Slide {idx + 1}"
            source_id = f"{source_id_base}-s{idx}"
            chunks.append(self._chunk(meeting_num, wg, "Slides", date, url,
                                      source_id, first_line, slide_text))
        return chunks

    # ── Transcripts ────────────────────────────────────────────────────────────

    def parse_transcript(self, segments: list, session_num: int,
                         meeting_num: int, wg: str, date: str,
                         youtube_url: str) -> List[Dict[str, Any]]:
        """
        Chunk transcript into TRANSCRIPT_WINDOW_SECS windows with
        TRANSCRIPT_OVERLAP_SECS overlap. Each chunk prefixed with timestamp.

        segments: list of dicts {'text': str, 'start': float}
        """
        if not segments:
            return []

        source_id_base = f"meeting/{meeting_num}/{wg}/transcript-{session_num}"
        chunks = []

        window    = TRANSCRIPT_WINDOW_SECS
        overlap   = TRANSCRIPT_OVERLAP_SECS
        end_time  = segments[-1]['start'] + 10  # estimate last segment end
        t_start   = 0.0

        while t_start < end_time:
            t_end = t_start + window
            # Collect segments within this window (include overlap at start)
            overlap_start = max(0, t_start - overlap)
            window_segs = [
                s for s in segments
                if overlap_start <= s['start'] < t_end
            ]
            if not window_segs:
                t_start += window
                continue

            text_body = " ".join(s['text'] for s in window_segs).strip()
            if len(text_body) < MIN_CHUNK_CHARS:
                t_start += window
                continue

            ts_label   = _fmt_seconds(t_start)
            ts_anchor  = int(t_start)
            yt_link    = f"{youtube_url}&t={ts_anchor}s" if youtube_url else ""
            source_id  = f"{source_id_base}-t{ts_anchor}"
            section    = f"Session {session_num} [{ts_label}]"

            header = (
                f"[IETF {meeting_num} | {wg.upper()} | Transcript Session {session_num} "
                f"| {date} | t={ts_label}]\n\n"
            )
            content = header + text_body

            chunks.append({
                "source_type": "meeting",
                "source_id":   source_id,
                "title":       f"IETF {meeting_num} {wg.upper()} — Transcript Session {session_num}",
                "section":     section,
                "vendor":      None,
                "date":        date,
                "url_or_path": yt_link or youtube_url,
                "content":     content,
            })

            t_start += window

        return chunks

    # ── Internal split helpers ─────────────────────────────────────────────────

    def _split_on_headers(self, text: str):
        """
        Split text on markdown/numbered section headers.
        Returns list of (heading, body) tuples.
        """
        header_re = re.compile(
            r'^(#{1,3}\s+.+|'           # ## Markdown headers
            r'\d+\.\s+[A-Z].+|'         # 1. Numbered items (capital)
            r'Agenda\s+Item\s+\d+.*|'   # Agenda Item N
            r'[A-Z][A-Z\s]{5,50})$',    # ALL CAPS HEADERS
            re.MULTILINE,
        )
        matches = list(header_re.finditer(text))
        if not matches:
            return [(None, text)]

        sections = []
        for i, m in enumerate(matches):
            heading = m.group(0)
            body_start = m.end()
            body_end   = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            body = text[body_start:body_end]
            sections.append((heading, body))
        return sections

    def _split_paragraphs(self, text: str, max_chars: int = 1500):
        """Split on blank lines, merge short paragraphs up to max_chars."""
        paras = [p.strip() for p in re.split(r'\n{2,}', text) if p.strip()]
        sections = []
        current = []
        current_len = 0
        for p in paras:
            if current_len + len(p) > max_chars and current:
                sections.append((None, "\n\n".join(current)))
                current = [p]
                current_len = len(p)
            else:
                current.append(p)
                current_len += len(p)
        if current:
            sections.append((None, "\n\n".join(current)))
        return sections
