"""indexwatch init: the config file, the credentials taken from the environment or the default folder, and the sites.
No network, no real keys, no real Google modules."""

import json
import os
import stat
import tomllib
import urllib.request
from pathlib import Path

import pytest
from helpers import (
    BING_KEY,
    KEY,
    PEM,
    GErr,
    Svc,
    World,
    conf_dir,
    data_dir,
    entries,
    fake_google,
    http_error,
    run_cli,
    sa_key,
)

from indexwatch import config, google_api

pytestmark = pytest.mark.usefixtures("home")


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def config_file():
    return conf_dir() / "config.toml"


def parsed(path=None):
    return tomllib.loads((path or config_file()).read_text())


def run_init(monkeypatch, capsys, *argv):
    return run_cli(monkeypatch, capsys, "init", *argv)


def default_dir(tmp_path):
    """The default config folder of the private home, which is not the folder the config under test is in."""
    folder = Path(os.environ["HOME"]) / ".config" / "indexwatch"
    folder.mkdir(parents=True)
    return folder


def google_world(monkeypatch, tmp_path, maps=None):
    """A service account key named by GOOGLE_APPLICATION_CREDENTIALS that Search Console accepts; returns the key file
    and the fake service."""
    svc = Svc(entries(("sc-domain:c.dev", "siteOwner")), maps or {})
    fake_google(monkeypatch, svc)
    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)

    key = sa_key(tmp_path / "sa.json")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))
    return key, svc


def both_engines(monkeypatch, tmp_path):
    World(monkeypatch, hosts=("a.dev", "b.dev"))
    return google_world(
        monkeypatch, tmp_path, {"sc-domain:c.dev": ["https://c.dev/s.xml"]}
    )


# ---------------------------------------------------------------- the first run
def test_first_run_with_both_environment_variables(monkeypatch, capsys, tmp_path):
    key, _ = both_engines(monkeypatch, tmp_path)

    code, out, err = run_init(monkeypatch, capsys)
    assert code == 0 and err == ""

    cf = parsed()
    assert set(cf) == {"sites"} and set(cf["sites"]) == {"a.dev", "b.dev", "c.dev"}
    assert config_file().read_text().startswith("# Config written by")

    assert (conf_dir() / ".env").read_text() == f"BING_API_KEY={KEY}\n"
    assert (conf_dir() / "credentials.json").read_bytes() == key.read_bytes()

    assert (
        "Config   created" in out
        and "Sites    3 added        a.dev, b.dev, c.dev" in out
    )
    assert "Bing     connected      the key in BING_API_KEY works" in out
    assert (
        "Google   connected      the key in GOOGLE_APPLICATION_CREDENTIALS works" in out
    )
    assert out.strip().splitlines()[-1] == "Next: indexwatch sync"

    for text in (out, err):
        assert KEY not in text and PEM not in text and "BEGIN PRIVATE" not in text


def test_the_secrets_are_private_and_so_is_the_new_folder(monkeypatch, capsys, tmp_path):
    both_engines(monkeypatch, tmp_path)

    assert run_init(monkeypatch, capsys)[0] == 0
    assert mode(conf_dir()) == 0o700
    assert mode(conf_dir() / ".env") == 0o600
    assert mode(conf_dir() / "credentials.json") == 0o600


def test_a_second_run_changes_nothing(monkeypatch, capsys, tmp_path):
    both_engines(monkeypatch, tmp_path)
    assert run_init(monkeypatch, capsys)[0] == 0

    names = ("config.toml", ".env", "credentials.json")
    before = {n: (conf_dir() / n).read_bytes() for n in names}
    stamps = {n: (conf_dir() / n).stat().st_mtime_ns for n in names}

    code, out, _ = run_init(monkeypatch, capsys)
    assert code == 0 and "Config   unchanged" in out
    assert "added:" not in out and "is kept" in out

    assert {n: (conf_dir() / n).read_bytes() for n in names} == before
    assert {n: (conf_dir() / n).stat().st_mtime_ns for n in names} == stamps

    code, out, _ = run_init(monkeypatch, capsys, "--json")
    doc = json.loads(out)
    assert code == 0 and doc["created"] is False and doc["sites_added"] == []
    assert doc["credentials"]["bing"]["state"] == "kept"
    assert doc["credentials"]["google"]["state"] == "kept"


