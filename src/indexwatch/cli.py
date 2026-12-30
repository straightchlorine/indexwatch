"""indexwatch - Bing Webmaster and Google Search Console tooling for your own sites."""

import argparse
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import NoReturn

from rich_argparse import RawDescriptionRichHelpFormatter

from indexwatch import (
    __version__,
    audit,
    config,
    connect,
    doctor,
    engines,
    init,
    output,
    reports,
    snapshots,
    submit,
    sync,
    triage,
    web,
)

EPILOG = """\
a first session, in this order:
  indexwatch init                        write the config, with the keys and sites the environment and engines know
  indexwatch check example.com           check a site's pages and sitemap; no account or config needed
  indexwatch connect bing                store and check a Bing Webmaster key
  indexwatch connect google              store and check Google Search Console access
  indexwatch doctor                      what is set up, what is missing, and the next step
  indexwatch sync                        take a snapshot (resumable), then print what changed since the last one
  indexwatch changes                     what changed between the last two snapshots
  indexwatch changes --since 7           ... between the latest and one at least 7 days older (or a date)
  indexwatch status                      one screen from the latest snapshot
  indexwatch ui                          browse the snapshots in the terminal
  indexwatch issues                      the findings of the latest snapshot in groups, with a suggested action
  indexwatch issues --all                every finding, also those a root cause explains
  indexwatch triage -o FILE              every finding group labelled against the live HTML, with a default decision
  indexwatch import                      read the Search Console exports (Indexing > Pages) in ~/Downloads not read yet
  indexwatch import --refresh            ... then inspect its URLs again within the daily budget: how many are fixed
  indexwatch sites                       the sites the engines and the config know, and which are tracked
  indexwatch submit                      dry run: stale or pending sitemaps, Bing and Google
  indexwatch submit --apply --force      resubmit every sitemap to both

after that: indexwatch sync every day or two, then status (one screen), changes (what moved) and issues (what to fix); ui browses all of it.

advanced:
  indexwatch list sync                   dry run: sitemap URLs missing from the Bing list, lines to drop
  indexwatch bing status                 per-site Bing index, crawl, traffic, sitemaps
  indexwatch bing submit                 dry run: which sitemaps are stale
  indexwatch google perf                 Google clicks, impressions, top pages and queries
  indexwatch connect google --oauth FILE browser login with your own OAuth client, instead of a service account

With no command: a terminal opens ui, a pipe prints status.

only `submit --apply`, `bing submit --apply` and `list sync --apply` write anything outside the tool's own files; everything else reads.
add --json to any command except ui (status --json has the same numbers): stdout then holds one JSON document (with "command" and "exit") and nothing else.

config: $INDEXWATCH_CONFIG, else $XDG_CONFIG_HOME/indexwatch/config.toml (default ~/.config/indexwatch/config.toml).
secrets: `connect` stores them next to the config (.env, credentials.json, google-token.json, mode 0600).
         For scripts: BING_API_KEY and GOOGLE_APPLICATION_CREDENTIALS in the environment win over the files.
writes: every write of submit --apply, bing submit --apply and list sync --apply is appended to writes.log in data_dir.
history: history.db in data_dir (default $XDG_DATA_HOME/indexwatch, i.e. ~/.local/share/indexwatch).
colors and bold switch off by themselves when piped; set NO_COLOR=1 for plain text on a terminal too.

exit codes:
  0  ran, nothing to act on
  1  ran and found problems: an error finding, something worse, a failed submission, changes to make, triage rows to do, import --refresh with URLs still bad
  2  usage or setup error: missing key, bad config, a key the engine rejects, a sync or import started while another one runs, a file that is no export
  3  an API or the network failed, or lookups kept failing; 3 wins over 1, the JSON still has the findings
  130  interrupted (Ctrl-C)
"""


def has_terminal():
    return sys.stdout.isatty() and sys.stdin.isatty()


def cmd_ui(a):
    """The terminal UI; with no snapshot, how to start; with no terminal or with --json, an error."""
    if getattr(a, "json", False):
        output.die(
            "indexwatch ui has no --json; indexwatch status --json prints the same numbers"
        )
    return cmd_home(a, ui=True)


