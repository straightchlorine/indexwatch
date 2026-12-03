"""Reading the sites over HTTP: fetching with retries, robots.txt sitemaps, sitemap XML, and turning a SITE argument into a URL."""

import datetime
import http.client
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib

from indexwatch import __version__, config, output, urltools

PAGE_MAX = 5_000_000  # bytes read of one page
SITEMAP_MAX = 50_000_000  # bytes of a sitemap, also after gunzip
SITEMAP_CHILDREN = 200  # child sitemaps followed from one sitemap index
SITEMAP_DEPTH = 2  # levels of sitemap index followed
SITEMAP_ROOT = re.compile(r"<(?:[\w.-]+:)?(?:urlset|sitemapindex)\b")


DEAD: dict[str, int] = {}  # host -> network-level failures in this run, see fetch_full
SKIPPED: dict[str, int] = {}  # host -> requests skipped because the host is dead


def transient(e):
    """Worth another try: timeouts, connection errors, HTTP 429 and 5xx, Bing's throttle replies."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or e.code >= 500 or "Throttle" in getattr(e, "body", "")

    status = getattr(
        getattr(e, "resp", None), "status", None
    )  # googleapiclient.errors.HttpError
    if status:
        return status == 429 or status >= 500

    return isinstance(e, (OSError, http.client.HTTPException)) or type(e).__name__ in (
        "ServerNotFoundError",
        "TransportError",
    )


def retry(fn, tries=4, base=2.0, cap=60.0, retriable=transient):
    """Call fn(); on a retriable exception sleep base, 2*base, ... (up to cap) and try again, re-raising the last one."""
    for n in range(tries):
        try:
            return fn()
        except Exception as e:
            if n == tries - 1 or not retriable(e):
                raise
            time.sleep(min(base * 2**n, cap))


def user_agent():
    """What page, robots and sitemap fetches send; the Bing API calls send their own."""
    return (
        config.CFG.get("user_agent")
        or f"Mozilla/5.0 (compatible; indexwatch/{__version__}; +https://pypi.org/project/indexwatch/)"
    )


CHARSET = r"charset\s*=\s*[\"']?([\w.:-]+)"


def text_of(body, content_type):
    """Body as text: the charset of the Content-Type header, else the one a <meta> in the first 2 KB declares, else UTF-8; bad bytes become U+FFFD."""
    head = body[:2048].decode("ascii", "replace")
    m = re.search(CHARSET, content_type, re.I) or re.search(
        r"<meta[^>]*?" + CHARSET, head, re.I
    )

    try:
        return body.decode(m.group(1) if m else "utf-8", "replace")
    except LookupError:  # a charset Python does not know
        return body.decode("utf-8", "replace")


class WebRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects to http and https only; urllib would also follow ftp."""

    def redirect_request(self, req, fp, code, reason, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            return None  # the 3xx answer is returned as it is
        return super().redirect_request(req, fp, code, reason, headers, newurl)


def fetch_full(url, limit=PAGE_MAX, whole=False):
    """(status, final_url, headers, text); headers have lower-case names, status 0 = network failure.
    At most `limit` bytes are read, and a longer body is cut, or a failure when `whole` is set. A gzip body (by its first bytes,
    not by the URL) is decompressed, up to SITEMAP_MAX."""
    host = urllib.parse.urlsplit(url).netloc
    if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
        output.FAILS.append(
            f"fetch {urltools.bare(url)}: only http and https URLs are fetched"
        )
        return 0, url, {}, ""

    if (
        DEAD.get(host, 0) >= 3
    ):  # known limit: no per-host deadline, a host with 3 network-level failures (after the retries) is written off for the run
        old = f"{host}: {SKIPPED.get(host, 0)} requests skipped after repeated network failures"
        SKIPPED[host] = SKIPPED.get(host, 0) + 1
        if old in output.FAILS:
            output.FAILS.remove(old)
        output.FAILS.append(
            f"{host}: {SKIPPED[host]} requests skipped after repeated network failures"
        )
        return 0, url, {}, ""

    try:
        head = urltools.origin(url)  # the host is not percent-encoded
        enc = (
            head + urllib.parse.quote(url[len(head) :], safe="%:/?#[]@!$&'()*+,;=~")
            if url.startswith(head)
            else url
        )
        req = urllib.request.Request(enc, headers={"User-Agent": user_agent()})
    except ValueError as e:  # no scheme (UnicodeError is a ValueError too)
        output.FAILS.append(f"fetch {urltools.bare(url)}: {output.msg(e)}")
        return 0, url, {}, ""

    def once():
        try:
            with urllib.request.urlopen(req, timeout=config.CFG["timeout"]) as r:
                return (
                    r.status,
                    url if r.url == enc else r.url,
                    r.headers,
                    r.read(limit + 1),
                )
        except urllib.error.HTTPError as e:
            with e:
                if transient(e):
                    raise
                return e.code, url, e.headers, e.read(limit + 1)

    try:
        st, final, hd, body = retry(once, tries=2)
        heads = {}
        for (
            k,
            v,
        ) in hd.items():  # repeated headers (X-Robots-Tag) are joined, not overwritten
            heads[k.lower()] = f"{heads[k.lower()]}, {v}" if k.lower() in heads else v

        if whole and len(body) > limit:
            raise ValueError("response is over 50 MB")

        body = body[:limit]
        if body[:2] == b"\x1f\x8b":
            body = zlib.decompressobj(31).decompress(body, SITEMAP_MAX + 1)
            if len(body) > SITEMAP_MAX:
                raise ValueError("decompressed size is over 50 MB")

        return st, final, heads, text_of(body, heads.get("content-type", ""))
    except urllib.error.HTTPError as e:  # still 429/5xx after the retries
        output.FAILS.append(f"fetch {urltools.bare(url)}: {output.msg(e)}")
        return e.code, url, {}, ""
    except (OSError, http.client.HTTPException) as e:
        if transient(e):
            output.FAILS.append(f"fetch {urltools.bare(url)}: {output.msg(e)}")
            DEAD[host] = DEAD.get(host, 0) + 1
        return 0, url, {}, ""
    except (ValueError, zlib.error) as e:
        output.FAILS.append(f"fetch {urltools.bare(url)}: {output.msg(e)}")
        return 0, url, {}, ""


def fetch(url):
    """Body text of a 2xx answer, else an empty string."""
    st, _, _, text = fetch_full(url)
    return text if 200 <= st < 300 else ""


def sitemaps_of(site):
    """Sitemap URLs a site declares in robots.txt (or in the config, which then wins). robots.txt is read at the origin root;
    a relative Sitemap: value is read against it, a value that is no http(s) address is recorded and left out."""
    cfg = config.CFG["sites"].get(urltools.host(site), {})
    if cfg.get("sitemaps"):
        return cfg["sitemaps"]

    url = urltools.origin(site) + "/robots.txt"
    st, _, _, text = fetch_full(url)
    if st and not (200 <= st < 300 or st in (404, 410, 429) or st >= 500):
        output.FAILS.append(
            f"fetch {urltools.bare(url)}: HTTP {st}"
        )  # 0, 429 and 5xx fetch_full recorded

    found = []
    for value in (
        re.findall(r"(?im)^sitemap:[ \t]*(\S+)", text.lstrip("\ufeff"))
        if 200 <= st < 300
        else []
    ):
        try:
            sm = urllib.parse.urljoin(url, value)
        except ValueError:  # an address urllib cannot read, such as a broken IPv6 host
            sm = value

        if sitemap_loc_ok(sm):
            found.append(sm)
        else:
            sitemap_fail(output.printable(value)[:200], None, "not an http(s) address")

    return list(dict.fromkeys(found))


def sitemap_loc_ok(loc):
    """True for an absolute http(s) address with no whitespace or control characters."""
    return (
        urltools.is_url(loc)
        and output.printable(loc) == loc
        and not re.search(r"\s", loc)
    )


def parse_sitemap(xml, tag="url", skipped=None, alternates=None):
    """[(loc, lastmod)] of the <url> (or, with tag="sitemap", the <sitemap>) elements of sitemap XML; lastmod may be empty.
    Elements are matched by local name, so a namespace prefix does not matter. A loc that fails sitemap_loc_ok is left out and
    appended to `skipped`. `alternates`, when given, gets {loc: [(language code, URL)]} from the <xhtml:link
    rel="alternate" hreflang href> children of each <url>. Raises ValueError for text that is not XML, or that declares a
    DOCTYPE or an entity."""
    xml = xml.lstrip("\ufeff").strip()
    if not xml:
        return []

    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ValueError(
            "sitemap has a DOCTYPE or ENTITY declaration, which is not read"
        )

    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise ValueError(f"sitemap is not valid XML ({e})") from e

    rows = []
    for el in root.iter():
        if not isinstance(el.tag, str) or el.tag.rsplit("}", 1)[-1] != tag:
            continue

        child, links = {}, []
        for c in el:  # the first loc and lastmod among the direct children
            name = str(c.tag).rsplit("}", 1)[-1]
            child.setdefault(name, (c.text or "").strip())
            if (
                name == "link"
                and "alternate" in (c.get("rel") or "").lower().split()
                and c.get("hreflang")
                and urltools.is_url((c.get("href") or "").strip())
            ):
                link = (
                    output.printable(c.get("hreflang")).strip(),
                    output.printable(c.get("href").strip()),
                )
                if link not in links:
                    links.append(link)

        loc = child.get("loc", "")
        if sitemap_loc_ok(loc):
            rows.append((loc, child.get("lastmod", "")))
            if alternates is not None and links:
                alternates.setdefault(loc, []).extend(
                    x for x in links if x not in alternates.get(loc, [])
                )
        elif skipped is not None:
            skipped.append(loc)

    return rows


def sitemap_fail(sm, st, why=None, failed=None):
    """Record a sitemap that failed, once, and append it to `failed`; a request skipped on a dead host is already counted in FAILS.
    `st` is the HTTP status, 0 for a network failure, None when nothing was fetched."""
    e = f"sitemap {sm}: {why or f'HTTP {st}'}"
    if e not in output.FAILS and not (
        st == 0 and urllib.parse.urlsplit(sm).netloc in SKIPPED
    ):
        output.FAILS.append(e)

    if failed is not None and sm not in failed:
        failed.append(sm)


def sitemap_urls(sm, failed=None, optional=False, _path=(), _seen=None, alternates=None):
    """[(loc, lastmod)] of a sitemap. The one place that reads sitemaps: follows a sitemap index (SITEMAP_DEPTH levels,
    SITEMAP_CHILDREN children in all, each sitemap once), reads gzip, drops locs that are no clean http(s) address. A sitemap
    that fails, is cut at SITEMAP_MAX, has no URL and no child, or has locs dropped is recorded in FAILS and appended to
    `failed`. optional = a guessed /sitemap.xml: 404, 410 or an answer that is no sitemap (a page) returns None, no record.
    `alternates`, when given, gets the hreflang pairs the <url> elements declare (see parse_sitemap)."""
    seen = set() if _seen is None else _seen
    st, _, _, text = fetch_full(sm, limit=SITEMAP_MAX, whole=True)
    if optional and (st in (404, 410) or st == 200 and not SITEMAP_ROOT.search(text)):
        return None
    if st != 200:
        sitemap_fail(sm, st, failed=failed)
        return []

    skipped = []
    try:
        rows = parse_sitemap(text, "url", skipped, alternates)
        kids = [] if rows else parse_sitemap(text, "sitemap", skipped)
    except ValueError as e:
        sitemap_fail(sm, st, str(e), failed)
        return []

    if skipped:
        sitemap_fail(
            sm,
            st,
            f"{len(skipped)} addresses left out, they are not http(s) URLs without spaces",
            failed,
        )

    if not kids:
        if not rows and not skipped:
            sitemap_fail(sm, st, "sitemap has no URLs", failed)
        return rows

    path = _path + (sm,)
    if len(_path) >= SITEMAP_DEPTH:
        sitemap_fail(
            sm, st, f"index nested deeper than {SITEMAP_DEPTH} levels, not read", failed
        )
        return []

    wanted = list(dict.fromkeys(loc for loc, _ in kids))
    if loops := [k for k in wanted if k in path]:
        sitemap_fail(sm, st, f"index lists {loops[0]}, which is above it: a loop")

    todo = [k for k in wanted if k not in path and k not in seen]
    cut = 0
    for k in todo:
        if k in seen:  # a sibling's index read it meanwhile
            continue
        if len(seen) >= SITEMAP_CHILDREN:
            cut += 1
            continue
        seen.add(k)
        rows += sitemap_urls(k, failed, False, path, seen, alternates) or []

    # not read: the run is incomplete, and so is whatever is compared with these URLs
    if cut > 0:
        sitemap_fail(
            sm,
            st,
            f"{cut} of {len(wanted)} child sitemaps not read (limit {SITEMAP_CHILDREN})",
            failed,
        )

    return rows


def site_sitemaps(site, failed=None, alternates=None):
    """[(sitemap url, rows)] for the sitemaps a site declares, else its /sitemap.xml; rows is None when the site has no sitemap at all.
    `alternates` gets the hreflang pairs of the <url> elements, as for sitemap_urls."""
    declared = sitemaps_of(site)
    got = []
    for sm in declared or [urltools.origin(site) + "/sitemap.xml"]:
        kw = {"alternates": alternates}
        if failed is not None:
            kw["failed"] = failed
        if not declared:
            kw["optional"] = True
        got.append((sm, sitemap_urls(sm, **kw)))

    return got


def lastmod_date(lm):
    """The date of a lastmod value; None when it is not a real date (2024-02-30)."""
    try:
        return datetime.date.fromisoformat(lm[:10])
    except ValueError:
        return None


def split_site(arg):
    """(origin, page) of a command-line site. page is the URL when it has a path other than /, else None."""
    t = urllib.parse.urldefrag(arg.strip())[0]
    t = t if "://" in t else "https://" + t
    try:
        sp = urllib.parse.urlsplit(t)
        sp.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        sp = None

    if sp is None or sp.scheme.lower() not in ("http", "https") or not sp.hostname:
        output.die(
            f"not a site address: {arg} (examples: example.com, https://example.com, http://localhost:8000)"
        )

    return urltools.origin(t), (None if sp.path in ("", "/") and not sp.query else t)


def site_host(arg):
    """The host of a site given as a host name or a URL: lower case, no trailing dot, no default port."""
    sp = urllib.parse.urlsplit(split_site(arg)[0])
    host = urltools.clean_host(sp.hostname or "")
    if ":" in host:
        host = f"[{host}]"

    return (
        host
        if sp.port in (None, 443 if sp.scheme == "https" else 80)
        else f"{host}:{sp.port}"
    )
