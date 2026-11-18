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


def mkproc(root, pid, argv, ppid, rollup=None, smaps=None, threads=None,
           fdinfo=None):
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
    if threads is not None:  # list of comm names, one fake task dir per entry
        task = d / "task"
        task.mkdir()
        for i, name in enumerate(threads):
            tid = task / f"{pid}0{i:02d}"
            tid.mkdir()
            (tid / "comm").write_text(name + "\n")
    if fdinfo is not None:  # {fd number: file text}
        fds = d / "fdinfo"
        fds.mkdir()
        for num, text in fdinfo.items():
            (fds / str(num)).write_text(text)


AMDGPU_FDINFO = (
    "pos:\t0\nflags:\t0210002\nmnt_id:\t19\n\n"
    "drm-driver:\tamdgpu\ndrm-client-id:\t{cid}\ndrm-pdev:\t0000:03:00.0\n"
    "drm-total-cpu:\t0\ndrm-shared-cpu:\t0\ndrm-resident-cpu:\t0\n"
    "drm-total-gtt:\t{gtt} KiB\ndrm-resident-gtt:\t{gtt} KiB\n"
    "drm-total-vram:\t{vram} KiB\ndrm-shared-vram:\t16896 KiB\n"
    "drm-resident-vram:\t{vram} KiB\ndrm-purgeable-vram:\t12 MiB\n"
    "drm-engine-gfx:\t98474339126 ns\ndrm-engine-compute:\t44 ns\n")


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
               "PySide6/QtCore.abi3.so\nRss:                    900 kB\n"
               # anon maps hitting several histogram buckets:
               "80000-80100 rw-p 00000000 00:00 0\nRss:                 128 kB\n"
               "81000-8a000 rw-p 00000000 00:00 0\nRss:                9600 kB\n"
               "8b000-96000 rw-p 00000000 00:00 0\nRss:               22000 kB\n"
               "97000-97001 rw-p 00000000 00:00 0 [anon:llvm_alloc]\nRss:   2048 kB\n"),
           threads=["python", "riko-session", "riko-vad", "VizCompositorT",
                    "VizCompositorT", "Chrome_IOThread", "WorkerThread",
                    "WorkerThread", "WorkerThread", "alsa-capture"],
           fdinfo={24: AMDGPU_FDINFO.format(cid=150740, vram=1_823_496, gtt=8_576),
                   # second fd of the SAME client: identical totals repeated
                   25: AMDGPU_FDINFO.format(cid=150740, vram=1_823_496, gtt=8_576),
                   # second drm card (client-less legacy form)
                   31: ("drm-driver:\tvirtio_gpu\ndrm-memory-vram:\t1024 KiB\n"
                        "drm-memory-cpu:\t0 KiB\n")},
           )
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
               "880000-880001 rw-p 00000000 00:00 0\nRss:               263000 kB\n"),
           # the GPU context fd was passed down: the SAME client appears here
           fdinfo={12: AMDGPU_FDINFO.format(cid=150740, vram=1_823_496, gtt=8_576)})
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
    # with the anon maps summed the group ([anon] = 12+128+9600+22000 kB)
    # outranks libgallium's single 27000 kB map, so top=3 cuts libgallium
    assert any(m["mapping"] == "[anon]" and m["rss_kb"] == 31_740
               for m in browser["top_mappings"])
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


# ── round 2: GPU (drm fdinfo), threads, anon histogram ───────────────
def test_gpu_memory_dedupes_repeated_fds(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100)
    browser = next(p for p in report["processes"] if p["pid"] == 100)
    gpu = browser["gpu"]
    # two fds of client 150740 collapse into one client row, not double sums
    assert len(gpu["clients"]) == 2
    amdgpu = next(c for c in gpu["clients"] if c["driver"] == "amdgpu")
    assert amdgpu["client_id"] == "150740"
    assert amdgpu["stats"]["drm-total-vram"] == 1_823_496
    assert amdgpu["stats"]["drm-engine-gfx"] == 98_474_339_126  # ns, kept raw
    # summary: amdgpu totals + the legacy client-less virtio card
    assert gpu["summary_kb"] == {"vram_kb": 1_823_496 + 1024, "gtt_kb": 8_576}


def test_gpu_tree_totals_dedupe_across_processes(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100)
    renderer = next(p for p in report["processes"] if p["pid"] == 103)
    assert renderer["gpu"]["clients"][0]["client_id"] == "150740"  # passed fd
    # 150740 shows in BOTH processes but counts once; virtio 1024 once.
    assert report["gpu_totals_kb"]["vram_kb"] == 1_823_496 + 1024
    assert report["gpu_totals_kb"]["gtt_kb"] == 8_576
    # per-process numbers stay as read (the renderer really maps that client)
    assert renderer["gpu"]["summary_kb"]["vram_kb"] == 1_823_496


def test_processes_without_drm_fds_have_no_gpu_key(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100)
    zygote = next(p for p in report["processes"] if p["pid"] == 101)
    assert "gpu" not in zygote


def test_thread_counts_and_grouped_names(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100)
    browser = next(p for p in report["processes"] if p["pid"] == 100)
    assert browser["thread_count"] == 10
    assert report["total_threads"] == 10  # others have no task dir in fixture
    names = {n["comm"]: n["count"] for n in browser["threads"]["names"]}
    assert names == {"WorkerThread": 3, "VizCompositorT": 2, "python": 1,
                     "riko-session": 1, "riko-vad": 1, "Chrome_IOThread": 1,
                     "alsa-capture": 1}
    assert browser["threads"]["distinct_names"] == 7


