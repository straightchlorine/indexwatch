# indexwatch

A command-line tool for people who own a few websites. For every page in a
site's sitemap it shows whether Google has indexed it and whether Bing knows
it, what changed since the last time you looked, and what is wrong with the
page's HTML. It keeps the history in a small local database.

It is meant for someone with a handful of sites who wants to see, page by
page, how Google and Bing treat them, without opening two web consoles every
week. It is a command-line tool, not a library: the interface is the commands,
the JSON output and the exit codes.

## Status

Pre-release. It is not on PyPI yet, and it has been tested on Linux only,
with Python 3.11 to 3.14. Command and file names may still change.

To install from a clone today:

    git clone https://codeberg.org/piotrkrzysztof/indexwatch.git
    cd indexwatch
    uv tool install .

`pipx install .` should work the same way. Once the package is published,
`pip install indexwatch` will be the way to install it.

## First steps

Running `indexwatch` with nothing set up prints these four steps.

1. Check a site. No account and no configuration are needed. The tool reads
   robots.txt and the sitemap, fetches the pages and lists what it finds.
   A small site takes seconds to a minute.

        indexwatch check example.com

2. Connect Bing. You paste a Bing Webmaster API key; the tool checks it by
   listing your sites and stores it. A few minutes.

        indexwatch connect bing

3. Connect Google. This is the slow part. Google needs a Cloud project with a
   service account that you add to your Search Console property, so plan on
   15 to 25 minutes, once. One engine alone is enough to start; the other
   shows as "not connected", which is not an error.

        indexwatch connect google

   The second Google path is a browser login with your own OAuth client:
   `indexwatch connect google --oauth CLIENT_SECRETS`. Google ends that login
   after 7 days when the OAuth client is left in "Testing" status, and you then
   log in again. A service account does not expire this way.

4. See what is set up and what to do next, then take the first snapshot.

        indexwatch doctor
        indexwatch sync

## Everyday use

Run `indexwatch sync` every day or two. It reads the sitemaps, audits the
pages, asks the connected engines about the pages it has not checked
recently, and ends by printing what changed since the previous snapshot. A
run that is interrupted continues where it stopped the next time.

An example of the end of a sync (the sites are made up):

    changes from 2026-11-14 08:00 to 2026-11-16 08:00 UTC (2 days apart): 4 changes on 1 site

    example.com
      Google lost   example.com/blog/old-post  (Crawled - currently not indexed)
      new finding   error page-status  example.com/blog/old-post
      title         example.com/about  About us -> About example.com
      Google gained example.com/pricing
      traffic       Google impressions 310 -> 342 (+32), clicks 12 -> 12 (same)

`indexwatch` with no arguments opens the terminal UI on the stored snapshots.
It needs no network and starts at once. Without a terminal it prints `status`
instead.

| Key | Action |
| --- | --- |
| Enter | open the selected row |
| Esc | go back (first clears a filter) |
| `/` | filter the rows as you type |
| `:` | switch view: `sites`, `changes`, `issues` |
| `G` `B` `I` `U` | on the pages view, sort by Google, Bing, impressions, URL |
| `o` | open the page, or the site's home page, in the browser |
| `g` | open the page in Google Search Console |
| `b` | open Bing Webmaster Tools |
| `r` | start a sync in the background |
| `?` | help and column descriptions |
| `q` | quit |

Three more commands read the stored snapshots and need no network:

    indexwatch status           one screen: pages, indexed, known, traffic, findings
    indexwatch changes --since 7   compare with a snapshot at least 7 days older
    indexwatch issues           the stored findings, each with a suggested action

If you want it, a cron line can run the sync for you. This is optional:

    17 6 * * *  indexwatch sync > /dev/null

## How long a sync takes

Bing throttles URL lookups to about one per 3 seconds. Google's URL
inspection takes several seconds per page. For about 120 pages the first run
took 25 to 30 minutes, and a second run on the same day took under 2 minutes,
because values checked within the last day are carried forward.

Google allows 2000 inspections a day per property. The tool stops at 1800 by
default and spreads a larger site over several days, checking the pages it
looked at longest ago first. Pages it did not reach keep their old values and
old dates. That is not an error. `indexwatch sync --fresh` asks about every
page again.

