"""The Search Console API: credentials into a client, requests, inspection, properties, traffic."""

import datetime
import re
import socket
import time
import urllib.parse

from indexwatch import config, output, urltools, web

QUOTA_SPENT = "quota spent"
REPORT_URL = "https://search.google.com/search-console/index?resource_id={}"


ANSWER_KEYS = (
    "indexStatusResult",
    "richResultsResult",
    "inspectionResultLink",
)  # what the history keeps of an answer
SEARCH_ROWS = 25000  # the most rows one Search Analytics answer holds


READ = "https://www.googleapis.com/auth/webmasters.readonly"
WRITE = "https://www.googleapis.com/auth/webmasters"

LEVELS = {
    "siteOwner": "owner",
    "siteFullUser": "full",
    "siteRestrictedUser": "restricted",
    "siteUnverifiedUser": "unverified",
}
CAN_WRITE = ("owner", "full")


def gsc_entries(svc):
    """The properties of the account: [{"siteUrl", "permissionLevel"}]."""
    return ex(svc.sites().list()).get("siteEntry", [])


def property_levels(entries):
    """[{"site", "level"}] of the entries of gsc_entries, with the level named as in LEVELS."""
    return [
        {
            "site": e["siteUrl"],
            "level": LEVELS.get(e.get("permissionLevel"), e.get("permissionLevel")),
        }
        for e in entries
    ]


def gsc_props(svc):
    """The properties to work with: the one in the config when it is set, else the account's verified ones."""
    if config.CFG["property"]:
        return [config.CFG["property"]]
    return [
        e["siteUrl"]
        for e in gsc_entries(svc)
        if e.get("permissionLevel") != "siteUnverifiedUser"
    ]


def lower_origin(url):
    sp = urllib.parse.urlsplit(url)
    return f"{sp.scheme.lower()}://{sp.netloc.lower()}{sp.path or '/'}"


def property_for(url, props):
    """The Search Console property that covers url: the longest URL-prefix property the URL starts with, else
    the sc-domain: property of its host or of the nearest parent domain, else None."""
    full = lower_origin(url)
    prefix = [
        p
        for p in props
        if not p.startswith("sc-domain:") and full.startswith(lower_origin(p))
    ]

    if prefix:
        return max(prefix, key=len)

    labels = (urllib.parse.urlsplit(url).hostname or "").rstrip(".").split(".")
    for n in range(len(labels)):
        if (name := "sc-domain:" + ".".join(labels[n:])) in props:
            return name

    return None


def property_of(url, props):
    """property_for, except that 'property' in the config covers every URL."""
    return config.CFG["property"] or property_for(url, props)


def gsc_sitemaps(svc, site):
    return ex(svc.sitemaps().list(siteUrl=site)).get("sitemap", [])


def google_unusable(e):
    """The failure line for Google credentials that cannot be turned into a client."""
    why = (e.text if isinstance(e, output.Die) else output.msg(e, 100)).split("\n")[0]
    return f"Google: the login or key cannot be used ({why}). Run indexwatch connect google again"


def google_hosts():
    """The hosts Search Console knows: those of the sitemaps registered in each property, the host of every
    URL-prefix property and the domain of every domain property. With 'property' in the config, only the
    sitemap hosts of that property."""
    hosts = []
    try:
        svc = gsc()
        for p in gsc_props(svc):
            if not config.CFG["property"]:
                hosts.append(
                    f"https://{p[10:]}/"
                    if p.startswith("sc-domain:")
                    else urltools.origin(p) + "/"
                )

            try:
                hosts += [urltools.origin(m["path"]) + "/" for m in gsc_sitemaps(svc, p)]
            except Exception as e:
                output.FAILS.append(f"Google sitemaps.list: {output.msg(e)}")
    except (
        SystemExit
    ) as e:  # die() already said why on stderr; this caller only wanted extra hosts
        output.FAILS.append(
            google_unusable(e)
        )  # callers ask only when Google is connected
        return []
    except Exception as e:
        output.FAILS.append(f"Google sites.list: {output.msg(e)}")

    return sorted(set(hosts))


def gsc(write=False):
    config.need_google()
    if problem := config.google_env_problem():
        output.die(problem)

    kind, path = config.google_source() or (None, None)
    scope = WRITE if write else READ
    try:
        if kind == "token":
            creds = user_credentials(path, write)
        else:
            from google.oauth2 import service_account

            creds = service_account.Credentials.from_service_account_file(
                path, scopes=[scope]
            )
    except ValueError:  # google.auth's MalformedError is one; a network OSError is not
        output.die(f"{config.unreadable_key(path)}\n{config.google_how()}")

    return client(creds)


def ex(request):
    """Run a Search Console request, retried on transient errors and on rate-limit answers."""
    return web.retry(
        request.execute, retriable=lambda e: web.transient(e) or quota_spent(e)
    )


def quota_spent(e):
    """Google says the quota is used up: HTTP 429, or a 403 whose error reason or message names quota or rate limit.
    Other errors (an ordinary 403 for a missing permission, 5xx, network) are not."""
    status = getattr(getattr(e, "resp", None), "status", None)
    if status == 429:
        return True
    if status != 403:
        return False

    content = getattr(e, "content", b"")
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")

    return bool(re.search(r"quota|rate\s*limit", f"{content} {e}", re.I))


