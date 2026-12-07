"""The pure part of the terminal UI: shortening text to terminal cells, filtering rows, what a finished sync says. No Textual."""

from helpers import T3, conf, put_snapshot
from rich.cells import cell_len
from rich.text import Text

from indexwatch import output, snapshots, store, tui_data


def test_cut_keeps_both_ends_of_a_path():
    assert tui_data.cut("abcdef", 10) == "abcdef"
    assert tui_data.cut("abcdefghijkl", 8) == "abcde..."
    out = tui_data.cut("/docs/abcdefghij/index.html", 14, True)
    assert (
        len(out) <= 14
        and out.startswith("/docs")
        and out.endswith("html")
        and "..." in out
    )


def test_cut_measures_terminal_cells():
    wide = "/emoji/" + "\U0001f600" * 44
    out = tui_data.cut(wide, 60, True)
    assert cell_len(out) <= 60 and "..." in out and out.startswith("/emoji/")
    assert out.endswith("\U0001f600")
    out = tui_data.cut("日本語" * 10, 11)
    assert cell_len(out) <= 11 and out.endswith("...")
    assert tui_data.cut("日本語", 6) == "日本語"


def row(key, text, pinned=False):
    return tui_data.Row(key, [Text(text)], pinned=pinned)


def test_the_filter_keeps_the_rows_that_contain_the_text_and_the_pinned_ones():
    rows = [row("1", "Alpha"), row("2", "beta"), row("total", "total", pinned=True)]
    kept, note = tui_data.filter_rows(rows, "ALP", "")
    assert [r.key for r in kept] == ["1", "total"] and note == ""
    kept, note = tui_data.filter_rows(rows, "Zed", "")
    assert [r.key for r in kept] == [
        "total"
    ] and note == "nothing matches the filter 'Zed'"
    assert tui_data.filter_rows(rows, "", "empty") == (rows, "empty")


def test_a_finished_sync_says_how_it_ended():
    done = '{"changes": {"counts": {"total": 1}}, "errors": ["boom"]}'
    assert tui_data.sync_message(0, done) == "sync finished: 1 change"
    assert tui_data.sync_message(1, '{"changes": {"counts": {"total": 2}}}') == (
        "sync finished: 2 changes"
    )
    assert tui_data.sync_message(3, done) == "sync finished with errors: 1 change: boom"
    assert tui_data.sync_message(2, done) == "sync failed (exit 2): boom"
    assert tui_data.sync_message(2, "not json") == (
        "sync failed (exit 2): no error message"
    )


def test_the_sites_view_cells_carry_the_palette_values_not_its_names():
    r = {"pages": 5, "google_indexed": 3, "google_looked_up": 4, "google_not_in": 0}
    cell = tui_data.engine_cell(r, "google", [])
    styles = {str(s.style) for s in cell.spans}
    assert styles == {output.STYLE["unsure"], output.STYLE["muted"]}
    assert not styles & set(output.STYLE) - set(output.STYLE.values())


def test_the_sites_view_says_no_site_for_a_host_bing_does_not_know():
    row = {"pages": 5, "bing_known": 0, "bing_looked_up": 0, "bing_not_in": 5}
    assert tui_data.engine_cell(row, "bing", ["bing"]).plain == "no site"

    total = {"pages": 9, "bing_known": 3, "bing_looked_up": 4, "bing_not_in": 5}
    assert tui_data.engine_cell(total, "bing", []).plain == "3/4 (+5 no site)"

    nothing = {"pages": 5, "bing_known": 0, "bing_looked_up": 0, "bing_not_in": 0}
    assert tui_data.engine_cell(nothing, "bing", ["bing"]).plain == "not connected"


def test_the_filter_keeps_a_group_with_the_rows_that_have_the_text_or_all_of_them():
    def g(key, text, group, head=False):
        return tui_data.Row(key, [Text(text)], group=group, head=head)

    rows = [
        g("g1", "title-length: /a", "g1", True),
        g("g1:0", "/a/x  short", "g1"),
        g("g1:1", "/a/y  long", "g1"),
        g("g2", "no lastmod", "g2", True),
        g("g2:0", "b.dev", "g2"),
    ]

    kept, _ = tui_data.filter_rows(rows, "LONG", "")
    assert [r.key for r in kept] == [
        "g1",
        "g1:1",
    ]  # the group's row stays for the row that has the text

    kept, _ = tui_data.filter_rows(rows, "lastmod", "")
    assert [r.key for r in kept] == [
        "g2",
        "g2:0",
    ]  # the text is in the group's own row: all of it stays

    kept, note = tui_data.filter_rows(rows, "nope", "")
    assert kept == [] and note == "nothing matches the filter 'nope'"


