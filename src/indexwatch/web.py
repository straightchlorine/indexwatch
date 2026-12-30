"""Fetching pages over HTTP with retries, reading robots.txt and sitemaps, and parsing a SITE argument."""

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


DEAD: dict[str, int] = {}  # host -> network failures in this run
SKIPPED: dict[str, int] = {}  # host -> requests skipped because the host is dead


def transient(e):
    """True for an error worth another try: network errors, HTTP 429 and 5xx, and Bing throttle replies."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or e.code >= 500 or "Throttle" in getattr(e, "body", "")

    status = getattr(
        getattr(e, "resp", None), "status", None
    )  # the shape of googleapiclient.errors.HttpError
    if status:
        return status == 429 or status >= 500

    return isinstance(e, (OSError, http.client.HTTPException)) or type(e).__name__ in (
        "ServerNotFoundError",
        "TransportError",
    )


def retry(fn, tries=4, base=2.0, cap=60.0, retriable=transient):
    """Call fn(), retrying a retriable exception with a doubling sleep (base, up to cap) and re-raising the last one."""
    for n in range(tries):
        try:
            return fn()
        except Exception as e:
            if n == tries - 1 or not retriable(e):
                raise
            time.sleep(min(base * 2**n, cap))


def user_agent():
    """The User-Agent header for page, robots.txt and sitemap fetches."""
    return (
        config.CFG.get("user_agent")
        or f"Mozilla/5.0 (compatible; indexwatch/{__version__}; +https://pypi.org/project/indexwatch/)"
    )


CHARSET = r"charset\s*=\s*[\"']?([\w.:-]+)"


def text_of(body, content_type):
    """Decode body with the charset of the header, else of a <meta> in the first 2 KB, else UTF-8."""
    head = body[:2048].decode("ascii", "replace")
    m = re.search(CHARSET, content_type, re.I) or re.search(
        r"<meta[^>]*?" + CHARSET, head, re.I
    )

    try:
        return body.decode(m.group(1) if m else "utf-8", "replace")
    except LookupError:  # Python does not know this charset
        return body.decode("utf-8", "replace")


class WebRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects to http and https only, where urllib would also follow ftp."""

    def redirect_request(self, req, fp, code, reason, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            return None  # the caller gets the 3xx response itself
        return super().redirect_request(req, fp, code, reason, headers, newurl)


def fetch_failed(url, why, status=0):
    """Record a failed fetch of `url` in FAILS and return the failure answer (status, url, {}, "")."""
    output.FAILS.append(f"fetch {urltools.bare(url)}: {why}")
    return status, url, {}, ""


def skip_dead(host):
    """True when `host` has 3 network failures (after retries) and is skipped for the rest of the run.
    It counts the skipped request in the one "N requests skipped" line of FAILS."""
    if DEAD.get(host, 0) < 3:
        return False

    old = f"{host}: {SKIPPED.get(host, 0)} requests skipped after repeated network failures"
    SKIPPED[host] = SKIPPED.get(host, 0) + 1
    if old in output.FAILS:
        output.FAILS.remove(old)

    output.FAILS.append(
        f"{host}: {SKIPPED[host]} requests skipped after repeated network failures"
    )
    return True


def encoded_request(url):
    """Return (encoded URL, Request) for `url`, where only the part after the origin is percent-encoded.
    Raises ValueError, which includes UnicodeError."""
    head = urltools.origin(url)
    enc = (
        head + urllib.parse.quote(url[len(head) :], safe="%:/?#[]@!$&'()*+,;=~")
        if url.startswith(head)
        else url
    )
    return enc, urllib.request.Request(enc, headers={"User-Agent": user_agent()})


def joined_headers(hd):
    """The headers as a dict with lower-case names, where a repeated header such as X-Robots-Tag is joined with ", "."""
    heads = {}
    for k, v in hd.items():
        k = k.lower()
        heads[k] = f"{heads[k]}, {v}" if k in heads else v

    return heads


def fetch_full(url, limit=PAGE_MAX, whole=False):
    """Return (status, final_url, headers, text), where status 0 is a failure and headers have lower-case names.
    A body over `limit` bytes is cut, or is a failure when `whole` is set.
    A gzip body, found by its first bytes, is decompressed up to SITEMAP_MAX."""
    try:
        scheme, host = urllib.parse.urlsplit(url)[:2]
    except ValueError as e:
        return fetch_failed(url, output.msg(e))

    if scheme.lower() not in ("http", "https"):
        return fetch_failed(url, "only http and https URLs are fetched")

    if skip_dead(host):
        return 0, url, {}, ""

    try:
        enc, req = encoded_request(url)
    except ValueError as e:  # includes UnicodeError
        return fetch_failed(url, output.msg(e))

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
        heads = joined_headers(hd)

        if whole and len(body) > limit:
            raise ValueError("response is over 50 MB")

        body = body[:limit]
        if body[:2] == b"\x1f\x8b":
            body = zlib.decompressobj(31).decompress(body, SITEMAP_MAX + 1)
            if len(body) > SITEMAP_MAX:
                raise ValueError("decompressed size is over 50 MB")

        return st, final, heads, text_of(body, heads.get("content-type", ""))
    except urllib.error.HTTPError as e:  # still 429 or 5xx after the retries
        return fetch_failed(url, output.msg(e), e.code)
    except (OSError, http.client.HTTPException) as e:
        if transient(e):
            output.FAILS.append(f"fetch {urltools.bare(url)}: {output.msg(e)}")
            DEAD[host] = DEAD.get(host, 0) + 1
        return 0, url, {}, ""
    except (ValueError, zlib.error) as e:
        return fetch_failed(url, output.msg(e))


def fetch(url):
    """The body text of a 2xx answer, else an empty string."""
    st, _, _, text = fetch_full(url)
    return text if 200 <= st < 300 else ""


def sitemaps_of(site):
    """The sitemap URLs a site declares in the config, which wins, else in the robots.txt at its origin.
    A relative Sitemap: value is resolved against the robots.txt URL. A value that is not an http(s) address is recorded and left out."""
    cfg = config.CFG["sites"].get(urltools.host(site), {})
    if cfg.get("sitemaps"):
        return cfg["sitemaps"]

    url = urltools.origin(site) + "/robots.txt"
    st, _, _, text = fetch_full(url)
    if st and not (200 <= st < 300 or st in (404, 410, 429) or st >= 500):
        output.FAILS.append(
            f"fetch {urltools.bare(url)}: HTTP {st}"
        )  # fetch_full already recorded status 0, 429 and 5xx

    found = []
    for value in (
        re.findall(r"(?im)^sitemap:[ \t]*(\S+)", text.lstrip("\ufeff"))
        if 200 <= st < 300
        else []
    ):
        try:
            sm = urllib.parse.urljoin(url, value)
        except ValueError:  # urljoin cannot read it, for example a broken IPv6 host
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


def alternate_link(rel, lang, href):
    """(language code, URL) of a rel="alternate" link that names a language, for an absolute `href`. Else None."""
    link = (output.printable(lang or "").strip(), output.printable(href))
    if "alternate" in (rel or "").lower().split() and link[0] and urltools.is_url(href):
        return link

    return None


def parse_sitemap(xml, tag="url", skipped=None, alternates=None):
    """Return [(loc, lastmod)] for the <url> elements of sitemap XML, or the <sitemap> elements with tag="sitemap".
    A loc that fails sitemap_loc_ok is left out and appended to `skipped`.
    `alternates` gets {loc: [(language code, URL)]} from the xhtml:link hreflang children.
    Raises ValueError for text that is not XML or that declares a DOCTYPE or an entity."""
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
        for c in el:  # the first child of each name wins
            name = str(c.tag).rsplit("}", 1)[-1]
            child.setdefault(name, (c.text or "").strip())
            if name == "link":
                link = alternate_link(
                    c.get("rel"), c.get("hreflang"), (c.get("href") or "").strip()
                )
                if link and link not in links:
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
    """Record a failed sitemap in FAILS once and append it to `failed`.
    A request skipped on a dead host is already counted in FAILS. `st` is the HTTP status, 0 for a network failure, None if nothing was fetched."""
    e = f"sitemap {sm}: {why or f'HTTP {st}'}"
    if e not in output.FAILS and not (
        st == 0 and urllib.parse.urlsplit(sm).netloc in SKIPPED
    ):
        output.FAILS.append(e)

    if failed is not None and sm not in failed:
        failed.append(sm)


def read_index(sm, st, kids, failed, parents, seen, alternates):
    """Return the rows of the child sitemaps listed in `kids`, the <sitemap> rows of the index `sm` that was fetched with status `st`.
    `parents` are the indexes above `sm`. An index nested deeper than SITEMAP_DEPTH, a loop, and children over SITEMAP_CHILDREN are recorded in FAILS."""
    rows = []

    path = parents + (sm,)
    if len(parents) >= SITEMAP_DEPTH:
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
        if k in seen:  # a sibling index read it in the meantime
            continue
        if len(seen) >= SITEMAP_CHILDREN:
            cut += 1
            continue

        seen.add(k)
        rows += sitemap_urls(k, failed, False, path, seen, alternates) or []

    # Unread child sitemaps leave the URL list incomplete, so the failure is recorded.
    if cut > 0:
        sitemap_fail(
            sm,
            st,
            f"{cut} of {len(wanted)} child sitemaps not read (limit {SITEMAP_CHILDREN})",
            failed,
        )

    return rows


def sitemap_urls(sm, failed=None, optional=False, _path=(), _seen=None, alternates=None):
    """Return [(loc, lastmod)] of a sitemap, following a sitemap index up to SITEMAP_DEPTH and SITEMAP_CHILDREN.
    A sitemap that fails, is too big, is empty, or has locs left out is recorded in FAILS and appended to `failed`.
    With `optional`, a 404, a 410 or an answer that is not a sitemap returns None without a record.
    `alternates` is filled as in parse_sitemap."""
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

    if not (kids or rows or skipped):
        sitemap_fail(sm, st, "sitemap has no URLs", failed)

    return (
        rows if not kids else read_index(sm, st, kids, failed, _path, seen, alternates)
    )


def site_sitemaps(site, failed=None, alternates=None):
    """Return [(sitemap url, rows)] for the sitemaps a site declares, else its /sitemap.xml.
    The rows are None when the site has no sitemap at all. `alternates` is filled as in sitemap_urls."""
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
    """The date in a lastmod value, or None when it is not a real date such as 2024-02-30."""
    try:
        return datetime.date.fromisoformat(lm[:10])
    except ValueError:
        return None


def split_site(arg):
    """Return (origin, page) for a command-line site, where page is the URL if it has a path or a query, else None."""
    t = urllib.parse.urldefrag(arg.strip())[0]
    t = t if "://" in t else "https://" + t
    try:
        sp = urllib.parse.urlsplit(t)
        sp.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        sp = None

    if (
        sp is None
        or sp.scheme.lower() not in ("http", "https")
        or not sp.hostname
        # several sites in one quoted argument
        or re.search(r"\s", sp.netloc)
        or re.search(r"\shttps?://", t)
    ):
        output.die(
            f"not a site address: {arg} (one site per argument; examples: example.com, https://example.com, http://localhost:8000)"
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