def inspect_urls(urls, site, on_row=None):
    """URL Inspection for every URL (retried: the API throws sporadic 500s). Returns the rows; failures are verdict ERROR.
    When Google says the quota is spent (see quota_spent) that URL and every later one are rows with verdict SKIPPED
    and coverageState QUOTA_SPENT: not retried, and not an ERROR. on_row(row) is called as each row is made.
    An answered row also has "answer": what Google gave, {indexStatusResult, richResultsResult,
    inspectionResultLink}, for the history to keep."""
    svc, rows = gsc(), []
    spent = False
    with output.err.status("inspecting URLs in Google") as st:
        for n, url in enumerate(urls, 1):
            if spent:
                rows.append(
                    {"url": url, "verdict": "SKIPPED", "coverageState": QUOTA_SPENT}
                )
                if on_row:
                    on_row(rows[-1])
                continue

            st.update(f"inspecting URLs in Google {n}/{len(urls)}")

            try:
                res = web.retry(
                    svc.urlInspection()
                    .index()
                    .inspect(
                        body={
                            "inspectionUrl": url,
                            "siteUrl": site,
                            "languageCode": "en-US",
                        }
                    )
                    .execute,
                    retriable=lambda e: web.transient(e) and not quota_spent(e),
                ).get("inspectionResult", {})

                idx = res.get("indexStatusResult", {})
                rows.append(
                    {
                        "url": url,
                        **idx,
                        "richResults": (res.get("richResultsResult") or {}).get(
                            "verdict", ""
                        ),
                        "link": res.get("inspectionResultLink"),
                        "answer": {k: res[k] for k in ANSWER_KEYS if k in res},
                    }
                )
            except Exception as e:  # keep going; the table shows the failure
                spent = quota_spent(e)
                rows.append(
                    {"url": url, "verdict": "SKIPPED", "coverageState": QUOTA_SPENT}
                    if spent
                    else {
                        "url": url,
                        "verdict": "ERROR",
                        "coverageState": output.msg(e, 100),
                    }
                )

            if on_row:
                on_row(rows[-1])

            time.sleep(0.3)

    return rows


def final_data_end():
    """The last day with final Search Console data: today minus two days."""
    return config.TODAY - datetime.timedelta(days=2)


def window_start(end, days):
    """The first day of a window of `days` days ending on `end`: Search Console counts both of its dates."""
    return str(end - datetime.timedelta(days=days - 1))


def search_rows(svc, site, body):
    """Every row of a Search Analytics query: pages of SEARCH_ROWS rows are read until a short one."""
    rows = []
    while True:
        page = ex(
            svc.searchanalytics().query(
                siteUrl=site,
                body={**body, "rowLimit": SEARCH_ROWS, "startRow": len(rows)},
            )
        ).get("rows", [])

        rows += page
        if len(page) < SEARCH_ROWS:
            return rows


def google_page_traffic(days, site, info=None, seen=None):
    """{page: [clicks, impressions, position]} over the last `days`, final data only. Rows of URLs that are the
    same page after norm() are added up, the position weighted by impressions. info, when given, gets
    "through": the last date with final data, from one more query by date. seen, when given, gets every URL
    as Google wrote it, with its impressions: {url: impressions}."""
    end = final_data_end()
    body = {
        "startDate": window_start(end, days),
        "endDate": str(end),
        "dimensions": ["page"],
        "dataState": "final",
    }

    svc = gsc()
    rows = search_rows(svc, site, body)

    if info is not None:
        dates = ex(
            svc.searchanalytics().query(
                siteUrl=site, body={**body, "dimensions": ["date"], "rowLimit": 1000}
            )
        ).get("rows", [])
        info["through"] = max((r["keys"][0] for r in dates), default=None)

    traffic = {}
    for r in rows:
        if seen is not None:
            seen[r["keys"][0]] = seen.get(r["keys"][0], 0) + r["impressions"]
        t = traffic.setdefault(urltools.norm(r["keys"][0]), [0, 0, 0.0])
        t[0] += r["clicks"]
        t[1] += r["impressions"]
        t[2] += r["position"] * r["impressions"]

    for t in traffic.values():
        t[2] = t[2] / t[1] if t[1] else 0.0

    return traffic


def client(creds):
    """The Search Console service for these credentials."""
    from googleapiclient.discovery import build

    socket.setdefaulttimeout(
        config.CFG["timeout"]
    )  # googleapiclient.http.build_http() takes its HTTP timeout from here
    return build("searchconsole", "v1", credentials=creds, cache_discovery=False)


def user_credentials(path, write):
    """The stored OAuth user token as credentials, refreshed (and written back) when it has expired.
    With write, a token that can only read ends the command with exit 2."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = Credentials.from_authorized_user_file(str(path))
    if write and WRITE not in (creds.scopes or []):
        output.die(
            "the stored Google login can only read, and this command writes.\n"
            "Log in again with: indexwatch connect google --oauth CLIENT_SECRETS --write"
        )

    if creds.expired or not creds.token:
        try:
            creds.refresh(Request())
        except Exception as e:
            if type(e).__name__ != "RefreshError":
                raise

            output.die(
                "the stored Google login has expired or was withdrawn.\n"
                "Log in again with: indexwatch connect google --oauth CLIENT_SECRETS\n"
                "(A client in Testing status with external users expires after 7 days.)"
            )

        config.write_private(path, creds.to_json().encode())

    return creds
