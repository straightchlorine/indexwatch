"""Tests for the connect commands, doctor, the Search Console property per site and writes.log.
No network, no real keys, no real Google modules."""

import http.client
import io
import json
import os
import stat
import sys
import types
import urllib.error
from pathlib import Path

import pytest
from test_cli import (  # noqa: F401  (fixtures and helpers of the main test file)
    D0,
    FakeBing,
    FakeResp,
    World,
    conf,
    db,
    sub_args,
    submit_setup,
    sync,
)
from test_cli import run_sync as run_list_sync

from indexwatch import cli, connect, store

KEY = "bing-secret-0123456789"
TOKEN_SECRET = "refresh-secret-abcdef"
PEM = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC-secret-private-body"
READ, WRITE = connect.READ, connect.WRITE


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """An empty home: config dir and data dir that do not exist yet, no keys, no network."""
    for d in (cli.FAILS, cli.DEAD, cli.SKIPPED, cli.CFG):
        d.clear()
    cli._KEY = ""
    for k in ("BING_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("INDEXWATCH_CONFIG", str(tmp_path / "conf" / "config.toml"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        cli.urllib.request,
        "urlopen",
        lambda *a, **k: pytest.fail("no network in this test"),
    )
    cli.load_config()
    return tmp_path


def conf_dir():
    return cli.CFG["path"].parent


def data_dir():
    return Path(cli.CFG["data_dir"])


def run(monkeypatch, capsys, *argv, stdin=None):
    monkeypatch.setattr(sys, "argv", ["indexwatch", *argv])
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    with pytest.raises(SystemExit) as e:
        cli.main()
    cap = capsys.readouterr()
    return e.value.code, cap.out, cap.err


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# ---------------------------------------------------------------- the property of a URL
PROPS = [
    "sc-domain:example.com",
    "sc-domain:docs.example.com",
    "https://example.com/",
    "https://example.com/blog/",
    "http://old.example.com/",
]


@pytest.mark.parametrize(
    "url, props, want",
    [
        ("https://example.com/blog/post", PROPS, "https://example.com/blog/"),  # longest
        (
            "https://example.com/about",
            PROPS,
            "https://example.com/",
        ),  # prefix beats domain
        ("https://example.com/blogger", PROPS, "https://example.com/"),
        ("https://docs.example.com/a", PROPS, "sc-domain:docs.example.com"),  # nearest
        ("https://api.example.com/a", PROPS, "sc-domain:example.com"),  # a parent
        ("https://a.b.example.com/", PROPS, "sc-domain:example.com"),
        ("https://notexample.com/", PROPS, None),  # not a subdomain
        ("https://other.org/", PROPS, None),
        ("http://example.com/", PROPS, "sc-domain:example.com"),  # http is not https
        ("http://old.example.com/a", PROPS, "http://old.example.com/"),
        ("https://old.example.com/a", PROPS, "sc-domain:example.com"),
        ("https://EXAMPLE.com/blog/x", PROPS, "https://example.com/blog/"),
        ("https://example.com", PROPS, "https://example.com/"),  # no path
        ("https://example.com/a", ["http://example.com/"], None),
        ("http://example.com/a", ["https://example.com/"], None),
        ("https://example.com/", [], None),
    ],
)
def test_property_for(url, props, want):
    assert cli.property_for(url, props) == want


def test_the_config_property_covers_everything():
    cli.CFG["property"] = "sc-domain:x.dev"
    assert cli.property_of("https://other.org/", PROPS) == "sc-domain:x.dev"


def entries(*pairs):
    return [{"siteUrl": s, "permissionLevel": lv} for s, lv in pairs]


class Svc:
    """A fake Search Console service: sites, sitemaps and a record of the calls."""

    def __init__(self, ent, maps=None):
        self.ent, self.maps, self.calls = ent, maps or {}, []

    def req(self, name, fn):
        self.calls.append(name)
        return types.SimpleNamespace(execute=fn)

    def sites(self):
        return types.SimpleNamespace(
            list=lambda: self.req("sites", lambda: {"siteEntry": self.ent})
        )

    def sitemaps(self):
        return types.SimpleNamespace(
            list=lambda siteUrl: self.req(
                "sitemaps " + siteUrl,
                lambda: {"sitemap": [{"path": p} for p in self.maps.get(siteUrl, [])]},
            ),
            submit=lambda siteUrl, feedpath: self.req(
                f"submit {siteUrl} {feedpath}", lambda: {}
            ),
        )


def test_unverified_properties_are_ignored_and_the_config_property_wins():
    svc = Svc(
        entries(
            ("sc-domain:a.dev", "siteOwner"), ("https://b.dev/", "siteUnverifiedUser")
        )
    )
    assert cli.gsc_props(svc) == ["sc-domain:a.dev"]
    cli.CFG["property"] = "sc-domain:z.dev"
    assert cli.gsc_props(Svc([])) == ["sc-domain:z.dev"]


def test_discovery_finds_properties_without_a_sitemap(monkeypatch):
    svc = Svc(
        entries(
            ("sc-domain:a.dev", "siteOwner"),
            ("https://b.dev/", "siteFullUser"),
            ("https://c.dev/", "siteRestrictedUser"),
            ("https://hidden.dev/", "siteUnverifiedUser"),
        ),
        {"https://c.dev/": ["https://cdn.c.dev/s.xml"]},
    )
    monkeypatch.setattr(cli, "gsc", lambda write=False: svc)
    assert cli.google_hosts() == [
        "https://a.dev/",
        "https://b.dev/",
        "https://c.dev/",
        "https://cdn.c.dev/",
    ]


# ---------------------------------------------------------------- sync with two properties
def engines_on(monkeypatch):
    monkeypatch.setattr(cli, "bing_connected", lambda: True)
    monkeypatch.setattr(cli, "google_connected", lambda: True)


