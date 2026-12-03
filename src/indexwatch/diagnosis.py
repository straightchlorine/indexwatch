"""The Google diagnosis: what Search Console says about a URL (the coverage states and their fixes), the evidence rules that explain it from what the history knows, and the findings and root causes made from the answers."""

import collections
import json
import re
import urllib.parse

from indexwatch import config, output, urltools, web

THIN_WORDS = 300  # a page with fewer words of text than this is thin
QUERY_MIN = 5  # URLs that differ only by a query parameter before it is a root cause

# label (as the API spells it, in ASCII) -> (severity of a page of the sitemap, severity of another URL, cause,
# fix for a page, fix for another URL). A severity of None means indexed with nothing to report.
GOOGLE_STATES = {
    "Submitted and indexed": (None, None, "", "", ""),
    "Indexed, not submitted in sitemap": (
        "info",
        None,
        "indexed, but Google does not tie it to a sitemap you submitted",
        "check that a sitemap in Search Console lists this exact URL",
        "check that a sitemap in Search Console lists this exact URL",
    ),
    "Indexed, though blocked by robots.txt": (
        "warning",
        "warning",
        "Google indexed it from links without reading it: robots.txt blocks it",
        "allow it in robots.txt; to keep it out of Google, allow crawling and add noindex instead",
        "allow it in robots.txt; to keep it out of Google, allow crawling and add noindex instead",
    ),
    "Page indexed without content": (
        "warning",
        "warning",
        "Google indexed the URL but found no content in it",
        "test the live URL in Search Console; make the text load without blocked scripts or styles",
        "test the live URL in Search Console; make the text load without blocked scripts or styles",
    ),
    "URL is unknown to Google": (
        "warning",
        "info",
        "Google has never seen this URL",
        "make sure a sitemap in Search Console lists it and a page links to it, then request indexing in Search Console",
        "make sure a sitemap in Search Console lists it and a page links to it, then request indexing in Search Console",
    ),
    "Discovered - currently not indexed": (
        "warning",
        "info",
        "Google knows the URL but has not crawled it yet",
        "link to it from pages Google crawls, then request indexing in Search Console",
        "link to it from pages Google crawls, then request indexing in Search Console",
    ),
    "Crawled - currently not indexed": (
        "warning",
        "info",
        "Google read it and chose not to index it for now",
        "make the page more substantial or distinct, and link to it from other pages",
        "make the page more substantial or distinct, and link to it from other pages",
    ),
    "Server error (5xx)": (
        "error",
        "warning",
        "the server answered 5xx when Google crawled",
        "check the server log for the crawl time and fix the error, then Validate fix in Search Console",
        "check the server log for the crawl time and fix the error, then Validate fix in Search Console",
    ),
    "Redirect error": (
        "error",
        "warning",
        "the redirect fails: a loop, a chain too long, or an empty or too long target",
        "redirect once, straight to the final URL",
        "redirect once, straight to the final URL",
    ),
    "Blocked by robots.txt": (
        "error",
        "info",
        "robots.txt forbids Google to crawl it",
        "remove the Disallow rule that matches it, or take it out of the sitemap",
        "nothing to do if it should stay out",
    ),
    "Excluded by 'noindex' tag": (
        "error",
        "info",
        "the page asks not to be indexed (meta robots or X-Robots-Tag noindex)",
        "remove noindex if it should be in Google, else take it out of the sitemap",
        "nothing to do if it should stay out",
    ),
    "Soft 404": (
        "error",
        "info",
        "the page answers 200 but looks like an error or empty page to Google",
        "give it real content, or answer 404 or 410",
        "give it real content, or answer 404 or 410",
    ),
    "Blocked due to unauthorized request (401)": (
        "error",
        "info",
        "Google gets 401: the page needs a login",
        "make it public, or take it out of the sitemap",
        "make it public, or take it out of the sitemap",
    ),
    "Not found (404)": (
        "error",
        "info",
        "the URL answers 404",
        "restore the page or redirect it to its new address, and take it out of the sitemap",
        "redirect it if other sites link to it",
    ),
    "Blocked due to access forbidden (403)": (
        "error",
        "info",
        "Google gets 403",
        "allow Googlebot (check firewall and CDN rules), or take it out of the sitemap",
        "allow Googlebot (check firewall and CDN rules), or take it out of the sitemap",
    ),
    "Blocked due to other 4xx issue": (
        "error",
        "info",
        "Google gets a 4xx answer other than 401, 403 and 404",
        "test the live URL in Search Console to see the code, then fix it",
        "test the live URL in Search Console to see the code, then fix it",
    ),
    "Blocked by page removal tool": (
        "warning",
        "warning",
        "a removal request in Search Console hides it",
        "cancel the request in Search Console > Removals if it should come back",
        "cancel the request in Search Console > Removals if it should come back",
    ),
    "Alternate page with proper canonical tag": (
        "info",
        "info",
        "its canonical points to another URL, and Google follows it",
        "list the canonical URL in the sitemap instead of this one",
        "nothing to do if the canonical is the URL you want",
    ),
    "Duplicate without user-selected canonical": (
        "warning",
        "warning",
        "Google sees it as a duplicate and the page names no canonical",
        "add a canonical link to the URL you want indexed",
        "add a canonical link to the URL you want indexed",
    ),
    "Duplicate, Google chose different canonical than user": (
        "warning",
        "info",
        "your canonical names this URL, Google picked another",
        "make the canonical, the internal links and the sitemap name one URL",
        "make the canonical, the internal links and the sitemap name one URL",
    ),
    "Page with redirect": (
        "warning",
        "info",
        "the URL redirects",
        "list the final URL in the sitemap",
        "nothing to do if the redirect is intended",
    ),
    "Page removed because of legal complaint": (
        "error",
        "error",
        "Google removed it after a legal complaint",
        "see the notice in Search Console",
        "see the notice in Search Console",
    ),
    "Crawl anomaly": (
        "error",
        "info",
        "Google could not fetch it for an unnamed reason",
        "test the live URL in Search Console",
        "test the live URL in Search Console",
    ),
}
# a text Google gives that the table does not know
UNKNOWN_STATE = (
    "warning",
    "info",
    "Google gives this reason",
    "see the URL in Search Console",
    "see the URL in Search Console",
)
QUIET_STATE = (None, None, "", "", "")  # indexed, with a label the table does not know
INDEXED = tuple(list(GOOGLE_STATES)[:4])  # the labels of an indexed page
UNKNOWN, DISCOVERED, CRAWLED = (
    "URL is unknown to Google",
    "Discovered - currently not indexed",
    "Crawled - currently not indexed",
)
DUPLICATES = (
    "Duplicate without user-selected canonical",
    "Duplicate, Google chose different canonical than user",
)
TWIN_STATES = (
    UNKNOWN,
    DISCOVERED,
    CRAWLED,
    *DUPLICATES,
)  # where the same page in another language can be the reason
# where too little text, or a crawl older than the page, can be the reason: Google read the page and judged it
CONTENT_STATES = (CRAWLED, *DUPLICATES, "Soft 404")
# where the links that lead to the page can be the reason: Google has not read it, or read it and passed
LINK_STATES = (UNKNOWN, DISCOVERED, CRAWLED)
# The states with no choice in them: the page is blocked, gone, redirected or failing, or removed. The fix of the
# state always stays in the action; the rules may add to it, never replace it.
FIXED_STATES = (
    "Indexed, though blocked by robots.txt",
    "Server error (5xx)",
    "Redirect error",
    "Blocked by robots.txt",
    "Excluded by 'noindex' tag",
    "Blocked due to unauthorized request (401)",
    "Not found (404)",
    "Blocked due to access forbidden (403)",
    "Blocked due to other 4xx issue",
    "Blocked by page removal tool",
    "Page with redirect",
    "Page removed because of legal complaint",
    "Crawl anomaly",
)

