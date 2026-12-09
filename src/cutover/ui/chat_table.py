"""Chat tables (fix-chat-paging-table): column widths so no cell ends in "...".

Each column is as wide as its longest value (header included), estimated from the character count. When the
columns together are wider than the chat, the table scrolls sideways inside its frame: an owner's email or a long
task name is never cut. Pure and tested; the Chat page passes the result to st.dataframe's column_config.
"""

from __future__ import annotations

CHAR_PX = 8      # generous average width of one character in the table font (14px)
PAD_PX = 32      # cell padding + room for the sort icon
MIN_PX = 64


def column_widths(columns: list[str], rows: list[list[object]]) -> dict[str, int]:
    """Pixel width per column: the longest text in it (or its header) * CHAR_PX + PAD_PX."""
    out = {}
    for i, col in enumerate(columns):
        longest = max([len(str(col)), *(len("" if r[i] is None else str(r[i])) for r in rows if i < len(r))])
        out[col] = max(MIN_PX, longest * CHAR_PX + PAD_PX)
    return out
