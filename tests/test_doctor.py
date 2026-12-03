"""The doctor command: what is set up, what is missing and the next step, for each state of Bing and Google.
No network, no real keys, no real Google modules."""

import json
import sys
import types
import urllib.request

import pytest
from helpers import (
    BING_KEY,
    PEM,
    READ,
    SITES,
    FakeResp,
    Svc,
    conf_dir,
    data_dir,
    entries,
    fake_google,
    latin1_env,
    run_cli,
    sa_key,
    sitemap_published,
    stored_key,
)

from indexwatch import bing_api, config, doctor, google_api, output, store

pytestmark = pytest.mark.usefixtures("home")


def fake_bing(monkeypatch, state="ok", sites=SITES, quota=7):
    def bing(method, body=None, tries=4, base=2.0, key=None, **params):
        if method == "GetUserSites":
            return (200, sites) if state == "ok" else (400, "InvalidApiKey")
        assert method == "GetUrlSubmissionQuota"
        return 200, {"DailyQuota": quota, "MonthlyQuota": 100}

    monkeypatch.setattr(bing_api, "bing", bing)
    sitemap_published(monkeypatch)


def cells(out, host):
    """The cells of the Sites table row for host."""
    row = next(x for x in out.splitlines() if x.startswith(f"| {host} "))
    return [c.strip() for c in row.strip("|").split("|")]


def test_doctor_with_nothing_set_up(monkeypatch, capsys):
    code, out, err = run_cli(monkeypatch, capsys, "doctor")
    assert code == 0 and err == ""
    assert "Bing     not connected" in out and "indexwatch connect bing" in out
    assert "Google   not connected" in out and "indexwatch connect google" in out
    assert "none           the defaults are used" in out and "none yet" in out
    assert out.strip().splitlines()[-1].startswith("Next: run indexwatch connect bing")
    assert not data_dir().exists() and not conf_dir().exists()  # it never writes

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["exit"] == 0 and doc["bing"]["state"] == "missing"
    assert doc["google"]["state"] == "missing" and doc["sites"] == []