# how Search Console spells a state in its web pages and exports, as the key plain(text).lower() makes (and
# "alternative" made "alternate"), -> the label above. The label itself is a key too.
STATE_ALIASES = {
    **{label.lower(): label for label in GOOGLE_STATES},
    "indexed though blocked by robots.txt": "Indexed, though blocked by robots.txt",
    "url is not on google": "URL is unknown to Google",
    "submitted url has server error (5xx)": "Server error (5xx)",
    "url blocked by robots.txt": "Blocked by robots.txt",
    "submitted url blocked by robots.txt": "Blocked by robots.txt",
    "url marked 'noindex'": "Excluded by 'noindex' tag",
    "submitted url marked 'noindex'": "Excluded by 'noindex' tag",
    "submitted url seems to be a soft 404": "Soft 404",
    "submitted url returns unauthorized request (401)": "Blocked due to unauthorized request (401)",
    "submitted url not found (404)": "Not found (404)",
    "url blocked due to other 4xx issue": "Blocked due to other 4xx issue",
    "submitted url blocked due to other 4xx issue": "Blocked due to other 4xx issue",
    "duplicate, submitted url not selected as canonical": "Duplicate, Google chose different canonical than user",
    "submitted url has crawl issue": "Crawl anomaly",
}

# the states of an indexed page that are problems of their own: (answer key, finding code, the value that is fine,
# {value: (what Google found, fix)}, the finding text). The "*" value is any other that is not UNSPECIFIED.
FETCH_TEXT = {  # pageFetchState -> what Google did
    "SOFT_404": "judged it a soft 404",
    "BLOCKED_ROBOTS_TXT": "was blocked by robots.txt",
    "NOT_FOUND": "got 404",
    "ACCESS_DENIED": "got 401",
    "SERVER_ERROR": "got a server error (5xx)",
    "REDIRECT_ERROR": "hit a redirect error",
    "ACCESS_FORBIDDEN": "got 403",
    "BLOCKED_4XX": "got a 4xx answer",
    "INTERNAL_CRAWL_ERROR": "had an internal crawl error",
    "INVALID_URL": "could not read the URL",
    "*": "had a problem fetching it",
}
STATE_CHECKS = (
    (
        "pageFetchState",
        "google-fetch-failed",
        "SUCCESSFUL",
        {k: (v, "fix it before Google drops the page") for k, v in FETCH_TEXT.items()},
        "Google {text} on its last crawl ({date}) and keeps the page for now",
    ),
    (
        "robotsTxtState",
        "google-robots-blocked",
        "ALLOWED",
        {
            "DISALLOWED": (
                "robots.txt now blocks Google",
                "remove the Disallow rule that matches it",
            ),
            "*": (
                "robots.txt now blocks Google",
                "remove the Disallow rule that matches it",
            ),
        },
        "{text}",
    ),
    (
        "indexingState",
        "google-indexing-forbidden",
        "INDEXING_ALLOWED",
        {
            "BLOCKED_BY_META_TAG": (
                "the page says noindex (meta robots noindex)",
                "remove noindex if the page should stay in Google",
            ),
            "BLOCKED_BY_HTTP_HEADER": (
                "the page says noindex (an X-Robots-Tag noindex header)",
                "remove noindex if the page should stay in Google",
            ),
            "BLOCKED_BY_ROBOTS_TXT": (
                "robots.txt does not let Google index it",
                "remove the Disallow rule that matches it",
            ),
            "*": (
                "the page says noindex",
                "remove noindex if the page should stay in Google",
            ),
        },
        "{text}; Google will drop it",
    ),
)
# the fetch states that the answer 200 of the page today can show to be over (not a soft 404, not robots.txt)
FETCH_CHANGED = tuple(
    k for k in FETCH_TEXT if k not in ("SOFT_404", "BLOCKED_ROBOTS_TXT", "*")
)
NOINDEX_STATES = ("BLOCKED_BY_META_TAG", "BLOCKED_BY_HTTP_HEADER")
LANGUAGE = re.compile(r"^[a-z]{2}(-[a-z]{2})?$")  # a path segment that names a language
RECRAWL = "request indexing in Search Console"
LINKS_FIX = (
    "link to it from other pages of the site, such as the home page and the navigation"
)
RICH_FIX = "fix this structured data, then test it with the Rich Results Test"
ONE_URL_FIX = "make the canonical, the links and the sitemap name one URL"


