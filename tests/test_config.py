"""Config validation, the shared table and console, and the top-level command line behaviour."""

import io
import json
import sys
from pathlib import Path

import pytest
from helpers import fake_google_libs, run_cli
from rich.console import Console

from indexwatch import cli, config, output, snapshots, submit, sync, urltools, web

pytestmark = pytest.mark.usefixtures("engines_connected")

BAD_CONFIG = [
    ('timeout = "30"', "timeout"),
    ("timeout = -5", "timeout"),
    ("timeout = 0", "timeout"),
    ('min_words = "x"', "min_words"),
    ('user_agent = "a\\nb"', "user_agent"),
    ("property = 5", "property"),
    ("url_list = 5", "url_list"),
    ("data_dir = 5", "data_dir"),
    ("env_file = 5", "env_file"),
    ("credentials = 5", "credentials"),
    ("sites = 3", "sites"),
    ('import_dirs = "~/Downloads"', "import_dirs"),
    ("import_dirs = [5]", "import_dirs"),
    ('import_dirs = [""]', "import_dirs"),
    ('[sites."a.dev"]\nsitemaps = "https://a.dev/sitemap.xml"', "sitemaps"),
    ('[sites."a.dev"]\nsitemaps = ["/sitemap.xml"]', "sitemaps"),
    ('[sites."a.dev"]\napi = 5', "api"),
    ('[sites."a.dev"]\npages = "x"', "pages"),
    ('[sites."a.dev"]\nnotes = 5', "notes"),
    ('[sites."https://a.dev"]\nnotes = "x"', "use the bare host"),
    ('[sites."a.dev/blog"]\nnotes = "x"', "use the bare host"),
    ('[sites."A.dev"]\nnotes = "x"\n[sites."a.DEV"]\nnotes = "y"', "listed twice"),
]


@pytest.mark.parametrize(("text", "named"), BAD_CONFIG)
def test_bad_config_value_exits_2_naming_the_key(cfg, capsys, text, named):
    with pytest.raises(output.Die) as e:
        cfg(text)
    assert e.value.code == 2
    assert named in capsys.readouterr().err


def test_good_config_values_load(cfg):
    cfg(
        'timeout = 2.5\nmin_words = 0\nuser_agent = "bot/1"\nproperty = "sc-domain:a.dev"\n'
        '[sites."a.dev"]\nsitemaps = ["https://a.dev/s.xml"]\npages = 3\n'
        'api = "https://api.a.dev"\nnotes = "n"\n'
    )
    assert config.CFG["timeout"] == 2.5 and config.CFG["min_words"] == 0


def test_site_keys_are_lower_cased_and_found(cfg):
    cfg('[sites."Foo.com."]\nsitemaps = ["https://foo.com/s.xml"]\n')
    assert list(config.CFG["sites"]) == ["foo.com"]
    assert web.sitemaps_of("https://FOO.com/page") == ["https://foo.com/s.xml"]


def test_narrow_terminal_keeps_the_site_name(monkeypatch):
    t = output.table("site", "a number", "another", right=("a number", "another"))
    t.add_row("example.dev", "1234", "5")
    narrow = Console(width=20, record=True)
    narrow.print(t)
    text = narrow.export_text()
    assert "example.dev" in text and all(len(x) <= 20 for x in text.splitlines())

    wide = Console(width=80, record=True)
    wide.print(t)
    assert "+-" in wide.export_text()


