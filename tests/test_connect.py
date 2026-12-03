"""Tests for the connect commands, the Search Console property per site and writes.log.
No network, no real keys, no real Google modules."""

import json
import os
import stat
import sys
import types
import urllib.error
import urllib.request

import pytest
from helpers import (
    BING_KEY,
    PEM,
    READ,
    SITEMAP_XML,
    SITES,
    WRITE,
    Creds,
    FakeBing,
    FakeResp,
    Svc,
    World,
    conf_dir,
    data_dir,
    db,
    entries,
    fake_google,
    http_error,
    latin1_env,
    run_cli,
    run_list_sync,
    sa_key,
    sitemap_published,
    stored_key,
    sub_args,
    submit_setup,
    sync_json,
)

from indexwatch import (
    bing_api,
    cli,
    config,
    connect,
    doctor,
    google_api,
    output,
    snapshots,
    store,
    submit,
)

pytestmark = pytest.mark.usefixtures("home")


TOKEN_SECRET = "refresh-secret-abcdef"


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
    assert google_api.property_for(url, props) == want


def test_the_config_property_covers_everything():
    config.CFG["property"] = "sc-domain:x.dev"
    assert google_api.property_of("https://other.org/", PROPS) == "sc-domain:x.dev"


def test_unverified_properties_are_ignored_and_the_config_property_wins():
    svc = Svc(
        entries(
            ("sc-domain:a.dev", "siteOwner"), ("https://b.dev/", "siteUnverifiedUser")
        )
    )
    assert google_api.gsc_props(svc) == ["sc-domain:a.dev"]
    config.CFG["property"] = "sc-domain:z.dev"
    assert google_api.gsc_props(Svc([])) == ["sc-domain:z.dev"]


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

    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)
    assert google_api.google_hosts() == [
        "https://a.dev/",
        "https://b.dev/",
        "https://c.dev/",
        "https://cdn.c.dev/",
    ]


# ---------------------------------------------------------------- sync with two properties
def engines_on(monkeypatch):
    monkeypatch.setattr(config, "bing_connected", lambda: True)
    monkeypatch.setattr(config, "google_connected", lambda: True)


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
    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)
    code, doc, _ = sync_json(monkeypatch, capsys)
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
    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)

    sync_json(monkeypatch, capsys, "a.dev")
    seen["inspect"].clear()

    code, doc, _ = sync_json(monkeypatch, capsys, "b.dev")
    assert code == 0 and len(seen["inspect"]) == 3
    assert {s for s, _ in seen["inspect"]} == {"sc-domain:b.dev"}


def test_a_site_without_a_property_is_not_in_search_console(
    cfg, monkeypatch, capsys, tmp_path, today
):
    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    engines_on(monkeypatch)

    w = World(monkeypatch, hosts=("a.dev", "c.dev"))
    svc, seen = two_property_service(w, entries(("sc-domain:a.dev", "siteFullUser")))
    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)

    code, doc, _ = sync_json(monkeypatch, capsys)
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
        config.write_private(target, b"x")
        assert seen == [0o600] and mode(target) == 0o600
        assert mode(target.parent) == 0o700

        target.chmod(0o644)  # an old, wider file is replaced by a 0600 one
        config.write_private(target, b"y")
        assert target.read_bytes() == b"y" and mode(target) == 0o600
        assert [p.name for p in target.parent.iterdir()] == ["secret.txt"]
    finally:
        os.umask(old)


