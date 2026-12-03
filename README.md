<h1 align="center">indexwatch</h1>

<div align="center">

[Codeberg](https://codeberg.org/piotrkrzysztof/indexwatch) &middot; [GitHub](https://github.com/straightchlorine/indexwatch) &middot; [PyPI](https://pypi.org/project/indexwatch/)

Which of your pages Google and Bing have indexed, from the command line.

</div>

<p align="center">
  <img src="https://codeberg.org/piotrkrzysztof/indexwatch/raw/branch/master/docs/screenshot.png"
       alt="Terminal: indexwatch status shows three sites with their pages indexed in Google and known to Bing, traffic and finding counts; indexwatch issues lists a sitemap missing from Search Console, a sitemap URL that answers 404 and a page Google crawled but did not index, each with its fix."
       width="800">
</p>

<p align="center"><sub>Made-up sites in a history built for the screenshot. The layout and colours are the tool's own output.</sub></p>

`indexwatch` reads the sitemaps of your sites and shows, page by page, whether
Google has indexed the page and whether Bing knows it, what changed since the
last snapshot, and what is wrong with the page's HTML.

When Google leaves a page out, it says why, as far as that can be seen from your
side, and gives one fix. The history stays in a small SQLite database on your
machine.

## Features

- Checks a site without any account: status codes and redirects, noindex,
  canonicals, robots.txt, sitemap dates, icons, and pages with little text
  before JavaScript runs
- Asks Google's URL inspection and Bing Webmaster about every page, within
  Google's 2000 inspections a day and Bing's throttling; a large site is
  covered over several days
- Shows what changed between two snapshots: pages gained or lost, HTTP status,
  titles, findings, traffic
- Explains Google's verdict from your side: the sitemap read before the page
  changed, a canonical Google ignored, the indexed page of another language
- Groups the findings by kind of address (`/blog/{slug}`) with a count, three
  examples and the fix, and shows a root cause, such as a sitemap missing from
  Search Console, instead of every page it explains
- Reads the Page indexing report you export from Search Console
  (`indexwatch import`), and with `--refresh` asks Google again about its URLs
  after you deploy a fix
- Resubmits stale sitemaps to Bing and Google and submits URLs to Bing; these
  are dry runs until you add `--apply`, and every write is logged
- A terminal UI on the stored snapshots, which needs no network
- `--json` on every command but `ui`, and fixed exit codes, for scripts and cron

## Getting started

Python 3.11 or newer is required. For Google you need a service account that
your Search Console property lets in (15 to 25 minutes, once). For Bing you need
the API key from Bing Webmaster Tools (Settings, API Access).

```bash
pip install indexwatch          # or: uv tool install indexwatch

indexwatch check example.com    # no account needed
export BING_API_KEY='...'
export GOOGLE_APPLICATION_CREDENTIALS=~/Downloads/service-account.json
indexwatch init                 # writes ~/.config/indexwatch/config.toml, checks and stores both keys
indexwatch doctor               # what is set up, what is missing
indexwatch sync                 # takes a snapshot, then prints what changed
indexwatch issues               # the findings in groups, each with a fix
indexwatch                      # the terminal UI
```

The first sync of about 120 pages takes 25 to 30 minutes: Bing allows about one
URL lookup per 3 seconds, and a Google inspection takes several seconds. A
second run on the same day takes under 2 minutes, because values checked within
the last day are kept. An interrupted sync continues where it stopped.

Toward Google and Bing everything is read-only, except `submit --apply`,
`bing submit --apply` and `list sync --apply`.

`indexwatch --help` lists every command, the files it uses, the exit codes and
the environment variables.

## Configuration

Nothing is required. `~/.config/indexwatch/config.toml` only changes a default.
Unknown keys and values of the wrong kind are an error.

| Key | Meaning |
| --- | --- |
| `max_age_days` | a value younger than this is not asked for again (default 1) |
| `inspect_budget` | Google inspection calls per day and property, answered or failed, over all syncs of the day (default 1800) |
| `timeout` | seconds to wait for any request: pages, Bing and Google (default 30) |
| `min_words` | fewer words than this in the raw HTML gives a `shell` finding (default 50) |
| `user_agent` | the User-Agent sent to your sites |
| `url_list` | the hand-kept Bing URL list used by `list sync` |
| `env_file`, `credentials`, `data_dir` | where secrets and history live |
| `property` | override the Search Console property |
| `import_dirs` | the folders `import` looks in for an export, when you give no path (default `~/Downloads` and the config folder) |
| `[sites."example.com"]` | per site: `sitemaps` (a list of URLs), `pages`, `api`, `notes` |

## Who is it for?

Someone with a handful of sites who wants to see, page by page, how Google and
Bing treat them, without opening two web consoles every week. It is meant for
sites you own, and it is tested on Linux only.

It reads the raw HTML and does not run JavaScript, and it audits only the pages
in your sitemaps.

## License

MIT License. See [LICENSE](https://codeberg.org/piotrkrzysztof/indexwatch/src/branch/master/LICENSE) for details.

---

<div align="center">

To the only God, be honour and glory for ever and ever.

</div>
