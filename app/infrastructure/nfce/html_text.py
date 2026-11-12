from html.parser import HTMLParser

_BLOCK_TAGS = frozenset(
    {
        "address", "article", "aside", "blockquote", "body", "br", "caption",
        "dd", "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer",
        "form", "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "hr",
        "html", "li", "main", "nav", "ol", "p", "pre", "section", "table",
        "tbody", "td", "tfoot", "th", "thead", "title", "tr", "ul",
    }
)
_IGNORED_TAGS = frozenset({"noscript", "script", "style", "template"})


class _TextExtractor(HTMLParser):
    """Visible text of a page, one line per block element."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[list[str]] = [[]]
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _IGNORED_TAGS:
            self._ignored_depth += 1
        elif tag in _BLOCK_TAGS:
            self._break_line()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK_TAGS:
            self._break_line()

    def handle_endtag(self, tag: str) -> None:
        if tag in _IGNORED_TAGS:
            self._ignored_depth = max(0, self._ignored_depth - 1)
        elif tag in _BLOCK_TAGS:
            self._break_line()

    def handle_data(self, data: str) -> None:
        if self._ignored_depth:
            return
        words = data.split()
        if words:
            self.lines[-1].extend(words)

    def _break_line(self) -> None:
        if self.lines[-1]:
            self.lines.append([])


def html_to_text(html: str, *, max_chars: int) -> str:
    """Visible text of an HTML page as plain lines, capped at `max_chars`."""
    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    text = "\n".join(" ".join(words) for words in extractor.lines if words)
    return text[:max_chars]