def test_write_private_reports_a_failure_in_plain_words(tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(SystemExit) as e:
        config.write_private(blocker / "x", b"y")
    assert e.value.code == 2 and "cannot write" in capsys.readouterr().err


# ---------------------------------------------------------------- connect bing
def bing_urlopen(monkeypatch, sites, calls=None):
    def uo(req, timeout=None):
        if calls is not None:
            calls.append(req.full_url)
        assert req.full_url.startswith(bing_api.BING)
        return FakeResp(req.full_url, [], json.dumps({"d": sites}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", uo)


def bing_rejects(monkeypatch, status=400):
    def uo(req, timeout=None):
        body = json.dumps({"Message": f"InvalidApiKey {req.full_url}"}).encode()
        raise http_error(req.full_url, status, body=body)

    monkeypatch.setattr(urllib.request, "urlopen", uo)


def test_connect_bing_asks_verifies_and_stores(monkeypatch, capsys):
    bing_urlopen(monkeypatch, SITES)
    asked = []
    monkeypatch.setattr(
        connect.getpass, "getpass", lambda prompt="": asked.append(prompt) or BING_KEY
    )

    code, out, err = run_cli(monkeypatch, capsys, "connect", "bing")
    assert code == 0 and len(asked) == 1

    env = conf_dir() / ".env"
    assert env.read_text() == f"BING_API_KEY={BING_KEY}\n"
    assert mode(env) == 0o600 and mode(conf_dir()) == 0o700

    assert "https://www.bing.com/webmasters" in out and "API Access" in out
    assert "Verified sites (2)" in out and "https://a.dev/" in out
    assert "Not verified yet (1)" in out and "https://c.dev/" in out
    assert "import every site you have in Google Search Console" in out
    assert BING_KEY not in out + err and "InvalidApiKey" not in out


def test_connect_bing_key_stdin_and_json(monkeypatch, capsys):
    bing_urlopen(monkeypatch, SITES)
    monkeypatch.setattr(
        connect.getpass, "getpass", lambda *a: pytest.fail("must not ask")
    )

    code, out, err = run_cli(
        monkeypatch,
        capsys,
        "connect",
        "bing",
        "--key-stdin",
        "--json",
        stdin=BING_KEY + "\n",
    )
    doc = json.loads(out)
    assert code == 0 and doc["exit"] == 0 and doc["command"] == "connect bing"
    assert doc["verified"] == ["https://a.dev/", "https://b.dev/"]
    assert doc["unverified"] == ["https://c.dev/"]
    assert BING_KEY not in out + err and BING_KEY in (conf_dir() / ".env").read_text()


def test_connect_bing_rejected_key_stores_nothing(monkeypatch, capsys):
    bing_rejects(monkeypatch)
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: BING_KEY)

    code, out, err = run_cli(monkeypatch, capsys, "connect", "bing", "--json")
    doc = json.loads(out)
    assert code == 2 and doc["exit"] == 2 and "did not accept" in err
    assert not conf_dir().exists()  # not even the directory

    for text in (out, err, json.dumps(doc)):
        assert BING_KEY not in text


def test_a_rejected_key_never_appears_in_an_exception_text(monkeypatch):
    bing_rejects(monkeypatch)
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: BING_KEY)

    a = types.SimpleNamespace(key_stdin=False, replace=False, json=False)
    with pytest.raises(SystemExit) as e:
        connect.cmd_connect_bing(a)

    assert e.value.code == 2 and BING_KEY not in e.value.text
    assert output.redact(f"x {BING_KEY} y") == "x *** y"


def test_connect_bing_network_failure_stores_nothing_exit_3(monkeypatch, capsys):
    def boom(req, timeout=None):
        raise urllib.error.URLError(f"cannot reach {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: BING_KEY)

    code, out, err = run_cli(monkeypatch, capsys, "connect", "bing")
    assert code == 3 and not conf_dir().exists() and BING_KEY not in out + err


def test_connect_bing_working_key_stops_unless_replace(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    bing_urlopen(monkeypatch, SITES)
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: pytest.fail("no ask"))

    code, out, err = run_cli(monkeypatch, capsys, "connect", "bing")
    assert code == 0 and "already connected" in out and "--replace" in out
    assert BING_KEY not in out + err and not conf_dir().exists()

    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: "other-key-999")
    code, out, err = run_cli(monkeypatch, capsys, "connect", "bing", "--replace")
    assert code == 0 and "other-key-999" in (conf_dir() / ".env").read_text()
    assert "other-key-999" not in out + err


def test_connect_bing_keeps_other_lines_and_replaces_the_old_key(monkeypatch, capsys):
    conf_dir().mkdir(parents=True)
    (conf_dir() / ".env").write_text("OTHER=1\nBING_API_KEY=old\n")
    monkeypatch.setattr(bing_api, "bing", lambda *a, **k: (200, SITES))

    code, _, _ = run_cli(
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
    monkeypatch.setattr(bing_api, "bing", lambda *a, **k: next(answers))
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: "fresh-key")

    code, out, _ = run_cli(monkeypatch, capsys, "connect", "bing")
    assert code == 0 and "not accepted" in out
    assert "fresh-key" in (conf_dir() / ".env").read_text()


# ---------------------------------------------------------------- fake Google modules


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

    code, out, err = run_cli(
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

    code, out, _ = run_cli(monkeypatch, capsys, "connect", "google")
    assert code == 0 and "Google Search Console API" in out
    assert (conf_dir() / "credentials.json").exists()


def test_a_service_account_that_sees_no_property_is_not_a_failure(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, Svc([]))
    key = sa_key(tmp_path / "k.json")

    code, out, err = run_cli(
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

    code, out, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(bad)
    )
    assert code == 2 and word in err
    assert not (conf_dir() / "credentials.json").exists()


def test_connect_google_missing_file_and_write_without_oauth(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, Svc([]))

    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(tmp_path / "no.json")
    )
    assert code == 2 and "cannot read" in err

    code, _, err = run_cli(monkeypatch, capsys, "connect", "google", "--write")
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
    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(key)
    )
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
    code, out, err = run_cli(monkeypatch, capsys, *argv)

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

    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--oauth", str(tmp_path / "no.json")
    )
    assert code == 2 and "not found" in err

    some = tmp_path / "c.json"
    some.write_text("{}")
    code, _, err = run_cli(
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
    config.load_config()

    env_key = sa_key(tmp_path / "env.json")
    file_key = (
        sa_key(conf_dir() / "credentials.json") if conf_dir().mkdir() is None else None
    )
    token = conf_dir() / "google-token.json"
    token.write_text(json.dumps({"token": "t", "scopes": [READ]}))

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(env_key))
    assert (
        config.google_source() == ("environment", env_key) and config.google_connected()
    )
    google_api.gsc()
    assert rec.sa[-1][0] == str(env_key) and not rec.user

    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS")
    assert config.google_source() == ("file", file_key)
    google_api.gsc()
    assert rec.sa[-1][0] == str(file_key) and not rec.user

    file_key.unlink()
    assert config.google_source() == ("token", token) and config.google_connected()
    google_api.gsc()
    assert rec.user == [str(token)] and len(rec.sa) == 2

    token.unlink()
    assert config.google_source() is None and not config.google_connected()


