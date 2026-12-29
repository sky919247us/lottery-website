"""
手動觸發預告爬蟲的權限測試
爬蟲本身以假函式取代，不會連到台彩
"""

import pytest
from fastapi.testclient import TestClient

from app import main
from app.model.admin import ROLE_ADMIN, ROLE_MERCHANT, ROLE_SUPER_ADMIN, AdminUser
from app.model.database import get_db
from app.service.admin_auth_service import create_admin_jwt

URL = "/api/admin/crawl-preview"


@pytest.fixture
def crawls(monkeypatch):
    """記錄爬蟲被觸發的次數"""
    calls = []

    async def _fake_crawler():
        calls.append(1)
        return 3

    monkeypatch.setattr(main, "run_preview_crawler", _fake_crawler)
    return calls


@pytest.fixture
def api(db_session):
    # 不用 with：略過 startup，避免啟動排程器與寫入實際資料庫
    main.app.dependency_overrides[get_db] = lambda: db_session
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


def _auth(db_session, role: str) -> dict[str, str]:
    admin = AdminUser(username=f"u_{role}", passwordHash="x", passwordSalt="x", role=role)
    db_session.add(admin)
    db_session.commit()
    return {"Authorization": f"Bearer {create_admin_jwt(admin.id, role)}"}


def test_anonymous_is_rejected(api, crawls):
    assert api.post(URL).status_code == 401
    assert crawls == []


def test_invalid_token_is_rejected(api, crawls):
    assert api.post(URL, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert crawls == []


@pytest.mark.parametrize("role", [ROLE_ADMIN, ROLE_MERCHANT])
def test_other_roles_are_rejected(api, crawls, db_session, role):
    assert api.post(URL, headers=_auth(db_session, role)).status_code == 403
    assert crawls == []


def test_super_admin_can_trigger(api, crawls, db_session):
    resp = api.post(URL, headers=_auth(db_session, ROLE_SUPER_ADMIN))
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "count": 3}
    assert crawls == [1]