def sites_view(hosts, columns):
    """The first column of the sites view for these hosts at this terminal width, as the cells show it."""
    pages = [
        {
            "g_indexed": 1,
            "b_known": 1,
            "g_impressions": 5,
            "g_clicks": 0,
            "b_impressions": 5,
            "b_clicks": 0,
        }
    ]

    rows = [snapshots.status_row(h, pages, []) for h in hosts]
    total = snapshots.status_row("total", pages * len(hosts), [])
    data = tui_data.Data(
        snap={},
        newer=None,
        status={"sites": rows, "total": total, "not_connected": []},
        changes=None,
        sites={},
        pages={},
        findings=[],
        by_url={},
        counts={"error": 0, "warning": 0},
    )

    cols, shown, _ = tui_data.sites_rows(data, columns < tui_data.NARROW)
    return [c[0].plain for c in tui_data.fit_cells(cols, shown, columns)]


def test_the_site_column_takes_the_width_of_the_longest_host_when_there_is_room():
    hosts = ["docs.http-collector.example.dev", "docs.watchdog-service.example.dev"]

    # Both hosts are longer than 30 cells and still show whole.
    assert sites_view(hosts, 150)[:2] == hosts
    assert sites_view(hosts, 80)[0] != hosts[0]  # on a narrow terminal it is cut
    assert all(cell_len(x) <= 80 for x in sites_view(hosts, 80))


def frame(kind, arg=None, text=""):
    return {"kind": kind, "arg": arg, "filter": text}


def test_the_hints_fill_a_column_of_five_then_start_the_next_and_pad_the_keys():
    lines = tui_data.hint_text("sites", 80).plain.splitlines()
    assert len(lines) == 5
    assert lines[0].startswith("<enter> open") and lines[1].startswith("</>     filter")
    assert lines[0].rstrip().endswith("<q> quit")
    assert all("<q>" not in x for x in lines[1:])

    pages = tui_data.hint_text("pages", 80).plain.splitlines()
    assert len(pages) == 5 and pages[3].startswith("<G/B/I/U> sort")

    assert all(
        cell_len(x) <= 12 for x in tui_data.hint_text("sites", 12).plain.splitlines()
    )


def test_the_hint_keys_are_bold_blue_and_the_labels_dim():
    text = tui_data.hint_text("page", 80)
    styles = {text.plain[s.start : s.end].strip(): str(s.style) for s in text.spans}
    assert (
        styles["<esc>"] == f"bold {tui_data.COLORS['key']}" and styles["back"] == "dim"
    )


def test_the_frame_title_counts_the_rows_shown_not_the_total_row():
    sites = [
        row("a.example.dev", "x"),
        row("b.example.dev", "y"),
        row("total", "t", True),
    ]
    title = tui_data.frame_title(None, frame("sites"), sites)
    assert title.plain == "Sites[2]"

    count = next(s for s in title.spans if title.plain[s.start : s.end] == "2")
    assert str(count.style) == f"bold {tui_data.COLORS['count']}"
    assert tui_data.frame_title(None, frame("changes"), sites[:1]).plain == "Changes[1]"


def test_the_pages_title_names_the_site_and_the_filter_is_in_reverse():
    rows = [row("1", "a"), row("2", "b")]
    title = tui_data.frame_title(None, frame("pages", "docs.example.dev", "ab"), rows)
    assert title.plain == "Pages(docs.example.dev)[2] </ab>"

    styles = {title.plain[s.start : s.end]: str(s.style) for s in title.spans}
    assert styles["docs.example.dev"] == f"bold {tui_data.COLORS['subject']}"
    assert styles["ab"] == "reverse"


def test_the_issues_title_counts_groups_and_not_their_member_rows():
    group = tui_data.Row("g1", [Text("g")], group="g1", head=True)
    member = tui_data.Row("g1:0", [Text("m")], group="g1")
    title = tui_data.frame_title(None, frame("issues"), [group, member, member])
    assert title.plain == "Issues[1 group]"


def test_the_issues_title_says_groups_when_there_are_several():
    heads = [
        tui_data.Row(f"g{n}", [Text("g")], group=f"g{n}", head=True) for n in (1, 2)
    ]
    title = tui_data.frame_title(None, frame("issues"), heads)
    assert title.plain == "Issues[2 groups]"


def test_brackets_in_a_title_are_text():
    """The title is a Text, so a "[" from a host or the filter is shown as it is, never read as markup."""
    title = tui_data.frame_title(None, frame("pages", "a[b].example.dev", "[q"), [])
    assert title.plain == "Pages(a[b].example.dev)[0] </[q>"


def test_the_page_title_has_its_path():
    title = tui_data.frame_title(None, frame("page", "https://example.dev/docs/a"), [])
    assert title.plain == "Page(/docs/a)"


def test_a_path_is_read_decoded_once():
    url = "https://example.dev/t/1984%E2%80%9385_NFL%2541?q=%C3%A9"
    assert tui_data.path_of(url) == "/t/1984–85_NFL%41?q=é"  # %25 is a % and stays one
    assert tui_data.path_of("https://example.dev") == "/"


def test_the_page_title_and_the_crumb_read_the_path_decoded():
    url = "https://example.dev/t/1984%E2%80%9385"
    assert tui_data.frame_title(None, frame("page", url), []).plain == (
        "Page(/t/1984–85)"
    )
    stack = [{"kind": "page", "arg": url}]
    assert tui_data.crumb_names(stack, None) == ["/t/1984–85"]


