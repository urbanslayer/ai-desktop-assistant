"""Tests for scripts/mem_report.py — run against FIXTURE /proc trees only.

Every test builds a fake proc root under tmp_path; nothing here reads the
live system (that would make assertions depend on the owner's machine).
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import mem_report  # noqa: E402

PY = "/example/.venv/bin/python"


def mkproc(root, pid, argv, ppid, rollup=None, smaps=None):
    d = root / str(pid)
    d.mkdir(parents=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    comm = os.path.basename(argv[0])[:15] if argv else "?"
    (d / "stat").write_text(f"{pid} ({comm}) S {ppid} 0 0\n")
    if rollup is not None:
        (d / "smaps_rollup").write_text(
            "".join(f"{k}: {v} kB\n" for k, v in rollup.items()))
    if smaps is not None:
        (d / "smaps").write_text(smaps)


def rollup(rss, pss, anon=0, file_=0, swap=0):
    return {"Rss": rss, "Pss": pss, "Pss_Anon": anon, "Pss_File": file_, "Swap": swap}


@pytest.fixture
def proc_tree(tmp_path):
    """The live shape: desktop.py -> zygote -> child-zygote -> renderer,
    plus an audio utility; decoy processes that must NOT match detection."""
    root = tmp_path / "proc"
    root.mkdir()
    mkproc(root, 100, [PY, "desktop.py"], ppid=1,
           rollup=rollup(586_000, 412_000, 275_000, 100_000, 0),
           smaps=(
               "55a000-55a20 rw-p 00000000 00:00 0 [heap]\nRss:               48000 kB\n"
               "7f0000-7f046 rw-p 00000000 08:01 111 /usr/lib/libLLVM-20.so\nRss:             75000 kB\n"
               "7f1000-7f200 rw-p 00000000 08:01 222 /usr/lib/dri/libgallium-25.2.3.so\nRss:           27000 kB\n"
               "7f3000-7f301 rw-p 00000000 00:00 0\nRss:                  12 kB\n"
               "7f4000-7f410 r-xp 00000000 08:01 333 /example/.venv/lib/python3.12/site-packages/"
               "PySide6/QtCore.abi3.so\nRss:                    900 kB\n"))
    mkproc(root, 101, ["/opt/Qt/QtWebEngineProcess", "--type=zygote"], ppid=100,
           rollup=rollup(50_000, 20_000, 15_000, 5_000))
    mkproc(root, 102, ["/opt/Qt/QtWebEngineProcess", "--type=zygote"], ppid=101,
           rollup=rollup(50_000, 20_000, 15_000, 5_000))
    mkproc(root, 103, ["/opt/Qt/QtWebEngineProcess", "--type=renderer",
                       "--enable-gpu-rasterization"], ppid=102,
           rollup=rollup(1_734_000, 1_685_000, 1_602_000, 60_000, 0),
           smaps=(
               "7ff000-800000 rw-p 00000000 00:00 0 [anon:partition_alloc]\n"
               "Rss:             1020000 kB\n"
               "800000-847000 rw-p 00000000 00:00 0 [heap]\nRss:             284000 kB\n"
               "850000-871000 rw-p 00000000 00:00 0 [anon:v8]\nRss:              33000 kB\n"
               "880000-880001 rw-p 00000000 00:00 0\nRss:               263000 kB\n"))
    mkproc(root, 104, ["/opt/Qt/QtWebEngineProcess --type=utility "
                       "--utility-sub-type=audio.mojom.AudioService --lang=en-GB"],
           ppid=100, rollup=rollup(40_000, 19_000, 12_000, 7_000))
    # Decoys: shells/greps mentioning desktop.py, another python, init.
    mkproc(root, 200, ["/bin/sh", "-c", "grep [.]venv/bin/python desktop.py"], ppid=1)
    mkproc(root, 201, ["/usr/bin/python3", "-m", "http.server"], ppid=1)
    mkproc(root, 1, ["/init"], ppid=0)
    return root


def test_finds_only_the_desktop_python(proc_tree):
    # exclude_pid stands in for "our own shell/python" — never pgrep -f.
    assert mem_report.find_app_pids(str(proc_tree), exclude_pid=999) == [100]


def test_walks_full_tree_and_classifies(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100)
    kinds = {p["pid"]: p["kind"] for p in report["processes"]}
    assert kinds == {100: "browser", 101: "zygote", 102: "zygote",
                     103: "renderer", 104: "utility:audio"}
    assert report["totals_kb"]["Pss"] == 412_000 + 20_000 + 20_000 + 1_685_000 + 19_000
    assert report["totals_kb"]["Rss"] == 586_000 + 50_000 + 50_000 + 1_734_000 + 40_000


def test_measures_come_from_rollup(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100)
    browser = next(p for p in report["processes"] if p["pid"] == 100)
    assert browser["Rss"] == 586_000 and browser["Pss"] == 412_000
    assert browser["Pss_Anon"] == 275_000 and browser["Pss_File"] == 100_000


def test_top_mappings_grouped_and_ranked(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100, top=3)
    renderer = next(p for p in report["processes"] if p["pid"] == 103)
    got = [(m["mapping"], m["rss_kb"]) for m in renderer["top_mappings"]]
    assert got == [("[anon:partition_alloc]", 1_020_000), ("[heap]", 284_000),
                   ("[anon]", 263_000)]  # [anon:v8] cut by top=3
    browser = next(p for p in report["processes"] if p["pid"] == 100)
    paths = [m["mapping"] for m in browser["top_mappings"]]
    assert any(p.endswith("libLLVM-20.so") for p in paths)
    assert any("libgallium" in p for p in paths)
    # utility/zygote get no mapping dump (only browser + renderer)
    util = next(p for p in report["processes"] if p["pid"] == 104)
    assert "top_mappings" not in util


def test_repeated_file_mappings_sum(proc_tree):
    (proc_tree / "100" / "smaps").write_text(
        (proc_tree / "100" / "smaps").read_text()
        + "7f0010-7f0020 rw-p 00001000 08:01 111 /usr/lib/libLLVM-20.so\nRss: 5000 kB\n")
    report = mem_report.build_report(str(proc_tree), 100)
    browser = next(p for p in report["processes"] if p["pid"] == 100)
    llvm = next(m for m in browser["top_mappings"] if "libLLVM" in m["mapping"])
    assert llvm["rss_kb"] == 80_000


def test_text_output_contains_rows_and_totals(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100)
    text = mem_report.format_report(report)
    assert "browser" in text and "renderer" in text and "utility:audio" in text
    assert "TOTAL" in text
    assert str(report["totals_kb"]["Pss"]) in text


def test_json_output_schema(proc_tree, capsys):
    assert mem_report.main(["--pid", "100", "--json", "--proc-root", str(proc_tree)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["root_pid"] == 100
    assert {p["pid"] for p in data["processes"]} == {100, 101, 102, 103, 104}
    assert all(k in p for p in data["processes"] for k in mem_report.MEASURE_KEYS)


def test_auto_detect_when_no_pid(proc_tree, capsys):
    assert mem_report.main(["--json", "--proc-root", str(proc_tree),
                            "--top", "1"], self_pid=12345) == 0
    assert json.loads(capsys.readouterr().out)["root_pid"] == 100


def test_no_app_found_exits_2(tmp_path, capsys):
    root = tmp_path / "proc"
    root.mkdir()
    mkproc(root, 7, ["/bin/sh"], ppid=1)
    assert mem_report.main(["--proc-root", str(root)], self_pid=99) == 2
    assert "no desktop.py" in capsys.readouterr().err


def test_watch_reports_growth(proc_tree, monkeypatch, capsys):
    slept = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))

    def bump():  # second sample: renderer grew 100 MB of anon
        (proc_tree / "103" / "smaps_rollup").write_text(
            "".join(f"{k}: {v} kB\n" for k, v in
                    rollup(1_834_000, 1_785_000, 1_702_000, 60_000).items()))

    monkeypatch.setattr("time.monotonic", lambda: 0.0)
    real_sleep = slept.append

    def sleep_then_bump(s):
        real_sleep(s)
        bump()

    monkeypatch.setattr("time.sleep", sleep_then_bump)
    # --watch 1 is clamped up to the 5 s floor.
    assert mem_report.main(["--pid", "100", "--watch", "1", "--count", "2",
                            "--proc-root", str(proc_tree)]) == 0
    out = capsys.readouterr().out
    assert slept == [5.0]
    assert "+100000" in out  # renderer d_Pss
    assert "+100000" in out.split("TOTAL")[-1]  # total growth line too


def test_watch_new_process_flagged(proc_tree, monkeypatch, capsys):
    monkeypatch.setattr("time.sleep", lambda s: None)

    def appear(_):
        mkproc(proc_tree, 105, ["/opt/Qt/QtWebEngineProcess", "--type=renderer"],
               ppid=102, rollup=rollup(100, 50, 40, 10))

    calls = {"n": 0}

    def sleep(_s):
        calls["n"] += 1
        appear(None)

    monkeypatch.setattr("time.sleep", sleep)
    assert mem_report.main(["--pid", "100", "--watch", "6", "--count", "2",
                            "--proc-root", str(proc_tree)]) == 0
    assert "new process" in capsys.readouterr().out