def cmd_home(a, ui=False):
    """`indexwatch` with no arguments: the UI on a terminal, else the status when there is a snapshot,
    else how to start."""
    conn = config.open_store_ro()
    try:
        have = snapshots.latest_snapshot(conn)[0]
    finally:
        conn.close()

    if have and ui and not has_terminal():
        output.die(
            "indexwatch ui needs a terminal; indexwatch status prints the same numbers"
        )

    if have and (ui or has_terminal() and not getattr(a, "json", False)):
        from indexwatch import tui  # textual is imported only here

        return tui.run()

    if have:
        a.cmd = "status"
        return snapshots.cmd_status(a)

    def render(d):
        output.out.print(
            "indexwatch has no snapshot yet. Four steps:\n\n"
            "1. Check a site (no account needed):\n"
            "     indexwatch check example.com\n\n"
            "2. Connect an engine (one is enough, the other can follow):\n"
            "     indexwatch connect bing\n"
            "     indexwatch connect google    needs a Google Cloud project\n\n"
            "3. See what is set up and what to do next:\n"
            "     indexwatch doctor\n\n"
            "4. Take the first snapshot, and again every day or two:\n"
            "     indexwatch sync\n\n"
            "For scripts: BING_API_KEY and GOOGLE_APPLICATION_CREDENTIALS in the environment\n"
            "work too (see indexwatch --help).\n",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )

    a.cmd = "status"
    return output.finish(a, {"snapshot": None}, render)


# ---------------------------------------------------------------- CLI
def whole_number(low):
    """argparse type: a whole number of `low` or more."""

    def parse(text):
        try:
            n = int(text)
        except ValueError:
            n = low - 1

        if n < low:
            raise argparse.ArgumentTypeError(
                f"{text!r} is not a whole number of {low} or more"
            )

        return n

    return parse


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kw):
        kw.setdefault("allow_abbrev", False)  # only the literal --json is the JSON flag
        super().__init__(*args, **kw)

    def error(self, message) -> NoReturn:
        """A usage error; with --json on the command line the JSON error document goes to stdout too."""
        print(f"{self.prog}: error: {output.redact(message)}", file=sys.stderr)
        if "--json" in sys.argv[1:]:
            name = self.prog.split(" ", 1)[1] if " " in self.prog else ""
            output.print_document(name, {}, [output.redact(message)], 2)
        sys.exit(2)


def add_setup_commands(sub, add):
    """`init`, `check`, `connect` and `doctor`: no history needed, no engine writes."""
    s = add(
        sub,
        "init",
        init.cmd_init,
        "write the config file and take the setup from the environment (reads; writes only its own files)\n"
        "Safe to run again: a key, a file or a line that is there is never changed. BING_API_KEY is checked with Bing and stored "
        "next to the config; GOOGLE_APPLICATION_CREDENTIALS is checked and stored as credentials.json. "
        "When the config is not in the default config folder and that folder has a key, the config points at it. "
        "Each HOST and each site the engines know gets a table of its own in the config. It creates no history and no data folder.",
    )
    s.add_argument(
        "hosts",
        nargs="*",
        metavar="HOST",
        help="sites to put in the config, besides the ones the connected engines know",
    )
    s.add_argument(
        "--data-dir",
        metavar="DIR",
        help="write data_dir into the config (the folder is not created)",
    )
    s.add_argument(
        "--url-list",
        metavar="FILE",
        help="write url_list into the config (the file is not created)",
    )

    s = add(
        sub,
        "check",
        audit.cmd_check,
        "check a site's pages and sitemap: no account, no config needed (reads)\n"
        "A site is example.com, https://example.com or http://localhost:8000; with a path (https://example.com/blog/post) only that page is checked.",
    )
    s.add_argument("sites", nargs="+", metavar="SITE")
    s.add_argument(
        "--limit",
        type=whole_number(0),
        default=200,
        help="check the first N sitemap URLs of a site, 0 = all (default %(default)s)",
    )
    s.add_argument(
        "--social",
        action="store_true",
        help="also check the Open Graph and Twitter card tags, and that each og:image resolves",
    )

    c = add(
        sub,
        "connect",
        None,
        "store and check the credentials of an engine (writes only the tool's own files)",
    ).add_subparsers(dest="sub", metavar="engine", required=True)

    s = add(
        c,
        "bing",
        connect.cmd_connect_bing,
        "store and check a Bing Webmaster API key\n"
        "Prints the steps, asks for the key (hidden), checks it by listing your sites, then stores it in the env file.",
    )
    s.add_argument(
        "--key-stdin",
        action="store_true",
        help="read the key from stdin instead of asking",
    )
    s.add_argument(
        "--replace",
        action="store_true",
        help="store a new key even when the one in use works",
    )

    s = add(
        c,
        "google",
        connect.cmd_connect_google,
        "store and check Google Search Console access\n"
        "Default: a service account key file. With --oauth: a browser login with your own OAuth client.",
    )
    s.add_argument(
        "--key-file", metavar="PATH", help="the service account key (else you are asked)"
    )
    s.add_argument(
        "--oauth",
        metavar="CLIENT_SECRETS",
        help="log in with a browser, using your OAuth client file (type Desktop app); needed when your organization blocks service account keys",
    )
    s.add_argument(
        "--write",
        action="store_true",
        help="with --oauth: also allow writing (indexwatch submit --apply); default is read only",
    )

    add(
        sub,
        "doctor",
        doctor.cmd_doctor,
        "what is set up, what is missing, and the next step (reads; a few API calls)\n"
        "Exit 0 when an engine works or nothing is set up yet, 1 when something set up does not work, 3 when the network failed.",
    )


