"""Console account tile diagnostics.

The render test uses a throwaway in-memory database. The live account test
requires explicit opt-in on an isolated demo terminal, never a terminal the
scanner already owns. Test collection does not connect to MT5.
"""
import os
import re
from dataclasses import replace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.web import create_app
from config import get_settings
from database.models import Base
from database.repository import Repository

from test_web import _sign_in


def _throwaway_repo():
    """An in-memory database, so the diagnostic never touches the real file."""
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    return Repository(session=maker())


def test_print_dashboard_account_tile():
    repo = _throwaway_repo()
    app = create_app(settings=replace(get_settings(),
                                      flask_secret_key="test-secret"),
                     repository=repo, setup_db=False)
    client = app.test_client()
    _sign_in(client, repo)               # the console is admin-only now

    resp = client.get("/console")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    for pat, label in [
        (r'id="account-balance"[^>]*>\s*([^<]*)<', "balance tile"),
        (r'id="account-fetched"[^>]*>\s*([^<]*)<', "fetched"),
        (r'id="account-who"[^>]*>\s*([^<]*)<', "who"),
        (r'id="account-equity"[^>]*>\s*([^<]*)<', "equity tile"),
    ]:
        m = re.search(pat, html)
        print(f"  {label} = {m.group(1).strip()!r}" if m else f"  {label} NOT FOUND")


@pytest.mark.skipif(os.environ.get("RUN_LIVE_MT5_DIAGNOSTIC") != "1",
                    reason="manual MT5 account diagnostic requires isolated demo opt-in")
def test_live_mt5_account_read():
    """Prove the server-side path returns the real MT5 account."""
    from runner import JobManager

    jm = JobManager()
    try:
        jm.request_account_refresh()
        state = jm.wait_for_account(timeout=30)
        assert state["state"] == "done"
        assert state["balance"] is not None
    finally:
        jm.shutdown()
