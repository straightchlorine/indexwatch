"""The page audit rules and the `check` command that runs them."""

import hashlib
import json
import re
import time
import urllib.parse
from html.parser import HTMLParser

from indexwatch import config, output, urltools, web

W3C = re.compile(
    r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2}))?$"
)
HTML_TYPES = ("text/html", "application/xhtml+xml")


# Chinese, Japanese and Thai are written without spaces, so each of these characters counts as one word.
NO_SPACES = re.compile(
    "[\u0e00-\u0e7f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]"
)


def count_words(text):
    return len(NO_SPACES.findall(text)) + len(NO_SPACES.sub(" ", text).split())


class PageFacts(HTMLParser):
    """What the SEO checks need from one HTML page."""

    def __init__(self, url=""):
        super().__init__()

        self.title = ""
        self.desc = None
        self.canonical = None
        self.lang = None
        self.h1 = 0
        self.imgs_no_alt = 0
        self.noindex = False
        self.viewport = False
        self.og = {}
        self.twitter = {}

        self.ld = []
        self._in = None
        self._buf = ""
        self.words = 0
        self._head = False
        self._skip = 0
        self._titled = False

        self.icons = []
        self.icon_inline = False
        self.url = url
        self.base = None
        self.hreflang = []

    def resolve(self, href):
        """`href` made absolute against the page URL and its <base href>; a malformed one is returned as it is."""
        try:
            return urllib.parse.urljoin(
                urllib.parse.urljoin(self.url, self.base or ""), href
            )
        except ValueError:
            return href

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "head":
            self._head = True
        elif tag == "body":
            self._head = False  # the closing </head> tag is optional
        elif tag in ("script", "style", "template", "title"):
            self._skip += 1

        if tag == "html":
            self.lang = a.get("lang")
        elif tag == "meta":
            self._meta(a)
        elif tag == "base" and self.base is None:
            self.base = a.get("href")
        elif tag == "link":
            self._link(a)
        elif tag == "h1":
            self.h1 += 1
        elif tag == "img" and a.get("alt") is None:
            self.imgs_no_alt += 1
        elif (
            tag == "title" and not self._titled
        ):  # an inline <svg><title> must not replace the page title
            self._in, self._buf, self._titled = tag, "", True
        elif tag == "script" and a.get("type") == "application/ld+json":
            self._in, self._buf = tag, ""

    def _meta(self, a):
        """The description, robots, viewport, Open Graph and Twitter card of one <meta> tag."""
        name = (a.get("name") or "").lower()
        prop = (a.get("property") or "").lower()
        content = output.printable(a.get("content") or "")
        if prop.startswith("og:"):
            self.og.setdefault(prop, content)

        card = name if name.startswith("twitter:") else prop
        if card.startswith("twitter:"):
            self.twitter.setdefault(card, content)

        if name == "description":
            self.desc = content
        elif name in ("robots", "googlebot", "bingbot") and noindex(
            a.get("content") or ""
        ):
            self.noindex = True
        elif name == "viewport":
            self.viewport = True

    def _link(self, a):
        """The canonical, hreflang alternate or icon of one <link> tag; a canonical link is nothing else."""
        rel = (a.get("rel") or "").lower().split()
        if "canonical" in rel:
            self.canonical = output.printable(a.get("href"))
        elif "alternate" in rel and a.get("hreflang") and a.get("href"):
            link = web.alternate_link(
                a.get("rel"), a["hreflang"], self.resolve(a["href"].strip())
            )
            if link and link not in self.hreflang:
                self.hreflang.append(link)
        elif "icon" in rel and a.get("href"):
            href = self.resolve(a["href"])
            if a["href"].strip().lower().startswith("data:"):
                self.icon_inline = True
            elif urltools.is_url(href) and href not in self.icons:
                self.icons.append(href)

    def handle_data(self, data):
        if self._in:
            self._buf += data
        if not self._head and not self._skip:
            self.words += count_words(data)

    def handle_endtag(self, tag):
        if tag == "head":
            self._head = False
        if tag in ("script", "style", "template", "title"):
            self._skip = max(0, self._skip - 1)

        if tag == self._in:
            if tag == "title":
                self.title = output.printable(self._buf).strip()
            else:
                self.ld.append(self._buf)
            self._in = None


