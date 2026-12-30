<h1 align="center">indexwatch</h1>

<div align="center">

[Codeberg](https://codeberg.org/piotrkrzysztof/indexwatch) &middot; [GitHub](https://github.com/straightchlorine/indexwatch) &middot; [PyPI](https://pypi.org/project/indexwatch/)

Which of your pages Google and Bing have indexed, from the command line.

</div>

<p align="center">
  <img src="https://codeberg.org/piotrkrzysztof/indexwatch/raw/branch/master/docs/status.png"
       alt="Terminal: indexwatch status shows six sites with their pages indexed in Google and known to Bing, impressions, clicks and finding counts, then a table of the pages Google or Bing are missing, each with Google's reason."
       width="800">
</p>

<p align="center"><sub>Made-up sites in a history built for the screenshots. The layout and colours are the tool's own output.</sub></p>

`indexwatch` reads the sitemaps of your sites and shows, page by page, whether
Google has indexed the page and whether Bing knows it, what changed since the
last snapshot, and what is wrong with the page's HTML.

When Google leaves a page out, it says why, as far as that can be seen from your
side, and gives one fix. The history stays in a small SQLite database on your
machine.

## Features

- Checks a site without any account: status codes and redirects, noindex,
  canonicals, robots.txt, sitemap dates, icons, and pages with little text
  before JavaScript runs; with `--social`, also the Open Graph and Twitter card
  tags and whether each `og:image` loads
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
- Resubmits stale sitemaps to Bing and Google, or only the one you name with
  `submit --sitemap URL`, and submits URLs to Bing; these are dry runs until you
  add `--apply`, and every write is logged
- A terminal UI on the stored snapshots, which needs no network
- `--json` on every command but `ui`, and fixed exit codes, for scripts and cron

## In the terminal

`indexwatch ui` (or `indexwatch` alone) opens a terminal UI over the stored
snapshots: the sites, then the pages of a site, the changes and the issues.

<p align="center">
  <img src="https://codeberg.org/piotrkrzysztof/indexwatch/raw/branch/master/docs/tui-sites.png"
       alt="indexwatch ui, sites view: snapshot facts and key hints at the top, a framed table of six sites with Google indexed, Bing known, errors and warnings, impressions and the changes since the previous snapshot."
       width="800">
</p>
<p align="center">
  <img src="https://codeberg.org/piotrkrzysztof/indexwatch/raw/branch/master/docs/tui-pages.png"
       alt="indexwatch ui, pages view of docs.example.dev: each page with its Google state, Google crawl date, Bing state, Bing crawl date, impressions and findings; crawled, unknown and discovered pages stand out."
       width="800">
</p>

`indexwatch issues` groups the findings by site, each with its fix:

<p align="center">
  <img src="https://codeberg.org/piotrkrzysztof/indexwatch/raw/branch/master/docs/issues.png"
       alt="indexwatch issues for docs.example.dev: pages Google crawled or discovered but did not index, a URL unknown to Google, two h1 elements, a title over 60 characters and a short description, each with the page and a fix."
       width="800">
</p>

## Getting started

Python 3.11 or newer is required. For Google you need a service account that
your Search Console property lets in (`indexwatch connect google` walks you
through it, once). For Bing you need the API key from Bing Webmaster Tools
(Settings, API Access).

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

The first sync takes a while: Bing throttles its URL lookups and each Google
inspection takes a few seconds, so the progress line shows how much is left.
Later runs are quick, because values checked within the last day are kept. An
interrupted sync continues where it stopped.

Toward Google and Bing everything is read-only, except `submit --apply`,
`bing submit --apply` and `list sync --apply`.

`indexwatch --help` lists every command, the files it uses, the exit codes and
the environment variables.

`indexwatch triage -o FILE` writes every finding group of the latest snapshot
with a label (still in the live HTML, fixed since, new, not checked, or not about
the HTML) and a default decision. An AI agent can run that pass, read-only, from
`skills/indexwatch/SKILL.md` (a Claude Code skill: copy or link the folder into
`~/.claude/skills/`).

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

---

<div align="center">

To the only God, be honour and glory for ever and ever.

</div>
