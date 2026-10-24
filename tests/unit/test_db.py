import threading
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, select, text

from applypilot.core.db import make_engine, make_session_factory, session_scope, sqlite_url, upgrade
from applypilot.core.models import Base, Event, Job

EXPECTED = {
    "profile_versions", "jobs", "scores", "resumes", "applications", "field_memory",
    "action_cache", "llm_calls", "tasks", "outcomes", "events",
}  # fmt: skip


def _db(tmp_path: Path):  # type: ignore[no-untyped-def]
    url = sqlite_url(tmp_path / "t.sqlite")
    upgrade(url)
    return make_engine(url)


def test_migration_creates_every_section6_table(tmp_path: Path) -> None:
    engine = _db(tmp_path)
    assert set(inspect(engine).get_table_names()) >= EXPECTED


def test_models_and_migrations_agree(tmp_path: Path) -> None:
    engine = _db(tmp_path)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def test_wal_and_pragmas_on_every_connection(tmp_path: Path) -> None:
    engine = _db(tmp_path)
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert conn.execute(text("PRAGMA busy_timeout")).scalar() == 30000


def test_upgrade_is_idempotent(tmp_path: Path) -> None:
    url = sqlite_url(tmp_path / "t.sqlite")
    upgrade(url)
    upgrade(url)


def test_concurrent_writers_do_not_lose_rows(tmp_path: Path) -> None:
    engine = _db(tmp_path)
    factory = make_session_factory(engine)
    errors: list[BaseException] = []

    def writer(prefix: str) -> None:
        try:
            for i in range(25):
                with session_scope(factory) as s:
                    s.add(Job(id=f"{prefix}{i}", source="manual_link"))
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(p,)) for p in "abcd"]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with session_scope(factory) as s:
        assert len(s.scalars(select(Job)).all()) == 100


def test_session_scope_rolls_back_on_error(tmp_path: Path) -> None:
    factory = make_session_factory(_db(tmp_path))
    try:
        with session_scope(factory) as s:
            s.add(Event(job_id="j", to_state="new"))
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    with session_scope(factory) as s:
        assert s.scalars(select(Event)).all() == []


def test_job_defaults(tmp_path: Path) -> None:
    factory = make_session_factory(_db(tmp_path))
    with session_scope(factory) as s:
        s.add(Job(id="j1", source="discovery"))
    with session_scope(factory) as s:
        job = s.get(Job, "j1")
        assert job is not None and job.state == "new" and job.fetched_at