def add_snapshot_commands(sub, add):
    """The commands that take or read snapshots, and choose the sites."""
    s = add(
        sub,
        "sync",
        sync.cmd_sync,
        "take a snapshot of the tracked sites into the history database (reads; writes only its own files)\n"
        "Reads the sitemaps, audits every page, and asks the connected engines about the pages not checked in "
        "the last max_age_days. An interrupted run continues where it stopped. Exit 3 when something failed.\n"
        'Google lookups left over by inspect_budget or the daily quota are no failure: they are listed under "skipped" and the exit code stays 0.',
    )
    s.add_argument(
        "sites",
        nargs="*",
        metavar="SITE",
        help="read only these sites; the other tracked sites are carried forward unchanged",
    )
    s.add_argument(
        "--fresh",
        action="store_true",
        help="ask the engines about every page again, whatever the checked dates say (Google inspections still stop at the day's inspect_budget)",
    )

    s = add(
        sub,
        "changes",
        snapshots.cmd_changes,
        "what changed between two snapshots: pages, Google and Bing state, HTTP status, titles, findings, traffic (reads the history)\n"
        "Compares the latest snapshot with the one before it. Exit 1 when something got worse:\n"
        "  a page lost in Google or Bing\n"
        "  a page that no longer answers 200\n"
        "  a new error or warning finding (not one of a page that joined the sitemap)\n"
        "  an error finding of a site that is new",
    )
    s.add_argument(
        "--since",
        metavar="N|DATE",
        help="compare with the newest snapshot at least N days older than the latest, or finished on or before DATE (YYYY-MM-DD); "
        "the oldest one when none is that old",
    )

    add(
        sub,
        "status",
        snapshots.cmd_status,
        "one screen from the latest snapshot: pages, indexed in Google, known to Bing, traffic, findings (reads the history, no network)",
    )

    s = add(
        sub,
        "issues",
        snapshots.cmd_issues,
        "the findings stored with the latest snapshot, each with a suggested action (reads the history, no network)",
    )
    s.add_argument("--site", metavar="HOST", help="only this site's findings")
    s.add_argument(
        "--all",
        action="store_true",
        help="every finding, also those a root cause explains, not only three examples of each group",
    )

    s = add(
        sub,
        "triage",
        triage.cmd_triage,
        "every finding group of the latest snapshot with a label and a default decision (reads the history and the live sites)\n"
        "The label: LIVE (the live HTML has it), FIXED (gone from it), NEW (only in the live check), "
        "ENGINE (not about the HTML: from Google, Bing, the URL list or the config), "
        "SNAPSHOT (not checked live, or not completely enough to say that it is gone). The decision: FIX-REPO, BY-HAND, WAIT, IGNORE, ASK-OWNER, or JUDGE when no rule knows it.\n"
        "Checks every sitemap page of each site with an error or warning, like check --social --limit 0: minutes on big sites. "
        'For "Google names only X as linking here" it also reads the home page, and says when the home page links the page.\n'
        "Exit 1 when a row needs doing now (any decision but IGNORE and WAIT).",
    )
    s.add_argument("--site", metavar="HOST", help="only this site")
    s.add_argument(
        "--no-live",
        action="store_true",
        help="read no site: page findings are labelled SNAPSHOT, and the home page is not looked at",
    )
    s.add_argument(
        "-o",
        "--output",
        metavar="FILE",
        help="write the table to FILE and print its path, line count and totals (not with --json)",
    )

    s = add(
        sub,
        "import",
        reports.cmd_import,
        "read a Search Console Page indexing export into the history (reads the export; writes only its own files)\n"
        "Takes the overview (Indexing > Pages > Export) or the drill-down of one reason: a ZIP, a folder of CSV files "
        "or a CSV file. Without PATH, every export in the folders of import_dirs that is not imported yet, oldest first "
        "(default ~/Downloads and the config folder), is read. The same export again changes nothing. "
        "With --refresh the URLs of the drill-downs are inspected again within the daily budget, to show how many are fixed: "
        "a URL that is still bad is asked again once its last inspection is older than max_age_days, one seen as fixed is not.",
    )
    s.add_argument(
        "path",
        nargs="?",
        metavar="PATH",
        help="the export: a ZIP, a folder or a CSV file (default: look in import_dirs)",
    )
    s.add_argument(
        "--refresh",
        action="store_true",
        help="also inspect the URLs of the imported drill-downs again, never inspected first, then the oldest "
        "(needs Google; uses the daily budget)",
    )
    s.add_argument(
        "--property",
        metavar="PROP",
        help="the Search Console property, like sc-domain:example.com (default: from the file name)",
    )

    add(
        sub,
        "ui",
        cmd_ui,
        "the terminal UI on the stored snapshots: sites, pages, changes, issues (reads the history, no network)\n"
        "Enter opens, Esc goes back, / filters, : switches view, ? shows the keys, r starts a sync.",
    )

    s = add(
        sub,
        "sites",
        sync.cmd_sites,
        "show the sites each engine and the config know, and choose the tracked ones\n"
        "With no choice made every site is tracked. A host no engine knows may be tracked too: it gets the page audit only.",
    )
    g = s.add_mutually_exclusive_group()
    g.add_argument(
        "--only",
        nargs="+",
        metavar="HOST",
        help="track only these hosts (stored in the history database); until you choose, every site is tracked",
    )
    g.add_argument(
        "--all", action="store_true", help="clear the choice: track every site"
    )