def two_property_service(w, entries_):
    """The World's service plus sites(), recording every call by property."""
    inner, seen = w.service(), {"query": [], "maps": [], "inspect": []}
    svc = Svc(entries_)

    def query(siteUrl, body):
        seen["query"].append(siteUrl)
        return inner.searchanalytics().query(siteUrl=siteUrl, body=body)

    def inspect(body):
        seen["inspect"].append((body["siteUrl"], body["inspectionUrl"]))
        return inner.urlInspection().index().inspect(body)

    def maps_list(siteUrl):
        seen["maps"].append(siteUrl)
        return inner.sitemaps().list(siteUrl=siteUrl)

    svc.searchanalytics = lambda: types.SimpleNamespace(query=query)
    svc.urlInspection = lambda: types.SimpleNamespace(
        index=lambda: types.SimpleNamespace(inspect=inspect)
    )
    svc.sitemaps = lambda: types.SimpleNamespace(list=maps_list)
    return svc, seen


def test_sync_reads_traffic_once_per_property_and_budgets_each(
    cfg, monkeypatch, capsys, tmp_path, today
):
    cfg(f'data_dir = "{tmp_path / "data"}"\ninspect_budget = 3\n')  # no 'property'
    engines_on(monkeypatch)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    svc, seen = two_property_service(
        w, entries(("sc-domain:a.dev", "siteFullUser"), ("sc-domain:b.dev", "siteOwner"))
    )
    monkeypatch.setattr(cli, "gsc", lambda write=False: svc)
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["errors"] == []
    # two queries per property (by page, by date), not per host or per page
    assert sorted(seen["query"]) == ["sc-domain:a.dev"] * 2 + ["sc-domain:b.dev"] * 2
    # the budget of 3 is per property: both properties inspected their 3 pages
    by = {}
    for site, url in seen["inspect"]:
        by.setdefault(site, []).append(url)
    assert {k: len(v) for k, v in by.items()} == {
        "sc-domain:a.dev": 3,
        "sc-domain:b.dev": 3,
    }
    assert all(u.startswith("https://a.dev/") for u in by["sc-domain:a.dev"])
    g = {s["host"]: s["google"] for s in doc["sites"]}
    assert g["a.dev"]["property"] == "sc-domain:a.dev"
    assert g["b.dev"]["property"] == "sc-domain:b.dev"
    assert g["a.dev"]["inspected"] == g["b.dev"]["inspected"] == 3


def test_what_one_property_used_today_does_not_cost_another(
    cfg, monkeypatch, capsys, tmp_path, today
):
    cfg(f'data_dir = "{tmp_path / "data"}"\ninspect_budget = 3\n')
    engines_on(monkeypatch)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    svc, seen = two_property_service(
        w, entries(("sc-domain:a.dev", "siteFullUser"), ("sc-domain:b.dev", "siteOwner"))
    )
    monkeypatch.setattr(cli, "gsc", lambda write=False: svc)
    sync(monkeypatch, capsys, "a.dev")
    seen["inspect"].clear()
    code, doc, _ = sync(monkeypatch, capsys, "b.dev")
    assert code == 0 and len(seen["inspect"]) == 3
    assert {s for s, _ in seen["inspect"]} == {"sc-domain:b.dev"}


def test_a_site_without_a_property_is_not_in_search_console(
    cfg, monkeypatch, capsys, tmp_path, today
):
    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    engines_on(monkeypatch)
    w = World(monkeypatch, hosts=("a.dev", "c.dev"))
    svc, seen = two_property_service(w, entries(("sc-domain:a.dev", "siteFullUser")))
    monkeypatch.setattr(cli, "gsc", lambda write=False: svc)
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["errors"] == []  # not an error
    g = {s["host"]: s["google"] for s in doc["sites"]}
    assert g["c.dev"] == {"known": False, "property": None}
    assert g["a.dev"]["known"] is True
    assert all(u.startswith("https://a.dev/") for _, u in seen["inspect"])
    data = db(tmp_path, "SELECT data FROM site WHERE host='c.dev'")[0]["data"]
    assert json.loads(data)["google"]["property"] is None


# ---------------------------------------------------------------- writing private files
def test_private_files_have_mode_0600_from_the_start_and_the_directory_0700(
    tmp_path, monkeypatch
):
    old = os.umask(0)  # a mode that holds under umask 0 was asked for, not inherited
    try:
        seen = []
        real = os.replace

        def spy(src, dst):  # the file as it is before it gets its name
            seen.append(mode(src))
            real(src, dst)

        monkeypatch.setattr(os, "replace", spy)
        target = tmp_path / "new" / "sub" / "secret.txt"
        connect.write_private(target, b"x")
        assert seen == [0o600] and mode(target) == 0o600
        assert mode(target.parent) == 0o700
        target.chmod(0o644)  # an old, wider file is replaced by a 0600 one
        connect.write_private(target, b"y")
        assert target.read_bytes() == b"y" and mode(target) == 0o600
        assert [p.name for p in target.parent.iterdir()] == ["secret.txt"]
    finally:
        os.umask(old)