def state_label(text):
    """The label of a coverage state in ASCII, as the API spells it: Search Console's web pages and exports use
    curly quotes, en dashes and sometimes other words ("Alternative page"). A text the table does not know comes
    back as plain ASCII."""
    key = output.plain(text).lower().replace("alternative page", "alternate page")
    return STATE_ALIASES.get(key, output.plain(text))


def stored_answer(page):
    """An answer made from what a page row keeps (g_state, g_indexed, g_crawled, g_canonical, g_link), for a page
    checked before the history kept answers. None when the page was never inspected. The answer has no referring
    URLs and says so with None (Google's own answer has no key when it knows none): nothing in it shows that no
    page links to this one."""
    if not page.get("g_checked") or page.get("g_indexed") is None:
        return None

    return {
        "indexStatusResult": {
            "verdict": "PASS" if page["g_indexed"] else "NEUTRAL",
            "coverageState": page.get("g_state") or "",
            "referringUrls": None,
            **({"lastCrawlTime": page["g_crawled"]} if page.get("g_crawled") else {}),
            **(
                {"googleCanonical": page["g_canonical"]}
                if page.get("g_canonical")
                else {}
            ),
        },
        "inspectionResultLink": page.get("g_link"),
    }


def site_facts(host, pages, answers, listed, gsc, audit_codes):
    """What the evidence rules know about the site: its pages by path, the language folders it uses, the sitemap
    each page is listed in (listed: {url: sitemap}), what Search Console says about each sitemap it has
    (gsc: {sitemap: {downloaded, submitted}}), every sitemap named so far, and the audit codes of each page
    (audit_codes: {url: set of codes}), and the html_hash of each app shell (`shells`): HTML that output.SHELL_PAGES
    pages serve."""
    by_path = {}
    for p in pages:
        by_path.setdefault(urllib.parse.urlsplit(p["url"]).path, p)

    langs = sorted(
        {
            segs[1]
            for path in by_path
            if len(segs := path.split("/")) > 2 and LANGUAGE.match(segs[1])
        }
    )

    named = {
        s
        for a in answers.values()
        for s in a.get("indexStatusResult", {}).get("sitemap", [])
    }

    hashes = collections.Counter(p["html_hash"] for p in pages if p.get("html_hash"))

    return {
        "host": host,
        "pages_by_path": by_path,
        "shells": {h for h, n in hashes.items() if n >= output.SHELL_PAGES},
        "languages": langs,
        "listed": listed,
        "gsc": gsc,
        "sitemaps": sorted({*listed.values(), *gsc, *named}),
        "audit_codes": audit_codes,
    }


# ---- the evidence rules: (url, idx, page, site) -> (sentence, topic, fix) or None. idx is the indexStatusResult, page the
# stored page row (None for a URL outside the sitemaps: only R10, R11 and R15 say anything then), site what
# site_facts made. Of the fixes of one topic only the first is used.
def state_of(idx):
    return state_label(idx.get("coverageState"))


def crawled(idx):
    """The day Google last crawled the URL, or ""."""
    return (idx.get("lastCrawlTime") or "")[:10]


def changed(page):
    """The day of the page's last change in the sitemap, or None."""
    return web.lastmod_date(page.get("lastmod") or "") if page else None


