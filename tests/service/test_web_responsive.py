"""Phone layout: record tables become labelled cards, comparison tables scroll, and the main pages sit in a
bottom tab bar (the rest under More)."""

import re

from stocks_service.web.cells import label_cells

from .test_web import _client, _load_nvda, _login


def _cells(html):
    return re.findall(r"<td\b([^>]*)>(.*?)</td>", html, re.S)


def test_cells_are_labelled_with_their_column():
    cols = ["Symbol", ("Exp. return", "num key"), ("Why", "wide"), ('A "quoted" <b>', "num")]
    html = ('<tr><td><a href="/symbol/X">X</a></td><td class="num">+1%</td><td>because</td><td>1</td></tr>'
            '<tr><td>Y</td><td colspan="2">no estimate</td><td>  \n </td></tr>')
    out = _cells(str(label_cells(html, cols)))
    assert out[0] == (' data-label="Symbol"', '<a href="/symbol/X">X</a>')
    assert out[1][0] == ' class="num" data-label="Exp. return" data-key'
    assert out[2][0] == ' data-label="Why" data-wide'
    assert out[3][0] == ' data-label="A &#34;quoted&#34; &lt;b&gt;"'           # header text is escaped
    assert out[5][0] == ' colspan="2" data-wide'                                  # a spanning cell has no label...
    assert out[6][0] == ' data-label="A &#34;quoted&#34; &lt;b&gt;" data-empty'  # ...and the next cell keeps its column
    assert out[4][1] == "Y"                                                       # content untouched


def test_empty_state_row_spans_the_card():
    out = _cells(str(label_cells('<tr><td colspan="4" class="empty">No accounts yet.</td></tr>', ["a", "b", "c", "d"])))
    assert out == [(' colspan="4" class="empty" data-wide', "No accounts yet.")]


def test_record_tables_become_cards_and_comparison_tables_scroll(db):
    _load_nvda(db)
    with _client(db) as c:
        _login(c)
        dashboard, ops = c.get("/").text, c.get("/ops").text
        symbol = c.get("/symbol/NVDA").text
    wrap = dashboard.split('class="table-wrap table-wrap--cards', 1)[1].split("</table>", 1)[0]
    body = wrap.split("<tbody>", 1)[1]
    tds = _cells(body)
    assert tds and all("data-label=" in a or "data-wide" in a for a, _ in tds)    # every cell can be read on its own
    assert ' data-label="Day" data-key' in body and 'data-label="Last close"' in body
    assert body.count("data-key") == 1          # NVDA's day change; GLD has no prices (one spanning "no price history" cell)
    assert '<td colspan="' in body and "no price history" in body
    # Timings and yearly returns are compared across rows: they stay tables (no card labels).
    assert ops.count("table-wrap--scroll") == 5 and "table-wrap--cards" in ops    # the schedule editor is cards
    for page in (ops, symbol):
        for t in page.split('table-wrap--scroll')[1:]:
            assert "data-label=" not in t.split("</table>", 1)[0]


def test_phone_tab_bar_keeps_the_main_pages_visible(db):
    _load_nvda(db)
    with _client(db) as c:
        assert '<nav class="tabbar"' not in c.get("/login").text                  # signed out: no navigation
        _login(c)
        pages = {p: c.get(p).text for p in ("/", "/outlook", "/accounts", "/paper", "/research", "/ops", "/connect", "/security")}
    for path, html in pages.items():
        bar = html.split('<nav class="tabbar"', 1)[1].split("</nav>", 1)[0]
        tabs = re.findall(r'<a class="tabbar__item" href="([^"]+)"', bar)
        assert tabs == ["/", "/outlook", "/accounts", "/paper"], path
        sheet = bar.split('class="tabbar__sheet"', 1)[1]
        assert re.findall(r'href="([^"]+)"', sheet) == ["/research", "/performance", "/ops", "/docs", "/connect", "/security"]
        assert "data-theme-toggle" in sheet and 'action="/logout"' in sheet
        current = re.findall(r'class="tabbar__item"(?: href="([^"]*)")? aria-current="page"', bar)
        expected = {"/": "/", "/outlook": "/outlook", "/accounts": "/accounts", "/paper": "/paper"}.get(path, "")
        assert current == [expected], (path, current)                             # More is current for the rest
    assert 'viewport-fit=cover' in pages["/"]                                     # the bar clears the home indicator


def test_stylesheet_has_the_phone_layout():
    from stocks_service.web.routes import STATIC_DIR
    css = (STATIC_DIR / "app.css").read_text()
    assert "container: table / inline-size" in css and "@container table (max-width: 640px)" in css
    assert "env(safe-area-inset-bottom)" in css
    pinned = next(b for b in css.split("}") if "position: sticky" in b and "table--pin-first" in b)
    assert "min-width: 12ch" in pinned and "ellipsis" not in pinned          # never one letter per line, never cut off
    cards_head = css.split(".table-wrap--cards thead {", 1)[1].split("}", 1)[0]
    assert "display: none" not in cards_head and "clip-path: inset(50%)" in cards_head   # headers stay for screen readers