def test_write_private_reports_a_failure_in_plain_words(tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(SystemExit) as e:
        connect.write_private(blocker / "x", b"y")
    assert e.value.code == 2 and "cannot write" in capsys.readouterr().err


# ---------------------------------------------------------------- connect bing
def bing_urlopen(monkeypatch, sites, calls=None):
    def uo(req, timeout=None):
        if calls is not None:
            calls.append(req.full_url)
        assert req.full_url.startswith(cli.BING)
        return FakeResp(req.full_url, [], json.dumps({"d": sites}).encode())

    monkeypatch.setattr(cli.urllib.request, "urlopen", uo)


def bing_rejects(monkeypatch, status=400):
    def uo(req, timeout=None):
        body = json.dumps({"Message": f"InvalidApiKey {req.full_url}"}).encode()
        raise urllib.error.HTTPError(
            req.full_url, status, "x", http.client.HTTPMessage(), io.BytesIO(body)
        )

    monkeypatch.setattr(cli.urllib.request, "urlopen", uo)


SITES = [
    {"Url": "https://a.dev/", "IsVerified": True},
    {"Url": "https://b.dev/", "IsVerified": True},
    {"Url": "https://c.dev/", "IsVerified": False},
]


def test_connect_bing_asks_verifies_and_stores(monkeypatch, capsys):
    bing_urlopen(monkeypatch, SITES)
    asked = []
    monkeypatch.setattr(
        connect.getpass, "getpass", lambda prompt="": asked.append(prompt) or KEY
    )
    code, out, err = run(monkeypatch, capsys, "connect", "bing")
    assert code == 0 and len(asked) == 1
    env = conf_dir() / ".env"
    assert env.read_text() == f"BING_API_KEY={KEY}\n"
    assert mode(env) == 0o600 and mode(conf_dir()) == 0o700
    assert "https://www.bing.com/webmasters" in out and "API Access" in out
    assert "Verified sites (2)" in out and "https://a.dev/" in out
    assert "Not verified yet (1)" in out and "https://c.dev/" in out
    assert "Import from Google Search Console" in out
    assert KEY not in out + err and "InvalidApiKey" not in out


def test_connect_bing_key_stdin_and_json(monkeypatch, capsys):
    bing_urlopen(monkeypatch, SITES)
    monkeypatch.setattr(
        connect.getpass, "getpass", lambda *a: pytest.fail("must not ask")
    )
    code, out, err = run(
        monkeypatch, capsys, "connect", "bing", "--key-stdin", "--json", stdin=KEY + "\n"
    )
    doc = json.loads(out)
    assert code == 0 and doc["exit"] == 0 and doc["command"] == "connect bing"
    assert doc["verified"] == ["https://a.dev/", "https://b.dev/"]
    assert doc["unverified"] == ["https://c.dev/"]
    assert KEY not in out + err and KEY in (conf_dir() / ".env").read_text()


def test_connect_bing_rejected_key_stores_nothing(monkeypatch, capsys):
    bing_rejects(monkeypatch)
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: KEY)
    code, out, err = run(monkeypatch, capsys, "connect", "bing", "--json")
    doc = json.loads(out)
    assert code == 2 and doc["exit"] == 2 and "did not accept" in err
    assert not conf_dir().exists()  # not even the directory
    for text in (out, err, json.dumps(doc)):
        assert KEY not in text


def test_a_rejected_key_never_appears_in_an_exception_text(monkeypatch):
    bing_rejects(monkeypatch)
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: KEY)
    a = types.SimpleNamespace(key_stdin=False, replace=False, json=False)
    with pytest.raises(SystemExit) as e:
        connect.cmd_connect_bing(a)
    assert e.value.code == 2 and KEY not in e.value.text
    assert cli.redact(f"x {KEY} y") == "x *** y"


def test_connect_bing_network_failure_stores_nothing_exit_3(monkeypatch, capsys):
    def boom(req, timeout=None):
        raise urllib.error.URLError(f"cannot reach {req.full_url}")

    monkeypatch.setattr(cli.urllib.request, "urlopen", boom)
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: KEY)
    code, out, err = run(monkeypatch, capsys, "connect", "bing")
    assert code == 3 and not conf_dir().exists() and KEY not in out + err


def test_connect_bing_working_key_stops_unless_replace(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", KEY)
    bing_urlopen(monkeypatch, SITES)
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: pytest.fail("no ask"))
    code, out, err = run(monkeypatch, capsys, "connect", "bing")
    assert code == 0 and "already connected" in out and "--replace" in out
    assert KEY not in out + err and not conf_dir().exists()
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: "other-key-999")
    code, out, err = run(monkeypatch, capsys, "connect", "bing", "--replace")
    assert code == 0 and "other-key-999" in (conf_dir() / ".env").read_text()
    assert "other-key-999" not in out + err


def test_connect_bing_keeps_other_lines_and_replaces_the_old_key(monkeypatch, capsys):
    conf_dir().mkdir(parents=True)
    (conf_dir() / ".env").write_text("OTHER=1\nBING_API_KEY=old\n")
    monkeypatch.setattr(cli, "bing", lambda *a, **k: (200, SITES))
    code, _, _ = run(
        monkeypatch,
        capsys,
        "connect",
        "bing",
        "--key-stdin",
        "--replace",
        stdin="new-key\n",
    )
    assert code == 0
    assert (conf_dir() / ".env").read_text() == "OTHER=1\nBING_API_KEY=new-key\n"


def test_connect_bing_rejected_existing_key_asks_for_a_new_one(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", "stale")
    answers = iter([(400, "bad"), (200, SITES)])
    monkeypatch.setattr(cli, "bing", lambda *a, **k: next(answers))
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: "fresh-key")
    code, out, _ = run(monkeypatch, capsys, "connect", "bing")
    assert code == 0 and "not accepted" in out
    assert "fresh-key" in (conf_dir() / ".env").read_text()