def noindex_unseen(url, idx, site):
    """Google saw noindex, and this run's audit of the page finds none."""
    return idx.get("indexingState") in NOINDEX_STATES and not {
        "noindex-meta",
        "noindex-header",
    } & set(site["audit_codes"].get(url, ()))


def script_page(page, site):
    """The raw HTML of the page says little of what Google renders: it is one of several pages that serve the same HTML
    (an app shell, `site["shells"]`), or it has fewer words of text than min_words."""
    words = page.get("words")
    return page.get("html_hash") in site["shells"] or (
        words is not None and words < config.CFG["min_words"]
    )


def rule_fixed_since_crawl(url, idx, page, site):
    """R1: Google could not fetch the page, or saw noindex, and the page answers 200 without noindex now. Not for a
    page of script_page: its noindex may come from JavaScript (R1b)."""
    if not page or page.get("status") != 200 or not crawled(idx):
        return None

    fetch, day = idx.get("pageFetchState"), crawled(idx)
    if fetch in FETCH_CHANGED:
        text = f"Google {FETCH_TEXT[fetch]} on {day}; the page answers 200 now"
    elif noindex_unseen(url, idx, site) and not script_page(page, site):
        text = f"Google saw noindex on {day}; the page has none now"
    else:
        return None

    return text, "recrawl", f"{RECRAWL}, or Validate fix in the Page indexing report"


def rule_noindex_by_script(url, idx, page, site):
    """R1b: Google saw noindex on a page whose raw HTML has none and that JavaScript builds: the page may add it
    itself. Nothing is claimed to be fixed, and the fix of the state stays."""
    if (
        page
        and page.get("status") == 200
        and script_page(page, site)
        and noindex_unseen(url, idx, site)
    ):
        return (
            "the server HTML has no noindex; if your JavaScript adds one, Google sees it when it renders the page",
            "noindex-script",
            None,
        )

    return None


def rule_unsubmitted_sitemap(url, idx, page, site):
    """R2: the page is listed in a sitemap that Search Console does not have."""
    sm = site["listed"].get(url)
    if page and sm and sm not in site["gsc"] and state_of(idx) in (UNKNOWN, DISCOVERED):
        return (
            f"listed in {urltools.bare(sm)}, which is not in Search Console",
            "sitemap",
            "submit the sitemap: indexwatch submit --apply",
        )

    return None


def rule_sitemap_read(url, idx, page, site):
    """R3: Google does not know the page, and the sitemap that lists it was read on some day."""
    sm = site["listed"].get(url)
    if not page or not sm or sm not in site["gsc"] or state_of(idx) != UNKNOWN:
        return None

    read, last = (site["gsc"][sm].get("downloaded") or "")[:10], changed(page)
    where = urltools.bare(sm)
    if not read:
        return (
            f"listed in {where}, which Google has not read yet",
            "recrawl",
            f"{RECRAWL}, and link to it from a page Google has indexed",
        )

    if last and read < str(last):
        return (
            f"listed in {where}, which Google last read on {read}, before the page changed on {last}",
            "recrawl",
            f"resubmit the sitemap (indexwatch submit --apply --force), then {RECRAWL}",
        )

    return (
        f"listed in {where}, which Google read on {read}"
        + (f"; last changed {last}" if last else ""),
        "recrawl",
        f"{RECRAWL}, and link to it from a page Google has indexed",
    )


def rule_crawled_before_change(url, idx, page, site):
    """R4: Google crawled the page before its last change, and read it and judged it (CONTENT_STATES): for any other
    state a new crawl is no fix, or R1 says it."""
    last = changed(page)
    if (
        last
        and crawled(idx)
        and crawled(idx) < str(last)
        and state_of(idx) in CONTENT_STATES
    ):
        return (
            f"crawled {crawled(idx)}, before your last change on {last}",
            "recrawl",
            f"{RECRAWL} so Google reads the current version",
        )

    return None


def rule_never_crawled(url, idx, page, site):
    """R5: Google knows the URL and never crawled it."""
    if page and state_of(idx) == DISCOVERED and not crawled(idx):
        return "Google has not crawled it yet", None, None
    return None


def twin_of(url, page, site):
    """The indexed page that is the same page in another language: (its path, its row) or None."""
    segs = urllib.parse.urlsplit(url).path.split("/")
    own = segs[1] if len(segs) > 2 and LANGUAGE.match(segs[1]) else None
    rest = segs[1:] if own is None else segs[2:]  # the path without its language folder

    paths = [] if own is None else ["/".join(["", *rest])]
    paths += ["/".join(["", lang, *rest]) for lang in site["languages"] if lang != own]
    for path in paths:
        twin = site["pages_by_path"].get(path)
        if twin and twin["g_indexed"] == 1:
            return path, twin

    return None


def hreflang_of(page):
    """The stored hreflang of a page row as {lang, links, sitemap?}, or None when the page was not audited. links
    are the pairs in the page head and the Link header, sitemap those its <url> in a sitemap declares."""
    return json.loads(page["hreflang"]) if page.get("hreflang") else None