def test_missing_google_libraries_stop_gsc_before_it_reads_the_key(
    monkeypatch, tmp_path, capsys, bare_env
):
    key = sa_key(tmp_path / "env.json")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))
    monkeypatch.setitem(sys.modules, "googleapiclient.discovery", None)
    with pytest.raises(output.Die):
        google_api.gsc()
    assert "Google is not connected" in capsys.readouterr().err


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
    google_api.gsc()
    assert rec.refreshed == ["request"]
    assert json.loads(token.read_text())["token"] == "new-access"
    assert mode(token) == 0o600
    assert [p.name for p in conf_dir().iterdir()] == ["google-token.json"]

    rec.refreshed.clear()
    rec.user_creds = Creds(token="fine", expired=False, scopes=[READ])
    google_api.gsc()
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
        google_api.gsc()

    err = capsys.readouterr().err
    assert e.value.code == 2 and "connect google --oauth" in err and "7 days" in err
    assert TOKEN_SECRET not in err + e.value.text


def test_submit_apply_with_a_read_only_token_ends_with_a_message(monkeypatch, capsys):
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    (conf_dir() / "google-token.json").write_text(
        json.dumps({"token": "t", "scopes": [READ]})
    )
    monkeypatch.setattr(config, "bing_connected", lambda: False)

    code, out, err = run_cli(monkeypatch, capsys, "submit", "--apply", "--json")
    assert code == 2 and "can only read" in err and "--write" in err
    assert json.loads(out)["exit"] == 2

    code, _, err = run_cli(
        monkeypatch, capsys, "submit", "--json"
    )  # a dry run only reads
    assert "can only read" not in err


# ---------------------------------------------------------------- doctor