## How fresh the numbers are

The web interfaces of both engines sometimes show newer data than their APIs.
The tool does not hide that. It stores when each value was checked and how far
each engine's data runs, and it shows both. A Google index state describes the
page at its last crawl, not today. Google traffic is read as final data only.
In the UI, `g` opens the same page in Search Console so you can compare.

Some things the APIs do not offer at all, so the tool cannot show them: the
live URL test of Search Console, and which URLs caused Bing's crawl errors.

## What it reads and what it writes

Everything is read-only toward Google and Bing except three commands:
`submit --apply`, `bing submit --apply` and `list sync --apply`. Without
`--apply` they are dry runs. Each write is appended to `writes.log`.

Files, with the default paths:

| What | Where |
| --- | --- |
| config (optional) | `~/.config/indexwatch/config.toml` |
| Bing key | `~/.config/indexwatch/.env`, mode 0600 |
| Google service account key | `~/.config/indexwatch/credentials.json`, mode 0600 |
| Google OAuth token | `~/.config/indexwatch/google-token.json`, mode 0600 |
| history database | `~/.local/share/indexwatch/history.db` |
| write log | `~/.local/share/indexwatch/writes.log` |

`$INDEXWATCH_CONFIG`, `$XDG_CONFIG_HOME` and `$XDG_DATA_HOME` move them. The
variables `BING_API_KEY` and `GOOGLE_APPLICATION_CREDENTIALS` win over the
files.

A Bing API key gives full access to the sites of that Bing account. To revoke
it, regenerate or remove it under Settings, API Access in Bing Webmaster
Tools, then store the new one with `indexwatch connect bing --replace`.
A Google service account key is a long-lived secret: keep the file private,
and revoke it by deleting the key in the Cloud console or removing the service
account from the Search Console property.

## For scripts

Every command takes `--json`. Stdout then holds exactly one JSON document,
with `command` and `exit` fields, and nothing else.

| Exit code | Meaning |
| --- | --- |
| 0 | ran, nothing to act on |
| 1 | ran and found problems (an error finding, something got worse) |
| 2 | usage or setup error: missing key, bad config, a key the engine rejects |
| 3 | an API or the network failed, or data is incomplete; wins over 1 |
| 130 | interrupted (Ctrl-C) |

Every finding carries a `code`, a short stable name such as `page-status` or
`shell`. Later runs are matched by `code` and place, so codes do not change
once released.

## Configuration

Nothing is required. A config file is only for changing a default. Unknown
keys are an error (exit 2).

| Key | Meaning |
| --- | --- |
| `max_age_days` | a value younger than this is not asked for again (default 1) |
| `inspect_budget` | Google inspections per run (default 1800) |
| `timeout` | seconds to wait for a page (default 30) |
| `min_words` | fewer words than this in the raw HTML gives a `shell` finding (default 50) |
| `user_agent` | the User-Agent sent to your sites |
| `url_list` | the hand-kept Bing URL list used by `list sync` |
| `env_file`, `credentials`, `data_dir` | where secrets and history live |
| `property` | override the Search Console property |
| `[sites."example.com"]` | per site: `sitemaps`, `pages`, `api`, `notes` |

## What it is not

It does not cover the whole Bing or Google API, export large search analytics
tables, crawl a site beyond its sitemap, or serve AI agents. Other packages
do those things:

- `bing-webmaster-tools`: a library covering most of the Bing Webmaster API.
- `google-search-console`: a Search Console client with large exports and bulk
  inspection.
- `advertools`: sitemaps, robots.txt and crawling for SEO analysis.

## Limits known today

- Only tested on Linux.
- The page audit reads the raw HTML and does not run JavaScript. That is what
  the `shell` finding is about: a page with little text in the raw HTML.
- Pages are fetched one at a time.
- Only URLs in the sitemap are looked at.
- It is meant for sites you own.

## Development

    git clone https://codeberg.org/piotrkrzysztof/indexwatch.git
    cd indexwatch
    uv sync
    uv run pytest
    uv run ruff check .
    uv run ruff format --check .
    uv run mypy src

The tests use no network and no real keys.

## License

MIT. See `LICENSE`.