def declared_to(h, url):
    """How the stored hreflang `h` of a page declares the page at `url`: "page" (its head or Link header),
    "sitemap", or None. The page head wins when both do."""
    for where, links in (("page", h["links"]), ("sitemap", h.get("sitemap", []))):
        if any(urltools.same_page(u, url) for _, u in links):
            return where
    return None


def rule_twin_no_hreflang(url, idx, page, site):
    """R6: the same page in another language is indexed; are the two linked with hreflang? Google reads the pair
    from the page head, the Link header or the sitemap alike, so each counts."""
    if not page or state_of(idx) not in TWIN_STATES:
        return None

    found = twin_of(url, page, site)
    if found is None:
        return None

    path, twin = found
    mine, theirs = hreflang_of(page), hreflang_of(twin)
    lang = ((theirs or {}).get("lang") or "").upper() or "other"
    head = f"the {lang} version {path} is indexed"
    if mine is None or theirs is None:
        return head, None, None

    ab, ba = declared_to(mine, twin["url"]), declared_to(theirs, url)
    if ab and ba:
        how = (
            "the hreflang links are in place"
            if ab == ba == "page"
            else "the pair is declared in the sitemap"
        )
        return f"{head}; {how}", None, None

    how = (
        "and there is no hreflang link between the two"
        if not (ab or ba)
        else "and the hreflang link goes only one way"
    )
    return (
        f"{head}, {how}",
        "hreflang",
        'declare the pair in the page head (<link rel="alternate" hreflang>) or in the sitemap '
        "(<xhtml:link>), in both versions",
    )


def rule_shell(url, idx, page, site):
    """R7: almost no text before JavaScript runs."""
    if page and page.get("status") == 200 and state_of(idx) in CONTENT_STATES:
        w = page.get("words")
        if w is not None and w < config.CFG["min_words"]:
            return (
                f"only {w} words of text before JavaScript runs",
                "content",
                "prerender the text of this route so Google does not have to run JavaScript",
            )

    return None


def rule_thin(url, idx, page, site):
    """R8: a page with little text."""
    if page and page.get("status") == 200 and state_of(idx) in CONTENT_STATES:
        w = page.get("words")
        if w is not None and config.CFG["min_words"] <= w < THIN_WORDS:
            return f"{w} words of text", "content", "add text that is not on other pages"
    return None


def rule_canonical_js_only(url, idx, page, site):
    """R9: Google has a canonical that the server HTML does not name."""
    uc = idx.get("userCanonical")
    if (
        uc
        and page
        and page.get("a_checked")
        and page.get("status") == 200
        and not page.get("canonical")
    ):
        return (
            f"your canonical {urltools.bare(uc)} is set only by JavaScript; the server HTML has none",
            "canonical-html",
            "put the canonical link in the server HTML",
        )

    return None


def query_only(gc, base):
    """The two URLs have the scheme, host and path in common, and not the query."""
    a, b = urllib.parse.urlsplit(gc), urllib.parse.urlsplit(base)
    return (a.scheme.lower(), a.netloc.lower(), urltools.norm(a.path)) == (
        b.scheme.lower(),
        b.netloc.lower(),
        urltools.norm(b.path),
    ) and a.query != b.query


def path_query(url):
    x = urllib.parse.urlsplit(url)
    return x.path + (f"?{x.query}" if x.query else "")


def rule_canonical_query_only(url, idx, page, site):
    """R10 (also another URL): Google chose a URL that differs from the canonical only by its query."""
    gc, base = idx.get("googleCanonical"), idx.get("userCanonical") or url
    if not gc or not query_only(gc, base):
        return None

    names = [n for n in urltools.query_names(gc) if n not in urltools.query_names(base)]
    fix = (
        f"drop {' and '.join(f'?{n}=' for n in names)} from your internal links: Google keeps the URL your links use"
        if names
        else ONE_URL_FIX
    )

    return (
        f"Google chose {path_query(gc)} over your canonical {path_query(base)}",
        "canonical",
        fix,
    )


def rule_canonical_elsewhere(url, idx, page, site):
    """R11 (also another URL): Google indexes another URL than this one."""
    gc = idx.get("googleCanonical")
    if (
        gc
        and state_of(idx) != "Page with redirect"  # R15 says where it goes
        and not urltools.same_page(gc, url)
        and not query_only(gc, idx.get("userCanonical") or url)
    ):
        return f"Google indexes {urltools.bare(gc)} instead", "canonical", ONE_URL_FIX

    return None


def is_sitemap(ref, idx, site):
    return (
        ref in site["sitemaps"]
        or ref in idx.get("sitemap", [])
        or ref.lower().endswith((".xml", ".xml.gz"))
    )


def rule_only_sitemap_links(url, idx, page, site):
    """R12: the only thing that links to the page is a sitemap."""
    refs = idx.get("referringUrls") or []
    if (
        page
        and state_of(idx) in LINK_STATES
        and refs
        and all(is_sitemap(r, idx, site) for r in refs)
    ):
        return "only the sitemap links here", "links", LINKS_FIX

    return None


def rule_one_referrer(url, idx, page, site):
    """R13: one page links to it."""
    refs = idx.get("referringUrls") or []
    if (
        page
        and state_of(idx) in LINK_STATES
        and len(refs) == 1
        and not is_sitemap(refs[0], idx, site)
    ):
        same = urltools.host(refs[0]) == urltools.host(url)
        return (
            f"only {path_query(refs[0]) if same else urltools.bare(refs[0])} links here, as far as Google knows",
            "links",
            LINKS_FIX,
        )

    return None