# Matches one robots directive: noindex or none, bare or scoped to Googlebot or bingbot.
# Directives for other crawlers and max-image-preview:none do not match.
NOINDEX = re.compile(
    r"(?:(?:googlebot(?:-[\w-]+)?|bingbot)\s*:\s*)?(noindex|none)", re.I
)


def noindex(content):
    return any(NOINDEX.fullmatch(d.strip()) for d in content.split(","))


CRAWLERS = ("Googlebot", "bingbot", "*")


def rule_status(w, u, st, final):
    if (
        300 <= st < 400
    ):  # urllib leaves a 3xx status when a redirect loop or chain is too long
        return [
            output.fnd(
                "page-status",
                "error",
                "Page",
                w,
                f"sitemap URL redirects without reaching a page (HTTP {st})",
                "fix the redirect loop, or list the final URL in the sitemap",
            )
        ]

    if st != 200:
        return [
            output.fnd(
                "page-status",
                "error",
                "Page",
                w,
                f"sitemap URL returns HTTP {st}",
                "fix the page or remove it from the sitemap",
            )
        ]

    if final != u:
        return [
            output.fnd(
                "page-redirect",
                "error",
                "Page",
                w,
                f"sitemap URL redirects to {output.printable(final)}",
                "list the final URL in the sitemap",
            )
        ]

    return []


def rule_thin(w, words, min_words):
    """Under min_words words of raw-HTML text the page counts as a JavaScript shell."""
    if words < min_words:
        return [
            output.fnd(
                "shell",
                "warning",
                "Page",
                w,
                f"{words} words of text in the raw HTML (threshold {min_words})",
                "content appears only after JavaScript runs: prerender real text for this route",
            )
        ]

    return []


def rule_xrobots(w, headers):
    if noindex(headers.get("x-robots-tag", "")):
        return [
            output.fnd(
                "noindex-header",
                "error",
                "Page",
                w,
                "X-Robots-Tag noindex in the response",
                "remove the header if the page should be indexed",
            )
        ]

    return []


def rule_shared_canonical(canons):
    """canons = {(host, canonical): [sitemap urls whose raw HTML declares it]}."""
    return [
        output.fnd(
            "canonical-shared",
            "warning",
            "Page",
            host,
            f"{len(set(ws))} routes share one canonical: {c}",
            "each route needs its own self-referencing canonical in the raw HTML (same shell served for every route?)",
        )
        for (host, c), ws in canons.items()
        if len(set(ws)) > 1
    ]


def robots_groups(robots):
    """The rules of robots.txt as {crawler name in lower case: [(allow, pattern)]}, the groups of one crawler merged."""
    groups, names, ruled = {}, [], False
    for line in robots.splitlines():
        field, _, value = line.partition("#")[0].partition(":")
        field, value = field.strip().lower(), value.strip()

        if field == "user-agent":
            if ruled:
                names, ruled = [], False

            names.append(value.lower())
            groups.setdefault(value.lower(), [])
        elif field in ("allow", "disallow") and names:
            ruled = True
            if value:
                for name in names:
                    groups[name].append((field == "allow", value))

    return groups


def robots_allows(groups, agent, path):
    """True when `agent` may fetch `path`. As Google reads robots.txt (RFC 9309): the group of the crawler, else
    of *; the longest matching rule wins, Allow wins a tie, and * and $ are wildcards."""
    name = agent.lower()
    rules = groups[name] if name in groups else groups.get("*", [])
    best = (-1, True)
    for allow, pattern in rules:
        regex = re.escape(pattern.rstrip("$")).replace(r"\*", ".*")
        if re.match(regex + ("$" if pattern.endswith("$") else ""), path):
            best = max(best, (len(pattern), allow))

    return best[1]


