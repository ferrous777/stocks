"""Label table cells on the server so a narrow table can be shown as cards without JavaScript.

``label_cells`` adds ``data-label`` (the column header) to every ``<td>`` of a table body. Columns whose spec has
the class ``key`` get ``data-key`` (the card's headline number), ``wide`` gets ``data-wide`` (spans the card), and
a cell with no content at all gets ``data-empty`` (hidden on a card). Cells that span several columns are
labelled with nothing and marked ``data-wide``.
"""

from __future__ import annotations

import re

from markupsafe import Markup, escape

_ROW = re.compile(r"<tr\b.*?</tr>", re.S)
_CELL = re.compile(r"<td\b([^>]*)>(.*?)</td>", re.S)
_COLSPAN = re.compile(r'\bcolspan\s*=\s*"?(\d+)')


def _column(spec) -> tuple[str, set[str]]:
    if isinstance(spec, str):
        return spec, set()
    return spec[0], set((spec[1] or "").split()) if len(spec) > 1 else set()


def label_cells(html: str, cols: list) -> Markup:
    columns = [_column(c) for c in cols]

    def row(m: re.Match) -> str:
        index = 0

        def cell(c: re.Match) -> str:
            nonlocal index
            attrs, body = c.group(1), c.group(2)
            span = _COLSPAN.search(attrs)
            width = int(span.group(1)) if span else 1
            extra = []
            if width > 1 or index >= len(columns):
                extra.append('data-wide')
            else:
                label, classes = columns[index]
                extra.append(f'data-label="{escape(label)}"')
                extra += [f"data-{k}" for k in ("key", "wide") if k in classes]
            if not body.strip():
                extra.append("data-empty")
            index += width
            return f"<td{attrs} {' '.join(extra)}>{body}</td>"

        return _CELL.sub(cell, m.group(0))

    return Markup(_ROW.sub(row, str(html)))