def add_submit_commands(sub, add):
    """`submit` and `list`: the commands that write, with a dry run by default."""
    s = add(
        sub,
        "submit",
        submit.cmd_submit,
        "resubmit sitemaps to Bing and Google: only stale or pending ones, all with --force, or the one named with --sitemap (writes with --apply)",
    )
    s.add_argument(
        "--apply", action="store_true", help="actually submit (default is a dry run)"
    )
    s.add_argument("--force", action="store_true", help="resubmit every sitemap")
    s.add_argument(
        "--sitemap",
        metavar="URL",
        help="only this sitemap, stale or not: one that your sites declare",
    )
    s.add_argument(
        "--stale-days",
        type=whole_number(0),
        default=30,
        help="a sitemap not read for N days counts as stale (default %(default)s)",
    )

    only = s.add_mutually_exclusive_group()
    only.add_argument("--bing-only", action="store_true", help="Bing only")
    only.add_argument("--google-only", action="store_true", help="Google only")

    lst = add(
        sub,
        "list",
        None,
        "the Bing URL list (url_list of the config): list sync compares it with the sitemaps",
    ).add_subparsers(dest="sub", metavar="action", required=True)

    s = add(
        lst,
        "sync",
        submit.cmd_list_sync,
        "compare the list with the sitemaps: URLs to add, lines to drop, stale lines (writes with --apply)\n"
        "Exit 1 on a dry run with changes, 3 when a sitemap could not be fetched. --apply keeps a <list>.bak and replaces the file atomically.",
    )
    s.add_argument(
        "--apply", action="store_true", help="write the list (default is a dry run)"
    )
    s.add_argument("--list", help="URL list (default: url_list of the config)")