def rule_robots(host, api, robots):
    """Findings from robots.txt, which is the text of the API's origin when an api is configured, else of the host."""
    groups = robots_groups(robots)

    def blocked(path):
        return not all(robots_allows(groups, agent, path) for agent in CRAWLERS)

    if api:
        x = urllib.parse.urlsplit(api)
        if blocked((x.path or "/") + (f"?{x.query}" if x.query else "")):
            return [
                output.fnd(
                    "robots-blocks-api",
                    "error",
                    "Page",
                    host,
                    f"robots.txt blocks the API the pages load: {api}",
                    "crawlers that render JavaScript then see an empty page (Soft 404): remove the Disallow and send X-Robots-Tag: noindex on the API instead",
                )
            ]
    elif path := next(
        (
            c
            for c in re.findall(
                r"(?im)^disallow:[ \t]*(/api(?:/\S*)?)\s*(?:#.*)?$", robots
            )
            if blocked(c)
        ),
        None,
    ):
        return [
            output.fnd(
                "robots-disallows-api",
                "warning",
                "Page",
                host,
                f"robots.txt disallows {path}",
                "fine only if no page loads data from it; set api for this site in the config to check exactly",
            )
        ]

    return []


def rule_api_header(api, st, headers):
    if st == 200 and not noindex(headers.get("x-robots-tag", "")):
        return [
            output.fnd(
                "api-header-missing",
                "warning",
                "Page",
                urltools.bare(api),
                "API response has no X-Robots-Tag: noindex",
                "JSON endpoints can end up in the index: send the header",
            )
        ]

    if st not in (0, 200):
        return [
            output.fnd(
                "api-status",
                "info",
                "Page",
                urltools.bare(api),
                f"API returned HTTP {st}: header not checked",
                "check the api URL in the config",
            )
        ]

    return []


def rule_icons(host, declared, favicon=None):
    """Findings for icons: declared maps icon URL to (status, content type), and favicon is the same for /favicon.ico."""

    def miss(a):
        # A 429 or 5xx is an incomplete fetch, not a missing icon.
        # A 200 text/html is an app shell answering for a missing file.
        return (400 <= a[0] < 500 and a[0] != 429) or (
            a[0] == 200 and a[1].lower().startswith("text/html")
        )

    f = [
        output.fnd(
            "icon-broken",
            "warning",
            "Page",
            host,
            f"declared icon does not resolve: {u}",
            "serve an image at that URL or fix the <link>",
        )
        for u, a in declared.items()
        if miss(a)
    ]

    if not declared and favicon and miss(favicon):
        f.append(
            output.fnd(
                "icon-none",
                "warning",
                "Page",
                host,
                "no icon: pages declare none and /favicon.ico is missing",
                'declare one with <link rel="icon"> or serve /favicon.ico',
            )
        )

    return f


# Codes of the per-host and cross-page rules (host_findings, og_findings, cross_findings).
# When the audit of a site was incomplete, sync keeps the findings it already had for these codes.
HOST_CODES = {
    "title-duplicate",
    "description-duplicate",
    "canonical-shared",
    "og-image-missing",
    "robots-blocks-api",
    "robots-disallows-api",
    "api-header-missing",
    "api-status",
    "icon-broken",
    "icon-none",
}


def host_findings(base, icons=(), inline_icon=False, guess_api=True):
    """Per-host findings for the origin base; guess_api also looks for a Disallow: /api rule when the config has no api."""
    host = urllib.parse.urlsplit(base).netloc
    api = config.CFG["sites"].get(host.lower(), {}).get("api")
    root = urltools.origin(api) if api else base

    f = (
        rule_robots(host, api, web.fetch(root + "/robots.txt"))
        if api or guess_api
        else []
    )

    if api:
        st, _, hd, _ = web.fetch_full(api)
        f += rule_api_header(api, st, hd)

    def probe(u):
        st, _, hd, _ = web.fetch_full(u)
        return st, hd.get("content-type", "")

    return f + rule_icons(
        host,
        {u: probe(u) for u in icons},
        None if icons or inline_icon else probe(base + "/favicon.ico"),
    )