def test_no_color_prints_no_styles_at_all(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    plain = output.console(force_terminal=True, file=io.StringIO())
    plain.print("[bold cyan]x[/]")
    assert plain.file.getvalue() == "x\n"

    monkeypatch.delenv("NO_COLOR")
    styled = output.console(force_terminal=True, file=io.StringIO())
    styled.print("[bold cyan]x[/]")
    assert "\x1b[" in styled.file.getvalue()


def test_ui_json_is_a_usage_error(cfg, monkeypatch, capsys):
    cfg()
    monkeypatch.setattr(cli, "has_terminal", lambda: True)
    code, out, err = run_cli(monkeypatch, capsys, "ui", "--json")
    doc = json.loads(out)
    assert code == 2 and doc["command"] == "ui" and doc["exit"] == 2
    assert "status --json" in err


@pytest.mark.parametrize(
    ("argv", "command"),
    [
        (("check", "--json", "--bogus", "x"), "check"),
        (("bing", "status", "--json", "--bogus"), "bing status"),
        (("check", "--bogus", "--json"), "check"),
    ],
)
def test_unrecognized_argument_names_the_command(monkeypatch, capsys, argv, command):
    code, out, _ = run_cli(monkeypatch, capsys, *argv)
    assert code == 2 and json.loads(out)["command"] == command


def test_json_flag_is_not_abbreviated(monkeypatch, capsys):
    code, out, err = run_cli(monkeypatch, capsys, "check", "--js", "a.dev")
    assert code == 2 and out == "" and "unrecognized arguments: --js" in err


def test_submit_bing_only_and_google_only_exclude_each_other(monkeypatch, capsys):
    code, _, err = run_cli(monkeypatch, capsys, "submit", "--bing-only", "--google-only")
    assert code == 2 and "not allowed with" in err


def test_submit_bing_only_does_not_report_google_missing(
    cfg, bare_env, monkeypatch, capsys
):
    cfg()
    monkeypatch.setenv("BING_API_KEY", "k")
    monkeypatch.setattr(
        submit, "plan_bing_submit", lambda a, urls, reserve: {"sitemaps": [], "urls": []}
    )
    code, out, _ = run_cli(monkeypatch, capsys, "submit", "--bing-only", "--json")
    assert code == 0 and json.loads(out)["not_connected"] == []


@pytest.mark.parametrize(
    ("command", "owner", "hint"),
    [("status", snapshots, ""), ("sync", sync, "run indexwatch sync again to continue")],
)
def test_interrupt_says_so_on_stderr(cfg, monkeypatch, capsys, command, owner, hint):
    cfg()

    def stop(a):
        raise KeyboardInterrupt

    monkeypatch.setattr(owner, f"cmd_{command}", stop)
    code, out, err = run_cli(monkeypatch, capsys, command)
    assert code == 130 and out == "" and err.startswith("Interrupted.") and hint in err

    code, out, err = run_cli(monkeypatch, capsys, command, "--json")
    assert code == 130 and err == "" and json.loads(out)["errors"] == ["interrupted"]


def test_config_defaults(cfg, monkeypatch, tmp_path):
    f = cfg("")
    c = config.CFG
    assert c["property"] is None
    assert c["url_list"] == f.parent / "url-list.txt"
    assert c["env_file"] == f.parent / ".env"
    assert c["credentials"] == f.parent / "credentials.json"
    assert (c["timeout"], c["min_words"], c["sites"]) == (30, 50, {})


def test_import_dirs_default_to_downloads_and_the_config_folder_and_take_a_list(
    cfg, monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    f = cfg("")
    assert config.CFG["import_dirs"] == [tmp_path / "me" / "Downloads", f.parent]

    cfg('import_dirs = ["~/exports", "/srv/gsc"]')
    assert config.CFG["import_dirs"] == [tmp_path / "me" / "exports", Path("/srv/gsc")]

    cfg("import_dirs = []")
    assert config.CFG["import_dirs"] == []


def test_config_missing_file_means_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("INDEXWATCH_CONFIG", str(tmp_path / "nope.toml"))
    config.load_config()
    assert config.CFG["timeout"] == 30


def test_config_values_and_tilde(cfg, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg(
        'property = "sc-domain:x.dev"\nenv_file = "~/e.env"\ntimeout = 5\n'
        '[sites."a.x.dev"]\nnotes = "n"\npages = 3\nsitemaps = ["https://a.x.dev/s.xml"]\n'
    )

    c = config.CFG
    assert c["property"] == "sc-domain:x.dev"
    assert c["env_file"] == tmp_path / "e.env"
    assert c["timeout"] == 5
    assert c["sites"]["a.x.dev"]["notes"] == "n"
    assert web.sitemaps_of("https://a.x.dev/") == [
        "https://a.x.dev/s.xml"
    ]  # config wins, no fetch


@pytest.mark.parametrize(
    "text",
    [
        'propertty = "x"\n',
        '[sites."a"]\nrepo = "x"\n',
        'bing_list = "x"\n',
        'cache_dir = "~/c"\n',
    ],
)
def test_config_unknown_key_exits_2(cfg, text, capsys):
    with pytest.raises(SystemExit) as e:
        cfg(text)
    assert e.value.code == 2
    assert "unknown key" in capsys.readouterr().err


def test_bing_key_env_wins_then_file(cfg, monkeypatch, tmp_path):
    env = tmp_path / "e.env"
    env.write_text('BING_API_KEY="from-file"\n')
    cfg(f'env_file = "{env}"\n')
    monkeypatch.delenv("BING_API_KEY", raising=False)
    assert config.bing_key() == "from-file"

    monkeypatch.setenv("BING_API_KEY", "from-env")
    assert config.bing_key() == "from-env"

    monkeypatch.delenv("BING_API_KEY")
    env.unlink()
    with pytest.raises(SystemExit) as e:
        config.bing_key()
    assert e.value.code == 2


@pytest.mark.parametrize(
    "line,key",
    [
        ("export BING_API_KEY=abc", "abc"),
        ("BING_API_KEY=abc  # my key", "abc"),
        ('export BING_API_KEY="a#b" # c', "a#b"),
        ("  BING_API_KEY='abc'", "abc"),
    ],
)
def test_env_file_export_and_comments(cfg, monkeypatch, tmp_path, line, key):
    e = tmp_path / "e.env"
    e.write_text(f"# c\n{line}\n")
    cfg(f'env_file = "{e}"\n')
    monkeypatch.delenv("BING_API_KEY", raising=False)
    assert config.bing_key() == key


def test_bing_connected_from_env_or_file_and_never_dies(
    bare_env, monkeypatch, tmp_path, capsys
):
    assert config.bing_connected() is False
    monkeypatch.setenv("BING_API_KEY", "x")
    assert config.bing_connected() is True

    monkeypatch.delenv("BING_API_KEY")
    (tmp_path / "none").mkdir()
    (tmp_path / "none" / ".env").write_text("BING_API_KEY=abc\n")
    assert config.bing_connected() is True

    (tmp_path / "none" / ".env").unlink()
    (tmp_path / "none" / ".env").mkdir()  # unreadable as a file
    assert config.bing_connected() is False
    assert capsys.readouterr().err == ""


def test_google_connected_needs_a_file_and_the_libraries(
    bare_env, monkeypatch, tmp_path, capsys
):
    fake_google_libs(monkeypatch)
    assert config.google_connected() is False  # no credentials file

    creds = tmp_path / "c.json"
    creds.write_text("{}")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds))
    assert config.google_connected() is True

    monkeypatch.setitem(sys.modules, "googleapiclient.discovery", None)  # not installed
    assert config.google_connected() is False

    monkeypatch.undo()
    assert capsys.readouterr().err == ""


def test_google_connected_from_config_credentials(bare_env, cfg, monkeypatch, tmp_path):
    fake_google_libs(monkeypatch)
    creds = tmp_path / "cfg-creds.json"
    creds.write_text("{}")
    cfg(f'credentials = "{creds}"\n')
    assert config.google_connected() is True


def test_a_host_has_one_spelling_in_the_config_and_on_the_command_line(cfg):
    assert urltools.clean_host("Example.COM.") == "example.com"
    cfg('[sites."Example.COM."]\nnotes = "x"\n')
    assert list(config.CFG["sites"]) == ["example.com"]
    assert web.site_host("https://Example.COM./a") == "example.com"