def test_init_creates_no_history_and_no_data_folder(monkeypatch, capsys, tmp_path):
    both_engines(monkeypatch, tmp_path)

    assert run_init(monkeypatch, capsys, "--data-dir", str(tmp_path / "data"))[0] == 0
    assert not data_dir().exists() and not (tmp_path / "data").exists()
    assert list(tmp_path.rglob("history.db")) == []
    assert list(tmp_path.rglob("sync.lock")) == []


# ---------------------------------------------------------------- an existing config
OLD = """\
# my config, my words
timeout = 20   # seconds

import_dirs = [
    "~/Downloads",
]

# the main site
[sites."a.dev"]
notes = "mine"   # not yours
"""


def test_an_existing_config_keeps_every_line(monkeypatch, capsys, tmp_path):
    conf_dir().mkdir(parents=True)
    config_file().write_text(OLD)
    config_file().chmod(0o644)

    code, out, _ = run_init(
        monkeypatch, capsys, "c.dev", "--data-dir", str(tmp_path / "data")
    )
    assert code == 0 and "Config   updated" in out and "settings added: data_dir" in out
    assert mode(config_file()) == 0o644

    text = config_file().read_text()
    lines = text.splitlines()
    rest = iter(lines)
    assert all(line in rest for line in OLD.splitlines())  # in order, none changed

    cf = parsed()
    assert cf["data_dir"] == str(tmp_path / "data") and cf["timeout"] == 20
    assert cf["sites"]["a.dev"] == {"notes": "mine"} and "c.dev" in cf["sites"]

    # the new key is a top-level key, and the comment still sits on its table
    assert lines.index(f'data_dir = "{tmp_path / "data"}"') < lines.index(
        "# the main site"
    )
    assert lines[lines.index("# the main site") + 1] == '[sites."a.dev"]'
    assert text.endswith('\n[sites."c.dev"]\n')


