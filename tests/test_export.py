"""tools/export.py against a fake inbox and a local bare remote (no network, no gh)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import export  # noqa: E402

CSV = b"\x1f\x8bfake-gzip"


def git(*args, cwd) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return out.stdout


def row(n: int, who="a1b2c3d4e5f60718", kind="capture", csv=True) -> dict:
    return {
        "id": f"id-{n}",
        "contributor": who,
        "kind": kind,
        "local_id": f"20261126-1{n:05d}-cs2" if kind == "capture" else f"x{n}~y{n}",
        "schema": 1,
        "app_version": "0.0.1",
        "game": "Counter-Strike 2",
        "exe": "cs2.exe",
        "created_at": "2026-11-26T10:00:00+00:00",
        "updated_at": f"2026-11-26T10:00:{n:02d}.000000+00:00",
        "data": {"n": n},
        "csv_sha256": hashlib.sha256(CSV).hexdigest() if csv else None,
        "csv_bytes": len(CSV) if csv else None,
        "csv_url": "https://example.invalid/csv" if csv else None,
        "csv_archive": None,
    }


class FakeInbox:
    def __init__(self, rows, deletions=(), renames=()):
        self.rows, self.deletions, self.acks, self.done = list(rows), list(deletions), [], []
        self.renames = list(renames)

    def __call__(self, token, body):
        assert token == "token"
        if body["action"] == "done":
            self.done.append(body)
            return {"ok": True, "release": len(self.done), "ari": "sent"}
        if body["action"] == "pull":
            after = body.get("after") or ""
            rows = [r for r in self.rows if r["updated_at"] > after][: body["limit"]]
            return {"rows": rows, "deletions": self.deletions, "renames": self.renames}
        self.acks += body["rows"]
        acked = {a["id"] for a in body["rows"]}
        self.rows = [r for r in self.rows if r["id"] not in acked]
        return {"ok": True, "acked": len(body["rows"])}


class FakeReleases:
    assets: dict[str, set[str]] = {}

    def __init__(self, dry):
        pass

    def upload(self, data, name, month):
        tag = f"csv-{month}"
        self.assets.setdefault(tag, set()).add(name)
        return f"{tag}/{name}"

    def delete_prefix(self, prefix):
        gone = 0
        for names in self.assets.values():
            for n in [n for n in names if n.startswith(prefix + "_")]:
                names.discard(n)
                gone += 1
        return gone


@pytest.fixture
def repo(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    git("config", "user.email", "t@example.invalid", cwd=work)
    git("config", "user.name", "t", cwd=work)
    (work / "README.md").write_text("main\n")
    git("add", ".", cwd=work)
    git("commit", "-qm", "main", cwd=work)
    git("push", "-q", "origin", "HEAD:main", cwd=work)
    monkeypatch.chdir(work)
    monkeypatch.setattr(export, "WORK", Path("dataset"))
    monkeypatch.setattr(export, "oidc_token", lambda: "token")
    monkeypatch.setattr(export, "download", lambda url: CSV)
    monkeypatch.setattr(export, "Releases", FakeReleases)
    FakeReleases.assets = {}
    return origin


def branch_files(origin: Path) -> list[str]:
    return sorted(git("ls-tree", "-r", "--name-only", "data", cwd=origin).split())


def test_export_publishes_rows_archives_csvs_and_acks(repo, monkeypatch):
    inbox = FakeInbox([row(1), row(2), row(3, kind="comparison", csv=False)])
    monkeypatch.setattr(export, "call", inbox)
    assert export.main([]) == 0
    files = branch_files(repo)
    assert "captures/cs2/a1b2c3d4e5f60718/20261126-100001-cs2.json" in files
    assert "comparisons/cs2/a1b2c3d4e5f60718/x3~y3.json" in files
    assert "stats.json" in files and "README.md" in files
    rec = json.loads(
        git("show", "data:captures/cs2/a1b2c3d4e5f60718/20261126-100001-cs2.json", cwd=repo)
    )
    assert rec["csv"]["url"].endswith("/csv-2026-11/a1b2c3d4e5f60718_20261126-100001-cs2.csv.gz")
    assert rec["data"] == {"n": 1}
    assert len(inbox.acks) == 3 and inbox.acks[0]["csv_archive"].startswith("csv-2026-11/")
    assert "csv_archive" not in inbox.acks[2]  # the comparison has no CSV
    stats = json.loads(git("show", "data:stats.json", cwd=repo))
    assert stats["captures"] == 2 and stats["comparisons"] == 1 and stats["contributors"] == 1
    assert len(git("rev-list", "data", cwd=repo).split()) == 1


def test_pages_through_more_than_one_pull(repo, monkeypatch):
    monkeypatch.setattr(export, "PAGE", 2)
    inbox = FakeInbox([row(n) for n in range(1, 6)])
    monkeypatch.setattr(export, "call", inbox)
    export.main([])
    assert len([f for f in branch_files(repo) if f.startswith("captures/")]) == 5


def test_deletions_remove_files_and_assets_and_leave_no_history(repo, monkeypatch):
    other = "ffffeeeeddddcccc"
    monkeypatch.setattr(export, "call", FakeInbox([row(1), row(2, who=other)]))
    export.main([])
    assert any(other in f for f in branch_files(repo))
    monkeypatch.setattr(export, "call", FakeInbox([], deletions=[{"contributor": other}]))
    export.main([])
    files = branch_files(repo)
    assert not any(other in f for f in files)
    assert any("a1b2c3d4e5f60718" in f for f in files)
    assert not any(n.startswith(other) for names in FakeReleases.assets.values() for n in names)
    assert len(git("rev-list", "data", cwd=repo).split()) == 1  # a new root, the old one is gone
    assert "contributors/a1b2c3d4e5f60718.md" in files  # their page goes with their data


def test_an_idle_run_pushes_nothing(repo, monkeypatch):
    monkeypatch.setattr(export, "call", FakeInbox([row(1)]))
    export.main([])
    first = git("rev-parse", "data", cwd=repo)
    monkeypatch.setattr(export, "call", FakeInbox([]))
    export.main([])
    assert git("rev-parse", "data", cwd=repo) == first


def test_a_bad_checksum_keeps_the_csv_in_the_inbox(repo, monkeypatch):
    bad = row(1)
    bad["csv_sha256"] = "0" * 64
    inbox = FakeInbox([bad])
    monkeypatch.setattr(export, "call", inbox)
    export.main([])
    rec = json.loads(
        git("show", "data:captures/cs2/a1b2c3d4e5f60718/20261126-100001-cs2.json", cwd=repo)
    )
    assert rec["csv"] is None and "csv_archive" not in inbox.acks[0]


def test_a_run_fails_when_the_inbox_refuses_the_acks(repo, monkeypatch):
    inbox = FakeInbox([row(1), row(2)])

    def refusing(token, body):
        reply = inbox(token, body)
        return {"ok": True, "acked": 0} if body["action"] == "ack" else reply

    monkeypatch.setattr(export, "call", refusing)
    assert export.main([]) == 1


def test_stats_count_benchmarks_bundles_and_settings_per_game(repo, monkeypatch):
    rows = [row(1), row(2), row(3), row(4, kind="comparison", csv=False)]
    rows[0]["data"] = {"user": {"benchmark": "Dust  Benchmark", "bundle": "b1", "label": "Base"},
                       "game": {"build": "26879581"}, "game_settings": {"settings": [["a", "1"]]}}
    rows[1]["data"] = {"user": {"benchmark": "Dust Benchmark", "bundle": "b1"},
                       "game": {"build": "26879581"}}
    rows[2]["data"] = {"user": {}}  # fmt: skip
    monkeypatch.setattr(export, "call", FakeInbox(rows))
    assert export.main([]) == 0
    stats = json.loads(git("show", "data:stats.json", cwd=repo))
    assert stats["by_game"]["cs2"] == {
        "captures": 3,
        "comparisons": 1,
        "benchmarks": {"Dust Benchmark": 2},
        "untagged": 1,
        "bundles": 1,
        "bundled": 2,
        "labelled": 1,
        "settings_read": 1,
        "builds": ["26879581"],
    }


def test_a_finished_release_is_reported_with_its_run_and_mode(repo, monkeypatch):
    monkeypatch.setenv("NOTIFY", "daily")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    inbox = FakeInbox([row(1), row(2)])
    monkeypatch.setattr(export, "call", inbox)
    assert export.main([]) == 0
    (done,) = inbox.done
    assert done["notify"] == "daily" and done["event"] == "workflow_dispatch"
    assert done["run"] == "https://github.com/melle62/frametrace-data/actions/runs/42"
    assert done["pulled"] == 2 and done["acked"] == 2 and done["pushed"] is True
    assert done["stats"]["captures"] == 2


def test_an_idle_release_is_reported_too_and_unknown_modes_mean_none(repo, monkeypatch):
    monkeypatch.setenv("NOTIFY", "loud")
    inbox = FakeInbox([])
    monkeypatch.setattr(export, "call", inbox)
    assert export.main([]) == 0
    assert inbox.done[0]["notify"] == "none" and inbox.done[0]["pulled"] == 0


def test_a_failed_report_doesnt_fail_the_published_release(repo, monkeypatch):
    inbox = FakeInbox([row(1)])

    def no_done(token, body):
        if body["action"] == "done":
            raise OSError("HTTP Error 400: action must be pull or ack")
        return inbox(token, body)

    monkeypatch.setattr(export, "call", no_done)
    assert export.main([]) == 0
    assert "captures/cs2/a1b2c3d4e5f60718/20261126-100001-cs2.json" in branch_files(repo)


def test_a_failed_run_reports_no_release(repo, monkeypatch):
    inbox = FakeInbox([row(1), row(2)])

    def refusing(token, body):
        reply = inbox(token, body)
        return {"ok": True, "acked": 0} if body["action"] == "ack" else reply

    monkeypatch.setattr(export, "call", refusing)
    assert export.main([]) == 1
    assert inbox.done == []


def test_system_tests_are_published_by_cpu_and_counted(repo, monkeypatch):
    test = row(5, kind="systest", csv=False)
    test.update(local_id="20261201-141500-tweaks", game=None, exe=None,
                cpu="AMD Ryzen 7 7800X3D 8-Core Processor")  # fmt: skip
    inbox = FakeInbox([row(1), test])
    monkeypatch.setattr(export, "call", inbox)
    assert export.main([]) == 0
    cpu = "amd-ryzen-7-7800x3d-8-core-processor"
    path = f"systests/{cpu}/a1b2c3d4e5f60718/20261201-141500-tweaks.json"
    assert path in branch_files(repo)
    rec = json.loads(git("show", f"data:{path}", cwd=repo))
    assert rec["kind"] == "systest" and rec["csv"] is None
    stats = json.loads(git("show", "data:stats.json", cwd=repo))
    assert stats["systests"] == 1 and stats["captures"] == 1 and stats["contributors"] == 1
    assert stats["systest_cpus"] == {cpu: 1}
    assert "1 system tests" in git("log", "-1", "--format=%s", "data", cwd=repo)
    page = git("show", "data:contributors/a1b2c3d4e5f60718.md", cwd=repo)
    assert "1 capture, 0 comparisons and 1 system test, the newest" in page
    assert f"| [`20261201-141500-tweaks`](../{path}) | `{cpu}` |" in page
    index = git("show", "data:contributors/README.md", cwd=repo)
    assert "| [`a1b2c3d4e5f60718`](a1b2c3d4e5f60718.md) | 1 | 0 | 1 |" in index

    # a kind this export doesn't know stays in the inbox (not acknowledged), the rest goes on
    later = row(6, kind="benchmark-2030", csv=False)
    inbox = FakeInbox([later, row(7)])
    monkeypatch.setattr(export, "call", inbox)
    assert export.main([]) == 0
    assert [a["id"] for a in inbox.acks] == ["id-7"]

    # deleting the contributor removes their system tests too
    monkeypatch.setattr(export, "call", FakeInbox([], [{"contributor": "a1b2c3d4e5f60718"}]))
    assert export.main([]) == 0
    assert not [f for f in branch_files(repo) if f.startswith(("systests/", "captures/"))]


def test_a_renamed_contributor_keeps_its_files_under_the_new_key(repo, monkeypatch):
    """The key changed form on 2026-12-01: the inbox moves the rows, the export the files."""
    old, new = "a1b2c3d4e5f60718", "0123456789abcdef"
    monkeypatch.setattr(export, "call", FakeInbox([row(1), row(2, kind="comparison", csv=False)]))
    export.main([])
    renames = [{"from": old, "to": new}]
    monkeypatch.setattr(export, "call", FakeInbox([row(3, who=new)], renames=renames))
    assert export.main([]) == 0
    files = branch_files(repo)
    assert not any(old in f for f in files)
    assert f"captures/cs2/{new}/20261126-100001-cs2.json" in files
    assert f"captures/cs2/{new}/20261126-100003-cs2.json" in files
    assert f"comparisons/cs2/{new}/x2~y2.json" in files
    rec = json.loads(git("show", f"data:captures/cs2/{new}/20261126-100001-cs2.json", cwd=repo))
    assert rec["contributor"] == new
    assert rec["csv"]["url"].endswith(f"/{old}_20261126-100001-cs2.csv.gz")  # the asset stays
    first = git("rev-parse", "data", cwd=repo)
    monkeypatch.setattr(export, "call", FakeInbox([], renames=renames))
    export.main([])
    assert git("rev-parse", "data", cwd=repo) == first  # nothing left to move


def test_each_contributor_gets_a_page_and_the_list_names_them_all(repo, monkeypatch):
    other = "ffffeeeeddddcccc"
    rows = [row(1), row(2), row(3, who=other), row(4, kind="comparison", csv=False)]
    rows[0]["data"] = {"user": {"benchmark": "Dust Benchmark", "label": "[x](https://evil) |`a"}}
    rows[3]["data"] = {"verdict": "B is better for higher 1% lows."}
    monkeypatch.setattr(export, "call", FakeInbox(rows))
    assert export.main([]) == 0
    files = branch_files(repo)
    assert {"contributors/README.md", "contributors/a1b2c3d4e5f60718.md"} <= set(files)
    assert f"contributors/{other}.md" in files
    page = git("show", "data:contributors/a1b2c3d4e5f60718.md", cwd=repo)
    assert "2 captures and 1 comparison," in page
    assert (
        "| [`20261126-100001-cs2`](../captures/cs2/a1b2c3d4e5f60718/20261126-100001-cs2.json)"
        " | `Dust Benchmark` | `[x](https://evil) \\|'a` |"
    ) in page  # a label is a code span: never a link, never a new table column
    assert page.index("100002") < page.index("100001")  # newest first
    assert "| [`x4~y4`](../comparisons/cs2/a1b2c3d4e5f60718/x4~y4.json) | B is better" in page
    index = git("show", "data:contributors/README.md", cwd=repo)
    assert "| [`a1b2c3d4e5f60718`](a1b2c3d4e5f60718.md) | 2 | 1 |" in index
    assert f"| [`{other}`]({other}.md) | 1 | 0 |" in index