# ---------------------------------------------------------------- fake Google modules
class Creds:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def fake_google(monkeypatch, svc=None, flow_creds=None):
    """The Google modules as fakes; returns a record of what was asked of them."""
    rec = types.SimpleNamespace(
        sa=[], sa_info=[], user=[], built=[], flow=[], refreshed=[], user_creds=None
    )
    mods = {}
    for name in (
        "google",
        "google.auth",
        "google.auth.transport",
        "google.auth.transport.requests",
        "google.oauth2",
        "google.oauth2.service_account",
        "google.oauth2.credentials",
        "googleapiclient",
        "googleapiclient.discovery",
        "google_auth_oauthlib",
        "google_auth_oauthlib.flow",
    ):
        mods[name] = types.ModuleType(name)
        monkeypatch.setitem(sys.modules, name, mods[name])

    def from_sa(path, scopes):
        rec.sa.append((str(path), scopes))
        return Creds(kind="service_account", path=str(path), scopes=scopes)

    def from_user(path, scopes=None):
        rec.user.append(str(path))
        info = json.loads(Path(path).read_text())
        creds = rec.user_creds or Creds(
            token=info.get("token"), expired=False, scopes=info.get("scopes")
        )
        creds.kind = "user"
        return creds

    def from_sa_info(info, scopes):
        rec.sa_info.append((info["client_email"], scopes))
        return Creds(kind="service_account", info=info, scopes=scopes)

    mods["google.oauth2.service_account"].Credentials = types.SimpleNamespace(
        from_service_account_file=from_sa, from_service_account_info=from_sa_info
    )
    mods["google.oauth2.credentials"].Credentials = types.SimpleNamespace(
        from_authorized_user_file=from_user
    )
    mods["google.auth.transport.requests"].Request = lambda: "request"

    def build(name, version, credentials=None, cache_discovery=True):
        rec.built.append(credentials)
        return svc

    mods["googleapiclient.discovery"].build = build

    class Flow:
        def __init__(self, path, scopes):
            rec.flow.append({"path": str(path), "scopes": scopes})

        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            return cls(path, scopes)

        def authorization_url(self, **kw):
            return "https://accounts.example/auth?x=1", "state"

        def run_local_server(self, **kw):
            self.authorization_url()
            rec.flow[-1].update(kw)
            return flow_creds

    mods["google_auth_oauthlib.flow"].InstalledAppFlow = Flow
    return rec


def sa_key(path, email="robot@proj.iam.gserviceaccount.com"):
    path.write_text(
        json.dumps(
            {
                "type": "service_account",
                "client_email": email,
                "private_key": f"-----BEGIN PRIVATE KEY-----\n{PEM}\n-----END PRIVATE KEY-----\n",
            }
        )
    )
    return path


class FlowCreds:
    def __init__(self, scopes):
        self.scopes = scopes

    def to_json(self):
        return json.dumps(
            {"token": "access-1", "refresh_token": TOKEN_SECRET, "scopes": self.scopes}
        )


# ---------------------------------------------------------------- connect google, service account
def test_connect_google_service_account_stores_and_lists_properties(
    monkeypatch, capsys, tmp_path
):
    svc = Svc(
        entries(
            ("sc-domain:a.dev", "siteFullUser"),
            ("https://b.dev/", "siteRestrictedUser"),
            ("https://hidden.dev/", "siteUnverifiedUser"),
        )
    )
    rec = fake_google(monkeypatch, svc)
    key = sa_key(tmp_path / "downloaded.json")
    code, out, err = run(
        monkeypatch, capsys, "connect", "google", "--key-file", str(key)
    )
    stored = conf_dir() / "credentials.json"
    assert code == 0 and stored.read_bytes() == key.read_bytes()
    assert mode(stored) == 0o600 and mode(conf_dir()) == 0o700
    assert rec.sa_info == [("robot@proj.iam.gserviceaccount.com", [READ])]
    assert "They see 2 properties" in out and "sc-domain:a.dev  (full)" in out
    assert "https://b.dev/  (restricted)" in out and "hidden.dev" not in out
    assert "robot@proj.iam.gserviceaccount.com" in out  # the address is not a secret
    assert PEM not in out + err and "BEGIN PRIVATE" not in out + err


def test_connect_google_asks_for_the_path(monkeypatch, capsys, tmp_path):
    fake_google(monkeypatch, Svc(entries(("sc-domain:a.dev", "siteOwner"))))
    key = sa_key(tmp_path / "k.json")
    monkeypatch.setattr("builtins.input", lambda *a: f'  "{key}"  ')
    code, out, _ = run(monkeypatch, capsys, "connect", "google")
    assert code == 0 and "Google Search Console API" in out
    assert (conf_dir() / "credentials.json").exists()


def test_a_service_account_that_sees_no_property_is_not_a_failure(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, Svc([]))
    key = sa_key(tmp_path / "k.json")
    code, out, err = run(
        monkeypatch, capsys, "connect", "google", "--key-file", str(key)
    )
    assert code == 0
    assert "cannot see any Search Console property" in out
    assert "robot@proj.iam.gserviceaccount.com" in out
    assert "Users and permissions" in out and "indexwatch doctor" in out
    assert (conf_dir() / "credentials.json").exists()  # the key is stored and valid


@pytest.mark.parametrize(
    "content, word",
    [
        (
            '{"type": "authorized_user", "refresh_token": "x"}',
            "not a service account key",
        ),
        ('{"installed": {"client_id": "x"}}', "--oauth"),
        ("not json at all", "cannot read"),
        ('{"type": "service_account"}', "not a service account key"),
    ],
)
def test_a_file_that_is_not_a_service_account_key(
    monkeypatch, capsys, tmp_path, content, word
):
    fake_google(monkeypatch, Svc([]))
    bad = tmp_path / "bad.json"
    bad.write_text(content)
    code, out, err = run(
        monkeypatch, capsys, "connect", "google", "--key-file", str(bad)
    )
    assert code == 2 and word in err
    assert not (conf_dir() / "credentials.json").exists()


def test_connect_google_missing_file_and_write_without_oauth(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, Svc([]))
    code, _, err = run(
        monkeypatch, capsys, "connect", "google", "--key-file", str(tmp_path / "no.json")
    )
    assert code == 2 and "cannot read" in err
    code, _, err = run(monkeypatch, capsys, "connect", "google", "--write")
    assert code == 2 and "--oauth" in err


def test_connect_google_api_disabled_says_so(monkeypatch, capsys, tmp_path):
    class Boom(Exception):
        resp = types.SimpleNamespace(status=403)
        content = (
            b'{"error": {"message": "Search Console API has not been used in project"}}'
        )

    svc = Svc([])
    svc.sites = lambda: types.SimpleNamespace(
        list=lambda: types.SimpleNamespace(
            execute=lambda: (_ for _ in ()).throw(Boom("x"))
        )
    )
    fake_google(monkeypatch, svc)
    key = sa_key(tmp_path / "k.json")
    code, _, err = run(monkeypatch, capsys, "connect", "google", "--key-file", str(key))
    assert code == 2 and "not enabled" in err and PEM not in err