def rule_no_referrers(url, idx, page, site):
    """R14: Google names nothing that links to the page."""
    if (
        page
        and state_of(idx) in (DISCOVERED, CRAWLED)
        and idx.get("referringUrls", []) == []  # None is "not known", see stored_answer
        and not idx.get("sitemap")
    ):
        return "Google names no page or sitemap that links here", "links", LINKS_FIX

    return None


def rule_redirect_target(url, idx, page, site):
    """R15 (also another URL): where the redirect goes."""
    if state_of(idx) == "Page with redirect" and idx.get("googleCanonical"):
        return f"redirects to {urltools.bare(idx['googleCanonical'])}", None, None
    return None


RULES = (
    rule_fixed_since_crawl,
    rule_noindex_by_script,
    rule_unsubmitted_sitemap,
    rule_sitemap_read,
    rule_crawled_before_change,
    rule_never_crawled,
    rule_twin_no_hreflang,
    rule_shell,
    rule_thin,
    rule_canonical_js_only,
    rule_canonical_query_only,
    rule_canonical_elsewhere,
    rule_only_sitemap_links,
    rule_one_referrer,
    rule_no_referrers,
    rule_redirect_target,
)


def evidence(url, idx, page, site):
    """[(rule, (sentence, topic, fix))] of the rules that say something about this URL."""
    found = []
    for rule in RULES:
        if got := rule(url, idx, page, site):
            found.append((rule, got))
    return found


def explain(results, cause, fix, state=None):
    """(detail, action) from what the rules said: the sentences joined, and the first fix of each topic. When no
    rule has a sentence the detail is `cause`, when none has a fix the action is `fix`. For a state of
    FIXED_STATES the fix of the state comes first and the fixes of the rules after it, unless R1 says the trouble
    is over. An action holds nothing that belongs to one URL, so that findings with the same action can be
    grouped."""
    fixes = {}
    if state in FIXED_STATES and not any(
        r is rule_fixed_since_crawl for r, _ in results
    ):
        fixes["state"] = fix

    for _, (_, topic, how) in results:
        if how:
            fixes.setdefault(topic, how)

    return "; ".join(s for _, (s, _, _) in results) or cause, "; ".join(
        fixes.values()
    ) or fix


def state_findings(where, state, idx, link, results):
    """The google-not-indexed or google-indexed-problem finding of the coverage state of a page, from the evidence
    of the rules, or [] when the state has nothing to report (an indexed page with no problem)."""
    indexed = idx.get("verdict") == "PASS" or state in INDEXED
    sev, _, cause, fix, _ = GOOGLE_STATES.get(state) or (
        QUIET_STATE if indexed else UNKNOWN_STATE
    )
    if not sev:
        return []

    fixed = dict(results).get(
        rule_fixed_since_crawl
    )  # Google's trouble is over, as far as the page shows

    detail, action = explain(results, cause, fix, state)
    f = []
    for code, wanted in (
        ("google-not-indexed", False),
        ("google-indexed-problem", True),
    ):
        if indexed == wanted:
            f.append(
                output.fnd(
                    code,
                    "warning" if fixed and sev == "error" else sev,
                    "Google",
                    where,
                    state or "not indexed",
                    action,
                    detail=detail,
                    link=link,
                )
            )

    return f


def check_findings(where, idx, link, results):
    """The findings of an indexed page that Google could not fetch, or that robots.txt or noindex now blocks
    (STATE_CHECKS). Where the page answers 200 now, a fetch or noindex problem is a warning and R1 says why."""
    fixed = dict(results).get(rule_fixed_since_crawl)
    f = []
    for key, code, ok, values, template in STATE_CHECKS:
        value = idx.get(key)
        if not value or value == ok or "UNSPECIFIED" in value:
            continue

        text, how = values.get(value) or values["*"]
        over = fixed if value in FETCH_CHANGED or value in NOINDEX_STATES else None

        f.append(
            output.fnd(
                code,
                "warning" if over else "error",
                "Google",
                where,
                template.format(text=text, date=crawled(idx) or "date unknown"),
                over[2] if over else how,
                **({"detail": over[0]} if over else {}),
                link=link,
            )
        )

    return f


def canonical_findings(where, idx, link, results):
    """The google-canonical-differs finding of an indexed page whose canonical Google did not take, or []."""
    gc, uc = idx.get("googleCanonical"), idx.get("userCanonical")
    if not (gc and uc and not urltools.same_page(gc, uc)):
        return []

    canon = [
        x
        for x in results
        if x[0]
        in (
            rule_canonical_js_only,
            rule_canonical_query_only,
            rule_canonical_elsewhere,
        )
    ]

    detail, action = explain(
        canon,
        f"Google indexes {urltools.bare(gc)}, not your canonical {urltools.bare(uc)}",
        "make the pages differ or point the canonical at the preferred URL",
    )
    return [
        output.fnd(
            "google-canonical-differs",
            "warning",
            "Google",
            where,
            f"Google chose another canonical: {urltools.bare(gc)}",
            action,
            detail=detail,
            link=link,
        )
    ]


