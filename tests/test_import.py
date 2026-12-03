"""`indexwatch import`: reading a Search Console export (a ZIP, a folder or one CSV file) into the history, the
same export again, the exports found in the folders of import_dirs, and --refresh. The files are the real
overview export and a made-up drill-down in tests/fixtures/gsc; every folder the command looks in is a tmp path."""

import datetime
import json
import os
import shutil
import zipfile

import pytest
from helpers import D0, FIX, T3, GErr, World, conf, db, indexed, put_snapshot, run_cli

from indexwatch import (
    config,
    diagnosis,
    output,
    report_view,
    reports,
    snapshots,
    store,
)

pytestmark = pytest.mark.usefixtures("engines_connected")
EXPORT, DRILL = FIX / "gsc" / "export", FIX / "gsc" / "drilldown"
OVERVIEW = "example.dev-Coverage-2026-11-27"
CRAWLED = "Crawled - currently not indexed"
PROP = "sc-domain:a.dev"


@pytest.fixture(autouse=True)
def stamps_of_the_test_day(monkeypatch):
    """An import is stamped with the day of the run, which a test fixes with `today`."""
    monkeypatch.setattr(config, "utc_now", lambda: f"{config.TODAY}T12:00:00Z")


def folder(tmp_path, name, source=EXPORT, where="exports"):
    """A copy of the files of an export, in a folder called `name`."""
    dest = tmp_path / where / name
    shutil.copytree(source, dest)
    return dest


def zipped(tmp_path, name, source=EXPORT, where="exports"):
    """The files of an export, byte for byte, in a ZIP called `name`.zip."""
    dest = tmp_path / where / f"{name}.zip"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as z:
        for f in sorted(source.iterdir()):
            z.write(f, f.name)
    return dest


def drill(
    tmp_path,
    urls,
    name="a.dev-Coverage-Drilldown-2026-11-27",
    reason=CRAWLED,
    where="exports",
):
    """A drill-down export of the reason with these URLs."""
    dest = tmp_path / where / name
    dest.mkdir(parents=True)

    (dest / "Metadata.csv").write_text(
        f"Property,Value\r\nIssue,{reason}\r\nSitemap,All known pages\r\n"
    )
    (dest / "Chart.csv").write_text(
        "Date,Affected pages\r\n2026-11-25,3\r\n2026-11-26,4\r\n"
    )
    (dest / "Table.csv").write_text(
        "URL,Last crawled\r\n" + "".join(f"{u},2026-11-20\r\n" for u in urls)
    )

    return dest


def do(monkeypatch, capsys, *argv):
    code, out, err = run_cli(monkeypatch, capsys, "import", *argv, "--json")
    return code, (json.loads(out) if out else None), err


# ---------------------------------------------------------------- reading the files
def test_the_real_overview_is_read_from_a_folder_a_zip_and_one_csv_alike(tmp_path):
    want = reports.read_export(EXPORT)
    assert (
        sorted(want[0]) == ["chart", "critical", "metadata", "non-critical"]
        and want[1] == []
    )

    assert reports.read_export(zipped(tmp_path, OVERVIEW)) == want
    assert (
        reports.read_export(EXPORT / "Critical issues.csv") == want
    )  # the files next to it
    assert want[0]["critical"].startswith("Reason,Source,Validation,Pages\n")
    assert "‘noindex’" in want[0]["critical"]  # the typographic characters are kept


def test_the_overview_has_nine_rows_with_the_labels_of_the_api(tmp_path):
    rows = reports.read_overview(reports.read_export(EXPORT)[0])
    assert len(rows) == 9 and all(r["critical"] == 1 for r in rows)

    got = {r["reason"]: (r["source"], r["validation"], r["pages"]) for r in rows}
    assert got["Excluded by 'noindex' tag"] == ("Website", "Not Started", 8699)
    assert got["Alternate page with proper canonical tag"] == (
        "Website",
        "Not Started",
        3010,
    )
    assert got[CRAWLED] == ("Google systems", "Failed", 1102)
    assert got["Discovered - currently not indexed"] == (
        "Google systems",
        "Passed",
        3,
    )  # no final newline
    assert got["Soft 404"][1:] == ("Passed", 0)
    assert {r["validation"] for r in rows} == {"Failed", "Not Started", "Passed"}


def test_the_chart_runs_through_the_last_day_that_has_a_value():
    chart, through = reports.read_chart(reports.read_export(EXPORT)[0]["chart"])
    assert chart["columns"] == ["Date", "Not indexed", "Indexed", "Impressions"]
    assert chart["rows"][0] == ["2026-08-29", None, None, 14]
    assert (
        chart["rows"][-1] == ["2026-11-23", 13174, 18547, 1277]
        and through == "2026-11-23"
    )
    assert reports.read_chart("") == ({"columns": [], "rows": []}, None)


def test_the_drilldown_names_its_reason_and_reads_both_kinds_of_dates():
    reason, validation, urls = reports.read_drilldown(reports.read_export(DRILL)[0])
    assert (reason, validation) == (CRAWLED, None)
    assert urls[0] == (
        "https://wiki.example.dev/t/Rojda_Sekers%C3%B6z?size=8000",
        "2026-11-21",
    )
    assert urls[1][1] == "2026-11-21"  # Nov 21, 2026
    assert urls[3][1] == "2026-09-30" and urls[4][1] is None


def test_a_file_with_a_bom_crlf_a_non_breaking_space_and_thousands_separators(tmp_path):
    (tmp_path / "Critical issues.csv").write_bytes(
        "﻿Reason,Source,Validation status,Affected pages\r\n"
        'Soft 404,Website,Started,"1,234"\r\n'
        "Not found (404),Website,Failed,  \r\n".encode()
    )

    rows = reports.read_overview(reports.read_export(tmp_path)[0])
    assert [(r["reason"], r["validation"], r["pages"]) for r in rows] == [
        ("Soft 404", "Started", 1234),
        ("Not found (404)", "Failed", None),
    ]


def test_numbers_and_days():
    assert [
        reports.number(x) for x in ("1,234", "1 234", "7", "", None, "x", "1.5")
    ] == [1234, 1234, 7, None, None, None, None]
    assert [
        reports.day(x)
        for x in (
            "2026-11-21",
            "Nov 21, 2026",
            "21 Nov 2026",
            "2026-11-21T10:00:00Z",
            "soon",
            "",
        )
    ] == [
        "2026-11-21",
        "2026-11-21",
        "2026-11-21",
        "2026-11-21",
        None,
        None,
    ]


def test_the_roles_of_the_files_and_the_files_that_have_none(tmp_path):
    d = folder(tmp_path, "x")
    (d / "Queries.csv").write_text("a\n1\n")
    (d / "notes.txt").write_text("no csv")
    texts, ignored = reports.read_export(d)
    assert ignored == ["Queries.csv"] and "non-critical" in texts and "critical" in texts

    assert [
        reports.role_of(n)
        for n in (
            "Non-critical issues.csv",
            "Critical issues.csv",
            "Chart.csv",
            "Metadata.csv",
            "Table.csv",
            "x.csv",
        )
    ] == [
        "non-critical",
        "critical",
        "chart",
        "metadata",
        "table",
        None,
    ]


@pytest.mark.parametrize(
    "name, known, override, want",
    [
        ("example.com", [], None, "sc-domain:example.com"),
        ("example.com", ["https://example.com/"], None, "https://example.com/"),
        (
            "example.com",
            ["sc-domain:example.com", "https://example.com/"],
            None,
            "sc-domain:example.com",
        ),
        ("https___example.com_", ["https://example.com/"], None, "https://example.com/"),
        ("https___example.com_", [], None, None),
        ("export", [], None, None),
        ("export", [], "sc-domain:example.com", "sc-domain:example.com"),
        (
            "example.com",
            ["sc-domain:example.com"],
            "https://example.com/",
            "https://example.com/",
        ),
        (None, ["sc-domain:example.com"], None, None),
    ],
)
def test_the_property_comes_from_the_file_name_or_the_flag(name, known, override, want):
    assert reports.export_property(name, known, override) == want