def test_a_new_host_is_appended_and_a_known_one_is_not(monkeypatch, capsys):
    old = '[sites."a.dev"]\nnotes = "x"\n'
    conf_dir().mkdir(parents=True)
    config_file().write_text(old)

    code, out, _ = run_init(monkeypatch, capsys, "b.dev", "A.DEV", "b.dev", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["sites_added"] == ["b.dev"] and doc["created"] is False
    assert config_file().read_text() == old + '\n[sites."b.dev"]\n'


def test_a_key_is_added_before_the_first_table_only_when_it_is_absent(
    monkeypatch, capsys, tmp_path
):
    old = 'data_dir = "/elsewhere"\n\n[sites."a.dev"]\n'
    conf_dir().mkdir(parents=True)
    config_file().write_text(old)

    code, out, _ = run_init(
        monkeypatch,
        capsys,
        "--data-dir",
        str(tmp_path / "new"),
        "--url-list",
        str(tmp_path / "urls.txt"),
        "--json",
    )
    doc = json.loads(out)
    assert (
        code == 0
        and doc["keys_added"] == ["url_list"]
        and doc["keys_left"] == ["data_dir"]
    )

    cf = parsed()
    assert cf["data_dir"] == "/elsewhere" and cf["url_list"] == str(
        tmp_path / "urls.txt"
    )
    assert set(cf["sites"]["a.dev"]) == set()  # the key did not fall into the table


def test_a_bracket_inside_an_array_is_no_table(monkeypatch, capsys, tmp_path):
    old = 'import_dirs = [\n  "a",\n]\nuser_agent = "x [y]"\n'
    conf_dir().mkdir(parents=True)
    config_file().write_text(old)

    assert run_init(monkeypatch, capsys, "--url-list", str(tmp_path / "u"))[0] == 0
    assert config_file().read_text() == old + f'url_list = "{tmp_path / "u"}"\n'


# ---------------------------------------------------------------- Bing
def bing_refuses(monkeypatch, status=401):
    def urlopen(req, timeout=None):
        raise http_error(req.full_url, status, body=b'{"Message":"InvalidApiKey"}')

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def test_a_rejected_bing_key_stores_nothing(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    bing_refuses(monkeypatch)

    code, out, err = run_init(monkeypatch, capsys, "a.dev")
    assert code == 2 and "did not accept" in err
    assert not conf_dir().exists()
    assert BING_KEY not in out + err

    code, out, _ = run_init(monkeypatch, capsys, "--json")
    doc = json.loads(out)
    assert code == 2 and doc["exit"] == 2 and doc["command"] == "init"
    assert BING_KEY not in out and not conf_dir().exists()


def test_an_unreachable_bing_stores_nothing_and_exits_3(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    bing_refuses(monkeypatch, status=503)

    code, out, err = run_init(monkeypatch, capsys)
    assert code == 3 and "could not reach Bing" in err
    assert not conf_dir().exists() and BING_KEY not in out + err


def test_a_stored_key_that_differs_from_the_environment_is_kept(monkeypatch, capsys):
    World(monkeypatch)
    conf_dir().mkdir(parents=True)
    (conf_dir() / ".env").write_text("OTHER=1\nBING_API_KEY=stored-key\n")

    code, out, err = run_init(monkeypatch, capsys)
    assert code == 0
    assert (conf_dir() / ".env").read_text() == "OTHER=1\nBING_API_KEY=stored-key\n"
    assert (
        "Bing     key kept       BING_API_KEY has a different key" in out
        and "indexwatch connect bing --replace" in out
    )
    assert KEY not in out + err and "stored-key" not in out + err

    code, out, _ = run_init(monkeypatch, capsys, "--json")
    bing = json.loads(out)["credentials"]["bing"]
    assert bing["state"] == "kept" and bing["differs"] is True


def test_the_other_lines_of_the_env_file_stay_when_a_key_is_stored(monkeypatch, capsys):
    World(monkeypatch)
    conf_dir().mkdir(parents=True)
    (conf_dir() / ".env").write_text("OTHER=1\n")

    assert run_init(monkeypatch, capsys)[0] == 0
    assert (conf_dir() / ".env").read_text() == f"OTHER=1\nBING_API_KEY={KEY}\n"


# ---------------------------------------------------------------- Google
@pytest.mark.parametrize(
    "error, code, text",
    [
        (GErr(401, b"unauthorized"), 2, "did not accept"),
        (GErr(403, b"accessNotConfigured"), 2, "not enabled"),
        (GErr(503), 3, "could not reach Google"),
    ],
)
def test_google_credentials_that_do_not_work_store_nothing(
    monkeypatch, capsys, tmp_path, error, code, text
):
    google_world(monkeypatch, tmp_path)

    def refuse(svc):
        raise error

    monkeypatch.setattr(google_api, "gsc_entries", refuse)

    got, out, err = run_init(monkeypatch, capsys, "a.dev")
    assert got == code and text in err and "Nothing was stored" in err
    assert not conf_dir().exists() and PEM not in out + err


def test_a_variable_that_names_no_key_is_a_setup_error(monkeypatch, capsys, tmp_path):
    fake_google(monkeypatch, Svc([]))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "none.json"))

    code, _, err = run_init(monkeypatch, capsys)
    assert code == 2 and "cannot read" in err and not conf_dir().exists()


def test_a_stored_google_key_is_never_replaced(monkeypatch, capsys, tmp_path):
    key, _ = google_world(monkeypatch, tmp_path)
    conf_dir().mkdir(parents=True)
    stored = sa_key(conf_dir() / "credentials.json", "old@proj.iam.gserviceaccount.com")
    before = stored.read_bytes()

    code, out, _ = run_init(monkeypatch, capsys)
    assert code == 0 and stored.read_bytes() == before != key.read_bytes()
    assert "indexwatch connect google --key-file PATH" in out


# ---------------------------------------------------------------- the default config folder
def test_a_config_elsewhere_points_at_the_secrets_of_the_default_folder(
    monkeypatch, capsys, tmp_path
):
    World(monkeypatch)
    monkeypatch.delenv("BING_API_KEY")
    svc = Svc(entries(("sc-domain:c.dev", "siteOwner")))
    fake_google(monkeypatch, svc)
    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)

    default = default_dir(tmp_path)
    (default / ".env").write_text("BING_API_KEY=default-key\n")
    sa_key(default / "credentials.json")
    (default / "google-token.json").write_text("{}")

    code, out, err = run_init(monkeypatch, capsys)
    assert code == 0 and err == ""

    cf = parsed()
    assert cf["env_file"] == str(default / ".env")
    assert cf["credentials"] == str(default / "credentials.json")
    assert set(cf["sites"]) == {"a.dev", "c.dev"}  # found through the pointed key

    assert [p.name for p in conf_dir().iterdir()] == ["config.toml"]  # nothing is copied
    assert "default-key" not in config_file().read_text() + out + err
    assert f"the config points at the key in {default / '.env'}" in out
    assert f"a Google login is stored in {default / 'google-token.json'}" in out

    code, out, _ = run_init(monkeypatch, capsys, "--json")
    doc = json.loads(out)
    assert doc["credentials"]["bing"]["state"] == "kept"  # the config itself says where
    assert doc["credentials"]["google"]["token"] == str(default / "google-token.json")
    assert doc["keys_added"] == [] and doc["created"] is False


