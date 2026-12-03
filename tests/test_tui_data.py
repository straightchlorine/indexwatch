"""The pure part of the terminal UI: shortening text to terminal cells, filtering rows, what a finished sync says. No Textual."""

from rich.cells import cell_len
from rich.text import Text

from indexwatch import output, snapshots, tui_data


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


def test_the_sites_view_says_not_in_bing_for_a_host_bing_does_not_know():
    row = {"pages": 5, "bing_known": 0, "bing_looked_up": 0, "bing_not_in": 5}
    assert tui_data.engine_cell(row, "bing", ["bing"]).plain == "not in Bing"

    total = {"pages": 9, "bing_known": 3, "bing_looked_up": 4, "bing_not_in": 5}
    assert tui_data.engine_cell(total, "bing", []).plain == "3/4 (5 not in Bing)"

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
