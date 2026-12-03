"""The terminal UI: the Textual app, its screens and its keys.

Imported only when the UI starts. What it shows, and the reading of the history, is in `tui_data`; the app
writes nothing, and `r` starts `indexwatch sync` as a child process.
"""

import re
import sqlite3
import subprocess
import sys
import tempfile
import webbrowser

from rich.cells import cell_len
from rich.text import Text
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import DataTable, Input, Static

from indexwatch import config, output, tui_data

CONSOLE_BROWSERS = {"w3m", "lynx", "links", "links2", "elinks", "browsh", "www-browser"}
FILTER_DELAY = 0.15  # seconds after the last key before the filter redraws the table
COLORS = tui_data.COLORS
VIEWS = ("sites", "changes", "issues")
LOGO_MIN = 100  # below this many columns the logo and the sync status are not drawn
LOGO_WIDTH = 22
SORT_COLUMNS = {  # the pages column each sort key orders: its title in tui_data.pages_rows
    "U": "path",
    "G": "Google",
    "B": "Bing",
    "I": output.tag("google", "impr"),
}
FLASH = {  # the style of a message in the flash line
    "unsure": COLORS["warn"],
    "bad": COLORS["error"],
    "good": COLORS["good"],
    "muted": output.STYLE["muted"],
}

HELP = """\
Esc, <?> or <q> closes this help. The arrow keys scroll it.

[b]Keys[/b]
  <enter>     open the selected row
              (issues: a group row opens or closes the group)
  <esc>       back (first clears a filter)
  </>         filter the rows as you type
  <:>         command line: sites, changes, issues, q, quit
  <G/B/I/U>   pages: sort by Google, Bing, impressions or URL;
              the same key again reverses
  <home/end>  jump to the first or the last row
  <o>         open the page (or the site's home page) in the browser
  <g>         open the Search Console link of the page, group or row
  <b>         open Bing Webmaster Tools
  <r>         start a sync in the background
  <?>         this help
  <q>         quit

[b]Columns[/b]
  Google indexed, Bing known
      3/4+1? means 3 of 4 pages looked up are indexed (known), and 1 more
      page has not been looked up yet. The state is as of the last crawl
      date, not today.
  Google impr, Bing impr
      impressions in the last 28 days (Google: final data only)
  changes
      since the previous snapshot: lost = no longer indexed or known,
      new = added to the sitemap, other = everything else; - = none
  findings
      errors/warnings found by the page audit and the engines
  changed
      yes = something about the page changed since the previous snapshot
  not checked
      the engine was never asked about this page
  not connected
      the engine has no credentials: indexwatch connect bing|google
"""


def help_text():
    """The help as drawn: the headings bold, and each `<key>` bold in the key colour."""
    keyed = re.sub(r"<[^<>\s]+>", rf"[b {COLORS['key']}]\g<0>[/]", HELP)
    return Text.from_markup(keyed)


class HelpScreen(ModalScreen):
    BINDINGS = [
        Binding("escape", "app.pop_screen", "close"),
        Binding("question_mark", "app.pop_screen", "close"),
        Binding("q", "app.pop_screen", "close"),
    ]

    DEFAULT_CSS = f"""
    HelpScreen {{ align: center middle; }}
    HelpScreen VerticalScroll {{
        width: auto; max-width: 100%; height: auto; max-height: 100%;
        padding: 0 2; border: round {COLORS["frame"]}; border-title-align: center;
        background: $surface; scrollbar-size-vertical: 1;
        scrollbar-background: transparent; scrollbar-color: {COLORS["frame"]};
    }}
    HelpScreen Static {{ width: auto; }}
    """

    def compose(self) -> ComposeResult:
        with VerticalScroll() as box:
            box.border_title = Text(" Help ", style=f"bold {COLORS['name']}")
            yield Static(help_text())


class Table(DataTable):
    """The DataTable whose Home and End move the row cursor, as ctrl+Home and ctrl+End do."""

    BINDINGS = [
        Binding("home", "scroll_top", "Top", show=False),
        Binding("end", "scroll_bottom", "Bottom", show=False),
    ]