def rule_title(w, title):
    if not title:
        return [
            output.fnd("title-missing", "error", "Page", w, "no <title>", "add a title")
        ]

    if not 50 <= len(title) <= 60:
        return [
            output.fnd(
                "title-length",
                "warning",
                "Page",
                w,
                f"title is {len(title)} characters",
                "Bing recommends 50-60",
            )
        ]

    return []


def rule_description(w, desc):
    if desc is None or not desc.strip():
        return [
            output.fnd(
                "description-missing",
                "error",
                "Page",
                w,
                "no meta description",
                "add one",
            )
        ]

    if len(desc) > 160:
        return [
            output.fnd(
                "description-long",
                "warning",
                "Page",
                w,
                f"description is {len(desc)} characters (over 160)",
                "shorten it to 160 or fewer",
            )
        ]

    if len(desc) < 150:
        return [
            output.fnd(
                "description-short",
                "info",
                "Page",
                w,
                f"description is {len(desc)} characters (Bing suggests 150-160)",
                "fine if it says what the page is",
            )
        ]

    return []


def rule_h1(w, h1):
    if h1 != 1:
        return [
            output.fnd(
                "h1-count",
                "warning",
                "Page",
                w,
                f"{h1} <h1> elements",
                "use exactly one",
            )
        ]

    return []


def rule_canonical(w, u, canonical):
    """canonical = the page's canonical link made absolute: None when it has none, "" when it has no URL."""
    if not canonical:
        return [
            output.fnd(
                "canonical-missing",
                "warning",
                "Page",
                w,
                "no canonical link"
                if canonical is None
                else "canonical link has no URL",
                "add a self-referencing canonical",
            )
        ]

    if not urltools.same_page(canonical, u):
        return [
            output.fnd(
                "canonical-elsewhere",
                "warning",
                "Page",
                w,
                f"canonical points elsewhere: {urltools.bare(canonical)}",
                "check that this is intended",
            )
        ]

    return []


def rule_markup(w, p):
    """The rules on the page's markup that are not about one tag's text: noindex, lang, viewport, alt, JSON-LD."""
    f = []
    if p.noindex:
        f.append(
            output.fnd(
                "noindex-meta",
                "error",
                "Page",
                w,
                "meta robots noindex",
                "remove it if the page should be indexed",
            )
        )

    if not p.lang:
        f.append(
            output.fnd(
                "lang-missing",
                "warning",
                "Page",
                w,
                "no lang on <html>",
                "add lang",
            )
        )

    if not p.viewport:
        f.append(
            output.fnd(
                "viewport-missing",
                "warning",
                "Page",
                w,
                "no viewport meta",
                "add one for mobile",
            )
        )

    if p.imgs_no_alt:
        f.append(
            output.fnd(
                "img-alt-missing",
                "warning",
                "Page",
                w,
                f"{p.imgs_no_alt} images without alt",
                'describe them or use alt=""',
            )
        )

    for blob in p.ld:
        try:
            json.loads(blob)
        except ValueError:
            f.append(
                output.fnd(
                    "jsonld-invalid",
                    "error",
                    "Page",
                    w,
                    "JSON-LD does not parse",
                    "fix the structured data",
                )
            )

    return f


LINK_VALUE = re.compile(r"<([^>]*)>([^<]*)")
LINK_PARAM = re.compile(r'([A-Za-z*]+)\s*=\s*(?:"([^"]*)"|([^\s;,"]+))')