# ---------------------------------------------------------------- writes.log
def log_lines():
    path = data_dir() / "writes.log"
    assert mode(path) == 0o600
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_bing_submit_apply_is_logged(monkeypatch):
    submit_setup(monkeypatch, FakeBing())
    monkeypatch.setenv("BING_API_KEY", BING_KEY)

    a = sub_args(cmd="bing", sub="submit", apply=True, urls=False, reserve=5)
    submit.cmd_bing_submit(a)

    lines = log_lines()
    assert lines and all(x["command"] == "bing submit" for x in lines)
    assert all(set(x) == {"time", "command", "target", "result"} for x in lines)
    assert (
        lines[0]["time"].endswith("Z")
        and "SubmitFeed https://a.dev/" in lines[0]["target"]
    )
    assert (
        lines[0]["result"] == "submitted"
        and BING_KEY not in (data_dir() / "writes.log").read_text()
    )


def test_a_dry_run_writes_no_log(monkeypatch):
    submit_setup(monkeypatch, FakeBing())
    submit.cmd_bing_submit(sub_args(cmd="bing", sub="submit", urls=False, reserve=5))
    assert not (data_dir() / "writes.log").exists()


def test_submit_apply_logs_bing_and_google(monkeypatch):
    engines_on(monkeypatch)
    submit_setup(monkeypatch, FakeBing())

    svc = Svc(
        entries(("sc-domain:a.dev", "siteFullUser"), ("sc-domain:b.dev", "siteFullUser"))
    )
    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)
    monkeypatch.setattr(google_api, "google_hosts", lambda: [])

    submit.cmd_submit(sub_args(apply=True, bing_only=False))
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
    monkeypatch.setattr(output, "KEY", BING_KEY)
    submit.log_write("submit", "x", f"HTTP 400 {BING_KEY}")
    assert BING_KEY not in (data_dir() / "writes.log").read_text()


# ---------------------------------------------------------------- words
def test_every_not_connected_message_names_the_commands(monkeypatch, capsys):
    for text in (config.bing_how(), config.google_how()):
        assert "indexwatch connect" in text.splitlines()[0]
        assert "To script it" in text.splitlines()[1]

    f = snapshots.not_connected_findings(["bing", "google"])
    assert "indexwatch connect bing" in f[0]["action"]
    assert "indexwatch connect google" in f[1]["action"]

    code, out, err = run_cli(monkeypatch, capsys, "google", "perf")
    assert code == 2 and "indexwatch connect google" in err
    code, out, err = run_cli(monkeypatch, capsys, "bing", "status")
    assert code == 2 and "indexwatch connect bing" in err


def test_help_lists_the_commands_in_the_users_order(monkeypatch, capsys):
    code, out, _ = run_cli(monkeypatch, capsys, "--help")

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

    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)
    code, _, err = run_cli(monkeypatch, capsys, "google", "perf")
    assert code == 2 and "--site HOST" in err

    code, _, err = run_cli(monkeypatch, capsys, "google", "perf", "--site", "c.dev")
    assert code == 2 and "not in Search Console" in err


# ---------------------------------------------------------------- connect: stored files and output on failure
def test_a_key_that_cannot_be_loaded_is_not_stored(monkeypatch, capsys, tmp_path):
    """The working credentials file stays as it was."""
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
    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(key)
    )
    assert code == 2 and "Nothing was stored" in err and "Traceback" not in err
    assert stored.read_bytes() == before and PEM not in err
    assert not list(conf_dir().glob("*.tmp"))


def test_a_library_error_that_quotes_the_private_key_is_redacted(
    monkeypatch, capsys, tmp_path
):
    key = sa_key(tmp_path / "k.json")
    private = json.loads(key.read_text())["private_key"]

    def refuse():
        raise RuntimeError(f"invalid credentials {private} end")

    svc = Svc([])
    svc.sites = lambda: types.SimpleNamespace(
        list=lambda: types.SimpleNamespace(execute=refuse)
    )

    fake_google(monkeypatch, svc)
    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(key)
    )
    assert code == 2 and "Google did not accept the credentials" in err
    assert "invalid credentials ***" in err
    assert PEM not in err and "BEGIN PRIVATE" not in err


