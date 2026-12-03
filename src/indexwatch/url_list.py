"""The hand-kept URL list: read it, compare it with the sitemap URLs, write it. It does not depend on the engines."""

import codecs
import os
import re
import shutil
import urllib.parse
from pathlib import Path

from indexwatch import output, urltools


def with_tilde(path):
    """The path with the home folder written as ~."""
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home) :] if text.startswith(home) else text


def read_list(path):
    """The URLs of the list, in order; a line may carry a note after the URL, and comment lines are not URLs."""
    if not Path(path).exists():
        output.die(f"URL list not found: {path}")
    return [u for u in map(list_url, read_list_lines(path)[0]) if urltools.is_url(u)]


def list_key(u):
    """The identity of a URL in the list, after the normalisations of RFC 3986.

    The scheme and the host are lower case (the host only when it has no user info), percent escapes are upper case, and an empty path becomes "/" unless there is a query.
    """
    parts = urllib.parse.urlsplit(u)
    path = parts.path or ("" if parts.query else "/")

    canon = parts._replace(
        scheme=parts.scheme.lower(),
        netloc=parts.netloc.lower() if "@" not in parts.netloc else parts.netloc,
        path=path,
    ).geturl()

    return re.sub(r"%[0-9a-fA-F]{2}", lambda m: m.group().upper(), canon)


def list_url(line):
    """The URL of a list line, which is its first token. The rest of the line is the author's note."""
    return (line.split() or [""])[0]


def sort_lines(lines, sm):
    """(kept lines, removed entries) of the list; `sm` is the set of sitemap keys. Blank and non-URL lines are kept."""
    sm_by_norm = {}
    for u in sm:
        sm_by_norm.setdefault(urltools.norm(u), u)

    kept, remove = [], []
    seen, seen_by_norm = set(), {}
    for line in lines:
        tok = list_url(line)
        if not urltools.is_url(tok):
            kept.append(line)
            continue
        if "#" in tok:  # list_key drops an empty fragment, so ask the line
            remove.append({"line": tok, "reason": "fragment"})
            continue

        u = list_key(tok)
        if u in seen:
            why = "duplicate"
        elif u not in sm and (
            sm_by_norm.get(urltools.norm(u), u) != u
            or seen_by_norm.get(urltools.norm(u), u) != u
        ):
            why = "slash variant"
        else:
            why = None

        seen.add(u)
        seen_by_norm.setdefault(urltools.norm(u), u)

        if why:
            remove.append({"line": tok, "reason": why})
        else:
            kept.append(line)

    return kept, remove


def insert_by_host(kept, add):
    """The lines with each URL of `add` placed after the last line of its host, or at the end when the host has none."""
    last_of_host = {}
    for k, x in enumerate(kept):
        last_of_host[urllib.parse.urlsplit(list_url(x)).netloc] = k

    out_lines = list(kept)
    new_for_host = {}
    for u in add:
        new_for_host.setdefault(urllib.parse.urlsplit(u).netloc, []).append(u)

    # insert from the back so earlier positions stay valid
    inserts = sorted(
        (
            (last_of_host.get(host, len(kept) - 1), us)
            for host, us in new_for_host.items()
        ),
        key=lambda x: x[0],
    )

    for at, us in reversed(inserts):
        out_lines[at + 1 : at + 1] = us

    return out_lines


def plan_list(lines, sitemap):
    """The changes that make the list match the sitemap: URLs to add, lines to remove, stale URLs and the new lines. Blank and non-URL lines are kept as they are."""
    sm = {list_key(u) for u in sitemap}
    kept, remove = sort_lines(lines, sm)

    have = {list_key(list_url(x)) for x in kept}
    add = [u for u in dict.fromkeys(sitemap) if list_key(u) not in have]

    stale = [
        list_url(x)
        for x in kept
        if urltools.is_url(list_url(x)) and list_key(list_url(x)) not in sm
    ]

    return {
        "add": add,
        "remove": remove,
        "stale": stale,
        "lines": insert_by_host(kept, add),
    }


def read_list_lines(path):
    """(lines, newline, bom) of the URL list; lines split only on \\n or \\r\\n."""
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8-sig")
    lines = re.split(r"\r?\n", text)
    if lines[-1] == "":
        lines.pop()
    return lines, "\r\n" if "\r\n" in text else "\n", raw.startswith(codecs.BOM_UTF8)


def write_list(path, lines, newline, bom):
    """Replace the list with `lines` through a .tmp file; the previous content goes to .bak."""
    bak, tmp = path.with_name(path.name + ".bak"), path.with_name(path.name + ".tmp")
    body = newline.join(lines) + newline
    try:
        tmp.write_bytes((codecs.BOM_UTF8 if bom else b"") + body.encode("utf-8"))
        shutil.copymode(path, tmp)
        bak.write_bytes(path.read_bytes())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def list_findings(path, sitemap, failed):
    """The state of the Bing URL list as findings (source List)."""
    where = str(path)

    if not Path(path).exists():
        return [
            output.fnd(
                "list-file-missing",
                "info",
                "List",
                where,
                "Bing URL list not found",
                "set url_list in the config",
            )
        ]

    if failed:
        return [
            output.fnd(
                "list-not-compared",
                "info",
                "List",
                where,
                f"list not compared: could not fetch {', '.join(urltools.bare(x) for x in failed)}",
                "rerun when the sitemap answers",
            )
        ]

    plan = plan_list(read_list_lines(path)[0], sitemap)
    how = "indexwatch list sync (dry run) / indexwatch list sync --apply"
    frag = [r for r in plan["remove"] if r["reason"] == "fragment"]
    dup = [r for r in plan["remove"] if r["reason"] != "fragment"]

    f = []
    if frag:
        f.append(
            output.fnd(
                "list-fragments",
                "warning",
                "List",
                where,
                f"{output.plural(len(frag), 'list line')} {'is a fragment URL' if len(frag) == 1 else 'are fragment URLs'}",
                how,
            )
        )

    if dup:
        f.append(
            output.fnd(
                "list-duplicates",
                "warning",
                "List",
                where,
                f"{output.plural(len(dup), 'list line')} {'is a duplicate or slash variant' if len(dup) == 1 else 'are duplicates or slash variants'}",
                how,
            )
        )

    if plan["add"]:
        f.append(
            output.fnd(
                "list-urls-missing",
                "info",
                "List",
                where,
                f"{output.plural(len(plan['add']), 'sitemap URL')} missing from the Bing list",
                how,
            )
        )

    if plan["stale"]:
        f.append(
            output.fnd(
                "list-stale",
                "info",
                "List",
                where,
                f"{output.plural(len(plan['stale']), 'list line')} not in any sitemap",
                how,
            )
        )

    return f
