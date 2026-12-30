"""URL helpers with no I/O: what is a URL, its origin, and when two URLs are the same page or site."""

import re
import urllib.parse


def bare(url):
    return re.sub(r"^https?://", "", url)


def is_url(t):
    """What counts as a URL in the URL list, the sitemaps and the pages: http:// or https://, and it parses."""
    try:
        urllib.parse.urlsplit(t).port  # noqa: B018  (raises ValueError on a bad host or port)
    except ValueError:
        return False

    return t[:8].lower().startswith(("http://", "https://"))


def origin(url):
    return "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(url))


def host(url):
    """The host of a URL as the sites, the properties and the known URLs spell it: lower case, with its port if
    it has one."""
    return urllib.parse.urlsplit(url).netloc.lower()


def clean_host(host):
    """A host name in its one spelling: lower case, no trailing dot."""
    return host.lower().rstrip(".")


def norm(u):
    return u.rstrip("/")


def query_names(url):
    """The names of the query parameters of a URL, sorted, each once."""
    return sorted(
        {
            k
            for k, _ in urllib.parse.parse_qsl(
                urllib.parse.urlsplit(url).query, keep_blank_values=True
            )
        }
    )


def without_query(url, names=None):
    """The URL without its query, or without the parameters called `names`. The rest of the query stays as written."""
    x = urllib.parse.urlsplit(url)
    if names is None:
        return urllib.parse.urlunsplit(x._replace(query=""))

    keep = [
        p
        for p in x.query.split("&")
        if p and urllib.parse.unquote_plus(p.split("=", 1)[0]) not in names
    ]

    return urllib.parse.urlunsplit(x._replace(query="&".join(keep)))


def url_patterns(urls):
    """{url: pattern} for URLs or places (host/path) of one site, with the path and query as a template.

    A path segment of digits is `{n}`. The query keeps its parameter names, with `{n}` or `{v}` for the values.
    A segment that takes several values among URLs that are alike everywhere else is `{slug}`, so `/en/02-eda/`
    and `/en/03-regression/` are both `/en/{slug}/`. A segment with a single value stays as written, so `/blog/a`
    next to `/work/b` is not one pattern.
    """
    parts = {}
    for u in urls:
        x = urllib.parse.urlsplit(u if "://" in u else f"//{u}")
        segs = [re.sub(r"^\d+$", "{n}", s) for s in x.path.split("/") if s]

        query = "&".join(
            f"{k}={'{n}' if v.isdigit() else '{v}'}"
            for k, v in sorted(urllib.parse.parse_qsl(x.query, keep_blank_values=True))
        )

        parts[u] = (segs, (len(segs), x.path.endswith("/"), query))

    for i in range(max((len(s) for s, _ in parts.values()), default=0) - 1, -1, -1):
        buckets = {}
        for u, (segs, shape) in parts.items():
            if len(segs) > i:
                buckets.setdefault(
                    (shape, tuple(segs[:i]), tuple(segs[i + 1 :])), []
                ).append(u)

        for members in buckets.values():
            if len({parts[u][0][i] for u in members}) > 1:
                for u in members:
                    parts[u][0][i] = "{slug}"

    return {
        u: "/"
        + "/".join(segs)
        + ("/" if shape[1] and segs else "")
        + (f"?{shape[2]}" if shape[2] else "")
        for u, (segs, shape) in parts.items()
    }


def same_page(a, b):
    """True when two URLs name the same page. The case of scheme and host, a default port and a trailing slash do not matter."""

    def key(u):
        x = urllib.parse.urlsplit(u)
        port = {"http": 80, "https": 443}.get(x.scheme.lower())
        host = (x.hostname or "").lower() + (
            f":{x.port}" if x.port not in (None, port) else ""
        )
        return x.scheme.lower(), host, norm(x.path), x.query, x.fragment

    try:
        return key(a) == key(b)
    except ValueError:  # a port that is not a number or above 65535
        return norm(a) == norm(b)


def same_site(site, url):
    """True when `url` is on `site`: same scheme and host, and a path below the site's path. A string prefix would match `/blog` against `/blogger`."""
    a, b = urllib.parse.urlsplit(site), urllib.parse.urlsplit(url)
    return (a.scheme.lower(), a.netloc.lower()) == (
        b.scheme.lower(),
        b.netloc.lower(),
    ) and (b.path + "/").startswith(a.path.rstrip("/") + "/")


def page_base(base, urls):
    """The root of `base` with the scheme of the first page, or of `base` when there are no pages."""
    scheme = urllib.parse.urlsplit(urls[0] if urls else base).scheme
    return f"{scheme}://{urllib.parse.urlsplit(base).netloc}/"