def header_alternates(url, value):
    """[(language code, absolute URL)] of the rel="alternate" links with an hreflang in an HTTP Link header."""
    found = []
    for target, params in LINK_VALUE.findall(value or ""):
        attrs = {k.lower(): a or b for k, a, b in LINK_PARAM.findall(params)}
        link = web.alternate_link(
            attrs.get("rel"),
            attrs.get("hreflang"),
            urllib.parse.urljoin(url, target.strip()),
        )
        if link and link not in found:
            found.append(link)

    return found


def hreflang_json(p, url, headers, sitemap_links):
    """The hreflang fact that the history stores: the page language, its alternate links (HTML, then Link header) and the sitemap pairs."""
    return json.dumps(
        {
            "lang": (output.printable(p.lang) or "").strip() or None,
            "links": p.hreflang
            + [
                x
                for x in header_alternates(url, headers.get("link"))
                if x not in p.hreflang
            ],
            **({"sitemap": [list(x) for x in sitemap_links]} if sitemap_links else {}),
        }
    )


def audit_page(u, sitemap_links=()):
    """Fetch one page and return (facts, findings, PageFacts or None), or None when the fetch was incomplete.
    The facts are what the history stores. An HTML page that answered 200 adds html_hash and hreflang.
    `sitemap_links` are the (language code, URL) hreflang pairs that the page's sitemap entry declares."""
    code, final, hd, text = web.fetch_full(u)
    p, w = PageFacts(u), urltools.bare(u)
    if (
        code == 0 or code == 429 or code >= 500
    ):  # fetch_full already recorded it in FAILS
        return None

    f = rule_status(w, u, code, final)
    facts = dict.fromkeys(
        ("title", "description", "canonical", "h1", "words", "html_hash", "hreflang")
    )
    facts["status"] = code

    if code != 200:
        return facts, f, None

    ctype = hd.get("content-type", "").split(";")[0].strip().lower()
    if ctype not in HTML_TYPES:  # a PDF or an image gets no HTML rules
        return facts, f + rule_xrobots(w, hd), None

    p.feed(text)
    if p.canonical:
        p.canonical = p.resolve(
            p.canonical
        )  # a relative canonical is resolved against the page, or its <base>

    f += rule_thin(w, p.words, config.CFG["min_words"]) + rule_xrobots(w, hd)
    f += rule_title(w, p.title) + rule_description(w, p.desc) + rule_h1(w, p.h1)
    f += rule_canonical(w, u, p.canonical) + rule_markup(w, p)

    facts.update(
        title=p.title,
        description=p.desc,
        canonical=p.canonical or None,
        h1=p.h1,
        words=p.words,
        html_hash=hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16],
        hreflang=hreflang_json(p, u, hd, sitemap_links),
    )

    return facts, f, p


def new_extras():
    """The empty state that the pages of a run fill for the per-host and cross-page rules."""
    return {"icons": {}, "inline": set(), "no_og": {}}


def note_page(extras, u, p):
    host = urllib.parse.urlsplit(u).netloc
    extras["icons"].setdefault(host, {}).update(dict.fromkeys(p.icons))
    if p.icon_inline:
        extras["inline"].add(host)
    if "og:image" not in p.og:
        extras["no_og"].setdefault(host, []).append(urltools.bare(u))


def og_findings(extras):
    return [
        output.fnd(
            "og-image-missing",
            "info",
            "Page",
            host,
            f"{len(ws)} pages without og:image",
            "add one for link previews",
        )
        for host, ws in extras["no_og"].items()
    ]


# The Open Graph tags a page meant for sharing should carry. og:image is left out:
# og-image-missing reports it, in check and sync alike, so a snapshot and a live check name it the same way.
SOCIAL_REQUIRED = (
    "og:title",
    "og:description",
    "og:url",
    "og:site_name",
    "og:locale",
)