def test_a_stale_bing_variable_is_named_by_connect_and_doctor(monkeypatch, capsys):
    """The variable wins over the env file, so both commands say so."""
    monkeypatch.setenv("BING_API_KEY", "stale")

    def bing(method, body=None, tries=4, base=2.0, key=None, **params):
        if method == "GetUrlSubmissionQuota":
            return 200, {"DailyQuota": 7, "MonthlyQuota": 100}
        key = key or config.find_bing_key()
        return (200, SITES) if key == "fresh-key" else (400, "bad")

    monkeypatch.setattr(bing_api, "bing", bing)
    sitemap_published(monkeypatch)
    monkeypatch.setattr(connect.getpass, "getpass", lambda *a: "fresh-key")

    code, out, _ = run_cli(monkeypatch, capsys, "connect", "bing")
    assert code == 0 and "BING_API_KEY is set in your environment" in out
    assert out.index("BING_API_KEY is set") < out.index("To get a Bing")
    assert "not in use yet" in out and "unset BING_API_KEY" in out

    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert code == 1 and "the key in BING_API_KEY is not accepted" in out
    assert "that variable is used before the stored key" in out
    assert "Next: unset BING_API_KEY, or put a working key in it" in out
    assert "--replace" not in out

    monkeypatch.delenv("BING_API_KEY")
    output.FAILS.clear()
    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert code == 0 and "Bing     connected" in out and "BING_API_KEY" not in out


def test_oauth_url_goes_to_stderr_with_json(monkeypatch, capsys, tmp_path):
    """Stdout holds the one JSON document."""
    rec = fake_google(
        monkeypatch, Svc(entries(("sc-domain:a.dev", "siteOwner"))), FlowCreds([READ])
    )

    secrets = tmp_path / "client.json"
    secrets.write_text('{"installed": {"client_id": "id", "client_secret": "s"}}')

    code, out, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--oauth", str(secrets), "--json"
    )
    assert code == 0 and json.loads(out)["kind"] == "oauth"
    assert rec.flow[0]["authorization_prompt_message"] == ""
    assert "https://accounts.example/auth?x=1" in err


def test_an_unreadable_credentials_variable_is_a_setup_error(
    monkeypatch, capsys, tmp_path
):
    """No silent fall back to another identity; the stored file is not touched."""
    rec = fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    stored = conf_dir() / "credentials.json"
    sa_key(stored)
    before = stored.read_bytes()

    missing = tmp_path / "typo.json"
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(missing))

    with pytest.raises(output.Die) as e:
        google_api.gsc()
    assert e.value.code == 2
    assert (
        "GOOGLE_APPLICATION_CREDENTIALS" in e.value.text and str(missing) in e.value.text
    )
    assert not rec.sa and not rec.user and stored.read_bytes() == before

    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert code == 1 and "Google   problem" in out and str(missing) in out
    assert "Next: fix the Google credentials: GOOGLE_APPLICATION_CREDENTIALS" in out


def test_directories_made_for_secrets_are_private_with_their_parents(tmp_path):
    old = os.umask(0o022)
    try:
        deep = tmp_path / "one" / "two" / "conf"
        config.write_private(deep / "x.json", b"{}")
        for d in (deep, deep.parent, deep.parent.parent):
            assert mode(d) == 0o700

        conn = store.open_db(tmp_path / "p" / "q" / "data")
        conn.close()
        assert mode(tmp_path / "p") == mode(tmp_path / "p" / "q") == 0o700

        config.CFG["data_dir"] = tmp_path / "r" / "s" / "data"
        submit.log_write("x", "t", "ok")
        assert mode(tmp_path / "r") == mode(tmp_path / "r" / "s") == 0o700
    finally:
        os.umask(old)


def test_connect_google_help_says_when_oauth_is_needed(capsys):
    with pytest.raises(SystemExit):
        sys.argv = ["indexwatch", "connect", "google", "--help"]
        cli.main()
    text = " ".join(capsys.readouterr().out.split())
    assert "needed when your organization blocks service account keys" in text
    assert "minutes" not in text


# ---------------------------------------------------------------- connect google: what is stored


def refusing_service():
    """A Search Console service that answers every sites().list() like a deleted service account."""
    svc = Svc([])
    svc.sites = lambda: types.SimpleNamespace(
        list=lambda: types.SimpleNamespace(
            execute=lambda: (_ for _ in ()).throw(ValueError("invalid_grant"))
        )
    )

    return svc


