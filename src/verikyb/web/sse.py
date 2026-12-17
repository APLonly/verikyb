"""Server-sent events for HTMX's SSE extension, which swaps each event's data into the page as HTML."""

import re

LINE_BREAK = re.compile(r"\r\n|\r|\n")  # the three line endings the event stream format accepts


def sse(event: str, html: str) -> str:
    """One event: `event: step`, a `data:` line per line of the HTML (the browser joins them back
    with newlines), and the blank line that ends the event. Every line ending is split, a lone
    "\\r" included: left in the data, it would end the line early and the rest would be read as a
    field of its own."""
    if not event or LINE_BREAK.search(event):
        raise ValueError(f"an event name is one line of text, not {event!r}")
    data = "".join(f"data: {line}\n" for line in LINE_BREAK.split(html))
    return f"event: {event}\n{data}\n"