def social_findings(pages):
    """Opt-in Open Graph and Twitter card findings for pages that answered 200, and whether each og:image resolves.
    `pages` maps a page URL to its PageFacts. An image shared by several pages is fetched once."""
    f, images = [], {}
    for u, p in pages.items():
        w = urltools.bare(u)
        missing = [tag for tag in SOCIAL_REQUIRED if not (p.og.get(tag) or "").strip()]
        if missing:
            f.append(
                output.fnd(
                    "og-missing",
                    "warning",
                    "Page",
                    w,
                    "missing " + ", ".join(missing),
                    "add them for link previews in social apps and chat",
                )
            )

        differs = []
        if p.og.get("og:title") and p.title and p.og["og:title"] != p.title:
            differs.append("og:title differs from the title")
        if p.og.get("og:description") and p.desc and p.og["og:description"] != p.desc:
            differs.append("og:description differs from the description")
        og_url = (p.og.get("og:url") or "").strip()
        if og_url and not urltools.same_page(p.resolve(og_url), p.canonical or u):
            differs.append("og:url differs from the canonical")
        if differs:
            f.append(
                output.fnd(
                    "og-mismatch",
                    "info",
                    "Page",
                    w,
                    "; ".join(differs),
                    "keep the Open Graph tags equal to the page's title, description and canonical",
                )
            )

        if not (p.twitter.get("twitter:card") or "").strip():
            f.append(
                output.fnd(
                    "twitter-missing",
                    "info",
                    "Page",
                    w,
                    "no twitter:card",
                    "add summary_large_image, or summary, for X and Slack previews",
                )
            )

        if "og:image" in p.og:
            image = p.og["og:image"].strip()
            url = p.resolve(image) if image else ""
            if urltools.is_url(url):
                images.setdefault(url, []).append(w)
            else:
                f.append(
                    output.fnd(
                        "og-image-broken",
                        "warning",
                        "Page",
                        w,
                        f"og:image is not an http(s) URL: {image or '(empty)'}",
                        "use an absolute URL to an image that answers 200",
                    )
                )

    for url, where in images.items():
        st, _, hd, _ = web.fetch_full(url, limit=0)
        ctype = hd.get("content-type", "").split(";")[0].strip().lower()
        if (
            st == 0 or st == 429 or st >= 500
        ):  # no answer: fetch_full recorded it in FAILS
            continue

        if st != 200:
            why = f"answers HTTP {st}"
        elif not ctype.startswith("image/"):
            why = f"is {ctype or 'no content type'}, not an image"
        else:
            continue

        for w in where:
            f.append(
                output.fnd(
                    "og-image-broken",
                    "warning",
                    "Page",
                    w,
                    f"og:image {why}: {urltools.bare(url)}",
                    "point og:image at a 1200x630 image that answers 200",
                )
            )

    return f


def rule_app_shell(pages):
    """One finding for each group of output.SHELL_PAGES or more pages of a host that share one html_hash.
    Such pages are a JavaScript app that answers every route with one shell. `pages` maps URL to the facts of audit_page."""
    groups = {}
    for u, x in pages.items():
        if x.get("html_hash"):
            groups.setdefault(
                (urllib.parse.urlparse(u).netloc, x["html_hash"]), []
            ).append(u)

    f = []
    for (host, _), urls in groups.items():
        if len(urls) < output.SHELL_PAGES:
            continue

        first = pages[urls[0]]
        title = first["title"] or ""

        members = [urltools.bare(u) for u in urls]
        members += [
            f"{host}: {first[k][:50]}" for k in ("title", "description") if first[k]
        ]
        if first["canonical"] and len({pages[u]["canonical"] for u in urls}) == 1:
            members.append(host)

        f.append(
            output.fnd(
                "app-shell",
                "warning",
                "Page",
                f"{host}: {title[:50] or '(no title)'}",
                f'{len(urls)} pages serve the same HTML: title "{title[:50]}", {first["words"]} words of text'
                + ("" if first["canonical"] else ", no canonical"),
                "render each route on the server or prerender it, with its own title, text and canonical",
                members=members,
            )
        )

    return f