class IndexwatchApp(App):
    TITLE = "indexwatch"
    CSS = f"""
    #header {{ height: 5; padding: 0 1; }}
    #info {{ width: 38; height: 5; }}
    #hints {{ width: 1fr; height: 5; padding: 0 2; }}
    #logo {{ width: {LOGO_WIDTH}; height: 5; }}

    #prompt {{ height: 3; border: round {COLORS["command"]}; padding: 0 1; }}
    #prompt.filter {{ border: round {COLORS["filter"]}; }}
    #mark {{ width: 2; text-style: bold; color: {COLORS["command"]}; }}
    #prompt.filter #mark {{ color: {COLORS["filter"]}; }}
    #line, #line:focus {{
        width: 1fr; height: 1; border: none; padding: 0; background: transparent;
        background-tint: transparent;
    }}

    #frame {{
        height: 1fr; border: round {COLORS["frame"]}; padding: 0 1;
        border-title-align: center; border-subtitle-align: right;
        border-subtitle-color: {COLORS["muted"]};
    }}
    #table, #page {{
        height: 1fr; background: transparent; scrollbar-size-vertical: 1;
        scrollbar-background: transparent; scrollbar-color: {COLORS["frame"]};
    }}
    #table {{ scrollbar-gutter: stable; }}
    #table > .datatable--header {{ background: transparent; text-style: bold; }}
    #table > .datatable--cursor, #table:focus > .datatable--cursor {{
        background: {COLORS["cursor"]}; color: black; text-style: bold;
    }}
    #table > .datatable--hover {{ background: transparent; }}

    #crumbs {{ height: 1; }}
    #msg {{ height: 1; padding: 0 1; }}
    """

    BINDINGS = [
        Binding("escape", "back", "back"),
        Binding("slash", "filter", "filter"),
        Binding("colon", "command", "command"),
        Binding("question_mark", "help", "help"),
        Binding("q", "quit", "quit"),
        Binding("o", "browse", "open"),
        Binding("g", "google", "Google"),
        Binding("b", "bing", "Bing"),
        Binding("r", "sync", "sync"),
        *(Binding(k, f"sort('{k}')", "sort") for k in tui_data.SORTS),
    ]

    def __init__(self, data):
        super().__init__()
        self.data = data
        self.stack = [self.frame("sites")]

        self.mode = None  # "filter" or "command" while the input line is open
        self.rows = {}
        self.proc = None
        self.progress = ""
        self.result = None  # (text, style) of the last sync that ended, for the status in the logo column
        self.message = ""
        self.flavour = "unsure"  # the style of the message
        self.empty = ""
        self.quitting = False
        self.columns = tui_data.NARROW  # the terminal width the layout is drawn for
        self.redraw = None  # the timer that draws the table after the filter was typed

    @staticmethod
    def frame(kind, arg=None):
        return {
            "kind": kind,
            "arg": arg,
            "filter": "",
            "open": set(),  # the issues view: the ids of the open groups
            "sort": ("U", False),
            "cursor": None,
        }

    # ------------------------------------------------------------ layout
    def compose(self) -> ComposeResult:
        with Horizontal(id="header"):
            yield Static(id="info")
            yield Static(id="hints")
            yield Static(id="logo")

        with Horizontal(id="prompt"):
            yield Static("> ", id="mark")
            yield Input(id="line")

        with Vertical(id="frame"):
            yield Table(id="table", cursor_type="row")

            with VerticalScroll(id="page"):
                yield Static(id="body")

        yield Static(id="crumbs")
        yield Static(id="msg")

    def on_mount(self):
        self.columns = self.size.width
        self.query_one("#prompt").display = False
        self.fill()

    def on_resize(self, event):
        self.columns = event.size.width
        if self.query("#table"):
            self.fill()

    @property
    def top(self):
        return self.stack[-1]

    def narrow(self):
        return self.columns < tui_data.NARROW

    def has_logo(self):
        return self.columns >= LOGO_MIN

    # ------------------------------------------------------------ header, crumbs and flash line
    def say(self, message="", style="unsure"):
        """Put a message in the flash line; the style is "unsure" for a warning, "bad" an error, "good" a success, "muted" plain info."""
        self.message, self.flavour = message, style
        self.flash()

    def flash(self):
        """The flash line: the message in its style, and the sync progress when the logo column is not drawn."""
        line = Text(self.message, style=FLASH.get(self.flavour, ""))

        # without the logo column the sync progress has no other place
        if self.progress and not self.has_logo():
            gap = "  " if self.message else ""
            room = max(
                self.columns - cell_len(self.message + gap) - len("sync: ") - 2, 10
            )

            line.append(
                f"{gap}sync: {tui_data.cut(self.progress, room)}",
                style=output.STYLE["muted"],
            )

        self.query_one("#msg").update(line)

    def paint(self):
        """The header (info, key hints, logo and sync status), the crumbs and the flash line, drawn again."""
        logo = self.has_logo()
        wide = tui_data.info_width(self.data, self.columns)
        room = self.columns - 2 - wide - 4 - (LOGO_WIDTH if logo else 0)

        self.query_one("#info").styles.width = wide
        self.query_one("#info").update(tui_data.info_text(self.data, wide))
        self.query_one("#hints").update(tui_data.hint_text(self.top["kind"], room))

        self.query_one("#logo").display = logo
        self.query_one("#logo").update(self.logo_text())
        self.query_one("#crumbs").update(tui_data.crumb_text(self.stack, self.data))
        self.flash()

    def logo_text(self):
        """The logo column: the name, and on its last row the progress of the running sync or how the last one ended."""
        name = Text("indexwatch", style=f"bold {COLORS['label']}")
        status = Text(no_wrap=True)

        if self.progress:
            status = Text(
                tui_data.cut(self.progress, LOGO_WIDTH), style=output.STYLE["muted"]
            )
        elif self.result:
            text, style = self.result
            status = Text(f" {text} ", style=style)

        return Text("\n").join([name, Text(), Text(), Text(), status])

    def set_note(self, text):
        """The note of the selected row (or of an empty view), in the bottom border of the frame."""
        self.query_one("#frame").border_subtitle = Text(text) if text else ""

    # ------------------------------------------------------------ drawing
    def fill(self):
        """Draw the top view: the header, the table or the page, the note and the crumbs."""
        f = self.top

        if self.redraw is not None:
            self.redraw.stop()
            self.redraw = None

        table, page = self.query_one("#table", DataTable), self.query_one("#page")
        table.display, page.display = f["kind"] != "page", f["kind"] == "page"
        frame = self.query_one("#frame")
        self.rows = {}

        if f["kind"] == "page":
            self.query_one("#body").update(tui_data.page_text(self.data, f["arg"]))
            frame.border_title = tui_data.frame_title(self.data, f, [])
            self.set_note("")
            self.paint()
            page.focus()
            return

        cols, rows, empty = tui_data.view_rows(self.data, f, self.narrow())
        rows, empty = tui_data.filter_rows(rows, f["filter"], empty)
        self.rows = {r.key: r for r in rows}
        self.draw_table(table, f, cols, rows)

        frame.border_title = tui_data.frame_title(self.data, f, rows)
        self.empty = empty
        row = self.selected_row()
        self.set_note(empty or (row.note if row else ""))
        self.paint()

        if self.mode is None:
            table.focus()

    def header_label(self, title, right, arrow=""):
        """A column header: upper case, the engine tag as it is, and the sort arrow when this column is the sorted one."""
        label = Text.from_markup(title, justify="right" if right else "default")
        label = Text(
            label.plain.upper(), justify=label.justify, spans=label.spans, no_wrap=True
        )
        if arrow:
            label.append(f" {arrow}", style=f"bold {COLORS['label']}")

        return label

    def sorted_column(self, f, cols):
        """(index of the column the pages are sorted by, its arrow); (None, "") in the other views."""
        if f["kind"] != "pages":
            return None, ""

        letter, reverse = f["sort"]
        for i, (title, _, _) in enumerate(cols):
            if title == SORT_COLUMNS[letter]:
                return i, "↓" if reverse else "↑"

        return None, ""

    def draw_table(self, table, f, cols, rows):
        # the frame takes 2 columns of border and 2 of padding, the table 1 of scrollbar
        room = self.columns - 5
        shown = tui_data.fit_cells(cols, rows, room + 2)
        sort, arrow = self.sorted_column(f, cols)

        with self.prevent(
            DataTable.RowHighlighted
        ):  # f["cursor"] is the row the person chose
            table.clear(columns=True)

            labels = [
                self.header_label(title, right, arrow if i == sort else "")
                for i, (title, right, _) in enumerate(cols)
            ]

            # fixed widths: no measuring at idle
            widths = [
                max([label.cell_len, *(cell_len(cells[i].plain) for cells in shown)])
                for i, label in enumerate(labels)
            ]

            # the last column takes what is left, so that the cursor row spans the frame
            if widths:
                widths[-1] += max(room - sum(widths) - 2 * len(widths), 0)

            for i, label in enumerate(labels):
                table.add_column(label, width=widths[i], key=str(i))
            for r, cells in zip(rows, shown, strict=True):
                table.add_row(*cells, key=r.key)

            if f["cursor"] in self.rows:
                table.move_cursor(row=table.get_row_index(f["cursor"]))

    def selected_row(self):
        table = self.query_one("#table", DataTable)
        if self.top["kind"] == "page" or not table.row_count:
            return None
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return self.rows.get(key)

    def on_data_table_row_highlighted(self, event):
        row = self.rows.get(event.row_key.value)
        if row is not None:
            self.top["cursor"] = row.key
            if not self.empty:
                self.set_note(row.note)

    # ------------------------------------------------------------ moving around
    def push(self, kind, arg=None):
        self.stack.append(self.frame(kind, arg))
        self.close_line()
        self.say()
        self.fill()

    def goto(self, kind):
        del self.stack[1:]
        if kind != "sites":
            self.stack.append(self.frame(kind))

        self.close_line()
        self.say()
        self.fill()

    def on_data_table_row_selected(self, event):
        self.action_open(event.row_key.value)

    def action_open(self, key=None):
        row = self.rows.get(key) if key else self.selected_row()
        if row is None or self.top["kind"] == "page":
            return

        if row.head:
            self.top["open"] ^= {row.group}
            self.fill()
            return

        if row.target is None:
            if row.pinned:
                return
            self.say("that is not a page of the latest snapshot")
            return

        self.push(*row.target)

    def action_back(self):
        if self.mode:
            self.top["filter"] = "" if self.mode == "filter" else self.top["filter"]
            self.close_line()
            self.fill()
        elif self.top["filter"]:
            self.top["filter"] = ""
            self.fill()
        elif len(self.stack) > 1:
            self.stack.pop()
            self.say()
            self.fill()

    def action_sort(self, key):
        f = self.top
        if f["kind"] != "pages":
            return

        label, _, first_reversed = tui_data.SORTS[key]
        f["sort"] = (key, not f["sort"][1] if f["sort"][0] == key else first_reversed)

        self.say(
            f"sorted by {label}{', reversed' if f['sort'][1] != first_reversed else ''}",
            "muted",
        )
        self.fill()

    def action_help(self):
        self.push_screen(HelpScreen())

    def check_action(self, action, parameters):
        if isinstance(self.screen, HelpScreen):
            return action in ("quit", "pop_screen")
        return True

    # ------------------------------------------------------------ the filter and the command line
    def open_line(self, mode, value=""):
        if mode == "filter" and self.top["kind"] == "page":
            self.say("nothing to filter here")
            return

        self.mode = mode
        prompt, line = self.query_one("#prompt"), self.query_one("#line", Input)
        prompt.display = line.display = True
        prompt.set_class(mode == "filter", "filter")
        self.query_one("#mark").update("/ " if mode == "filter" else "> ")

        line.value = value
        line.placeholder = (
            "filter: Enter keeps it, Esc clears it"
            if mode == "filter"
            else "sites, changes, issues, q"
        )
        line.focus()

    def close_line(self):
        self.mode = None
        line = self.query_one("#line", Input)
        self.query_one("#prompt").display = line.display = False
        line.value = ""

    def action_filter(self):
        self.open_line("filter", self.top["filter"])

    def action_command(self):
        self.open_line("command")

    def on_input_changed(self, event):
        if self.mode == "filter":
            self.top["filter"] = event.value
            if self.redraw is not None:
                self.redraw.stop()
            self.redraw = self.set_timer(FILTER_DELAY, self.fill)

    def on_input_submitted(self, event):
        mode, text = self.mode, event.value.strip().lstrip(":").strip()
        self.close_line()

        if mode == "filter":
            self.fill()
            return

        if text in VIEWS:
            self.goto(text)
        elif text in ("q", "quit"):
            self.action_quit()
        else:
            self.say(f"unknown command '{text}': try sites, changes, issues or q")
            self.fill()

    # ------------------------------------------------------------ the browser
    def current_page(self):
        f = self.top
        if f["kind"] == "page":
            return self.data.by_url[f["arg"]]
        row = self.selected_row()
        return self.data.by_url.get(row.url) if row and row.url else None

    def action_browse(self):
        p = self.current_page()
        if p:
            return self.browse(p["url"])

        row = self.selected_row()
        host = row.host if row else None
        if host is None:
            self.say("select a site or a page first")
            return
        if not host:
            self.say("this row belongs to no site, so there is nothing to open")
            return

        self.browse(tui_data.home_url(self.data, host))

    def action_google(self):
        p = self.current_page()
        row = self.selected_row()
        if row and row.link:
            self.browse(row.link)
        elif p and (link := tui_data.console_link(self.data, p)):
            self.browse(link)
        else:
            self.say(
                "no Google link is stored for this page" if p else "select a page first"
            )

    def action_bing(self):
        self.browse(config.BING_URL)

    def browse(self, url):
        """Open a URL in the person's browser. A text-mode browser would draw over the UI, so it gets the
        terminal while the UI is suspended; one that cannot be waited for is not started."""
        shown = tui_data.cut(output.printable(url), 70, True)

        try:
            browser = webbrowser.get()
        except webbrowser.Error:
            browser = None

        if getattr(browser, "basename", None) in CONSOLE_BROWSERS:
            if isinstance(browser, webbrowser.BackgroundBrowser):
                self.say(f"{browser.basename} would draw over this screen: {shown}")
                return

            try:
                with self.suspend():
                    opened = browser.open(url)
            except SuspendNotSupported:
                self.say(f"{browser.basename} cannot run here: {shown}")
                return
        else:
            opened = webbrowser.open(url)

        if opened:
            self.say(f"opened {shown}", "good")
        else:
            self.say(f"no browser found: {shown}")

    # ------------------------------------------------------------ sync
    def action_sync(self):
        if self.proc is not None:
            self.say("a sync is already running")
            return

        out = tempfile.TemporaryFile("w+")
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-P", "-m", "indexwatch", "sync", "--json"],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
        except OSError as e:
            out.close()
            self.say(f"cannot start the sync: {e.strerror or type(e).__name__}", "bad")
            return

        self.progress, self.result = "starting", None
        self.say("sync started", "muted")
        self.paint()

        self.run_worker(
            lambda: self.watch(self.proc, out), thread=True, exit_on_error=False
        )

    def watch(self, proc, out):
        """In a thread: keep the last progress line of the child, and report how it ended."""
        try:
            try:
                for text in proc.stderr:
                    if text.strip() and not self.quitting:
                        self.call_from_thread(self.set_progress, text.strip())

                code = proc.wait()
                out.seek(0)
                body = out.read()
            # an unreadable pipe must not leave the sync "running" for good
            except Exception:
                proc.terminate()
                code, body = proc.wait(), ""

            if not self.quitting:
                self.call_from_thread(self.synced, code, body)
        except RuntimeError:  # the app is already gone
            pass
        finally:
            out.close()

    def set_progress(self, text):
        # the child's line is not trusted: no control characters (ESC included) reach the terminal
        self.progress = output.printable(text)
        self.paint()

    def synced(self, code, body):
        self.proc, self.progress = None, ""
        self.reload()

        message = tui_data.sync_message(code, body)
        failed = message.startswith("sync failed")
        style = "bad" if failed else "good" if code in (0, 1) else "unsure"

        self.result = {
            "bad": ("sync failed", f"bold white on {COLORS['fail_bg']}"),
            "good": ("sync finished", f"bold white on {COLORS['ok_bg']}"),
            "unsure": ("sync errors", f"bold black on {COLORS['warn']}"),
        }[style]

        self.say(message, style)
        self.paint()

    def reload(self):
        try:
            data = tui_data.load()
        # config.open_store_ro() dies when the database cannot be opened
        except (SystemExit, sqlite3.Error):
            self.say("the history database cannot be read; showing the old data", "bad")
            return

        if data is None:
            return

        self.data = data
        while len(self.stack) > 1 and not self.still_there(self.top):
            self.stack.pop()

        self.fill()

    def still_there(self, f):
        if f["kind"] == "pages":
            return f["arg"] in self.data.sites
        return f["kind"] != "page" or f["arg"] in self.data.by_url

    def stop_child(self):
        self.quitting = True
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()

    def on_unmount(self):
        self.stop_child()

    def action_quit(self):
        self.stop_child()
        self.exit()


def run():
    """Start the UI on the stored snapshots; the exit code of `indexwatch ui`."""
    app = IndexwatchApp(tui_data.load())
    try:
        app.run()
    finally:
        app.stop_child()

    return app.return_code or 0