def test_a_config_in_the_default_folder_points_at_nothing(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("INDEXWATCH_CONFIG")
    config.load_config()

    World(monkeypatch)
    monkeypatch.delenv("BING_API_KEY")
    svc = Svc([])
    fake_google(monkeypatch, svc)
    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)

    folder = tmp_path / "xdg" / "indexwatch"
    folder.mkdir(parents=True)
    (folder / ".env").write_text("BING_API_KEY=the-key\n")
    sa_key(folder / "credentials.json")
    (folder / "google-token.json").write_text("{}")

    code, out, _ = run_init(monkeypatch, capsys, "--json")
    doc = json.loads(out)
    assert code == 0 and doc["config"] == str(folder / "config.toml")
    assert "env_file" not in parsed(folder / "config.toml")
    assert "credentials" not in parsed(folder / "config.toml")
    assert doc["credentials"]["bing"]["state"] == "kept"
    assert doc["credentials"]["google"]["token"] is None
    assert doc["sites_added"] == ["a.dev"]


def test_the_environment_wins_over_the_default_folder(monkeypatch, capsys, tmp_path):
    World(monkeypatch)
    default = default_dir(tmp_path)
    (default / ".env").write_text("BING_API_KEY=default-key\n")

    code, out, _ = run_init(monkeypatch, capsys, "--json")
    doc = json.loads(out)
    assert code == 0 and doc["credentials"]["bing"]["state"] == "stored"
    assert "env_file" not in parsed()


# ---------------------------------------------------------------- flags and nothing connected
def test_data_dir_and_url_list_are_written_as_absolute_paths(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)

    code, out, _ = run_init(
        monkeypatch, capsys, "--data-dir", "try/data", "--url-list", "try/urls.txt"
    )
    assert code == 0 and "settings added: data_dir, url_list" in out

    cf = parsed()
    assert cf["data_dir"] == str(tmp_path / "try" / "data")
    assert cf["url_list"] == str(tmp_path / "try" / "urls.txt")
    assert (
        config.CFG["data_dir"] == tmp_path / "try" / "data"
    )  # the file loads as written
    assert not (tmp_path / "try").exists()  # the folder and the list are not made


def test_a_test_copy_with_its_own_folder(monkeypatch, capsys, tmp_path):
    World(monkeypatch)
    try_dir = tmp_path / "iw-try"
    monkeypatch.setenv("INDEXWATCH_CONFIG", str(try_dir / "config.toml"))
    config.load_config()

    code, _, _ = run_init(
        monkeypatch,
        capsys,
        "--data-dir",
        str(try_dir / "data"),
        "--url-list",
        str(try_dir / "url-list.txt"),
    )
    cf = parsed(try_dir / "config.toml")
    assert code == 0 and cf["data_dir"] == str(try_dir / "data")
    assert cf["url_list"] == str(try_dir / "url-list.txt") and "a.dev" in cf["sites"]
    assert (try_dir / ".env").read_text() == f"BING_API_KEY={KEY}\n"
    assert not (try_dir / "data").exists()