def cross_findings(pages):
    """Findings across pages, from the stored facts; `pages` maps URL to the facts of audit_page."""
    canons, seen_t, seen_d = {}, {}, {}
    for u, x in pages.items():
        host, w = urllib.parse.urlparse(u).netloc, urltools.bare(u)
        if x["canonical"]:
            canons.setdefault((host, x["canonical"]), []).append(w)
        seen_t.setdefault((host, x["title"]), []).append(w)
        seen_d.setdefault((host, x["description"]), []).append(w)

    f = rule_shared_canonical(canons) + rule_app_shell(pages)
    for seen, label in ((seen_t, "title"), (seen_d, "description")):
        for (host, text), ws in seen.items():
            if text and len(ws) > 1:
                f.append(
                    output.fnd(
                        f"{label}-duplicate",
                        "warning",
                        "Page",
                        f"{host}: {text[:50]}",
                        f"{len(ws)} pages share this {label}",
                        f"give each page its own {label}",
                    )
                )

    return f


def audit_findings(urls, guess_api=True, social=False, read=None):
    """Audit the live HTML of urls and return the page, host and cross-page findings.
    With `social`, also check the Open Graph and Twitter card tags and that each og:image resolves.
    `read` gets the place of each page that answered."""
    f, extras, facts, pages = [], new_extras(), {}, {}
    start = time.monotonic()
    with output.status("auditing pages") as st:
        for n, u in enumerate(urls, 1):
            st.update(
                f"auditing pages {n}/{len(urls)}" + output.pace(start, n - 1, len(urls))
            )

            if got := audit_page(u):
                if read is not None:
                    read.append(urltools.bare(u))
                facts[u] = got[0]
                f += got[1]
                if got[2]:
                    note_page(extras, u, got[2])
                    if social:
                        pages[u] = got[2]

    f += og_findings(extras) + (social_findings(pages) if social else [])
    f += cross_findings(facts)

    with output.status("checking robots.txt and icons"):
        for base in dict.fromkeys(urltools.origin(u) for u in urls):
            f += site_host_findings(base, extras, guess_api)

    return output.absorb(f)


def site_host_findings(base, extras, guess_api=True):
    """host_findings for the origin of base, with the icons and inline icon that the audited pages of that host noted in extras."""
    host = urllib.parse.urlsplit(base).netloc

    return host_findings(
        urltools.origin(base),
        list(extras["icons"].get(host, ())),
        host in extras["inline"],
        guess_api,
    )


def missing_findings(hosts):
    return [
        output.fnd(
            "sitemap-missing",
            "info",
            "Page",
            urltools.bare(h).rstrip("/"),
            "no sitemap found: robots.txt lists none and /sitemap.xml does not exist",
            "publish a sitemap and list it in robots.txt",
        )
        for h in dict.fromkeys(hosts)
    ]


LASTMOD_FINDINGS = {
    "lastmod-missing": (
        "info",
        "have no lastmod",
        "add the date each page last changed",
    ),
    "lastmod-bad": (
        "warning",
        "have a lastmod that is not a valid date",
        "use a W3C date such as 2026-01-31",
    ),
    "lastmod-future": (
        "warning",
        "have a lastmod in the future",
        "use the date the page last changed",
    ),
}


def sitemap_findings(sm, rows):
    """The lastmod checks of one sitemap as findings: one per problem, with the number of URLs it affects."""
    where = urltools.bare(sm)
    if not rows:
        return [
            output.fnd(
                "sitemap-empty",
                "warning",
                "Page",
                where,
                "the sitemap has no URLs, or could not be read",
                "list the pages in it, or fix the address",
            )
        ]

    n = {}
    for _, lm in rows:
        code = lastmod_problem(lm)[0]
        if code:
            n[code] = n.get(code, 0) + 1

    return [
        output.fnd(
            code,
            LASTMOD_FINDINGS[code][0],
            "Page",
            where,
            f"{k} of {output.plural(len(rows), 'URL')} "
            + (text if k > 1 else "has" + text.removeprefix("have")),
            LASTMOD_FINDINGS[code][2],
        )
        for code, k in n.items()
        for text in [LASTMOD_FINDINGS[code][1]]
    ]


