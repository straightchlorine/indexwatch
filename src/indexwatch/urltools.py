"""URL helpers with no I/O: what is a URL, its origin, and when two URLs are the same page or site."""

import re
import urllib.parse


def bare(url):
    return re.sub(r"^https?://", "", url)


def is_url(t):
    """What counts as a URL in the URL list, the sitemaps and the pages: http:// or https://."""
    return t[:8].lower().startswith(("http://", "https://"))


def origin(url):
    return "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(url))


def clean_host(host):
    """A host name in its one spelling: lower case, no trailing dot."""
    return host.lower().rstrip(".")


def norm(u):
    return u.rstrip("/")


def same_page(a, b):
    """True when two URLs name the same page: scheme and host in any case, default port and trailing slash do not matter."""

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
    """url is on site: same scheme and host (parsed, not a string prefix), and below the site's path."""
    a, b = urllib.parse.urlsplit(site), urllib.parse.urlsplit(url)
    return (a.scheme.lower(), a.netloc.lower()) == (
        b.scheme.lower(),
        b.netloc.lower(),
    ) and (b.path + "/").startswith(a.path.rstrip("/") + "/")


def page_base(base, urls):
    """base with the scheme of the pages (the first one decides): the root the pages are served from."""
    scheme = urllib.parse.urlsplit(urls[0] if urls else base).scheme
    return f"{scheme}://{urllib.parse.urlsplit(base).netloc}/"