# ---------------------------------------------------------------- the command
def test_importing_the_real_overview_stores_it_and_prints_the_table(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    src = folder(tmp_path, OVERVIEW)
    code, d, _ = do(monkeypatch, capsys, str(src))
    assert (
        code == 0 and d["command"] == "import" and d["exit"] == 0 and d["errors"] == []
    )

    (got,) = d["imported"]
    assert {k: v for k, v in got.items() if k != "rows"} == {
        "file": OVERVIEW,
        "report": 1,
        "property": "sc-domain:example.dev",
        "kind": "overview",
        "reason": None,
        "exported": "2026-11-27",
        "through": "2026-11-23",
        "urls": 0,
    }

    assert (
        len(got["rows"]) == 9
        and got["rows"][2]["previous"] is None
        and got["rows"][2]["change"] is None
    )
    assert (d["already"], d["ignored"], d["refresh"]) == ([], [], None)

    (rep,) = db(tmp_path, "SELECT * FROM report")
    assert (rep["kind"], rep["through"], rep["file"]) == (
        "overview",
        "2026-11-23",
        OVERVIEW,
    )
    assert db(tmp_path, "SELECT count(*) AS n, sum(critical) AS c FROM report_row") == [
        {"n": 9, "c": 9}
    ]
    assert json.loads(rep["chart"])["rows"][-1] == ["2026-11-23", 13174, 18547, 1277]

    code, out, _ = run_cli(
        monkeypatch, capsys, "import", str(src.parent / OVERVIEW / "Critical issues.csv")
    )
    assert code == 0 and "already imported" in out

    shutil.rmtree(tmp_path / "data")  # the text, on a fresh history
    code, out, _ = run_cli(
        monkeypatch, capsys, "import", str(zipped(tmp_path, OVERVIEW))
    )
    assert code == 0

    assert f"Imported  {OVERVIEW}.zip  (report 1)" in out
    assert (
        "overview of sc-domain:example.dev, exported 2026-11-27, data to 2026-11-23"
        in out
    )
    assert "Crawled - currently not indexed" in out and "1102" in out and "Failed" in out
    assert "‘" not in out and "–" not in out


def test_the_same_export_again_is_already_imported_whatever_its_form(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    assert do(monkeypatch, capsys, str(zipped(tmp_path, OVERVIEW)))[0] == 0

    code, d, _ = do(monkeypatch, capsys, str(folder(tmp_path, OVERVIEW)))
    assert code == 0 and d["imported"] == []
    (again,) = d["already"]
    assert (again["file"], again["report"], again["imported"]) == (
        OVERVIEW,
        1,
        again["imported"],
    )
    assert len(again["imported"]) == 10

    code, out, _ = run_cli(
        monkeypatch, capsys, "import", str(folder(tmp_path, OVERVIEW, where="other"))
    )
    assert (
        code == 0
        and f"{OVERVIEW} was already imported on {again['imported']} (report 1). Nothing new."
        in out
    )
    assert db(tmp_path, "SELECT count(*) AS n FROM report") == [{"n": 1}]


def test_a_new_overview_shows_the_change_since_the_one_before(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    do(monkeypatch, capsys, str(folder(tmp_path, OVERVIEW)))

    second = folder(tmp_path, "example.dev-Coverage-2026-12-04")
    text = (second / "Critical issues.csv").read_text(encoding="utf-8")
    (second / "Critical issues.csv").write_text(
        text.replace(",1102", ",1000").replace(",3010", ",3011"), encoding="utf-8"
    )

    code, d, _ = do(monkeypatch, capsys, str(second))
    assert code == 0 and d["imported"][0]["report"] == 2

    by = {
        r["reason"]: (r["pages"], r["previous"], r["change"])
        for r in d["imported"][0]["rows"]
    }
    assert by[CRAWLED] == (1000, 1102, -102)
    assert by["Alternate page with proper canonical tag"] == (3011, 3010, 1)
    assert by["Not found (404)"] == (335, 335, 0)
    assert [r["id"] for r in store_reports(tmp_path)] == [
        2,
        1,
    ]  # the newest export first


def test_the_change_column_is_only_there_when_a_row_has_a_change(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    _, out, _ = run_cli(monkeypatch, capsys, "import", str(folder(tmp_path, OVERVIEW)))
    assert "validation" in out and "change" not in out
    assert "\nNext:" not in out  # an overview has no URLs to inspect

    second = folder(tmp_path, "example.dev-Coverage-2026-12-04")
    text = (second / "Critical issues.csv").read_text(encoding="utf-8")
    (second / "Critical issues.csv").write_text(
        text.replace(",1102", ",1000"), encoding="utf-8"
    )

    _, out, _ = run_cli(monkeypatch, capsys, "import", str(second))
    assert "change" in out


def test_a_reason_that_did_not_move_says_same_in_the_import_and_the_issues_tables(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    do(monkeypatch, capsys, str(folder(tmp_path, OVERVIEW)))

    second = folder(tmp_path, "example.dev-Coverage-2026-12-04")
    text = (second / "Critical issues.csv").read_text(encoding="utf-8")
    (second / "Critical issues.csv").write_text(
        text.replace(",1102", ",1000"), encoding="utf-8"
    )

    code, out, _ = run_cli(monkeypatch, capsys, "import", str(second))
    row = next(x for x in out.splitlines() if "Not found (404)" in x)
    assert [c.strip() for c in row.split("|")[1:-1]][3:] == ["335", "same"]
    assert "+0" not in out

    _, out, _ = run_cli(monkeypatch, capsys, "issues")
    row = next(x for x in out.splitlines() if "Not found (404)" in x)
    assert [c.strip() for c in row.split("|")[1:-1]][4:6] == ["335", "same"]
    assert "+0" not in out


def store_reports(tmp_path):
    conn = store.open_db(tmp_path / "data")
    try:
        return store.reports(conn)
    finally:
        conn.close()


def test_the_property_the_name_does_not_tell_needs_the_flag(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    src = folder(tmp_path, "export")
    code, d, err = do(monkeypatch, capsys, str(src))
    assert (
        code == 2 and "run with --property sc-domain:example.com" in err and d["errors"]
    )
    assert (
        not (tmp_path / "data" / "history.db").exists()
        or db(tmp_path, "SELECT * FROM report") == []
    )

    code, d, _ = do(monkeypatch, capsys, str(src), "--property", "sc-domain:a.dev")
    assert code == 0 and d["imported"][0]["property"] == PROP


def test_the_property_can_be_one_the_latest_snapshot_has(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    run_cli(monkeypatch, capsys, "sync")

    code, d, _ = do(
        monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27"))
    )
    assert code == 0 and d["imported"][0]["property"] == PROP


def test_what_is_no_export_is_exit_2(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    empty = tmp_path / "x-Coverage-2026-11-27"
    empty.mkdir()
    (empty / "Chart.csv").write_text("Date,Indexed\n2026-11-01,3\n")
    code, _, err = do(monkeypatch, capsys, str(empty))
    assert (
        code == 2
        and "is not a Search Console Page indexing export: no Critical issues.csv and no Table.csv in it"
        in err
    )

    code, _, err = do(monkeypatch, capsys, str(tmp_path / "missing.zip"))
    assert code == 2 and "does not exist" in err

    bad = tmp_path / "bad-Coverage.zip"
    bad.write_bytes(b"PK\x03\x04 not a zip")
    code, _, err = do(monkeypatch, capsys, str(bad))
    assert code == 2 and "is not a ZIP file" in err

    text = tmp_path / "t.txt"
    text.write_text("hello")
    code, _, err = do(monkeypatch, capsys, str(text))
    assert code == 2 and "is not a ZIP file, a folder or a CSV file" in err

    (tmp_path / "lonely").mkdir()
    assert do(monkeypatch, capsys, str(tmp_path / "lonely"))[0] == 2  # an empty folder

    nameless = drill(tmp_path, [], reason="")
    (nameless / "Metadata.csv").write_text(
        "Property,Value\r\nSitemap,All known pages\r\n"
    )
    code, _, err = do(monkeypatch, capsys, str(nameless))
    assert code == 2 and "names no issue in its Metadata.csv" in err


def test_an_export_larger_than_the_limit_is_refused(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    monkeypatch.setattr(reports, "MAX_BYTES", 100)
    code, _, err = do(monkeypatch, capsys, str(zipped(tmp_path, OVERVIEW)))
    assert code == 2 and "the export is larger than" in err


# ---------------------------------------------------------------- a file that is not what it says
def csv_folder(tmp_path, files, name="a.dev-Coverage-2026-11-27"):
    """A folder called `name` with these files ({file name: text or bytes})."""
    dest = tmp_path / "x" / name
    dest.mkdir(parents=True, exist_ok=True)
    for n, content in files.items():
        data = content if isinstance(content, bytes) else content.encode("utf-8")
        (dest / n).write_bytes(data)
    return dest


OVERVIEW_CSV = "Reason,Source,Validation,Pages\r\nCrawled \u2013 currently not indexed,Google systems,Not Started,3\r\n"


def encrypted_zip(tmp_path):
    dest = tmp_path / "enc.dev-Coverage-2026-11-27.zip"
    with zipfile.ZipFile(dest, "w") as z:
        z.writestr("Critical issues.csv", OVERVIEW_CSV)

    data = bytearray(dest.read_bytes())
    for sig, at in (
        (b"PK\x03\x04", 6),
        (b"PK\x01\x02", 8),
    ):  # the flag bits: the member is encrypted
        i = data.index(sig) + at
        data[i] |= 0x1
    dest.write_bytes(bytes(data))
    return dest


def unsupported_zip(tmp_path):
    dest = tmp_path / "odd.dev-Coverage-2026-11-27.zip"
    info = zipfile.ZipInfo("Critical issues.csv")
    with zipfile.ZipFile(dest, "w") as z:
        z.writestr(info, OVERVIEW_CSV)

    data = bytearray(dest.read_bytes())
    for sig in (
        b"PK\x03\x04",
        b"PK\x01\x02",
    ):  # compression method 99 in the local and central header
        at = data.index(sig) + (8 if sig == b"PK\x03\x04" else 10)
        data[at : at + 2] = (99).to_bytes(2, "little")
    dest.write_bytes(bytes(data))
    return dest


def broken_zip(tmp_path):
    dest = tmp_path / "bad.dev-Coverage-2026-11-27.zip"
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Critical issues.csv", OVERVIEW_CSV * 40)

    data = bytearray(dest.read_bytes())
    at = data.index(b"PK\x03\x04") + 30 + len("Critical issues.csv") + 4
    data[at : at + 6] = b"\xff\xff\xff\xff\xff\xff"  # damage the compressed stream
    dest.write_bytes(bytes(data))
    return dest


UNREADABLE = {
    "a field csv cannot hold": lambda tp: csv_folder(
        tp, {"Critical issues.csv": "Reason,Pages\n" + "A" * 200000 + ",1\n"}
    ),
    "an encrypted member": encrypted_zip,
    "a method the zipfile module lacks": unsupported_zip,
    "a damaged stream": broken_zip,
}


@pytest.mark.parametrize("name", list(UNREADABLE))
def test_a_file_that_cannot_be_read_is_exit_2_with_its_name_and_not_an_exception(
    cfg, monkeypatch, capsys, tmp_path, name
):
    conf(cfg, tmp_path)
    path = UNREADABLE[name](tmp_path)
    code, d, err = do(monkeypatch, capsys, str(path))
    assert code == 2 and path.name in err and d["errors"]
    assert not (tmp_path / "data" / "history.db").exists()


def test_one_bad_candidate_does_not_stop_the_scan_and_it_is_named(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}"]\n')
    folder(tmp_path, "a.dev-Coverage-2026-11-27", where="dl")
    bad = tmp_path / "dl" / "b.dev-Coverage-2026-11-20"
    bad.mkdir()
    (bad / "Critical issues.csv").write_text("Reason,Pages\n" + "A" * 200000 + ",1\n")
    mtime(bad, -5)  # the oldest: read first

    code, d, err = do(monkeypatch, capsys)
    assert code == 0 and [x["file"] for x in d["imported"]] == [
        "a.dev-Coverage-2026-11-27"
    ]
    assert "b.dev-Coverage-2026-11-20" in err


def test_a_digit_that_is_not_ascii_is_no_number():
    assert reports.number("\u00b2") is None and reports.number("\u0663") is None
    assert reports.number("1,234") == 1234 and reports.number(" 7 ") == 7


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "not a zip",
        "no issue files",
        "no property",
        "drilldown with no issue",
        "empty overview",
        "wrong columns",
        "bad --property",
        "too large",
        "too many rows",
        "a field csv cannot hold",
    ],
)
def test_an_import_that_ends_with_exit_2_creates_nothing(
    cfg, monkeypatch, capsys, tmp_path, case
):
    conf(cfg, tmp_path)
    args = []
    if case == "missing":
        path = tmp_path / "nonexistent.zip"
    elif case == "not a zip":
        path = tmp_path / "bad-Coverage.zip"
        path.write_bytes(b"PK\x03\x04 not a zip")
    elif case == "no issue files":
        path = csv_folder(tmp_path, {"Other.csv": "a,b\n"})
    elif case == "no property":
        path = csv_folder(tmp_path, {"Critical issues.csv": OVERVIEW_CSV}, "holiday")
    elif case == "drilldown with no issue":
        path = csv_folder(
            tmp_path,
            {"Table.csv": "URL,Last crawled\r\n", "Metadata.csv": "Property,Value\r\n"},
        )
    elif case == "empty overview":
        path = csv_folder(tmp_path, {"Critical issues.csv": ""})
    elif case == "wrong columns":
        path = csv_folder(tmp_path, {"Critical issues.csv": "Foo,Bar\n1,2\n"})
    elif case == "bad --property":
        path, args = (
            csv_folder(tmp_path, {"Critical issues.csv": OVERVIEW_CSV}),
            ["--property", "[/]"],
        )
    elif case == "too large":
        monkeypatch.setattr(reports, "MAX_BYTES", 100)
        path = zipped(tmp_path, OVERVIEW)
    elif case == "too many rows":
        monkeypatch.setattr(reports, "MAX_ROWS", 3)
        path = csv_folder(
            tmp_path, {"Critical issues.csv": OVERVIEW_CSV + "A,B,C,1\n" * 5}
        )
    else:
        path = UNREADABLE[case](tmp_path)

    code, d, err = do(monkeypatch, capsys, str(path), *args)
    assert code == 2 and err
    assert not (tmp_path / "data" / "history.db").exists()
    assert not (tmp_path / "data" / "sync.lock").exists()


def test_a_scan_that_refuses_everything_creates_nothing_either(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}"]\n')
    bad = tmp_path / "dl" / "a.dev-Coverage-2026-11-27"
    bad.mkdir(parents=True)
    (bad / "Critical issues.csv").write_text("Foo,Bar\n")

    code, d, err = do(monkeypatch, capsys)
    assert code == 2 and "a.dev-Coverage-2026-11-27" in err
    assert not (tmp_path / "data").exists()


def test_a_garbage_overview_does_not_hide_the_real_one(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    do(monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27")))

    bad = csv_folder(
        tmp_path, {"Critical issues.csv": "garbage\n"}, "a.dev-Coverage-2026-12-04"
    )
    assert do(monkeypatch, capsys, str(bad))[0] == 2
    assert [r["id"] for r in store_reports(tmp_path)] == [1]

    code, d, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    assert len(d_ := json.loads(d)["groups"]) == 9 and {g["kind"] for g in d_} == {
        "report"
    }


def test_a_hidden_file_and_a_macos_folder_are_no_part_of_an_export(tmp_path):
    real = csv_folder(tmp_path, {"Critical issues.csv": OVERVIEW_CSV})
    (real / "._Critical issues.csv").write_bytes(b"\x00\x05\x16\x07binary")
    texts, ignored = reports.read_export(real)
    assert texts["critical"] == OVERVIEW_CSV and ignored == []

    z = tmp_path / "mac.dev-Coverage-2026-11-27.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("__MACOSX/._Critical issues.csv", b"\x00\x05binary")
        f.writestr("Critical issues.csv", OVERVIEW_CSV)

    texts, ignored = reports.read_export(z)
    assert texts["critical"] == OVERVIEW_CSV and ignored == []


def test_the_limits_keep_a_file_from_taking_the_memory_of_the_machine():
    assert reports.MAX_BYTES <= 5 * 1024 * 1024 and reports.MAX_ROWS <= 20000


# ---------------------------------------------------------------- markup and control characters in an export
def test_markup_in_an_export_is_text_and_never_breaks_import_issues_or_status(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)

    export = csv_folder(
        tmp_path,
        {
            "Critical issues.csv": OVERVIEW_CSV
            + "[/],[bold]x[/],[/red],7\r\n\x1b[31mCrawled \x07red,Website,Failed,1\r\n",
            "Chart.csv": "Date,Indexed\n[/],5\n2026-11-01,7\n2026-11-02,[/]\n",
            "[red]notes.csv": "a,b\n",
        },
        "a.dev-Coverage-2026-11-27\x1b[31m[red]",
    )

    code, out, err = run_cli(monkeypatch, capsys, "import", str(export))
    assert code == 0, err
    assert (
        "\x1b" not in out and "[red]notes.csv" in out
    )  # shown as typed, no control characters

    chart = store_reports(tmp_path)[0]["chart"]
    assert chart["rows"] == [
        ["2026-11-01", 7],
        ["2026-11-02", None],
    ]  # the row that is no day is gone

    for argv in (["issues"], ["issues", "--all"], ["status"], ["changes"]):
        code, out, err = run_cli(monkeypatch, capsys, *argv)
        assert code in (0, 1) and "MarkupError" not in err and "\x1b" not in out, argv

    code, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert "[bold]x[/]" in out and "Crawled red" in out


def test_a_control_sequence_in_the_issue_of_a_drilldown_does_not_reach_the_terminal(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    export = drill(tmp_path, ["https://a.dev/o0"], reason="Crawled \x1b[2Jhere\x07")

    code, out, err = run_cli(monkeypatch, capsys, "import", str(export))
    assert code == 0 and "\x1b" not in out and "\x07" not in out
    assert db(tmp_path, "SELECT reason FROM report WHERE kind='drilldown'") == [
        {"reason": "Crawled [2Jhere"}
    ]


# ---------------------------------------------------------------- the same export again, and another property
def test_the_same_export_saved_again_is_the_same_report_and_another_property_is_not(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    export = folder(tmp_path, "a.dev-Coverage-2026-11-27")
    code, d, _ = do(monkeypatch, capsys, str(export))
    assert [x["report"] for x in d["imported"]] == [1]

    csv_path = export / "Critical issues.csv"
    csv_path.write_text(
        csv_path.read_text(encoding="utf-8").replace("\r\n", "\n") + "\n\n",
        encoding="utf-8",
    )  # another line ending and blank lines at the end
    code, d, _ = do(monkeypatch, capsys, str(export))
    assert d["imported"] == [] and [x["report"] for x in d["already"]] == [1]

    code, d, _ = do(monkeypatch, capsys, str(export), "--property", "sc-domain:b.dev")
    assert [(x["report"], x["property"]) for x in d["imported"]] == [
        (2, "sc-domain:b.dev")
    ]


@pytest.mark.parametrize("bad", ["foo", "sc-domain:", "sc-domain:[/]", "ftp://a.dev/"])
def test_a_property_that_is_no_property_is_refused(
    cfg, monkeypatch, capsys, tmp_path, bad
):
    conf(cfg, tmp_path)
    code, _, err = do(
        monkeypatch, capsys, str(folder(tmp_path, OVERVIEW)), "--property", bad
    )
    assert code == 2 and "--property takes" in err


def test_a_drilldown_is_stored_with_its_urls_and_they_become_known_urls(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    do(monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27")))

    urls = [f"https://a.dev/o{n}" for n in range(3)] + [
        "https://a.dev/o0",
        "ftp://a.dev/x",
    ]
    code, d, _ = do(monkeypatch, capsys, str(drill(tmp_path, urls)))
    assert code == 0

    (got,) = d["imported"]
    assert (got["kind"], got["reason"], got["urls"], got["property"]) == (
        "drilldown",
        CRAWLED,
        3,
        PROP,
    )
    assert (
        got["rows"][0]["validation"] == "Failed" and got["rows"][0]["pages"] == 4
    )  # of the overview, the chart

    assert [
        r["url"]
        for r in db(
            tmp_path, "SELECT url FROM report_url WHERE report_id=2 ORDER BY url"
        )
    ] == urls[:3]

    rows = db(tmp_path, "SELECT * FROM known_url ORDER BY url")
    assert [(r["url"], r["source"], r["host"], r["checked"]) for r in rows] == [
        (u, "import", "a.dev", None) for u in urls[:3]
    ]
    assert len(rows[0]["first_seen"]) == 10

    code, out, _ = run_cli(
        monkeypatch,
        capsys,
        "import",
        str(drill(tmp_path, urls, "a.dev-Coverage-Drilldown-2026-12-01", "Soft 404")),
    )
    assert code == 0 and "Soft 404, 3 URLs of sc-domain:a.dev" in out


def test_import_holds_the_sync_lock(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    held = store.lock_sync(tmp_path / "data")
    code, d, err = do(monkeypatch, capsys, str(folder(tmp_path, OVERVIEW)))
    held.close()
    assert code == 2 and "another sync or import is running" in err


# ---------------------------------------------------------------- without a path
def mtime(path, n):
    os.utime(path, (1_700_000_000 + n, 1_700_000_000 + n))
    return path


def test_without_a_path_every_export_not_imported_yet_is_read_oldest_first(
    cfg, monkeypatch, capsys, tmp_path
):
    downloads, mine = tmp_path / "dl", tmp_path / "mine"
    conf(
        cfg,
        tmp_path,
        f'import_dirs = ["{downloads}", "{mine}", "{tmp_path / "none"}"]\n',
    )

    newer = mtime(zipped(tmp_path, "a.dev-Coverage-2026-11-27", where="dl"), 50)
    older = mtime(folder(tmp_path, "a.dev-Coverage-2026-11-20", where="mine"), 10)
    (older / "Critical issues.csv").write_text(
        "Reason,Source,Validation,Pages\nSoft 404,Website,Failed,7\n"
    )

    zipped(
        tmp_path, "holiday-photos", source=FIX / "gsc" / "drilldown", where="dl"
    )  # a ZIP that has a Chart.csv
    mtime(tmp_path / "dl" / "holiday-photos.zip", 30)
    (downloads / "report.zip").write_bytes(b"not an export")  # skipped
    (downloads / "notes").mkdir()

    code, d, err = do(monkeypatch, capsys)
    assert code == 0
    assert [(x["file"], x["report"]) for x in d["imported"]] == [
        ("a.dev-Coverage-2026-11-20", 1),
        ("a.dev-Coverage-2026-11-27.zip", 2),
    ]  # the oldest first
    assert (
        "holiday-photos" not in err
    )  # a Performance-like ZIP is no candidate: no noise

    code, d, _ = do(monkeypatch, capsys)  # again: nothing new
    assert code == 0 and d["imported"] == []
    assert [x["file"] for x in d["already"]] == [
        "a.dev-Coverage-2026-11-20",
        "a.dev-Coverage-2026-11-27.zip",
    ]
    assert newer.is_file()


def test_a_scan_takes_a_folder_or_zip_for_an_export_only_when_it_holds_the_issue_files(
    tmp_path,
):
    code_cov = tmp_path / "pytest-coverage"  # a code coverage report
    code_cov.mkdir()
    (code_cov / "coverage.csv").write_text("a,b\n")

    only_chart = tmp_path / "a.dev-Coverage-2026-11-27"
    only_chart.mkdir()
    (only_chart / "Chart.csv").write_text("Date,Impressions\n2026-11-01,1\n")
    performance = zipped(tmp_path, "a.dev-Performance-2026-11-27", source=DRILL)
    mac = tmp_path / "b.dev-Coverage-2026-11-27"
    mac.mkdir()
    (mac / "._Critical issues.csv").write_bytes(
        b"\x00\x05"
    )  # AppleDouble junk, no export
    real = folder(tmp_path, "c.dev-Coverage-2026-11-27")
    drilldown = zipped(tmp_path, "d.dev-Coverage-Drilldown-2026-11-27", source=DRILL)

    assert [
        reports.looks_like_export(p)
        for p in (code_cov, only_chart, performance, mac, real, drilldown)
    ] == [False, False, False, False, True, True]


def test_find_exports_skips_an_entry_it_cannot_examine(tmp_path, monkeypatch):
    folder(tmp_path, "a.dev-Coverage-2026-11-27", where="dl")
    os.symlink(tmp_path / "nowhere", tmp_path / "dl" / "gone-Coverage.zip")
    monkeypatch.setattr(reports, "looks_like_export", lambda p: True)
    assert [p.name for p in reports.find_exports([tmp_path / "dl"])] == [
        "a.dev-Coverage-2026-11-27"
    ]


def test_a_scan_skips_a_link_to_nothing_and_a_file_that_cannot_be_examined(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}"]\n')
    folder(tmp_path, "a.dev-Coverage-2026-11-27", where="dl")
    os.symlink(tmp_path / "nowhere", tmp_path / "dl" / "gone-Coverage.zip")

    code, d, err = do(monkeypatch, capsys)
    assert code == 0 and [x["file"] for x in d["imported"]] == [
        "a.dev-Coverage-2026-11-27"
    ]


def test_without_a_path_and_without_an_export_it_says_where_it_looked(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}", "{tmp_path / "mine"}"]\n')

    code, d, err = do(monkeypatch, capsys)
    assert code == 2 and len(d["errors"]) == 1 and "\n" not in d["errors"][0]
    assert d["errors"][0].endswith("then run indexwatch import PATH.")
    assert (
        f"No Search Console export found in {tmp_path / 'dl'}, {tmp_path / 'mine'}."
        in err
    )
    assert "Indexing > Pages, then Export > Download CSV" in err
    assert "\n       indexwatch import PATH\n" in err  # the command on its own line
    assert not (tmp_path / "data" / "history.db").exists()


def test_the_default_folders_are_downloads_and_the_config_folder(
    cfg, monkeypatch, capsys, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    conf(cfg, tmp_path)
    zipped(tmp_path, "a.dev-Coverage-2026-11-27", where="me/Downloads")
    code, d, _ = do(monkeypatch, capsys)
    assert code == 0 and d["imported"][0]["file"] == "a.dev-Coverage-2026-11-27.zip"

    other = folder(tmp_path, "other", where="src")
    (other / "Critical issues.csv").write_text(
        "Reason,Source,Validation,Pages\nSoft 404,Website,Failed,7\n"
    )
    zipped(
        tmp_path, "b.dev-Coverage-2026-11-28", source=other, where="."
    )  # in the folder of the config
    assert (tmp_path / "config.toml").is_file()

    code, d, _ = do(monkeypatch, capsys)
    assert [x["file"] for x in d["imported"]] == ["b.dev-Coverage-2026-11-28.zip"]
    assert [x["file"] for x in d["already"]] == ["a.dev-Coverage-2026-11-27.zip"]


# ---------------------------------------------------------------- --refresh
def known_world(cfg, monkeypatch, tmp_path, n=5, extra=""):
    """A drill-down of n URLs of a.dev has been imported (with its overview), today is D0."""
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}"]\n{extra}')
    w = World(monkeypatch)
    urls = [f"https://a.dev/o{i}" for i in range(n)]
    folder(tmp_path, "a.dev-Coverage-2026-11-27", where="dl")
    drill(tmp_path, urls, where="dl")
    return w, urls


def test_refresh_inspects_the_imported_urls_and_counts_fixed_changed_and_still(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, extra="inspect_budget = 4\n")
    w.answers = {
        urls[0]: indexed(urls[0]),  # fixed
        urls[1]: indexed(urls[1], "Soft 404", "NEUTRAL"),  # another state
        urls[2]: indexed(urls[2], CRAWLED, "NEUTRAL"),  # the same reason
        urls[3]: indexed(urls[3], CRAWLED, "NEUTRAL"),
    }

    code, d, _ = do(
        monkeypatch, capsys, "--refresh"
    )  # found in import_dirs, then refreshed
    assert code == 1 and d["exit"] == 1 and d["errors"] == []
    assert [x["kind"] for x in d["imported"]] == ["overview", "drilldown"]
    assert w.inspected == urls[:4]
    assert d["refresh"]["properties"] == {
        PROP: {"inspected": 4, "failed": 0, "left": 1, "stopped": "inspect_budget"}
    }

    (r,) = d["refresh"]["reports"]
    assert r == {
        "property": PROP,
        "reason": CRAWLED,
        "urls": 5,
        "inspected": 4,
        "fixed": 1,
        "changed": 1,
        "still": 2,
        "left": 1,
        "validation": "Failed",
    }

    assert db(tmp_path, "SELECT calls FROM inspect_calls") == [{"calls": 4}]
    assert [
        r["checked"] for r in db(tmp_path, "SELECT checked FROM known_url ORDER BY url")
    ] == [str(D0)] * 4 + [None]
    assert len(db(tmp_path, "SELECT url FROM inspection")) == 4

    w.forget()
    code, d, _ = do(
        monkeypatch, capsys, "--refresh"
    )  # the day's budget is spent: nothing is asked
    assert (
        code == 1
        and w.inspected == []
        and d["imported"] == []
        and len(d["already"]) == 2
    )
    assert d["refresh"]["reports"][0]["left"] == 1

    today(1)
    code, d, _ = do(
        monkeypatch, capsys, "--refresh"
    )  # the next day: the one never asked first, then the three not fixed, none of the fixed one
    assert w.inspected == [urls[4], urls[1], urls[2], urls[3]]
    assert d["refresh"]["reports"][0]["inspected"] == 5
    assert d["refresh"]["reports"][0]["fixed"] == 2


def test_refresh_text_names_the_counts(cfg, monkeypatch, capsys, tmp_path, today):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=2)
    w.answers = {urls[1]: indexed(urls[1], CRAWLED, "NEUTRAL")}
    code, out, _ = run_cli(monkeypatch, capsys, "import", "--refresh")
    assert code == 1

    lines = out.splitlines()
    head = next(
        i
        for i, x in enumerate(lines)
        if "reason" in x and "validation" in x and "URLs" in x
    )
    assert "fixed" in lines[head] and "still" in lines[head]
    assert any(CRAWLED in x and "Failed" in x for x in lines[head:])
    assert f"{PROP}: inspected 2" in out


def test_refresh_shares_the_budget_with_the_calls_of_the_day(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=3, extra="inspect_budget = 5\n")

    conn = store.open_db(tmp_path / "data")
    for _ in range(3):  # a sync has used 3 calls today
        store.count_inspect_call(conn, str(D0), PROP)
    conn.commit()
    conn.close()

    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert w.inspected == urls[:2] and d["refresh"]["properties"][PROP]["left"] == 1
    assert db(tmp_path, "SELECT calls FROM inspect_calls") == [{"calls": 5}]


def test_a_fresh_sync_after_a_refresh_stays_within_the_budget_of_the_day(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=3, extra="inspect_budget = 3\n")
    do(monkeypatch, capsys, "--refresh")
    assert w.inspected == urls  # the 3 calls of the day

    w.forget()
    run_cli(monkeypatch, capsys, "sync", "--fresh")
    assert (
        w.inspected == []
    )  # --fresh makes the pages stale, it does not give more calls
    assert db(tmp_path, "SELECT calls FROM inspect_calls") == [{"calls": 3}]


def test_refresh_takes_the_reasons_in_turns(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}"]\ninspect_budget = 3\n')
    w = World(monkeypatch)
    a = [f"https://a.dev/a{i}" for i in range(3)]
    b = [f"https://a.dev/b{i}" for i in range(3)]
    drill(tmp_path, a, where="dl")
    drill(tmp_path, b, "a.dev-Coverage-Drilldown-2026-11-28", "Soft 404", where="dl")

    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert w.inspected == [
        b[0],
        a[0],
        b[1],
    ]  # the newest drill-down first, then one URL of each in turn
    assert {r["reason"]: r["inspected"] for r in d["refresh"]["reports"]} == {
        CRAWLED: 1,
        "Soft 404": 2,
    }


def test_the_quota_spent_is_not_a_failure_and_an_api_error_is_exit_3(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=4)
    w.answers = {
        urls[2]: GErr(403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}'),
    }

    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert (
        code == 0 and d["errors"] == []
    )  # the two that were asked are indexed: nothing still has the reason
    assert d["refresh"]["properties"][PROP] == {
        "inspected": 2,
        "failed": 0,
        "left": 2,
        "stopped": "quota spent",
    }

    today(1)
    w.answers = {urls[2]: GErr(400, b"nope")}

    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert code == 3 and d["errors"] and "1 of 2 failed" in d["errors"][0]
    assert d["refresh"]["properties"][PROP]["failed"] == 1
    assert (
        d["refresh"]["reports"][0]["left"] == 1
    )  # the one that failed is asked again later
    assert db(tmp_path, "SELECT tried FROM known_url WHERE url=?", urls[2])[0][
        "tried"
    ] == str(D0 + datetime.timedelta(days=1))


def test_refresh_needs_google_and_nothing_is_read_before_that(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    monkeypatch.setattr(config, "google_connected", lambda: False)
    src = folder(tmp_path, OVERVIEW)
    code, d, err = do(monkeypatch, capsys, str(src), "--refresh")
    assert code == 2 and "Google is not connected" in err
    assert not (tmp_path / "data" / "history.db").exists()


def test_refresh_with_no_drilldown_says_how_to_get_one_and_a_plain_import_reads_no_google(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}"]\n')
    World(monkeypatch)
    folder(tmp_path, "a.dev-Coverage-2026-11-27", where="dl")

    code, out, _ = run_cli(monkeypatch, capsys, "import", "--refresh")
    assert (
        code == 0
        and "no drill-down export imported yet" in out
        and "indexwatch import PATH --refresh" in out
    )

    code, d, _ = do(
        monkeypatch, capsys, "--refresh"
    )  # nothing new now, and the refresh is empty
    assert code == 0 and d["refresh"] == {"properties": {}, "reports": []}

    code, d, _ = do(monkeypatch, capsys)  # a plain import asks Google nothing
    assert d["refresh"] is None


def test_refresh_with_nothing_found_in_the_folders_is_no_error(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "empty"}"]\n')
    World(monkeypatch)
    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert code == 0 and d["imported"] == [] and d["refresh"]["reports"] == []


def test_a_sync_that_inspects_an_imported_url_counts_for_the_refresh(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=2)
    do(monkeypatch, capsys)  # import only

    w.g_traffic = {"https://a.dev/a": (2, 10), urls[0]: (0, 3), urls[1]: (0, 2)}
    w.answers = {urls[0]: indexed(urls[0], CRAWLED, "NEUTRAL")}
    run_cli(
        monkeypatch, capsys, "sync"
    )  # the known URLs of a tracked host are inspected there

    w.forget()
    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert w.inspected == []  # already asked since the import

    (r,) = d["refresh"]["reports"]
    assert (r["inspected"], r["fixed"], r["still"], r["left"]) == (
        2,
        1,
        1,
        0,
    ) and code == 1


def test_a_url_that_is_still_bad_is_asked_again_the_next_day_and_counted_fixed_when_it_changes(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=3)
    w.answers = {u: indexed(u, CRAWLED, "NEUTRAL") for u in urls}
    code, d, _ = do(monkeypatch, capsys, "--refresh")
    (r,) = d["refresh"]["reports"]
    assert code == 1 and w.inspected == urls and (r["fixed"], r["still"]) == (0, 3)

    w.forget()
    code, d, _ = do(
        monkeypatch, capsys, "--refresh"
    )  # the same day: asked since the import
    assert code == 1 and w.inspected == [] and d["refresh"]["reports"][0]["still"] == 3

    today(1)  # the next day, the person has deployed a fix for the first page
    w.answers[urls[0]] = indexed(urls[0])
    code, d, _ = do(monkeypatch, capsys, "--refresh")
    (r,) = d["refresh"]["reports"]
    assert code == 1 and w.inspected == urls
    assert (r["fixed"], r["still"], r["left"]) == (1, 2, 0)

    w.forget()
    today(2)  # the fixed page is not asked again; the others are fixed now
    w.answers = {}
    code, d, _ = do(monkeypatch, capsys, "--refresh")
    (r,) = d["refresh"]["reports"]
    assert code == 0 and w.inspected == urls[1:]
    assert (r["fixed"], r["still"], r["inspected"]) == (3, 0, 3)

    w.forget()
    today(3)  # everything is fixed: nothing is asked
    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert code == 0 and w.inspected == [] and d["refresh"]["reports"][0]["fixed"] == 3
    assert db(tmp_path, "SELECT calls FROM inspect_calls ORDER BY day") == [
        {"calls": 3},
        {"calls": 3},
        {"calls": 2},
    ]


def test_a_url_is_asked_again_only_when_its_last_inspection_is_older_than_max_age_days(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=2, extra="max_age_days = 3\n")
    w.answers = {u: indexed(u, CRAWLED, "NEUTRAL") for u in urls}
    do(monkeypatch, capsys, "--refresh")

    for day, asked in ((1, []), (2, []), (3, urls)):
        w.forget()
        today(day)
        do(monkeypatch, capsys, "--refresh")
        assert w.inspected == asked, day


def test_never_inspected_urls_come_first_then_the_oldest_inspection(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=4, extra="inspect_budget = 2\n")
    w.answers = {u: indexed(u, CRAWLED, "NEUTRAL") for u in urls}
    do(monkeypatch, capsys, "--refresh")  # o0 and o1, on day 0
    assert w.inspected == urls[:2]

    w.forget()
    today(1)
    do(
        monkeypatch, capsys, "--refresh"
    )  # the never inspected ones before the day-0 ones
    assert w.inspected == urls[2:]

    w.forget()
    today(2)
    do(monkeypatch, capsys, "--refresh")  # the day-0 ones are older than the day-1 ones
    assert w.inspected == urls[:2]

    w.forget()
    today(3)
    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert w.inspected == urls[2:]
    assert d["refresh"]["properties"][PROP]["left"] == 2


def test_a_url_seen_as_fixed_is_asked_again_only_when_a_newer_import_lists_it(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=2)
    w.answers = {urls[1]: indexed(urls[1], CRAWLED, "NEUTRAL")}  # o0 is fixed
    do(monkeypatch, capsys, "--refresh")

    w.forget()
    today(1)
    do(monkeypatch, capsys, "--refresh")
    assert w.inspected == [urls[1]]  # the fixed one is left alone

    w.forget()
    today(2)  # a newer drill-down of the reason lists it again, and a new URL
    more = [*urls, "https://a.dev/o2"]
    drill(tmp_path, more, "a.dev-Coverage-Drilldown-2026-12-05", where="dl")

    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert w.inspected == [
        more[2],
        urls[0],
        urls[1],
    ]  # never inspected first, then the oldest

    (r,) = d["refresh"]["reports"]
    assert (r["urls"], r["inspected"], r["fixed"], r["still"]) == (3, 3, 2, 1)


def test_a_url_in_two_reports_is_asked_once(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}"]\n')
    w = World(monkeypatch)
    urls = ["https://a.dev/a0", "https://a.dev/a1"]
    drill(tmp_path, urls, where="dl")
    drill(tmp_path, urls, "a.dev-Coverage-Drilldown-2026-11-28", "Soft 404", where="dl")

    do(monkeypatch, capsys, "--refresh")
    assert sorted(w.inspected) == urls


def test_urls_that_keep_failing_do_not_starve_the_others(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=6, extra="inspect_budget = 3\n")
    w.answers = {u: GErr(400, b"nope") for u in urls[:3]}  # they fail for good

    asked = []
    for day in range(2):
        w.forget()
        today(day)
        do(monkeypatch, capsys, "--refresh")
        asked.append(list(w.inspected))
    assert asked == [
        urls[:3],
        urls[3:],
    ]  # the failed ones go last, the rest gets its turn


def test_a_page_that_a_sync_inspected_is_not_asked_again_by_the_refresh_of_the_day(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}"]\ninspect_budget = 100\n')
    w = World(monkeypatch)  # the pages of a.dev: /, /a, /b
    urls = ["https://a.dev/a", "https://a.dev/b"]
    w.answers = {u: indexed(u, CRAWLED, "NEUTRAL") for u in urls}
    folder(tmp_path, "a.dev-Coverage-2026-11-27", where="dl")
    drill(tmp_path, urls, where="dl")

    do(monkeypatch, capsys)  # the import only: the two are known URLs
    run_cli(monkeypatch, capsys, "sync")
    w.forget()

    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert w.inspected == []  # the sync asked about them as pages

    (r,) = d["refresh"]["reports"]
    assert (r["inspected"], r["still"], r["left"]) == (2, 2, 0)
    assert db(tmp_path, "SELECT calls FROM inspect_calls") == [{"calls": 3}]


def test_the_urls_of_an_import_are_kept_past_the_limit_of_known_urls_and_asked_once_a_day(
    cfg, monkeypatch, capsys, tmp_path, today
):
    monkeypatch.setattr(store, "DISCOVER_MAX", 2)
    w, urls = known_world(cfg, monkeypatch, tmp_path, n=5)
    w.answers = {u: indexed(u, CRAWLED, "NEUTRAL") for u in urls}

    do(monkeypatch, capsys, "--refresh")
    assert w.inspected == urls
    assert len(db(tmp_path, "SELECT url FROM known_url")) == 5

    w.forget()
    code, d, _ = do(monkeypatch, capsys, "--refresh")
    assert w.inspected == [] and d["refresh"]["reports"][0]["left"] == 0


def test_a_known_url_from_the_traffic_is_still_kept_out_past_the_limit(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(store, "DISCOVER_MAX", 2)
    conn = store.open_db(tmp_path)
    rows = [(f"https://a.dev/{n}", "a.dev", "search", 1) for n in range(4)]
    store.note_urls(conn, PROP, rows, str(D0))
    assert len(store.known_urls(conn, PROP)) == 2

    store.note_urls(conn, PROP, [("https://a.dev/i", "a.dev", "import", None)], str(D0))
    assert len(store.known_urls(conn, PROP)) == 3
    conn.close()


def test_the_urls_of_a_drilldown_outside_the_property_are_not_sent_to_google(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, f'import_dirs = ["{tmp_path / "dl"}"]\n')
    w = World(monkeypatch)
    inside = ["https://a.dev/ok", "https://www.a.dev/y"]
    urls = [
        inside[0],
        "https://evil.example/x",
        "http://169.254.169.254/latest",
        inside[1],
    ]

    folder(tmp_path, "a.dev-Coverage-2026-11-27", where="dl")
    drill(tmp_path, urls, where="dl")

    code, d, err = do(monkeypatch, capsys, "--refresh")
    assert sorted(w.inspected) == sorted(inside) and d["imported"][1]["urls"] == 2
    assert "2 of 4 URLs are not in sc-domain:a.dev" in err

    assert sorted(r["url"] for r in db(tmp_path, "SELECT url FROM known_url")) == sorted(
        inside
    )
    assert sorted(
        r["url"] for r in db(tmp_path, "SELECT url FROM report_url")
    ) == sorted(inside)


def test_the_import_command_has_its_path_and_two_flags(monkeypatch, capsys):
    code, out, _ = run_cli(monkeypatch, capsys, "import", "--help")
    assert (
        code == 0 and "PATH" in out and "--refresh" in out and "--property PROP" in out
    )

    code, _, err = run_cli(monkeypatch, capsys, "import", "a", "b")
    assert code == 2


# ---------------------------------------------------------------- the reports in issues and status
def with_snapshot(tmp_path, hosts=("a.dev",)):
    """A finished snapshot of these hosts, each with its Search Console property sc-domain:<host>."""
    put_snapshot(
        tmp_path,
        T3,
        {h: {} for h in hosts},
        data={
            h: {
                "pages": 0,
                "not_connected": [],
                "google": {"property": f"sc-domain:{h}"},
            }
            for h in hosts
        },
    )


def two_overviews(tmp_path, monkeypatch, capsys):
    """The real overview of a.dev, and a later one: the crawled-not-indexed pages down by 102, the 404 ones up,
    a reason that is gone, and a non-critical row."""
    do(monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27")))

    second = folder(tmp_path, "a.dev-Coverage-2026-12-04")
    text = (second / "Critical issues.csv").read_text(encoding="utf-8")
    (second / "Critical issues.csv").write_text(
        text.replace(",1102", ",1000").replace("Redirect error,Website,Failed,1\n", ""),
        encoding="utf-8",
    )
    (second / "Non-critical issues.csv").write_text(
        "Reason,Source,Validation,Pages\r\nBlocked by robots.txt,Website,Not Started,4\r\n",
        encoding="utf-8",
    )

    do(monkeypatch, capsys, str(second))


def test_issues_json_has_a_group_of_kind_report_for_each_reason_of_the_newest_overview(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    two_overviews(tmp_path, monkeypatch, capsys)

    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    d = json.loads(out)
    assert (
        code == 0 and d["exit"] == 0
    )  # a report is no finding: the exit code is the findings'
    assert d["findings"] == [] and d["counts"] == {"error": 0, "warning": 0, "info": 0}

    groups = d["groups"]
    assert [g["id"] for g in groups] == [f"g{n}" for n in range(1, 10)]
    assert {g["kind"] for g in groups} == {"report"}

    crawled = next(g for g in groups if g["reason"] == CRAWLED)
    assert crawled == {
        "id": crawled["id"],
        "kind": "report",
        "site": PROP,
        "property": PROP,
        "code": "search-console-report",
        "severity": "warning",
        "source": "Google systems",
        "reason": CRAWLED,
        "pattern": "",
        "count": 1000,
        "places": 1000,
        "previous": 1102,
        "change": -102,
        "since": {"import": str(D0)},
        "examples": [],
        "action": diagnosis.GOOGLE_STATES[CRAWLED][4],
        "link": "https://search.google.com/search-console/index?resource_id=sc-domain%3Aa.dev",
        "under": None,
        "absorbs": 0,
        "validation": "Failed",
        "critical": True,
        "refresh": None,
        "params": {},
        "explained_by": None,
    }

    by = {g["reason"]: g for g in groups}
    assert "Redirect error" not in by  # gone from the newest overview
    assert (
        by["Not found (404)"]["change"] == 0 and by["Not found (404)"]["previous"] == 335
    )

    robots = by["Blocked by robots.txt"]
    assert (
        (robots["severity"], robots["critical"], robots["count"])
        == (
            "info",  # the severity of the state for a URL outside the sitemap, not of the file it is in
            False,
            4,
        )
    )
    assert (robots["previous"], robots["change"]) == (
        0,
        4,
    )  # new since the overview before

    assert [g["critical"] for g in groups] == [True] * 8 + [False]  # critical first
    assert [i["kind"] for i in d["imports"]] == ["overview", "overview"]

    assert d["imports"][0]["chart"][0] == {
        "name": "Not indexed",
        "value": 13174,
        "day": "2026-11-23",
        "earlier": 25,
    }
    assert [c["name"] for c in d["imports"][0]["chart"]] == [
        "Not indexed",
        "Indexed",
        "Impressions",
    ]
    assert all("members" not in g for g in groups)


@pytest.mark.parametrize(
    "reason,pages,validation,want",
    [
        ("Excluded by 'noindex' tag", 8699, "Not Started", "info"),
        ("Not found (404)", 335, "Not Started", "info"),
        ("Excluded by 'noindex' tag", 8699, "Failed", "warning"),  # a failed validation
        ("Not found (404)", 3, "Failed", "warning"),
        ("Server error (5xx)", 2, "Not Started", "warning"),  # the state's own severity
        ("Server error (5xx)", 2, "Failed", "warning"),
        ("Not found (404)", 3, "Passed", "info"),
        ("Not found (404)", 0, "Failed", "info"),  # no page
        ("Some new reason", 5, "Not Started", "info"),
        ("Some new reason", 5, "Failed", "warning"),
    ],
)
def test_a_report_row_has_the_severity_of_its_state_for_other_urls(
    reason, pages, validation, want
):
    assert report_view.severity_of(reason, pages, validation) == want


def test_a_report_row_is_a_warning_or_a_note_by_its_state_for_other_urls_not_by_its_file(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    do(monkeypatch, capsys, str(folder(tmp_path, OVERVIEW)))

    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    got = {g["reason"]: g["severity"] for g in json.loads(out)["groups"]}
    assert (
        got
        == {
            "Excluded by 'noindex' tag": "info",  # a report covers every URL: noindex is usually deliberate
            "Alternate page with proper canonical tag": "info",
            CRAWLED: "warning",
            "Not found (404)": "info",
            "Duplicate without user-selected canonical": "warning",
            "Page with redirect": "warning",
            "Discovered - currently not indexed": "info",  # validation Passed
            "Redirect error": "warning",  # the state's own severity, and validation Failed
            "Soft 404": "info",  # no page, and validation Passed
        }
    )


def test_a_report_group_whose_urls_carry_a_parameter_says_which_root_explains_it(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)

    conn = store.open_db(tmp_path / "data")
    store.replace_findings(
        conn,
        1,
        "a.dev",
        [
            output.fnd(
                "google-query-duplicates",
                "warning",
                "Google",
                "a.dev: ?size=",
                "6 URLs Google knows carry ?size= (1, 2, 3)",
                "remove ?size= from your internal links",
            )
        ],
    )

    conn.commit()
    conn.close()

    do(monkeypatch, capsys, str(folder(tmp_path, OVERVIEW)))
    urls = [f"https://a.dev/t/x{n}?size=8000" for n in range(3)] + ["https://a.dev/t/y"]
    do(monkeypatch, capsys, str(drill(tmp_path, urls)))

    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    groups = json.loads(out)["groups"]
    root = next(g for g in groups if g["code"] == "google-query-duplicates")
    crawled = next(g for g in groups if g["reason"] == CRAWLED)

    assert crawled["params"] == {"size": 3}
    assert crawled["explained_by"] == {"id": root["id"], "param": "size"}
    assert all(
        g["explained_by"] is None
        for g in groups
        if g is not crawled and g["kind"] == "report"
    )

    _, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert (
        f"{CRAWLED}: 3 of its 4 URLs carry ?size=, which {root['id']} above explains"
        in out
    )


def test_a_first_overview_has_no_trend(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    do(monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27")))

    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    groups = json.loads(out)["groups"]
    assert len(groups) == 9
    assert all(
        (g["previous"], g["change"], g["since"]) == (None, None, None) for g in groups
    )


def test_issues_text_has_the_report_section_after_the_findings(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    two_overviews(tmp_path, monkeypatch, capsys)

    code, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert code == 0 and out.startswith("findings of snapshot 1")
    assert "nothing to report" in out
    assert out.index("nothing to report") < out.index(
        "Search Console report of sc-domain:a.dev"
    )
    assert "(exported 2026-12-04, data to 2026-11-23)" in out

    lines = out.splitlines()
    head = next(i for i, x in enumerate(lines) if "validation" in x and "pages" in x)
    row = next(x for x in lines[head:] if CRAWLED in x)
    assert "| Google " in row and "Failed" in row and "1000" in row and "-102" in row

    cells = next(x for x in lines[head:] if "Blocked by robots.txt" in x).split("|")
    assert [c.strip() for c in cells[1:-1]][:6] == [
        "Blocked by robots.txt",
        "INFO",  # the severity column
        "Website",
        "Not Started",
        "4",
        "new",
    ]

    assert "13174 not indexed on 2026-11-23 (28 days before: 25)" in out
    assert "18547 indexed on 2026-11-23 (28 days before: 107)" in out
    assert "\x1b" not in out and "‘" not in out and "–" not in out


def test_the_group_count_leaves_out_the_reports(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {}},
        findings={"a.dev": [("title-missing", "warning", "a.dev/x")]},
        data={"a.dev": {"pages": 1, "google": {"property": PROP}}},
    )

    do(monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27")))
    _, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert "1 group from 1 finding: 0 errors, 1 warning" in out

    groups_text = out.split("Search Console report of")[0]
    assert (
        groups_text.count("ERR") == 0
    )  # the reasons are in the table, not in the groups


def test_a_drilldown_adds_what_google_answered_since_the_import_to_its_group(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w, urls = known_world(cfg, monkeypatch, tmp_path, extra="inspect_budget = 4\n")
    w.answers = {
        urls[0]: indexed(urls[0]),
        urls[1]: indexed(urls[1], "Soft 404", "NEUTRAL"),
        urls[2]: indexed(urls[2], CRAWLED, "NEUTRAL"),
        urls[3]: indexed(urls[3], CRAWLED, "NEUTRAL"),
    }

    do(monkeypatch, capsys, "--refresh")
    with_snapshot(tmp_path)
    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    d = json.loads(out)

    g = next(g for g in d["groups"] if g["reason"] == CRAWLED)
    assert g["refresh"] == {
        "urls": 5,
        "inspected": 4,
        "fixed": 1,
        "changed": 1,
        "still": 2,
        "left": 1,
        "previous": None,
    }

    assert g["examples"] == [
        {"where": urls[0], "detail": "fixed: Submitted and indexed", "link": None},
        {"where": urls[1], "detail": "changed: Soft 404", "link": None},
        {"where": urls[2], "detail": f"still: {CRAWLED}", "link": None},
    ]
    assert [x for x in d["groups"] if x["refresh"]] == [g]

    _, out, _ = run_cli(monkeypatch, capsys, "issues")
    row = next(x for x in out.splitlines() if CRAWLED in x and "Failed" in x)
    assert "4 of 5: 1 fixed, 1 changed, 2 still" in row
    assert urls[4] not in out  # the URLs come with --all

    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--all")
    assert f"{urls[4]}  not inspected since the import" in out
    assert f"{urls[1]}  changed: Soft 404" in out


def test_the_urls_of_the_drilldown_before_are_counted_as_its_previous(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    do(monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27")))

    urls = [f"https://a.dev/o{n}" for n in range(3)]
    do(monkeypatch, capsys, str(drill(tmp_path, urls[:2])))
    do(
        monkeypatch,
        capsys,
        str(drill(tmp_path, urls, "a.dev-Coverage-Drilldown-2026-12-01")),
    )

    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    g = next(g for g in json.loads(out)["groups"] if g["refresh"])
    assert (g["refresh"]["urls"], g["refresh"]["previous"], g["refresh"]["left"]) == (
        3,
        2,
        3,
    )


def test_a_drilldown_of_a_property_with_no_overview_has_its_own_group(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)

    do(
        monkeypatch,
        capsys,
        str(drill(tmp_path, ["https://a.dev/o1"])),
        "--property",
        PROP,
    )

    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    (g,) = json.loads(out)["groups"]
    assert (g["reason"], g["count"], g["validation"], g["critical"]) == (
        CRAWLED,
        4,
        None,
        True,
    )
    assert g["refresh"]["urls"] == 1 and g["source"] == "Google"


def test_issues_for_one_site_shows_the_reports_of_its_property_only(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path, ("a.dev", "b.dev"))
    do(monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27")))

    for site, n in (("a.dev", 9), ("b.dev", 0), (None, 9)):
        _, out, _ = run_cli(
            monkeypatch, capsys, "issues", *(["--site", site] if site else []), "--json"
        )
        d = json.loads(out)
        assert len(d["groups"]) == n and len(d["imports"]) == (n and 1), site


def test_the_status_footer_names_the_numbers_of_the_report(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    _, out, _ = run_cli(monkeypatch, capsys, "status")
    assert "Search Console report" not in out  # none imported yet

    do(monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27")))
    _, out, _ = run_cli(monkeypatch, capsys, "status")
    assert (
        "Search Console report: 13174 not indexed, 18547 indexed "
        "(exported 2026-11-27, data to 2026-11-23)"
    ) in out

    _, out, _ = run_cli(monkeypatch, capsys, "status", "--json")
    assert json.loads(out)["search_console"] == [
        {
            "property": PROP,
            "exported": "2026-11-27",
            "through": "2026-11-23",
            "not_indexed": 13174,
            "indexed": 18547,
        }
    ]

    other = folder(tmp_path, "b.dev-Coverage-2026-11-27", where="more")
    (other / "Chart.csv").write_text("Date,Not indexed,Indexed\r\n2026-11-01,3,4\r\n")
    do(monkeypatch, capsys, str(other))

    _, out, _ = run_cli(monkeypatch, capsys, "status")
    assert (
        "Search Console report of sc-domain:b.dev: 3 not indexed, 4 indexed (exported"
        in out
    )
    assert (
        "Search Console report of sc-domain:a.dev: 13174 not indexed, 18547 indexed (exported"
        in out
    )


def test_the_lines_of_a_chart():
    chart = {
        "columns": ["Date", "Not indexed", "Indexed", "Nothing"],
        "rows": [
            ["2026-10-26", 5, None, None],
            ["2026-11-22", 9, 40, None],
            ["2026-11-23", 10, None, None],
        ],
    }

    assert report_view.chart_lines(chart) == [
        {"name": "Not indexed", "value": 10, "day": "2026-11-23", "earlier": 5},
        {"name": "Indexed", "value": 40, "day": "2026-11-22", "earlier": None},
    ]

    odd = {"columns": ["Date", "N"], "rows": [["Nov 3", 1]]}
    assert report_view.chart_lines(odd) == [
        {"name": "N", "value": 1, "day": "Nov 3", "earlier": None}
    ]

    assert report_view.chart_lines({"columns": [], "rows": []}) == []


def test_the_validation_of_a_report_row_is_coloured_by_its_state():
    cell = snapshots.validation_cell
    assert cell("Failed") == "[bad]Failed[/]"
    assert cell("Passed") == "[good]Passed[/]"
    assert cell("Not Started") == "[unsure]Not Started[/]"
    assert cell("Started") == "[unsure]Started[/]"
    assert cell(None) == "-" and cell("N/A") == "N/A"


def test_the_reports_table_has_a_coloured_severity_column(monkeypatch):
    con = output.console(width=150, force_terminal=True, record=True)
    monkeypatch.setattr(output, "out", con)

    g = {
        "kind": "report",
        "property": "sc-domain:a.dev",
        "reason": "Not found (404)",
        "severity": "error",
        "source": "Website",
        "validation": "Failed",
        "count": 3,
        "previous": None,
        "change": None,
        "refresh": None,
        "explained_by": None,
        "members": [],
    }

    imp = {
        "property": "sc-domain:a.dev",
        "kind": "overview",
        "exported": "x",
        "through": None,
        "chart": [],
    }

    snapshots.show_reports({"groups": [g], "imports": [imp]})
    text = con.export_text(styles=True)
    assert "\x1b[31mERR\x1b[0m" in text and "\x1b[31mFailed\x1b[0m" in text


def test_the_report_table_leaves_out_the_columns_that_say_nothing(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    with_snapshot(tmp_path)
    do(monkeypatch, capsys, str(folder(tmp_path, "a.dev-Coverage-2026-11-27")))

    out = run_cli(monkeypatch, capsys, "issues")[1]

    assert "validation" in out
    assert "change" not in out and "inspected since import" not in out