def test_doctor_bing_only(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    fake_bing(monkeypatch)

    code, out, err = run_cli(monkeypatch, capsys, "doctor")
    assert code == 0 and BING_KEY not in out + err
    assert "Bing     connected      2 verified sites, 1 not verified" in out
    assert "(key from BING_API_KEY)" in out and "URL submissions" not in out
    assert "Google   not connected" in out
    assert cells(out, "a.dev") == ["a.dev", "yes", "-", "found"]
    assert "Next: run indexwatch sync" in out


def test_doctor_google_only_and_no_property(monkeypatch, capsys, tmp_path):
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")

    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert code == 0  # nothing configured is broken
    assert (
        "works, but sees no property" in out
        and "robot@proj.iam.gserviceaccount.com" in out
    )
    assert "Bing     not connected" in out
    assert "Next: add robot@proj.iam.gserviceaccount.com as a user" in out


def test_doctor_both_working(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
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

    code, out, err = run_cli(monkeypatch, capsys, "doctor")
    assert code == 0 and BING_KEY not in out + err and PEM not in out + err
    assert "1 snapshot     the last one finished 2026-11-14 09:31 UTC" in out
    assert "2 properties: " in out and "sc-domain:a.dev (full)" in out
    assert "https://z.dev/ (restricted)" in out
    assert "can submit sitemaps (indexwatch submit --apply)" in out
    assert cells(out, "a.dev") == ["a.dev", "yes", "sc-domain:a.dev", "found"]
    assert "tracked" not in out  # every site is tracked
    assert cells(out, "b.dev")[:3] == ["b.dev", "yes", "no property"]
    assert cells(out, "z.dev")[:3] == ["z.dev", "no", "https://z.dev/"]

    assert (
        out.strip().splitlines()[-1]
        == "Next: add b.dev as a property in Search Console, with robot@proj.iam.gserviceaccount.com as a user"
    )

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    doc = json.loads(out)
    assert doc["data"]["snapshots"] == 1 and doc["bing"]["quota"]["daily"] == 7
    assert [s["host"] for s in doc["sites"]] == ["a.dev", "b.dev", "z.dev"]
    assert doc["google"]["write"] is True and doc["next"].startswith("add b.dev")


def test_doctor_picks_the_property_by_the_scheme_of_the_pages(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    fake_bing(monkeypatch, sites=[{"Url": "http://a.dev/", "IsVerified": True}])
    fake_google(monkeypatch, Svc(entries(("https://a.dev/", "siteFullUser"))))
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    site = json.loads(out)["sites"][0]
    assert site["host"] == "a.dev" and site["property"] == "https://a.dev/"


def test_doctor_does_not_count_a_bing_site_of_the_other_scheme(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    fake_bing(
        monkeypatch,
        sites=[
            {"Url": "http://a.dev/", "IsVerified": True},  # the pages are https
            {"Url": "https://b.dev/", "IsVerified": True},
        ],
    )

    fake_google(monkeypatch, Svc(entries(("sc-domain:a.dev", "siteFullUser"))))
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    doc = json.loads(out)
    assert {s["host"]: s["bing"] for s in doc["sites"]} == {
        "a.dev": False,
        "b.dev": True,
    }
    assert doc["next"].startswith("add a.dev in Bing Webmaster Tools")

    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert cells(out, "a.dev")[:3] == ["a.dev", "no", "yes"]


def test_doctor_rejected_key_exits_1(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    fake_bing(monkeypatch, state="rejected")

    code, out, err = run_cli(monkeypatch, capsys, "doctor")
    assert code == 1 and "Bing     problem" in out and "is not accepted" in out
    assert (
        "Next: unset BING_API_KEY, or put a working key in it" in out
        and BING_KEY not in out + err
    )

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    assert code == 1 and json.loads(out)["bing"]["state"] == "rejected"


def test_doctor_unreadable_credentials_exit_1(monkeypatch, capsys):
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    (conf_dir() / "credentials.json").write_text("garbage")

    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert code == 1 and "Google   problem" in out and "cannot be read" in out


def test_doctor_network_failure_exits_3(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)

    def boom(req, timeout=None):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    code, out, err = run_cli(monkeypatch, capsys, "doctor", "--json")
    assert code == 3 and json.loads(out)["exit"] == 3 and BING_KEY not in out + err


def test_doctor_finishes_when_the_google_check_raises(monkeypatch, capsys):
    """A malformed key, a bad token or no network is one line, not an aborted report."""
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    fake_bing(monkeypatch)
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")

    class TransportError(Exception):
        pass

    for exc, want, code in (
        (ValueError("Could not deserialize key data"), "Google   problem", 1),
        (KeyError("refresh_token"), "Google   problem", 1),
        (TransportError("no route"), "Google   unreachable", 3),
    ):

        def boom(write=False, exc=exc):
            raise exc

        monkeypatch.setattr(google_api, "gsc", boom)

        output.FAILS.clear()
        got, out, err = run_cli(monkeypatch, capsys, "doctor")
        assert got == code and want in out and "Traceback" not in err
        assert "Bing     connected" in out and "Sites (" in out and "\nNext: " in out

    assert "could not reach Google" in out


def test_doctor_finishes_when_the_bing_check_raises(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)

    def boom(*a, **k):
        raise RuntimeError("odd answer")

    monkeypatch.setattr(bing_api, "bing", boom)
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")

    code, out, err = run_cli(monkeypatch, capsys, "doctor")
    assert code == 1 and "Bing     problem" in out and "odd answer" in out
    assert "works, but sees no property" in out and "\nNext: " in out
    assert BING_KEY not in out + err


def test_doctor_names_the_browser_login_not_a_service_account(monkeypatch, capsys):
    """The next line says what is in use."""
    fake_google(monkeypatch, Svc([]))
    conf_dir().mkdir(parents=True)
    (conf_dir() / "google-token.json").write_text(
        json.dumps({"token": "t", "scopes": [READ]})
    )

    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    nxt = out.strip().splitlines()[-1]
    assert (
        nxt.startswith("Next: add the browser login's account")
        and "service account" not in nxt
    )


def test_an_env_file_that_is_not_utf8_is_a_doctor_problem(monkeypatch, capsys):
    path = latin1_env()
    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert code == 1 and "Bing     problem" in out and str(path) in out
    assert "no key" not in out


def test_doctor_and_the_commands_use_the_same_sentence_for_a_bad_key(
    monkeypatch, capsys
):
    fake_google(monkeypatch, Svc([]))
    bad = conf_dir() / "credentials.json"
    conf_dir().mkdir(parents=True)
    bad.write_text("garbage")

    _, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert config.unreadable_key(bad) in out


def test_a_bing_answer_that_is_not_json_makes_doctor_exit_3(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: FakeResp(req.full_url, [], b"<html>sign in</html>"),
    )

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    doc = json.loads(out)
    assert code == 3 and doc["exit"] == 3 and doc["bing"]["state"] == "network"
    assert len(doc["errors"]) == 1 and "GetUserSites" in doc["errors"][0]


def test_a_transient_bing_failure_is_one_error_in_doctor(monkeypatch, capsys):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)

    def down(req, timeout=None):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(urllib.request, "urlopen", down)
    _, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    assert len(json.loads(out)["errors"]) == 1


def google_doctor(monkeypatch, capsys, svc):
    fake_google(monkeypatch, svc)
    stored_key()
    return run_cli(monkeypatch, capsys, "doctor", "--json")


def test_doctor_tells_a_refusal_from_a_network_failure(monkeypatch, capsys):
    class Down(Exception):
        pass

    Down.__name__ = "TransportError"

    for exc, state, code, advice in (
        (Down("no route"), "network", 3, "again when the network is back"),
        (ValueError("invalid_grant"), "problem", 1, "fix the Google credentials"),
    ):
        svc = Svc([])
        svc.sites = lambda exc=exc: types.SimpleNamespace(
            list=lambda: types.SimpleNamespace(
                execute=lambda: (_ for _ in ()).throw(exc)
            )
        )

        output.FAILS.clear()
        got, out, _ = google_doctor(monkeypatch, capsys, svc)
        doc = json.loads(out)
        assert got == code and doc["google"]["state"] == state
        assert advice in doc["next"] and bool(doc["errors"]) == (state == "network")


def test_doctor_names_missing_google_libraries(monkeypatch, capsys):
    stored_key()
    for name in ("google.auth", "googleapiclient.discovery"):
        monkeypatch.setitem(sys.modules, name, None)  # import raises ImportError

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    g = json.loads(out)["google"]
    assert code == 1 and g["state"] == "problem" and g["libraries"] is False
    assert "pip install --upgrade indexwatch" in g["problem"]


def test_doctor_reports_a_gsc_die_as_one_problem_line(monkeypatch, capsys):
    fake_google(monkeypatch, Svc([]))
    stored_key()

    def refuse(write=False):
        output.die("the stored Google login has expired.\nLog in again.")

    monkeypatch.setattr(google_api, "gsc", refuse)
    code, out, err = run_cli(monkeypatch, capsys, "doctor", "--json")
    g = json.loads(out)["google"]
    assert code == 1 and g["problem"] == "the stored Google login has expired."
    assert "expired" not in err


# ---------------------------------------------------------------- hosts that are not tracked
A_ONLY = [{"Url": "https://a.dev/", "IsVerified": True}]
TRACK = 'to track it add [sites."wiki.a.dev"] to the config'


def untracked_setup(monkeypatch, pages, ent=None, sites=A_ONLY):
    monkeypatch.setenv("BING_API_KEY", BING_KEY)
    fake_bing(monkeypatch, sites=sites)

    svc = Svc(
        ent or entries(("sc-domain:a.dev", "siteFullUser")),
        {"sc-domain:a.dev": ["https://a.dev/s.xml"]},
        pages,
    )
    fake_google(monkeypatch, svc)
    conf_dir().mkdir(parents=True)
    sa_key(conf_dir() / "credentials.json")
    return svc


def test_doctor_lists_a_host_with_google_impressions_that_is_not_tracked(
    monkeypatch, capsys
):
    svc = untracked_setup(
        monkeypatch,
        {
            "sc-domain:a.dev": {
                "https://a.dev/x": 5,
                "https://wiki.a.dev/t/a?size=1": 3,
                "https://wiki.a.dev/t/b": 2,
            }
        },
    )

    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert code == 0  # the exit code does not change
    assert (
        f"  wiki.a.dev has 2 URLs with Google impressions in the last 28 days; {TRACK}"
        in out.splitlines()
    )

    assert out.strip().splitlines()[-1] == (
        'Next: track wiki.a.dev, which has Google impressions: add [sites."wiki.a.dev"] to the config'
    )
    assert out.count("with Google impressions") == 1  # the tracked host is not named

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    doc = json.loads(out)
    assert doc["untracked"] == [
        {"host": "wiki.a.dev", "property": "sc-domain:a.dev", "urls": 2}
    ]
    assert doc["untracked_problems"] == [] and doc["exit"] == 0
    assert svc.calls.count("query sc-domain:a.dev") == 2  # once for each run


def test_the_untracked_host_comes_after_the_per_site_checks_and_before_the_sitemap_one(
    monkeypatch, capsys
):
    untracked_setup(monkeypatch, {"sc-domain:a.dev": {"https://wiki.a.dev/t": 1}})
    sitemap_published(monkeypatch, status=404, text="")

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    assert json.loads(out)["next"].startswith("track wiki.a.dev")
    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert "wiki.a.dev has 1 URL with" in out  # singular


def test_a_site_the_history_does_not_track_counts_as_untracked(monkeypatch, capsys):
    untracked_setup(
        monkeypatch,
        {"sc-domain:b.dev": {"https://b.dev/x": 4}},
        entries(
            ("sc-domain:a.dev", "siteFullUser"), ("sc-domain:b.dev", "siteFullUser")
        ),
        sites=SITES[:2],
    )

    conn = store.open_db(data_dir())
    store.set_tracked(conn, ["a.dev"])
    conn.close()

    _, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    doc = json.loads(out)
    assert doc["untracked"] == [
        {"host": "b.dev", "property": "sc-domain:b.dev", "urls": 1}
    ]


def test_doctor_reads_no_search_data_without_google_or_for_an_unverified_property(
    monkeypatch, capsys
):
    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    assert json.loads(out)["untracked"] == []

    svc = untracked_setup(
        monkeypatch,
        {"https://z.dev/": {"https://z.dev/x": 1}},
        entries(
            ("sc-domain:a.dev", "siteFullUser"), ("https://z.dev/", "siteUnverifiedUser")
        ),
    )

    _, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    assert json.loads(out)["untracked"] == []
    assert (
        "query https://z.dev/" not in svc.calls and "query sc-domain:a.dev" in svc.calls
    )


def test_a_search_data_failure_is_one_line_and_a_network_one_is_exit_3(
    monkeypatch, capsys
):
    svc = untracked_setup(monkeypatch, {})

    def fails(exc):
        def query(siteUrl, body):
            raise exc

        svc.searchanalytics = lambda: types.SimpleNamespace(query=query)

    fails(ValueError("insufficient permission"))
    code, out, _ = run_cli(monkeypatch, capsys, "doctor")
    assert code == 0
    assert "  search data not read: sc-domain:a.dev: " in out
    assert "insufficient permission" in out and "Traceback" not in out

    down = ValueError("HTTP 503")
    down.resp = types.SimpleNamespace(status=503)
    fails(down)
    output.FAILS.clear()

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    doc = json.loads(out)
    assert code == 3 and doc["exit"] == 3 and doc["untracked"] == []
    assert len(doc["untracked_problems"]) == 1 and len(doc["errors"]) == 1


def test_next_advice_has_bold_commands_and_a_plain_json_copy():
    doc = {
        "bing": {"state": "missing"},
        "google": {"state": "missing"},
        "sites": [],
        "untracked": [],
        "data": {"snapshots": 0},
    }

    assert doctor.next_markup(doc) == (
        "run [strong]indexwatch connect bing[/], or [strong]indexwatch connect google[/]"
    )
    assert (
        doctor.next_step(doc)
        == "run indexwatch connect bing, or indexwatch connect google"
    )