# ---------------------------------------------------------------- connect google, OAuth
@pytest.mark.parametrize("write", [False, True])
def test_connect_google_oauth(monkeypatch, capsys, tmp_path, write):
    scopes = [WRITE] if write else [READ]
    rec = fake_google(
        monkeypatch, Svc(entries(("sc-domain:a.dev", "siteOwner"))), FlowCreds(scopes)
    )
    secrets = tmp_path / "client.json"
    secrets.write_text('{"installed": {"client_id": "id", "client_secret": "s"}}')
    argv = ["connect", "google", "--oauth", str(secrets)] + (
        ["--write"] if write else []
    )
    code, out, err = run(monkeypatch, capsys, *argv)
    token = conf_dir() / "google-token.json"
    assert code == 0 and mode(token) == 0o600 and mode(conf_dir()) == 0o700
    assert rec.flow[0]["scopes"] == scopes and rec.flow[0]["port"] == 0
    assert json.loads(token.read_text())["scopes"] == scopes
    assert ("read and write" if write else "read only") in out
    flat = " ".join(out.split())
    assert (
        "7 days" in flat and '"Testing" status' in flat and "A service account" in flat
    )
    assert TOKEN_SECRET not in out + err
    assert not (conf_dir() / "credentials.json").exists()


def test_oauth_needs_the_client_file_and_excludes_key_file(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, Svc([]))
    code, _, err = run(
        monkeypatch, capsys, "connect", "google", "--oauth", str(tmp_path / "no.json")
    )
    assert code == 2 and "not found" in err
    some = tmp_path / "c.json"
    some.write_text("{}")
    code, _, err = run(
        monkeypatch,
        capsys,
        "connect",
        "google",
        "--oauth",
        str(some),
        "--key-file",
        str(some),
    )
    assert code == 2 and "not both" in err


def test_the_oauth_library_has_what_connect_uses():
    """The lower bound in pyproject.toml holds only while this API exists (run with the lowest versions)."""
    import inspect

    from google_auth_oauthlib.flow import InstalledAppFlow

    assert (
        "scopes"
        in inspect.signature(InstalledAppFlow.from_client_secrets_file).parameters
    )
    params = inspect.signature(InstalledAppFlow.run_local_server).parameters
    assert "port" in params and "authorization_prompt_message" in params
    assert hasattr(InstalledAppFlow, "authorization_url")
    from google.oauth2.credentials import Credentials

    assert hasattr(Credentials, "from_authorized_user_file") and hasattr(
        Credentials, "to_json"
    )


# ---------------------------------------------------------------- how gsc() finds credentials
def test_credentials_are_looked_up_env_then_file_then_token(monkeypatch, tmp_path):
    rec = fake_google(monkeypatch, Svc([]))
    cli.load_config()
    env_key = sa_key(tmp_path / "env.json")
    file_key = (
        sa_key(conf_dir() / "credentials.json") if conf_dir().mkdir() is None else None
    )
    token = conf_dir() / "google-token.json"
    token.write_text(json.dumps({"token": "t", "scopes": [READ]}))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(env_key))
    assert cli.google_source() == ("environment", env_key) and cli.google_connected()
    cli.gsc()
    assert rec.sa[-1][0] == str(env_key) and not rec.user
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS")
    assert cli.google_source() == ("file", file_key)
    cli.gsc()
    assert rec.sa[-1][0] == str(file_key) and not rec.user
    file_key.unlink()
    assert cli.google_source() == ("token", token) and cli.google_connected()
    cli.gsc()
    assert rec.user == [str(token)] and len(rec.sa) == 2
    token.unlink()
    assert cli.google_source() is None and not cli.google_connected()


def test_an_expired_token_is_refreshed_and_written_back(monkeypatch):
    rec = fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    token = conf_dir() / "google-token.json"
    token.write_text(json.dumps({"token": "old", "scopes": [READ]}))
    token.chmod(0o644)

    class Expired(Creds):
        def refresh(self, request):
            self.token, self.expired = "new-access", False
            rec.refreshed.append(request)

        def to_json(self):
            return json.dumps(
                {
                    "token": self.token,
                    "refresh_token": TOKEN_SECRET,
                    "scopes": self.scopes,
                }
            )

    rec.user_creds = Expired(token="old", expired=True, scopes=[READ])
    cli.gsc()
    assert rec.refreshed == ["request"]
    assert json.loads(token.read_text())["token"] == "new-access"
    assert mode(token) == 0o600
    assert [p.name for p in conf_dir().iterdir()] == ["google-token.json"]
    rec.refreshed.clear()
    rec.user_creds = Creds(token="fine", expired=False, scopes=[READ])
    cli.gsc()
    assert rec.refreshed == []  # a valid token is not refreshed or rewritten


def test_a_revoked_token_asks_for_a_new_login(monkeypatch, capsys):
    rec = fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    (conf_dir() / "google-token.json").write_text(json.dumps({"scopes": [READ]}))

    class RefreshError(Exception):
        pass

    class Dead(Creds):
        def refresh(self, request):
            raise RefreshError(f"invalid_grant {TOKEN_SECRET}")

    rec.user_creds = Dead(token=None, expired=True, scopes=[READ])
    with pytest.raises(SystemExit) as e:
        cli.gsc()
    err = capsys.readouterr().err
    assert e.value.code == 2 and "connect google --oauth" in err and "7 days" in err
    assert TOKEN_SECRET not in err + e.value.text