def test_a_key_google_rejects_leaves_the_stored_key_in_place(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, refusing_service())
    stored = stored_key()
    before = stored.read_bytes()

    new = sa_key(tmp_path / "new.json", "new@proj.iam.gserviceaccount.com")
    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(new)
    )
    assert code == 2 and "did not accept" in err and "Nothing was stored" in err
    assert f"still {stored}" in err
    assert stored.read_bytes() == before and not list(conf_dir().glob("*.tmp"))


def test_a_rejected_first_key_is_not_stored(monkeypatch, capsys, tmp_path):
    fake_google(monkeypatch, refusing_service())
    new = sa_key(tmp_path / "new.json")
    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(new)
    )
    assert code == 2 and "Nothing was stored" in err and "still" not in err
    assert not (conf_dir() / "credentials.json").exists()


def test_a_good_key_behind_a_network_failure_or_a_disabled_api_is_stored(
    monkeypatch, capsys, tmp_path
):
    """Only a rejection keeps the old file: the message says 'The credentials are stored' for these two."""
    svc = Svc([])
    svc.sites = lambda: types.SimpleNamespace(
        list=lambda: types.SimpleNamespace(
            execute=lambda: (_ for _ in ()).throw(TimeoutError("slow"))
        )
    )

    fake_google(monkeypatch, svc)
    stored_key()
    new = sa_key(tmp_path / "new.json", "new@proj.iam.gserviceaccount.com")

    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(new)
    )
    assert code == 3 and "The credentials are stored" in err
    assert "new@proj" in (conf_dir() / "credentials.json").read_text()


def test_a_login_google_rejects_leaves_the_stored_login_in_place(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, refusing_service(), flow_creds=FlowCreds([READ]))
    conf_dir().mkdir(parents=True)
    token = conf_dir() / "google-token.json"
    token.write_text('{"token": "old"}')

    secrets = tmp_path / "client.json"
    secrets.write_text("{}")
    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--oauth", str(secrets)
    )
    assert code == 2 and "Nothing was stored" in err and str(token) in err
    assert token.read_text() == '{"token": "old"}'


# ---------------------------------------------------------------- secret files and the env file
def test_a_symlinked_secret_is_written_through_the_link(tmp_path):
    real = tmp_path / "dotfiles" / "indexwatch.env"
    real.parent.mkdir()
    real.write_text("BING_API_KEY=old\n")
    real.chmod(0o644)

    link = tmp_path / "conf" / ".env"
    link.parent.mkdir()
    link.symlink_to(real)

    connect.put_env_key(link, "new")
    assert link.is_symlink() and real.read_text() == "BING_API_KEY=new\n"
    assert mode(real) == 0o600 and [p.name for p in real.parent.iterdir()] == [real.name]


def test_a_dangling_symlink_is_filled_in_at_its_target(tmp_path):
    link = tmp_path / "credentials.json"
    link.symlink_to(tmp_path / "vault" / "credentials.json")
    config.write_private(link, b"{}")
    assert (
        link.is_symlink()
        and (tmp_path / "vault" / "credentials.json").read_bytes() == b"{}"
    )


@pytest.mark.parametrize(
    "line",
    [
        "BING_API_KEY=k",
        "export BING_API_KEY=k",
        "export\tBING_API_KEY=k",
        "  export   BING_API_KEY = k  ",
        "BING_API_KEY = 'k' # note",
        'BING_API_KEY="k"',
    ],
)
def test_one_env_file_parser_reads_and_replaces_every_spelling(line):
    path = conf_dir() / ".env"
    conf_dir().mkdir(parents=True)
    path.write_text(f"OTHER=1\n{line}\n")

    assert config.find_bing_key() == "k"
    connect.put_env_key(path, "fresh")
    assert path.read_text() == "OTHER=1\nBING_API_KEY=fresh\n"
    assert config.find_bing_key() == "fresh"


def test_commented_and_longer_names_are_not_the_key():
    conf_dir().mkdir(parents=True)
    (conf_dir() / ".env").write_text("# BING_API_KEY=a\nBING_API_KEY_OLD=b\n")
    assert config.find_bing_key() == ""


