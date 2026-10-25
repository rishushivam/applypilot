import sqlite3
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from applypilot.apply.snapshot import sanitize_html
from applypilot.backup import latest_backup_age_hours, run_backup
from applypilot.core.logging import RotatingLogFile


def make_data(d: Path) -> None:
    con = sqlite3.connect(d / "db.sqlite")
    con.execute("create table t(x)")
    con.execute("insert into t values (1)")
    con.commit()
    con.close()
    (d / "resumes").mkdir()
    (d / "resumes" / "a.pdf").write_bytes(b"pdf")
    (d / "fixed_answers.yaml").write_text("x: 1")
    (d / ".env").write_text("SECRET=1")
    (d / "chrome-profile").mkdir()
    (d / "chrome-profile" / "Cookies").write_text("c")


def names(path: Path) -> list[str]:
    with tarfile.open(path) as t:
        return t.getnames()


def test_backup_copies_db_resumes_and_files_but_never_secrets(tmp_path: Path) -> None:
    make_data(tmp_path)
    res = run_backup(tmp_path)
    assert len(res.made) == 3
    out = tmp_path / "backups"
    db = next(out.glob("db-*.sqlite"))
    assert sqlite3.connect(db).execute("select x from t").fetchone() == (1,)
    everything = names(next(out.glob("resumes-*"))) + names(next(out.glob("files-*")))
    assert not any(".env" in n or "chrome-profile" in n for n in everything)
    assert any(n.endswith("a.pdf") for n in everything)
    assert oct(out.stat().st_mode & 0o777) == "0o700"


def test_backup_keeps_only_the_newest(tmp_path: Path) -> None:
    make_data(tmp_path)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(4):
        run_backup(tmp_path, keep=2, now=base + timedelta(days=i))
    assert len(list((tmp_path / "backups").glob("db-*"))) == 2
    age = latest_backup_age_hours(tmp_path, now=base + timedelta(days=3, hours=5))
    assert age is not None and 4.9 < age < 5.1


def test_backup_without_a_database_does_not_crash(tmp_path: Path) -> None:
    res = run_backup(tmp_path)
    assert "no database yet" in res.skipped
    assert latest_backup_age_hours(tmp_path) is None


def test_log_file_rotates_and_drops_the_oldest(tmp_path: Path) -> None:
    p = tmp_path / "logs" / "a.jsonl"
    f = RotatingLogFile(p, max_bytes=50, keep=2)
    for i in range(20):
        f.write(f"line {i:02d} " + "x" * 20 + "\n")
    f.close()
    files = sorted(x.name for x in p.parent.iterdir())
    assert files == ["a.jsonl", "a.jsonl.1", "a.jsonl.2"]
    assert "line 19" in p.read_text()


def test_sanitize_removes_scripts_tokens_emails_and_phones() -> None:
    html = (
        '<script>var t="abc"</script><input type="hidden" name="csrf" value="SECRET">'
        '<label>Email jane@corp.com</label><p>Call +91 98765 43210</p><input name="first_name">'
    )
    out = sanitize_html(html)
    assert "SECRET" not in out and "abc" not in out
    assert "jane@corp.com" not in out and "98765" not in out
    assert 'name="first_name"' in out
