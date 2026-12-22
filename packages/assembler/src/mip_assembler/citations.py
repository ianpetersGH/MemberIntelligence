"""Deterministic citation registry and footnote numbering (Issue #72, Concept 10).

Hides raw URLs from the claim's visible typography while maintaining strict source traceability:
- Numbers unique source URLs sequentially (1, 2, 3, ...) in order of their first appearance across the document.
- Deduplicates repeated URLs so subsequent citations reuse the first occurrence number.
- Operator assertions have no marker and retain the explicit operator marking.
- Provides identical source ordering and numbering for Markdown, HTML, and PDF serializers.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from mip_contracts.render import RenderDoc, RenderSection


@dataclass
class CitationRegistry:
    """Ordered, deduplicated registry mapping source URLs to deterministic footnote numbers."""

    _url_to_index: dict[str, int] = field(default_factory=dict)
    _index_to_url: dict[int, str] = field(default_factory=dict)

    def __init__(self, doc_or_sections: RenderDoc | Sequence[RenderSection] | None = None) -> None:
        self._url_to_index = {}
        self._index_to_url = {}
        if doc_or_sections is not None:
            sections = (
                doc_or_sections.sections
                if isinstance(doc_or_sections, RenderDoc)
                else doc_or_sections
            )
            self.populate(sections)

    def register(self, url: str) -> int:
        """Register a URL and return its 1-based citation index."""
        cleaned = (url or "").strip()
        if not cleaned:
            raise ValueError("cannot register an empty or blank URL")
        if cleaned in self._url_to_index:
            return self._url_to_index[cleaned]
        idx = len(self._url_to_index) + 1
        self._url_to_index[cleaned] = idx
        self._index_to_url[idx] = cleaned
        return idx

    def populate(self, sections: Sequence[RenderSection]) -> None:
        """Populate the registry from sections in first-appearance order."""
        for section in sections:
            for row in section.rows:
                if row.source_url:
                    self.register(row.source_url)
            for src in section.sources:
                if src:
                    self.register(src)

    def get_index(self, url: str | None) -> int | None:
        """Return the 1-based index for a URL, or None if not registered."""
        if not url:
            return None
        return self._url_to_index.get(url.strip())

    def get_marker(self, url: str | None) -> str | None:
        """Return the bracketed marker string (e.g. '[1]') for a URL, or None."""
        idx = self.get_index(url)
        return f"[{idx}]" if idx is not None else None

    def items(self) -> list[tuple[int, str]]:
        """Return all registered (index, url) pairs in appearance order."""
        return [(idx, self._index_to_url[idx]) for idx in range(1, len(self._index_to_url) + 1)]

    def urls(self) -> list[str]:
        """Return all registered URLs in appearance order."""
        return [self._index_to_url[idx] for idx in range(1, len(self._index_to_url) + 1)]

    def __len__(self) -> int:
        return len(self._url_to_index)

    def __contains__(self, url: str) -> bool:
        return (url or "").strip() in self._url_to_index


__all__ = [
    "CitationRegistry",
]
