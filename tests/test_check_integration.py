# ruff: noqa: S608
"""``check`` against real servers in Docker: a good role versus a role with no grants."""

import pytest

from backup_ledger.agent import check
from backup_ledger.agent.sources.base import SourceContext
from backup_ledger.common.config import MysqlSource, PostgresSource

pytestmark = pytest.mark.integration


def _ctx(environ):
    import logging

    return SourceContext(job="j", run_id="check", environ=environ, log=logging.getLogger("t"))


@pytest.mark.dbs("postgres")
def test_postgres_good_role_vs_no_grant_role(tmp_path, postgres_server):
    srv = postgres_server
    wrap = srv.wrappers(tmp_path / "wrap")
    db = srv.unique("chk")
    good_r, bad_r, partial_r = (srv.unique(r) for r in ("good", "bad", "partial"))
    srv.sql(f"CREATE DATABASE {db}")
    srv.sql(
        "CREATE TABLE public.t1 (id int); CREATE TABLE public.t2 (id int); "
        f"CREATE ROLE {good_r} LOGIN PASSWORD 'pw' IN ROLE pg_read_all_data; "
        f"CREATE ROLE {bad_r} LOGIN PASSWORD 'pw'; "
        f"CREATE ROLE {partial_r} LOGIN PASSWORD 'pw'; GRANT SELECT ON public.t1 TO {partial_r};",
        database=db,
    )
    env = {"PG_PW": "pw", "BL_PG_BIN_DIR": str(wrap)}

    def run(user: str):
        cfg = PostgresSource(
            name="db", type="postgres", host="127.0.0.1", port=srv.port,
            database=db, user=user, password_env="PG_PW", pg_major=17,
        )  # fmt: skip
        return check.check_postgres(cfg, _ctx(env))

    good = run(good_r)
    assert good.status == check.OK, good.details
    assert "server PostgreSQL 17." in good.summary

    bad = run(bad_r)
    assert bad.status == check.FAIL
    assert "cannot read: public.t1" in bad.details and "cannot read: public.t2" in bad.details

    partial = run(partial_r)
    assert partial.status == check.FAIL
    assert "cannot read: public.t2" in partial.details
    assert "cannot read: public.t1" not in partial.details

    wrong = PostgresSource(
        name="db", type="postgres", host="127.0.0.1", port=srv.port, database=db,
        user=good_r, password_env="PG_PW_WRONG", pg_major=17,
    )  # fmt: skip
    res = check.check_postgres(wrong, _ctx({**env, "PG_PW_WRONG": "nope"}))
    assert res.status == check.FAIL and res.summary == "cannot query the database"


@pytest.mark.dbs("mysql", "mariadb")
@pytest.mark.parametrize("flavor", ["mysql", "mariadb"])
def test_mysql_good_user_vs_no_grant_user(tmp_path, request, flavor):
    srv = request.getfixturevalue(f"{flavor}_server")
    wrap = srv.wrappers(tmp_path / "wrap")
    db = srv.unique("chk")
    good_u, bad_u, noview_u = (srv.unique(u) for u in ("good", "bad", "noview"))
    srv.sql(f"CREATE DATABASE {db}")
    srv.sql(
        f"CREATE TABLE {db}.t1 (id int); CREATE VIEW {db}.v1 AS SELECT id FROM {db}.t1; "
        f"CREATE USER '{good_u}'@'%' IDENTIFIED BY 'pw'; "
        f"GRANT SELECT, SHOW VIEW, TRIGGER, EVENT, LOCK TABLES ON {db}.* TO '{good_u}'@'%'; "
        f"CREATE USER '{bad_u}'@'%' IDENTIFIED BY 'pw'; GRANT USAGE ON *.* TO '{bad_u}'@'%'; "
        f"CREATE USER '{noview_u}'@'%' IDENTIFIED BY 'pw'; "
        f"GRANT SELECT ON {db}.* TO '{noview_u}'@'%';"
    )
    env = {"MY_PW": "pw", "BL_MYSQL_BIN_DIR": str(wrap)}

    def run(user: str):
        cfg = MysqlSource(
            name="db", type="mysql", host="127.0.0.1", port=srv.port, database=db,
            user=user, password_env="MY_PW", flavor=flavor,
        )  # fmt: skip
        return check.check_mysql(cfg, _ctx(env))

    good = run(good_u)
    assert good.status in (check.OK, check.WARN), good.details
    assert "succeeded" in good.summary

    bad = run(bad_u)
    assert bad.status == check.FAIL, bad.summary
    assert any("denied" in d.lower() for d in bad.details)

    noview = run(noview_u)
    assert noview.status == check.FAIL