def test_thread_names_capped_with_remainder_note(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100, top=2)
    browser = next(p for p in report["processes"] if p["pid"] == 100)
    assert len(browser["threads"]["names"]) == 2  # WorkerThread, VizCompositorT
    text = mem_report.format_report(report)
    assert "threads (10): WorkerThreadx3, VizCompositorTx2 (+5 more names)" in text


def test_anon_histogram_buckets(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100)
    browser = next(p for p in report["processes"] if p["pid"] == 100)
    hist = browser["anon_histogram"]
    buckets = {b["bucket"]: (b["count"], b["rss_kb"]) for b in hist["buckets"]}
    # 12 kB + 128 kB share the < 64 kB / 64 kB - 1 MB buckets,
    # named [anon:llvm_alloc] counts too, [heap] is its own row.
    assert buckets["< 64 kB"] == (1, 12)
    assert buckets["64 kB - 1 MB"] == (1, 128)
    assert buckets["1 MB - 8 MB"] == (1, 2048)      # [anon:llvm_alloc]
    assert buckets["8 MB - 64 MB"] == (2, 9600 + 22000)
    assert buckets["[heap]"] == (1, 48000)
    # anon total EXCLUDES [heap] (named + unnamed anon only)
    assert hist["anon_total_kb"] == 12 + 128 + 2048 + 9600 + 22000
    # zygote/renderer keep a histogram too (browser + renderer kinds)
    renderer = next(p for p in report["processes"] if p["pid"] == 103)
    assert renderer["anon_histogram"]["anon_total_kb"] == 1020000 + 33000 + 263000


def test_gpu_threads_and_histogram_in_text(proc_tree):
    report = mem_report.build_report(str(proc_tree), 100)
    text = mem_report.format_report(report)
    assert "GPU memory (unique drm clients, kB): gtt=8576  vram=1824520" in text
    assert "gpu (2 drm client(s)): gtt=8576 kB  vram=1824520 kB" in text
    assert "anon maps (33788 kB total)" in text
    assert "Thr" in text.splitlines()[1]


def test_json_carries_gpu_threads_histogram(proc_tree, capsys):
    assert mem_report.main(["--pid", "100", "--json", "--proc-root",
                            str(proc_tree)]) == 0
    data = json.loads(capsys.readouterr().out)
    browser = next(p for p in data["processes"] if p["pid"] == 100)
    assert browser["gpu"]["summary_kb"]["vram_kb"] == 1_823_496 + 1024
    assert browser["thread_count"] == 10
    assert browser["anon_histogram"]["buckets"]
    assert data["total_threads"] == 10
    assert data["gpu_totals_kb"]["vram_kb"] == 1_823_496 + 1024


# ---- cmdline secret redaction (the Soloist API key leaked via -k) ---------
def test_redact_cmdline_rules():
    r = mem_report.redact_cmdline
    assert r(["python", "desktop.py", "-k", "SECRET"]) == \
        ["python", "desktop.py", "-k", "<redacted>"]
    assert r(["python", "desktop.py", "--soloist-key", "SECRET"]) == \
        ["python", "desktop.py", "--soloist-key", "<redacted>"]
    assert r(["x", "--api-key=SECRET", "--type=renderer"]) == \
        ["x", "--api-key=<redacted>", "--type=renderer"]
    assert r(["x", "--token", "T0K", "--api_token=T0K2"]) == \
        ["x", "--token", "<redacted>", "--api_token=<redacted>"]
    assert r(["x", "-kSECRET"]) == ["x", "-k<redacted>"]
    # near-miss flag names keep their values
    assert r(["x", "--monkey", "banana", "--keyboard", "us", "-l", "x"]) == \
        ["x", "--monkey", "banana", "--keyboard", "us", "-l", "x"]
    # trailing flag with no value: nothing invented
    assert r(["x", "--key"]) == ["x", "--key"]


def test_cmdline_secrets_never_reach_text_or_json_output(tmp_path, capsys):
    root = tmp_path / "proc"
    root.mkdir()
    mkproc(root, 100, [PY, "desktop.py", "-k", "SEKRIT-1", "--soloist-key", "SEKRIT-2",
                       "--token=SEKRIT-3"], ppid=1,
           rollup=rollup(1000, 900))
    mkproc(root, 101, ["QtWebEngineProcess --type=renderer --api-key SEKRIT-4"],
           ppid=100, rollup=rollup(500, 400))
    assert mem_report.find_app_pids(str(root), exclude_pid=99) == [100]  # detection intact
    red = mem_report.read_cmdline(str(root), 100)
    assert "SEKRIT-1" not in red and "SEKRIT-2" not in red and "SEKRIT-3" not in red
    assert " ".join(red).count("<redacted>") == 3
    report = mem_report.build_report(str(root), 100)
    text = mem_report.format_report(report)
    json_text = json.dumps(report)
    for secret in ("SEKRIT-1", "SEKRIT-2", "SEKRIT-3", "SEKRIT-4"):
        assert secret not in text
        assert secret not in json_text
    assert "<redacted>" in text and "<redacted>" in json_text
    assert mem_report.main(["--pid", "100", "--proc-root", str(root)]) == 0
    assert "SEKRIT" not in capsys.readouterr().out