def test_an_env_file_that_is_not_utf8_is_named_by_connect(monkeypatch, capsys):
    path = latin1_env()
    before = path.read_bytes()

    code, _, err = run_cli(
        monkeypatch, capsys, "connect", "bing", "--key-stdin", stdin=BING_KEY
    )
    assert code == 2 and str(path) in err and "not valid UTF-8" in err
    assert "Traceback" not in err and path.read_bytes() == before


def test_an_env_file_that_is_not_utf8_ends_a_command_with_exit_2(monkeypatch, capsys):
    path = latin1_env()
    code, out, err = run_cli(monkeypatch, capsys, "sync", "--json")
    assert code == 2 and str(path) in err and json.loads(out)["exit"] == 2


# ---------------------------------------------------------------- doctor and connect messages
def test_a_credentials_file_that_is_not_a_service_account_key_is_a_setup_error(
    monkeypatch, capsys
):
    rec = fake_google(monkeypatch, Svc([]))

    def malformed(path, scopes):
        raise ValueError("Service account info was not in the expected format")

    sys.modules[
        "google.oauth2.service_account"
    ].Credentials.from_service_account_file = malformed

    bad = conf_dir() / "adc.json"
    conf_dir().mkdir(parents=True)
    bad.write_text('{"type": "authorized_user"}')
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(bad))

    with pytest.raises(output.Die) as e:
        google_api.gsc()
    assert e.value.code == 2 and config.unreadable_key(bad) in e.value.text
    assert "indexwatch connect google" in e.value.text and not rec.built

    code, out, err = run_cli(monkeypatch, capsys, "google", "perf", "--json")
    assert code == 2 and json.loads(out)["exit"] == 2 and "cannot be read" in err


def test_a_stored_login_with_missing_fields_is_the_same_setup_error(monkeypatch):
    fake_google(monkeypatch, Svc([]))

    def malformed(path, scopes=None):
        raise ValueError("missing fields refresh_token")

    sys.modules[
        "google.oauth2.credentials"
    ].Credentials.from_authorized_user_file = malformed

    conf_dir().mkdir(parents=True)
    (conf_dir() / "google-token.json").write_text("{}")

    with pytest.raises(output.Die) as e:
        google_api.gsc()
    assert (
        e.value.code == 2 and "cannot be read as a service account key" in e.value.text
    )


def test_connect_bing_without_a_terminal_names_key_stdin(monkeypatch, capsys):
    monkeypatch.setattr(
        connect.getpass, "getpass", lambda *a: pytest.fail("must not ask")
    )
    code, out, err = run_cli(monkeypatch, capsys, "connect", "bing", "--json", stdin="")
    assert code == 2 and "--key-stdin" in err and json.loads(out)["exit"] == 2
    assert not (conf_dir() / ".env").exists()


def test_connect_google_without_an_answer_names_key_file(monkeypatch, capsys):
    fake_google(monkeypatch, Svc([]))
    code, _, err = run_cli(monkeypatch, capsys, "connect", "google", stdin="")
    assert code == 2 and "--key-file PATH" in err


@pytest.mark.parametrize(
    "declared, answers, want",
    [
        (["https://a.dev/s.xml"], {}, False),
        (
            ["https://a.dev/s.xml"],
            {"https://a.dev/s.xml": (200, "<h1>Not found</h1>")},
            False,
        ),
        (["https://a.dev/s.xml"], {"https://a.dev/s.xml": (200, SITEMAP_XML)}, True),
        (
            ["https://a.dev/s.xml"],
            {"https://a.dev/s.xml": (200, "<sitemapindex></sitemapindex>")},
            True,
        ),
        (
            ["https://a.dev/gone.xml", "https://a.dev/s.xml"],
            {"https://a.dev/s.xml": (200, SITEMAP_XML)},
            True,
        ),
        ([], {"https://a.dev/sitemap.xml": (200, "Not found, but friendly")}, False),
        ([], {"https://a.dev/sitemap.xml": (200, SITEMAP_XML)}, True),
        (
            ["https://a.dev/s.xml"],
            {
                "https://a.dev/s.xml": (
                    200,
                    '<sm:urlset xmlns:sm="http://www.sitemaps.org/schemas/sitemap/0.9"/>',
                )
            },
            True,
        ),
        ([], {}, False),
    ],
)
def test_a_sitemap_is_found_only_when_it_answers_with_a_sitemap(
    monkeypatch, declared, answers, want
):
    sitemap_published(monkeypatch, answers=answers, declared=declared)
    assert (doctor.sitemap_locs("https://a.dev/") is not None) is want