def url_findings(url, answer, page, site):
    """The Google findings of one page of the sitemap, from the answer Google gave for it (the inspection
    result: indexStatusResult, richResultsResult, inspectionResultLink), the page row and site_facts():
    - the coverage state, as google-not-indexed or google-indexed-problem, with the evidence in detail;
    - an indexed page that Google could not fetch, or that robots.txt or noindex now blocks;
    - an indexed page whose canonical Google did not take (google-canonical-differs);
    - rich results problems."""
    idx, link = answer.get("indexStatusResult") or {}, answer.get("inspectionResultLink")
    where, state = urltools.bare(url), state_of(idx)
    indexed = idx.get("verdict") == "PASS" or state in INDEXED
    results = evidence(url, idx, page, site)

    f = state_findings(where, state, idx, link, results)
    if indexed:
        f += check_findings(where, idx, link, results)
        f += canonical_findings(where, idx, link, results)

    return f + rich_findings(where, answer, link)


def rich_findings(w, answer, link):
    """One google-rich-results finding for each (type, message) among the issues of the answer's rich results:
    an error when Google says ERROR, else a warning, with `{n} items` as the detail when several items have it.
    A FAIL or PARTIAL verdict with no issue listed is one finding that says so."""
    rich, found = answer.get("richResultsResult") or {}, {}
    for kind in rich.get("detectedItems") or []:
        for item in kind.get("items") or []:
            for key in dict.fromkeys(
                (
                    kind.get("richResultType") or "rich result",
                    output.plain(i.get("issueMessage")),
                    i.get("severity") == "ERROR",
                )
                for i in item.get("issues") or []
            ):
                found.setdefault(key[:2], []).append(key[2])

    if not found and rich.get("verdict") not in (
        None,
        "",
        "PASS",
        "VERDICT_UNSPECIFIED",
    ):
        return [
            output.fnd(
                "google-rich-results",
                "warning",
                "Google",
                w,
                f"rich results {output.plain(rich['verdict'])}",
                RICH_FIX,
                link=link,
            )
        ]

    return [
        output.fnd(
            "google-rich-results",
            "error" if any(errors) else "warning",
            "Google",
            w,
            f"{kind}: {message}",
            RICH_FIX,
            **({"detail": f"{len(errors)} items"} if len(errors) > 1 else {}),
            link=link,
        )
        for (kind, message), errors in found.items()
    ]


def google_url_findings(pages, answers, site):
    """The Google findings of the pages of a site: url_findings() for each page that has an answer in `answers`
    ({url: answer}), or else one made from what its row keeps (stored_answer). A page never inspected has none."""
    f = []
    for p in pages:
        if answer := answers.get(p["url"]) or stored_answer(p):
            f += url_findings(p["url"], answer, p, site)
    return f


def known_url_findings(host, known, kanswers, site):
    """The findings for the URLs Google knows outside the sitemaps (known: their known_url rows, kanswers:
    {url: answer}): one finding for each state, URL pattern and action, with `count`, three `examples` and
    the number of URLs as the detail. Only the rules that make sense for a URL that is no page of the site speak
    (R10, R11, R15); an indexed URL without a problem has none."""
    patterns = urltools.url_patterns([k["url"] for k in known])
    groups = {}
    for k in known:
        if not (answer := kanswers.get(k["url"])):
            continue

        idx = answer.get("indexStatusResult") or {}
        state = state_of(idx)
        indexed = idx.get("verdict") == "PASS" or state in INDEXED
        _, sev, cause, _, fix = GOOGLE_STATES.get(state) or (
            QUIET_STATE if indexed else UNKNOWN_STATE
        )
        if sev is None:
            continue

        detail, action = explain(evidence(k["url"], idx, None, site), cause, fix, state)
        example = {
            "where": urltools.bare(k["url"]),
            "detail": detail,
            "link": answer.get("inspectionResultLink"),
        }

        groups.setdefault(
            (state or "not indexed", indexed, sev, patterns[k["url"]], action), []
        ).append((-(k.get("impressions") or 0), k["url"], example))

    f = []
    for (state, indexed, sev, pattern, action), rows in groups.items():
        for code, wanted in (
            ("google-urls-not-indexed", False),
            ("google-indexed-problem", True),
        ):
            if indexed == wanted:
                f.append(
                    output.fnd(
                        code,
                        sev,
                        "Google",
                        f"{host}{pattern}",
                        state,
                        action,
                        detail=f"{len(rows)} URL{'s' if len(rows) != 1 else ''} Google knows outside the sitemap",
                        count=len(rows),
                        examples=[x[2] for x in sorted(rows, key=lambda x: x[:2])[:3]],
                    )
                )

    return f