def add_engine_commands(sub, add):
    """`bing` and `google`: the engines' own commands."""
    b = add(
        sub,
        "bing",
        None,
        "Bing Webmaster API (needs a key: indexwatch connect bing)",
    ).add_subparsers(dest="sub", metavar="action", required=True)

    s = add(
        b,
        "status",
        engines.cmd_bing_status,
        "per-site index size, crawl, traffic, sitemaps (reads)",
    )
    s.add_argument(
        "--urls",
        action="store_true",
        help="also check each URL in --list with GetUrlInfo (slow: Bing throttles the lookups)",
    )
    s.add_argument("--list", help="URL list (default: url_list of the config)")

    s = add(
        b,
        "submit",
        submit.cmd_bing_submit,
        "plan sitemap and URL submissions; --apply sends them",
    )
    s.add_argument(
        "--apply", action="store_true", help="actually submit (default is a dry run)"
    )
    s.add_argument(
        "--urls",
        action="store_true",
        help="also plan URL submissions: unknown, changed or stale URLs, within the daily quota (slow; Bing throttles the lookups, "
        "and --apply asks Bing again, so its plan can differ from an earlier dry run's)",
    )
    s.add_argument(
        "--force",
        action="store_true",
        help="resubmit every sitemap, crawled recently or not",
    )
    s.add_argument(
        "--stale-days",
        type=whole_number(0),
        default=30,
        help="resubmit a sitemap or URL not crawled for N days (default %(default)s)",
    )
    s.add_argument(
        "--reserve",
        type=whole_number(0),
        default=5,
        help="keep N URL submissions of the daily quota unused (default %(default)s)",
    )

    g = add(
        sub,
        "google",
        None,
        "Google Search Console API (needs credentials: indexwatch connect google; perf only reads)",
    ).add_subparsers(dest="sub", metavar="action", required=True)

    s = add(
        g,
        "perf",
        engines.cmd_google_perf,
        "Search Console sitemaps, clicks and impressions, top pages and queries (reads)",
    )
    s.add_argument(
        "--days",
        type=whole_number(1),
        default=28,
        help="window for the top lists (default %(default)s)",
    )
    s.add_argument(
        "--top",
        type=whole_number(1),
        default=10,
        help="rows in the top lists (default %(default)s)",
    )
    s.add_argument(
        "--site",
        metavar="HOST",
        help="read the Search Console property of this host (needed when the account has several)",
    )


def build_parser():
    """(the parser of every command, the parser of each command by its prog name)."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print one JSON document on stdout instead of tables",
    )

    p = Parser(
        prog="indexwatch",
        description=__doc__,
        epilog=EPILOG,
        formatter_class=RawDescriptionRichHelpFormatter,
        parents=[common],
    )
    p.add_argument("--version", action="version", version=f"indexwatch {__version__}")
    sub = p.add_subparsers(dest="cmd", metavar="command")
    parsers = {}  # prog -> parser, so a usage error names the command

    def add(parent, name, fn, help_, **kw):
        s = parent.add_parser(
            name,
            help=help_.split("\n")[0],
            description=help_,
            formatter_class=RawDescriptionRichHelpFormatter,
            parents=[common],
            **kw,
        )
        s.set_defaults(fn=fn)
        parsers[s.prog] = s
        return s

    add_setup_commands(sub, add)
    add_snapshot_commands(sub, add)
    add_submit_commands(sub, add)
    add_engine_commands(sub, add)
    return p, parsers


def main():
    for stream in (
        sys.stdout,
        sys.stderr,
    ):  # a console that cannot encode a character gets "?" instead of a crash
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    p, parsers = build_parser()
    a, extra = p.parse_known_args()
    if extra:
        name = output.command_name(a)
        parsers.get(f"indexwatch {name}", p).error(
            f"unrecognized arguments: {' '.join(extra)}"
        )

    if a.cmd is None:
        a.fn = cmd_home

    urllib.request.install_opener(urllib.request.build_opener(web.WebRedirects))

    text = None
    try:
        config.load_config()
        code = a.fn(a) or 0
    except KeyboardInterrupt:
        code, text = 130, "interrupted"
        if not getattr(a, "json", False):
            # the terminal echoes ^C with no newline after it: start on a line of our own
            lead = "\n" if output.live_terminal() else ""
            again = (
                f" What was read so far is kept: run {output.cmd('indexwatch sync')} again to continue."
                if a.cmd == "sync"
                else ""
            )
            output.err.print(f"{lead}[unsure]Interrupted.[/]{again}", highlight=False)
    except output.Die as e:  # the message is already on stderr
        code, text = e.code, e.text
    except Exception as e:  # anything else becomes one redacted line
        if os.environ.get("INDEXWATCH_DEBUG"):
            raise

        text = (
            "another indexwatch is writing the history database; try again when it has finished"
            if isinstance(e, sqlite3.OperationalError) and "locked" in str(e)
            else output.msg(e, 300)
        )
        print(text, file=sys.stderr)
        code = 3

    if text is not None and getattr(
        a, "json", False
    ):  # --json promises one document on stdout, also when the run died
        output.print_document(output.command_name(a), {}, [output.redact(text)], code)

    sys.exit(code)


if __name__ == "__main__":
    main()