def test_the_stored_key_note_calls_a_broken_variable_a_problem(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, Svc(entries(("sc-domain:a.dev", "siteOwner"))))
    key = sa_key(tmp_path / "k.json")
    gone = tmp_path / "gone.json"
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(gone))

    code, out, _ = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(key)
    )
    assert code == 0 and f"{gone}, which is not a readable file" in out
    assert "cannot use this file until that is fixed" in out
    assert "is used before this file" not in out


def test_the_stored_key_note_names_a_working_variable(monkeypatch, capsys, tmp_path):
    fake_google(monkeypatch, Svc(entries(("sc-domain:a.dev", "siteOwner"))))
    key = sa_key(tmp_path / "k.json")
    other = sa_key(tmp_path / "other.json")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(other))
    _, out, _ = run_cli(monkeypatch, capsys, "connect", "google", "--key-file", str(key))
    assert f"GOOGLE_APPLICATION_CREDENTIALS is set to {other} and is used before" in out


def test_the_login_note_calls_a_broken_variable_a_problem(monkeypatch, capsys, tmp_path):
    fake_google(
        monkeypatch,
        Svc(entries(("sc-domain:a.dev", "siteOwner"))),
        flow_creds=FlowCreds([READ]),
    )

    secrets = tmp_path / "client.json"
    secrets.write_text("{}")

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "gone.json"))
    code, out, _ = run_cli(
        monkeypatch, capsys, "connect", "google", "--oauth", str(secrets)
    )
    assert code == 0 and "not a readable file" in out and "cannot use this login" in out


def test_the_google_messages_do_not_point_at_steps_that_are_not_on_screen(
    monkeypatch, capsys, tmp_path
):
    class Boom(Exception):
        resp = types.SimpleNamespace(status=403)
        content = b'{"error": {"message": "API has not been used in project"}}'

    svc = Svc([])
    svc.sites = lambda: types.SimpleNamespace(
        list=lambda: types.SimpleNamespace(
            execute=lambda: (_ for _ in ()).throw(Boom("x"))
        )
    )

    fake_google(monkeypatch, svc)
    key = sa_key(tmp_path / "k.json")
    _, _, err = run_cli(monkeypatch, capsys, "connect", "google", "--key-file", str(key))
    assert "step" not in err and "Google Search Console API" in err

    other = tmp_path / "o.json"
    other.write_text('{"type": "service_account"}')
    _, _, err = run_cli(
        monkeypatch, capsys, "connect", "google", "--key-file", str(other)
    )
    assert "not a service account key" in err and "step" not in err


def test_the_google_steps_name_the_key_creation_policy_and_the_way_around_it(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, Svc([]))
    monkeypatch.setattr("builtins.input", lambda *a: str(tmp_path / "none.json"))

    _, out, _ = run_cli(monkeypatch, capsys, "connect", "google")
    assert "iam.disableServiceAccountKeyCreation" in out
    assert "indexwatch connect google --oauth FILE" in out


def test_a_login_that_sees_no_property_is_told_to_log_in_with_the_owner(
    monkeypatch, capsys, tmp_path
):
    fake_google(monkeypatch, Svc([]), flow_creds=FlowCreds([READ]))
    secrets = tmp_path / "client.json"
    secrets.write_text("{}")

    _, out, _ = run_cli(
        monkeypatch, capsys, "connect", "google", "--oauth", str(secrets)
    )
    assert "cannot see any Search Console property" in out
    assert "Log in with the Google account that owns the property" in out
    assert "Add this e-mail" not in out

    _, out, _ = run_cli(monkeypatch, capsys, "doctor")  # the login just stored
    assert "works, but sees no property" in out
    assert "log in with the Google account that owns the property" in out
    assert "Add that address" not in out