def sitemap_unsubmitted(listed, gsc, findings):
    """One root finding for each sitemap the site lists that Search Console does not have, when Google does not
    know some of its pages (a google-not-indexed finding in the state "URL is unknown to Google" or "Discovered -
    currently not indexed"). listed: {page url: the sitemap that lists it}, gsc: {sitemap: ...} of the sitemaps
    Search Console has, findings: the findings made for the pages. Its members are those findings' places."""
    places = {}
    for url, sitemap in listed.items():
        places.setdefault(sitemap, []).append(urltools.bare(url))

    f = []
    for sitemap, mine in places.items():
        members = [
            x["where"]
            for x in findings
            if x["code"] == "google-not-indexed"
            and x["where"] in mine
            and x["finding"] in (UNKNOWN, DISCOVERED)
        ]

        if sitemap not in gsc and members:
            f.append(
                output.fnd(
                    "google-sitemap-unsubmitted",
                    "error",
                    "Google",
                    urltools.bare(sitemap),
                    f"sitemap is not in Search Console; Google does not know {len(members)} of its {len(mine)} pages",
                    "indexwatch submit --apply",
                    members=members,
                )
            )

    return f


def query_values(urls, name):
    """The values the URLs give the query parameter `name`, each once, numbers in order."""
    return sorted(
        {
            v
            for u in urls
            for k, v in urllib.parse.parse_qsl(
                urllib.parse.urlsplit(u).query, keep_blank_values=True
            )
            if k == name
        },
        key=lambda v: (not v.isdigit(), int(v) if v.isdigit() else 0, v),
    )


def query_carriers(pages, answers, known, kanswers):
    """({parameter: {URL: its answer or None}}, {parameter: set of places}): the URLs that carry each query
    parameter. A URL carries it when Google knows it so (a known URL, or the canonical Google chose for a page,
    which differs from the page's own only by that parameter), or when every page that links to a page of the site
    carries it. The places are those of the pages with such a canonical or links."""
    carriers, members = {}, {}

    def carry(url, name, answer=None):
        carried = carriers.setdefault(name, {})
        if carried.get(url) is None:
            carried[url] = answer

    for k in known:
        for name in urltools.query_names(k["url"]):
            carry(k["url"], name, kanswers.get(k["url"]))

    for p in pages:
        idx = (answers.get(p["url"]) or {}).get("indexStatusResult") or {}
        gc, own = idx.get("googleCanonical"), idx.get("userCanonical") or p["url"]
        if gc and query_only(gc, own):
            for name in set(urltools.query_names(gc)) - set(urltools.query_names(own)):
                carry(gc, name, answers[p["url"]])
                members.setdefault(name, set()).add(urltools.bare(p["url"]))

        refs = idx.get("referringUrls") or []
        shared = [set(urltools.query_names(r)) for r in refs]
        for name in set.intersection(*shared) if shared else ():
            for r in refs:
                carry(r, name)
            members.setdefault(name, set()).add(urltools.bare(p["url"]))

    return carriers, members


def canonical_drops(name, carried):
    """(the answers of the carriers that name a canonical of their own, how many of them have one that drops the
    parameter and Google kept the parameter anyway)."""
    named = [
        idx
        for a in carried.values()
        if a and (idx := a.get("indexStatusResult") or {}).get("userCanonical")
    ]

    drops = [
        idx
        for idx in named
        if name not in urltools.query_names(idx["userCanonical"])
        and name in urltools.query_names(idx.get("googleCanonical") or "")
    ]

    return len(named), len(drops)


def query_root(host, name, carried, members, bases):
    """The google-query-duplicates finding of one parameter, or None when it is no root cause: from QUERY_MIN
    URLs on that carry it, and one of them has a version without it among `bases` (the normalised pages and known
    URLs) or a canonical drops it and Google keeps it anyway."""
    named, drops = canonical_drops(name, carried)
    if len(carried) < QUERY_MIN or not (
        drops
        or any(
            urltools.norm(urltools.without_query(u, {name})) in bases for u in carried
        )
    ):
        return None

    values = query_values(carried, name)
    return output.fnd(
        "google-query-duplicates",
        "warning",
        "Google",
        f"{host}: ?{name}=",
        f"{len(carried)} URLs Google knows carry ?{name}= ({', '.join(values[:5])}{', ...' if len(values) > 5 else ''})"
        + (
            f"; for {drops} of {named} inspected, your canonical drops ?{name}= and Google keeps it anyway"
            if drops
            else ""
        ),
        f"remove ?{name}= from your internal links (or make it a fragment): Google keeps the URL your links use, "
        "and a canonical tag alone does not change that",
        members=sorted(members),
    )


def query_duplicates(host, pages, answers, known, kanswers, findings):
    """One root finding for each query parameter that gives the same page many URLs (see query_carriers and
    query_root). pages: the page rows, answers: {url: answer} for them, known and kanswers: the same for the URLs
    outside the sitemaps, findings: the findings made so far. The members are the places of the pages with such a
    canonical or links, and of the groups of known URLs with the parameter."""
    carriers, members = query_carriers(pages, answers, known, kanswers)

    bases = {urltools.norm(p["url"]) for p in pages} | {
        urltools.norm(k["url"]) for k in known
    }

    f = []
    for name, carried in sorted(carriers.items()):
        groups = {
            x["where"]
            for x in findings
            if x["code"] == "google-urls-not-indexed"
            and name in urltools.query_names(f"//{x['where']}")
        }

        root = query_root(host, name, carried, {*members.get(name, ()), *groups}, bases)
        if root:
            f.append(root)

    return f