def test_with_no_engine_and_no_host_it_still_writes_a_config(monkeypatch, capsys):
    code, out, err = run_init(monkeypatch, capsys)
    assert code == 0 and err == ""
    assert config_file().read_text().startswith("# Config written by")
    assert parsed() == {}

    assert "Bing     not connected  run: indexwatch connect bing" in out
    assert "Google   not connected  run: indexwatch connect google" in out
    assert "none yet" in out
    assert out.strip().splitlines()[-1] == "Next: indexwatch doctor"
    assert not data_dir().exists()


def test_a_host_alone_is_enough(monkeypatch, capsys):
    code, out, _ = run_init(monkeypatch, capsys, "Example.com.")
    assert code == 0 and list(parsed()["sites"]) == ["example.com"]
    assert "Sites    1 added        example.com" in out


# ---------------------------------------------------------------- an invalid result
def test_an_invalid_new_config_is_removed_with_its_folder(monkeypatch, capsys):
    World(monkeypatch)

    code, out, err = run_init(monkeypatch, capsys, "https://a.dev")
    assert code == 2 and "bad site" in err
    assert not conf_dir().exists()  # not the file, not the folder it made
    assert KEY not in out + err


def test_an_invalid_result_is_rolled_back_and_stores_nothing(monkeypatch, capsys):
    World(monkeypatch)
    conf_dir().mkdir(parents=True)
    config_file().write_text(OLD)
    before = config_file().read_bytes()

    code, _, err = run_init(monkeypatch, capsys, "a b")
    assert code == 2 and "bad site" in err and "left as it was" in err
    assert config_file().read_bytes() == before
    assert not (conf_dir() / ".env").exists()  # the key waits for a valid config


# ---------------------------------------------------------------- the JSON document
def test_the_json_document(monkeypatch, capsys, tmp_path):
    both_engines(monkeypatch, tmp_path)

    code, out, err = run_init(
        monkeypatch, capsys, "--json", "--url-list", str(tmp_path / "u")
    )
    assert code == 0 and err == ""

    doc = json.loads(out)  # one document, nothing else on stdout
    assert doc["command"] == "init" and doc["exit"] == 0 and doc["errors"] == []
    assert doc["config"] == str(config_file()) and doc["created"] is True
    assert doc["sites_added"] == ["a.dev", "b.dev", "c.dev"]
    assert doc["keys_added"] == ["url_list"] and doc["keys_left"] == []
    assert doc["next"] == "indexwatch sync"

    bing, google = doc["credentials"]["bing"], doc["credentials"]["google"]
    assert bing == {
        "state": "stored",
        "path": str(conf_dir() / ".env"),
        "differs": False,
    }
    assert google["state"] == "stored" and google["path"] == str(
        conf_dir() / "credentials.json"
    )
    assert KEY not in out and PEM not in out


def test_the_json_document_when_nothing_is_connected(monkeypatch, capsys):
    code, out, _ = run_init(monkeypatch, capsys, "--json")
    doc = json.loads(out)
    assert code == 0 and doc["next"] == "indexwatch doctor" and doc["sites_added"] == []
    assert doc["credentials"]["bing"]["state"] == "missing"
    assert doc["credentials"]["google"]["state"] == "missing"


def test_a_failed_site_listing_is_exit_3_and_the_config_is_still_written(
    monkeypatch, capsys, tmp_path
):
    World(monkeypatch)
    svc = Svc(entries(("sc-domain:c.dev", "siteOwner")))
    fake_google(monkeypatch, svc)
    key = sa_key(tmp_path / "sa.json")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))

    calls = []

    def gsc(write=False):
        calls.append(1)
        raise GErr(503)

    monkeypatch.setattr(google_api, "gsc", gsc)

    code, out, err = run_init(monkeypatch, capsys)
    assert code == 3 and calls and "Google sites.list" in err
    assert set(parsed()["sites"]) == {"a.dev"} and "Config   created" in out
