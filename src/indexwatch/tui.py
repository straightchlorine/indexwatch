"""The terminal UI: the Textual app, its screens and its keys.

Imported only when the UI starts. What it shows, and the reading of the history, is in `tui_data`; the app
writes nothing, and `r` starts `indexwatch sync` as a child process.
"""

import sqlite3
import subprocess
import sys
import tempfile
import webbrowser

from rich.cells import cell_len
from rich.text import Text
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import DataTable, Input, Static

from indexwatch import config, output, tui_data

CONSOLE_BROWSERS = {"w3m", "lynx", "links", "links2", "elinks", "browsh", "www-browser"}
FILTER_DELAY = 0.15  # seconds after the last key before the filter redraws the table
VIEWS = ("sites", "changes", "issues")

HINTS = {
    "sites": "Enter open  / filter  : view  o site  b Bing  r sync  ? help  q quit",
    "pages": "Enter open  Esc back  / filter  G B I U sort  o open  g Google  b Bing  r sync  ? help  q quit",
    "page": "Esc back  o open  g Google  b Bing  r sync  : view  ? help  q quit",
    "changes": "Enter open page  Esc back  / filter  : view  o open  g Google  b Bing  r sync  ? help  q quit",
    "issues": "Enter open group or page  Esc back  / filter  : view  o open  g Google  b Bing  r sync  ? help  q quit",
}

HELP = """\
Esc, ? or q closes this help. The arrow keys scroll it.

Keys
  Enter     open the selected row      Esc   back (first clears a filter)
            (issues: a group row opens or closes the group)
  /         filter the rows as you type
  :         command line: sites, changes, issues, q, quit
  G B I U   pages: sort by Google, Bing, impressions, URL; again reverses
  Home End  jump to the first or the last row
  o         open the page (or the site's home page) in the browser
  g         open the Search Console link of the page, group or row
  b         open Bing Webmaster Tools
  r         start a sync in the background
  ?         this help                  q     quit

Columns
  Google indexed, Bing known
      n/total: pages Google has indexed or Bing knows, of those looked up.
      +k? means k pages not looked up yet. The state is as of the last
      crawl date, not today.
  Google impr, Bing impr
      impressions in the last 28 days (Google: final data only)
  changes
      since the previous snapshot: lost = no longer indexed or known,
      new = added to the sitemap, other = everything else; - = none
  findings
      errors/warnings found by the page audit and the engines
  chg
      * = something about the page changed since the previous snapshot
  not checked
      the engine was never asked about this page
  not connected
      the engine has no credentials: indexwatch connect bing|google
"""


class HelpScreen(ModalScreen):
    BINDINGS = [
        Binding("escape", "app.pop_screen", "close"),
        Binding("question_mark", "app.pop_screen", "close"),
        Binding("q", "app.pop_screen", "close"),
    ]

    DEFAULT_CSS = """
    HelpScreen { align: center middle; }
    HelpScreen VerticalScroll {
        width: auto; max-width: 100%; height: auto; max-height: 100%;
        padding: 1 2; background: $panel;
    }
    HelpScreen Static { width: auto; }
    """

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Text(HELP))


class Table(DataTable):
    """The DataTable whose Home and End move the row cursor, as ctrl+Home and ctrl+End do."""

    BINDINGS = [
        Binding("home", "scroll_top", "Top", show=False),
        Binding("end", "scroll_bottom", "Bottom", show=False),
    ]


class IndexwatchApp(App):
    TITLE = "indexwatch"
    CSS = """
    #head { height: auto; padding: 0 1; background: $panel; }
    #table, #page { height: 1fr; }
    #page { padding: 0 1; }
    #note { height: auto; padding: 0 1; color: $text-muted; }
    #line { height: 1; border: none; padding: 0 1; }
    #msg { height: 1; padding: 0 1; }
    #foot { height: auto; padding: 0 1; background: $panel; }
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
        self.message = ""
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
        yield Static(id="head")
        yield Table(id="table", cursor_type="row", zebra_stripes=True)

        with VerticalScroll(id="page"):
            yield Static(id="body")

        yield Static(id="note")
        yield Input(id="line")
        yield Static(id="msg")
        yield Static(id="foot")

    def on_mount(self):
        self.columns = self.size.width
        self.query_one("#line").display = False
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

    # ------------------------------------------------------------ header and footer
    def say(self, message=""):
        self.message = message
        self.query_one("#msg").update(Text(message, style=output.STYLE["unsure"]))

    def paint(self):
        self.query_one("#head").update(
            tui_data.header_text(self.data, self.stack, self.progress, self.columns)
        )
        hint = HINTS[self.top["kind"]]
        self.query_one("#foot").update(Text(hint))

    # ------------------------------------------------------------ drawing
    def fill(self):
        """Draw the top view: the header, the table or the page, the note and the footer."""
        f = self.top

        if self.redraw is not None:
            self.redraw.stop()
            self.redraw = None

        table, page = self.query_one("#table", DataTable), self.query_one("#page")
        table.display, page.display = f["kind"] != "page", f["kind"] == "page"
        note = self.query_one("#note")
        self.rows = {}

        if f["kind"] == "page":
            self.query_one("#body").update(tui_data.page_text(self.data, f["arg"]))
            note.update("")
            self.paint()
            page.focus()
            return

        cols, rows, empty = tui_data.view_rows(self.data, f, self.narrow())
        rows, empty = tui_data.filter_rows(rows, f["filter"], empty)
        self.rows = {r.key: r for r in rows}
        self.draw_table(table, f, cols, rows)

        self.empty = empty
        row = self.selected_row()
        note.update(Text(empty or (row.note if row else "")))
        self.paint()

        if self.mode is None:
            table.focus()

    def draw_table(self, table, f, cols, rows):
        shown = tui_data.fit_cells(cols, rows, self.columns)
        with self.prevent(
            DataTable.RowHighlighted
        ):  # f["cursor"] is the row the person chose
            table.clear(columns=True)

            for i, (title, right, _) in enumerate(
                cols
            ):  # fixed widths: no measuring at idle
                width = max(
                    [cell_len(title), *(cell_len(cells[i].plain) for cells in shown)]
                )
                table.add_column(
                    Text(title, justify="right" if right else "default"),
                    width=width,
                    key=str(i),
                )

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
                self.query_one("#note").update(Text(row.note))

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
            f"sorted by {label}{', reversed' if f['sort'][1] != first_reversed else ''}"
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
        line = self.query_one("#line", Input)
        line.display = True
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
        line.display = False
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
        self.say(f"opened {shown}" if opened else f"no browser found: {shown}")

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
            self.say(f"cannot start the sync: {e.strerror or type(e).__name__}")
            return

        self.progress = "starting"
        self.say("sync started")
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
        self.say(tui_data.sync_message(code, body))

    def reload(self):
        try:
            data = tui_data.load()
        # config.open_store_ro() dies when the database cannot be opened
        except (SystemExit, sqlite3.Error):
            self.say("the history database cannot be read; showing the old data")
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