def test_submit_apply_with_a_read_only_token_ends_with_a_message(monkeypatch, capsys):
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    (conf_dir() / "google-token.json").write_text(
        json.dumps({"token": "t", "scopes": [READ]})
    )
    monkeypatch.setattr(cli, "bing_connected", lambda: False)
    code, out, err = run(monkeypatch, capsys, "submit", "--apply", "--json")
    assert code == 2 and "can only read" in err and "--write" in err
    assert json.loads(out)["exit"] == 2
    code, _, err = run(monkeypatch, capsys, "submit", "--json")  # a dry run only reads
    assert "can only read" not in err


# ---------------------------------------------------------------- doctor
def fake_bing(monkeypatch, state="ok", sites=SITES, quota=7):
    def bing(method, body=None, tries=4, base=2.0, key=None, **params):
        if method == "GetUserSites":
            return (200, sites) if state == "ok" else (400, "InvalidApiKey")
        assert method == "GetUrlSubmissionQuota"
        return 200, {"DailyQuota": quota, "MonthlyQuota": 100}

    monkeypatch.setattr(cli, "bing", bing)
    monkeypatch.setattr(cli, "sitemaps_of", lambda site: [site + "sitemap.xml"])


def test_doctor_with_nothing_set_up(monkeypatch, capsys):
    code, out, err = run(monkeypatch, capsys, "doctor")
    assert code == 0 and err == ""
    assert "missing  bing" in out and "indexwatch connect bing" in out
    assert "missing  google" in out and "indexwatch connect google" in out
    assert "none, the defaults are used" in out and "no snapshot yet" in out
    assert out.strip().splitlines()[-1].startswith("next: run indexwatch connect bing")
    assert not data_dir().exists() and not conf_dir().exists()  # it never writes
    code, out, _ = run(monkeypatch, capsys, "doctor", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["exit"] == 0 and doc["bing"]["state"] == "missing"
    assert doc["google"]["state"] == "missing" and doc["sites"] == []


def test_doctor_bing_only(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", KEY)
    fake_bing(monkeypatch)
    code, out, err = run(monkeypatch, capsys, "doctor")
    assert code == 0 and KEY not in out + err
    assert "key accepted, 2 verified sites, 1 not verified" in out
    assert "URL submissions left today for a.dev: 7" in out
    assert "missing  google" in out
    assert "a.dev  Bing: yes  Search Console: -  sitemap: found  tracked: yes" in out
    assert "next: run indexwatch sync" in out


def test_doctor_google_only_and_no_property(monkeypatch, capsys, tmp_path):
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")
    code, out, _ = run(monkeypatch, capsys, "doctor")
    assert code == 0  # nothing configured is broken
    assert (
        "works, but sees no property" in out
        and "robot@proj.iam.gserviceaccount.com" in out
    )
    assert "missing  bing" in out
    assert "next: add robot@proj.iam.gserviceaccount.com as a user" in out


def test_doctor_both_working(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("BING_API_KEY", KEY)
    fake_bing(monkeypatch)
    fake_google(
        monkeypatch,
        Svc(
            entries(
                ("sc-domain:a.dev", "siteFullUser"),
                ("https://z.dev/", "siteRestrictedUser"),
            ),
            {"sc-domain:a.dev": ["https://a.dev/s.xml"]},
        ),
    )
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")
    conn = store.open_db(data_dir())
    snap, _ = store.open_snapshot(conn, "2026-11-14T09:30:00Z")
    store.finish_snapshot(conn, snap, "2026-11-14T09:31:00Z")
    conn.close()
    code, out, err = run(monkeypatch, capsys, "doctor")
    assert code == 0 and KEY not in out + err and PEM not in out + err
    assert "1 snapshot, the last one finished 2026-11-14 09:31 UTC" in out
    assert "sees 2 properties:\n" in out and "sc-domain:a.dev (full)\n" in out
    assert "https://z.dev/ (restricted)\n" in out
    assert "writing (indexwatch submit --apply) is possible" in out
    assert (
        "a.dev  Bing: yes  Search Console: sc-domain:a.dev  sitemap: found  tracked: yes"
        in out
    )
    assert "b.dev  Bing: yes  Search Console: none" in out
    assert "z.dev  Bing: no  Search Console: https://z.dev/" in out
    assert (
        out.strip().splitlines()[-1]
        == "next: add b.dev as a property in Search Console, with robot@proj.iam.gserviceaccount.com as a user"
    )
    code, out, _ = run(monkeypatch, capsys, "doctor", "--json")
    doc = json.loads(out)
    assert doc["data"]["snapshots"] == 1 and doc["bing"]["quota"]["daily"] == 7
    assert [s["host"] for s in doc["sites"]] == ["a.dev", "b.dev", "z.dev"]
    assert doc["google"]["write"] is True and doc["next"].startswith("add b.dev")


def test_doctor_rejected_key_exits_1(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", KEY)
    fake_bing(monkeypatch, state="rejected")
    code, out, err = run(monkeypatch, capsys, "doctor")
    assert code == 1 and "problem  bing" in out and "is not accepted" in out
    assert (
        "next: unset BING_API_KEY, or put a working key in it" in out
        and KEY not in out + err
    )
    code, out, _ = run(monkeypatch, capsys, "doctor", "--json")
    assert code == 1 and json.loads(out)["bing"]["state"] == "rejected"


def test_doctor_unreadable_credentials_exit_1(monkeypatch, capsys):
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    (conf_dir() / "credentials.json").write_text("garbage")
    code, out, _ = run(monkeypatch, capsys, "doctor")
    assert code == 1 and "problem  google" in out and "cannot be read" in out


def test_doctor_network_failure_exits_3(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", KEY)

    def boom(req, timeout=None):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(cli.urllib.request, "urlopen", boom)
    code, out, err = run(monkeypatch, capsys, "doctor", "--json")
    assert code == 3 and json.loads(out)["exit"] == 3 and KEY not in out + err


# ---------------------------------------------------------------- writes.log
def log_lines():
    path = data_dir() / "writes.log"
    assert mode(path) == 0o600
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_bing_submit_apply_is_logged(monkeypatch):
    submit_setup(monkeypatch, FakeBing())
    monkeypatch.setenv("BING_API_KEY", KEY)
    a = sub_args(cmd="bing", sub="submit", apply=True, urls=False, reserve=5)
    cli.cmd_bing_submit(a)
    lines = log_lines()
    assert lines and all(x["command"] == "bing submit" for x in lines)
    assert all(set(x) == {"time", "command", "target", "result"} for x in lines)
    assert (
        lines[0]["time"].endswith("Z")
        and "SubmitFeed https://a.dev/" in lines[0]["target"]
    )
    assert (
        lines[0]["result"] == "submitted"
        and KEY not in (data_dir() / "writes.log").read_text()
    )


def test_a_dry_run_writes_no_log(monkeypatch):
    submit_setup(monkeypatch, FakeBing())
    cli.cmd_bing_submit(sub_args(cmd="bing", sub="submit", urls=False, reserve=5))
    assert not (data_dir() / "writes.log").exists()


def test_submit_apply_logs_bing_and_google(monkeypatch):
    engines_on(monkeypatch)
    submit_setup(monkeypatch, FakeBing())
    svc = Svc(
        entries(("sc-domain:a.dev", "siteFullUser"), ("sc-domain:b.dev", "siteFullUser"))
    )
    monkeypatch.setattr(cli, "gsc", lambda write=False: svc)
    monkeypatch.setattr(cli, "google_hosts", lambda: [])
    cli.cmd_submit(sub_args(apply=True, bing_only=False))
    lines = log_lines()
    assert {x["command"] for x in lines} == {"submit"}
    targets = [x["target"] for x in lines]
    assert any(t.startswith("bing SubmitFeed") for t in targets)
    assert "google sc-domain:a.dev https://a.dev/sitemap.xml" in targets
    assert "submit sc-domain:a.dev https://a.dev/sitemap.xml" in svc.calls
    assert all(x["result"] == "submitted" for x in lines)


def test_list_sync_apply_is_logged(monkeypatch, tmp_path):
    f = tmp_path / "list.txt"
    f.write_text("https://a.dev/old\n")
    run_list_sync(monkeypatch, f, ["https://a.dev/new"], apply=True)
    (line,) = log_lines()
    assert line["command"] == "list sync" and line["target"] == str(f)
    assert line["result"].startswith("written")
    f.write_text("https://a.dev/new\n")
    run_list_sync(monkeypatch, f, ["https://a.dev/new"], apply=True)  # nothing to write
    assert len(log_lines()) == 1


def test_the_log_survives_a_secret_in_the_result(monkeypatch):
    monkeypatch.setattr(cli, "_KEY", KEY)
    cli.log_write("submit", "x", f"HTTP 400 {KEY}")
    assert KEY not in (data_dir() / "writes.log").read_text()


# ---------------------------------------------------------------- words
def test_every_not_connected_message_names_the_commands(monkeypatch, capsys):
    for text in (cli.bing_how(), cli.google_how()):
        assert "indexwatch connect" in text.splitlines()[0]
        assert "To script it" in text.splitlines()[1]
    f = cli.not_connected_findings(["bing", "google"])
    assert "indexwatch connect bing" in f[0]["action"]
    assert "indexwatch connect google" in f[1]["action"]
    code, out, err = run(monkeypatch, capsys, "google", "perf")
    assert code == 2 and "indexwatch connect google" in err
    code, out, err = run(monkeypatch, capsys, "bing", "status")
    assert code == 2 and "indexwatch connect bing" in err


def test_help_lists_the_commands_in_the_users_order(monkeypatch, capsys):
    code, out, _ = run(monkeypatch, capsys, "--help")
    order = [
        "indexwatch check",
        "indexwatch connect bing",
        "indexwatch doctor",
        "indexwatch sync",
        "indexwatch changes",
        "indexwatch status",
        "indexwatch issues",
        "indexwatch sites",
        "indexwatch submit",
        "indexwatch bing status",
    ]
    out = out[out.index("a first session") :]
    at = [out.find(x) for x in order]
    assert min(at) >= 0 and at == sorted(at)


def test_perf_needs_a_site_when_the_account_has_several(monkeypatch, capsys):
    svc = Svc(
        entries(("sc-domain:a.dev", "siteOwner"), ("sc-domain:b.dev", "siteOwner"))
    )
    monkeypatch.setattr(cli, "gsc", lambda write=False: svc)
    code, _, err = run(monkeypatch, capsys, "google", "perf")
    assert code == 2 and "--site HOST" in err
    code, _, err = run(monkeypatch, capsys, "google", "perf", "--site", "c.dev")
    assert code == 2 and "not in Search Console" in err


# ---------------------------------------------------------------- the reviewed defects
def test_a_key_that_cannot_be_loaded_is_not_stored(monkeypatch, capsys, tmp_path):
    """Item 2: the working credentials file stays as it was."""
    fake_google(monkeypatch, Svc([]))

    def bad(info, scopes):
        raise ValueError("Could not deserialize key data")

    sys.modules[
        "google.oauth2.service_account"
    ].Credentials.from_service_account_info = bad
    conf_dir().mkdir(parents=True)
    stored = conf_dir() / "credentials.json"
    sa_key(stored, "old@proj.iam.gserviceaccount.com")
    before = stored.read_bytes()
    key = sa_key(tmp_path / "new.json", "new@proj.iam.gserviceaccount.com")
    code, _, err = run(monkeypatch, capsys, "connect", "google", "--key-file", str(key))
    assert code == 2 and "Nothing was stored" in err and "Traceback" not in err
    assert stored.read_bytes() == before and PEM not in err
    assert not list(conf_dir().glob("*.tmp"))


def test_doctor_finishes_when_the_google_check_raises(monkeypatch, capsys):
    """Item 3: a malformed key, a bad token or no network is one line, not an aborted report."""
    monkeypatch.setenv("BING_API_KEY", KEY)
    fake_bing(monkeypatch)
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")

    class TransportError(Exception):
        pass

    for exc, want, code in (
        (ValueError("Could not deserialize key data"), "problem  google", 1),
        (KeyError("refresh_token"), "problem  google", 1),
        (TransportError("no route"), "problem  google", 3),
    ):

        def boom(write=False, exc=exc):
            raise exc

        monkeypatch.setattr(cli, "gsc", boom)
        cli.FAILS.clear()
        got, out, err = run(monkeypatch, capsys, "doctor")
        assert got == code and want in out and "Traceback" not in err
        assert "ok       bing" in out and "sites (" in out and "\nnext: " in out
    assert "could not reach Google" in out


def test_doctor_finishes_when_the_bing_check_raises(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", KEY)

    def boom(*a, **k):
        raise RuntimeError("odd answer")

    monkeypatch.setattr(cli, "bing", boom)
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")
    code, out, err = run(monkeypatch, capsys, "doctor")
    assert code == 1 and "problem  bing" in out and "odd answer" in out
    assert "works, but sees no property" in out and "\nnext: " in out
    assert KEY not in out + err


def test_a_stale_bing_variable_is_named_by_connect_and_doctor(monkeypatch, capsys):
    """Item 6: the variable wins over the env file, so both commands say so."""
    monkeypatch.setenv("BING_API_KEY", "stale")

    def bing(method, body=None, tries=4, base=2.0, key=None, **params):
        if method == "GetUrlSubmissionQuota":
            return 200, {"DailyQuota": 7, "MonthlyQuota": 100}
        key = key or cli.find_bing_key()
        return (200, SITES) if key == "fresh-key" else (400, "bad")

    monkeypatch.setattr(cli, "bing", bing)
    monkeypatch.setattr(cli, "sitemaps_of", lambda site: [site + "sitemap.xml"])
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: "fresh-key")
    code, out, _ = run(monkeypatch, capsys, "connect", "bing")
    assert code == 0 and "BING_API_KEY is set in your environment" in out
    assert out.index("BING_API_KEY is set") < out.index("To get a Bing")
    assert "not in use yet" in out and "unset BING_API_KEY" in out
    code, out, _ = run(monkeypatch, capsys, "doctor")
    assert code == 1 and "key from the BING_API_KEY variable is not accepted" in out
    assert "unset it or put a working key in it" in out
    assert "next: unset BING_API_KEY, or put a working key in it" in out
    assert "--replace" not in out
    monkeypatch.delenv("BING_API_KEY")
    cli.FAILS.clear()
    code, out, _ = run(monkeypatch, capsys, "doctor")
    assert code == 0 and "key from the env file" in out


def test_oauth_url_goes_to_stderr_with_json(monkeypatch, capsys, tmp_path):
    """Item 7: stdout holds the one JSON document."""
    rec = fake_google(
        monkeypatch, Svc(entries(("sc-domain:a.dev", "siteOwner"))), FlowCreds([READ])
    )
    secrets = tmp_path / "client.json"
    secrets.write_text('{"installed": {"client_id": "id", "client_secret": "s"}}')
    code, out, err = run(
        monkeypatch, capsys, "connect", "google", "--oauth", str(secrets), "--json"
    )
    assert code == 0 and json.loads(out)["kind"] == "oauth"
    assert rec.flow[0]["authorization_prompt_message"] == ""
    assert "https://accounts.example/auth?x=1" in err


def test_an_unreadable_credentials_variable_is_a_setup_error(
    monkeypatch, capsys, tmp_path
):
    """Item 8: no silent fall back to another identity; the stored file is not touched."""
    rec = fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    stored = conf_dir() / "credentials.json"
    sa_key(stored)
    before = stored.read_bytes()
    missing = tmp_path / "typo.json"
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(missing))
    with pytest.raises(cli.Die) as e:
        cli.gsc()
    assert e.value.code == 2
    assert (
        "GOOGLE_APPLICATION_CREDENTIALS" in e.value.text and str(missing) in e.value.text
    )
    assert not rec.sa and not rec.user and stored.read_bytes() == before
    code, out, _ = run(monkeypatch, capsys, "doctor")
    assert code == 1 and "problem  google" in out and str(missing) in out
    assert "next: fix the Google credentials: GOOGLE_APPLICATION_CREDENTIALS" in out


def test_doctor_names_the_browser_login_not_a_service_account(monkeypatch, capsys):
    """Item 15: the next line says what is in use."""
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    (conf_dir() / "google-token.json").write_text(
        json.dumps({"token": "t", "scopes": [READ]})
    )
    code, out, _ = run(monkeypatch, capsys, "doctor")
    nxt = out.strip().splitlines()[-1]
    assert (
        nxt.startswith("next: add the browser login's account")
        and "service account" not in nxt
    )


def test_directories_made_for_secrets_are_private_with_their_parents(tmp_path):
    old = os.umask(0o022)
    try:
        deep = tmp_path / "one" / "two" / "conf"
        connect.write_private(deep / "x.json", b"{}")
        for d in (deep, deep.parent, deep.parent.parent):
            assert mode(d) == 0o700
        conn = store.open_db(tmp_path / "p" / "q" / "data")
        conn.close()
        assert mode(tmp_path / "p") == mode(tmp_path / "p" / "q") == 0o700
        cli.CFG["data_dir"] = tmp_path / "r" / "s" / "data"
        cli.log_write("x", "t", "ok")
        assert mode(tmp_path / "r") == mode(tmp_path / "r" / "s") == 0o700
    finally:
        os.umask(old)


def test_connect_google_help_says_once_only_for_the_service_account(capsys):
    with pytest.raises(SystemExit):
        sys.argv = ["indexwatch", "connect", "google", "--help"]
        cli.main()
    text = " ".join(capsys.readouterr().out.split())
    assert "a service account takes 15 to 25 minutes, once" in text