def check_site(base, page, limit, social=False, read=None):
    """The plain-data result of `check` for one site: one page, or the pages of its sitemaps.
    `complete` says that every page of its sitemaps was checked and no fetch failed. `read` is filled as in
    audit_findings."""
    doc = {
        "site": base,
        "reachable": True,
        "pages_total": 0,
        "pages_checked": 0,
        "complete": False,
        "sitemaps": [],
    }

    before = list(output.FAILS)
    first = len(before)
    if web.fetch_full(base + "/robots.txt")[0] == 0:  # status 0 means no answer at all
        why = re.sub(
            r"^fetch \S+: ",
            "",
            output.FAILS[first] if len(output.FAILS) > first else "no answer",
        )

        del output.FAILS[first:]
        output.FAILS.append(f"{urltools.bare(base)}: cannot connect: {why}")
        return {**doc, "reachable": False, **output.findings_doc([])}

    findings, urls, failed = [], [page], []
    if not page:
        urls = []
        for sm, rows in web.site_sitemaps(base + "/", failed):
            if rows is None:
                findings += missing_findings([base])
                continue
            doc["sitemaps"].append({"sitemap": sm, "urls": len(rows)})
            findings += sitemap_findings(sm, rows)
            urls += [loc for loc, _ in rows]
        urls = list(dict.fromkeys(urls)) or [base + "/"]

    doc["pages_total"] = len(urls)
    todo = urls[:limit] if limit else urls
    doc["pages_checked"] = len(todo)
    findings += audit_findings(todo, guess_api=False, social=social, read=read)
    doc["complete"] = bool(
        doc["sitemaps"] and todo == urls and not failed and output.FAILS == before
    )

    return {**doc, **output.findings_doc(findings)}


def cmd_check(a):
    if a.limit < 0:
        output.die("--limit must be 0 or more")

    targets = [
        web.split_site(x) for x in dict.fromkeys(a.sites)
    ]  # parse every argument before the first fetch

    d = {
        "sites": [
            check_site(base, page, a.limit, social=a.social) for base, page in targets
        ],
        "connected": {
            "bing": config.bing_connected(),
            "google": config.google_connected(),
        },
    }

    bad = any(s["counts"]["error"] for s in d["sites"])
    return output.finish(a, d, show_check, 1 if bad else 0)


def show_check(d):
    for s in d["sites"]:
        c, n, t = s["counts"], s["pages_checked"], s["pages_total"]
        pages = (
            f"checked {n} of {t} pages (raise with --limit)"
            if n < t
            else f"{output.plural(n, 'page')} checked"
        )

        output.out.print(
            f"[strong]{output.short(s['site'])}[/]: "
            + (
                f"{pages}, {output.count(c['error'], 'error', 'error')}, "
                f"{output.count(c['warning'], 'warning', 'warning')}, {output.count(c['info'], 'note', 'info')}"
                if s["reachable"]
                else "[bad]could not connect, nothing checked[/]"
            )
        )

    for s in d["sites"]:
        if s["findings"]:
            output.out.print()
            output.out.print(
                output.findings_table(
                    s["findings"],
                    title=urltools.bare(s["site"]) if len(d["sites"]) > 1 else None,
                    site=urltools.bare(s["site"]),
                    source=False,  # every finding of check is a Page one
                )
            )

    if not all(s["reachable"] for s in d["sites"]):
        output.out.print(
            "\nCheck the address and that the site is up, then run check again."
        )


def lastmod_problem(lm):
    """(code, why) when a lastmod value is missing, not a real W3C date or in the future, else (None, None)."""
    when = web.lastmod_date(lm) if W3C.match(lm) else None
    return (
        ("lastmod-missing", "no lastmod")
        if not lm
        else ("lastmod-bad", f"bad format {lm}")
        if when is None
        else ("lastmod-future", f"in the future {lm}")
        if when > config.TODAY
        else (None, None)
    )