def test_the_filter_matches_the_decoded_path():
    cells = [Text(tui_data.path_of("https://example.dev/t/1984%E2%80%9385"))]
    rows = [tui_data.Row("1", cells)]
    assert [r.key for r in tui_data.filter_rows(rows, "1984–85", "")[0]] == ["1"]
    assert not tui_data.filter_rows(rows, "%E2", "")[0]


def test_a_member_is_shown_decoded_once_and_keeps_its_url():
    data = type("D", (), {"url_of": lambda self, u: f"https://{u}"})()
    g = {"id": "g1", "severity": "warning", "site": "example.dev", "action": "fix"}
    m = {"where": "example.dev/t/a%E2%80%9385%2541", "detail": "", "link": None}
    r = tui_data.member_row(data, g, 0, m, "")
    assert r.cells[3].plain == "  /t/a–85%41"
    assert r.url == "https://example.dev/t/a%E2%80%9385%2541"
    assert r.note == "example.dev/t/a–85%41  ->  fix"


def test_the_old_and_new_canonical_of_a_change_are_read_decoded():
    e = {
        "url": "https://example.dev/a",
        "old": "https://example.dev/%E2%80%93",
        "new": "https://example.dev/b",
    }
    assert tui_data.detail("canonical_changed", e) == ("example.dev/– -> example.dev/b")


def test_a_long_canonical_is_decoded_before_it_is_clipped():
    e = {
        "url": "https://a.dev/x",
        "old": "https://a.dev/t/" + "a" * 21 + "1984%E2%80%9385_NFL",
        "new": "https://a.dev/b",
    }
    assert tui_data.detail("canonical_changed", e) == (
        "a.dev/t/aaaaaaaaaaaaaaaaaaaaa1984–85_NFL -> a.dev/b"
    )


def sized(cols, texts, width):
    rows = [tui_data.Row(str(i), [Text(t) for t in r]) for i, r in enumerate(texts)]
    return [[c.plain for c in r] for r in tui_data.fit_cells(cols, rows, width)]


def test_an_earlier_flexible_column_keeps_its_text_and_the_last_one_gets_the_rest():
    cols = [("site", False, None), ("pages", True, 8), ("changes", False, None)]
    host = "docs.honeywatch.example.dev"
    got = sized(cols, [(host, "12", "2 lost, 1 new, 2 other")], 70)
    assert got == [[host, "12", "2 lost, 1 new, 2 other"]]

    got = sized(
        cols, [(host, "12", "2 lost, 1 new, 2 other")], 50
    )  # the changes give way first
    assert (
        got[0][0] == host
        and cell_len(got[0][2]) <= 10
        and got[0][2] != "2 lost, 1 new, 2 other"
    )


def test_a_host_that_must_be_cut_loses_its_end_with_an_ellipsis():
    cols = [("site", False, None), ("pages", True, 8), ("changes", False, None)]
    got = sized(cols, [("docs.honeywatch.example.dev", "12", "-")], 30)
    assert (
        got[0][0].endswith("…")
        and got[0][0].startswith("docs.hon")
        and "..." not in got[0][0]
    )
    assert cell_len(got[0][0]) <= 19


def test_the_path_column_of_pages_is_cut_in_the_middle():
    cols = [("path", False, None), ("changed", False, 7)]
    path = "/docs/" + "x" * 60 + "/index.html"
    got = sized(cols, [(path, "yes")], 40)
    assert (
        got[0][0].startswith("/docs/")
        and got[0][0].endswith("index.html")
        and "..." in got[0][0]
    )


def test_a_capped_right_aligned_cell_that_is_cut_keeps_its_alignment():
    cols = [("path", False, None), ("pages", True, 5)]
    rows = [tui_data.Row("1", [Text("/a"), Text("1234567890", justify="right")])]
    cell = tui_data.fit_cells(cols, rows, 60)[0][1]
    assert cell.plain.endswith("…") and cell_len(cell.plain) == 5
    assert cell.justify == "right"


def test_the_issues_severity_uses_the_labels_of_the_cli():
    assert output.LABELS == {"error": "ERR", "warning": "WARN", "info": "INFO"}


def test_the_total_counts_only_the_findings_no_root_cause_explains(cfg, tmp_path):
    """The total row of the sites view counts as its site rows do, so the column adds up."""
    conf(cfg, tmp_path)
    snap = put_snapshot(tmp_path, T3, {"a.dev": {"/x": {}, "/y": {}}})
    conn = store.open_db(tmp_path / "data")
    try:
        findings = [
            output.fnd(
                "app-shell",
                "warning",
                "Page",
                "a.dev/set",
                "t",
                "a",
                members=["a.dev/x"],
            ),
            output.fnd("title-length", "warning", "Page", "a.dev/x", "t", "a"),
            output.fnd("title-length", "warning", "Page", "a.dev/y", "t", "a"),
        ]
        store.replace_findings(conn, snap, "a.dev", output.absorb(findings))
        conn.commit()
    finally:
        conn.close()

    data = tui_data.load()
    site = data.status["sites"][0]["findings"]
    assert (
        data.counts["warning"] == site["warning"] == 2
    )  # the explained /x is not counted twice
