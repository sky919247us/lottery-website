"""
新預告款 LINE 通知測試
所有測試都攔截 requests.post，不會真的呼叫 LINE API
"""

import asyncio

import pytest
from sqlalchemy.orm import sessionmaker

from app.model.database import Scratchcard
from app.model.preview_notification import PreviewNotification
from app.service import crawler_service, line_notify

ADMIN_ID = "U" + "a" * 32


def _card(game_id: str, name: str = "測試款", issue_date: str = "199/01/01", **extra) -> dict:
    return {
        "gameId": game_id, "name": name, "price": 200,
        "maxPrize": "NT$2,000,000", "maxPrizeAmount": 2000000,
        "issueDate": issue_date, "totalIssued": 0, "overallWinRate": "",
        "isPreview": True, "imageUrl": "https://cdn.example.com/a.jpg", "prizes": [],
        **extra,
    }


class _Response:
    def __init__(self, status_code: int):
        self.status_code = status_code
        self.text = ""


@pytest.fixture
def env(db_session, monkeypatch):
    """接上測試 DB、設好站長 ID，並記錄送往 LINE 的 payload"""
    class Env:
        sent: list[dict] = []
        status = 200
        db = db_session

        def crawl(self, *cards: dict) -> int:
            """模擬一次預告爬蟲（每次給全新的 dict，因為 save_to_database 會改動它）"""
            async def _fetch():
                return [dict(c, prizes=[]) for c in cards]
            monkeypatch.setattr(crawler_service, "fetch_preview_scratchcards", _fetch)
            return asyncio.run(crawler_service.run_preview_crawler())

        def notified_ids(self) -> set[str]:
            self.db.expire_all()
            return {r.gameId for r in self.db.query(PreviewNotification).all()}

    e = Env()
    e.sent = []

    def _post(url, json, headers, timeout):
        e.sent.append(json)
        if isinstance(e.status, Exception):
            raise e.status
        return _Response(e.status)

    monkeypatch.setattr(crawler_service, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(line_notify, "LINE_TOKEN", "test-token")
    monkeypatch.setattr(line_notify.requests, "post", _post)
    monkeypatch.setenv("LINE_ADMIN_USER_ID", ADMIN_ID)
    return e


def test_new_preview_notifies_admin_once(env):
    """新預告款通知一次，第二次爬蟲不再通知"""
    env.crawl(_card("g1", "金磚疊疊樂"))
    env.crawl(_card("g1", "金磚疊疊樂"))
    assert len(env.sent) == 1
    assert env.sent[0]["to"] == ADMIN_ID
    assert "金磚疊疊樂" in env.sent[0]["messages"][0]["altText"]
    assert env.notified_ids() == {"g1"}


def test_no_repeat_when_card_disappears_and_returns(env):
    """單款詳情抓取失敗會讓它暫時被刪掉，恢復後不可當成新款再通知"""
    env.crawl(_card("g1"), _card("g2"))
    env.crawl(_card("g2"))
    assert {c.gameId for c in env.db.query(Scratchcard)} == {"g2"}
    env.crawl(_card("g1"), _card("g2"))
    assert len(env.sent) == 1


def test_empty_list_keeps_upcoming_previews(env):
    """台彩清單抓不到時，還沒上市的預告款要留著，已上市的照清"""
    env.crawl(_card("g1"), _card("g2"))
    env.db.query(Scratchcard).filter_by(gameId="g2").update({"issueDate": "100/01/01"})
    env.db.commit()
    env.crawl()
    env.db.expire_all()
    assert {c.gameId for c in env.db.query(Scratchcard)} == {"g1"}


def test_only_new_card_is_sent(env):
    """已通知過的款式不會跟著新款再推一次"""
    env.crawl(_card("g1", "舊款"))
    env.crawl(_card("g1", "舊款"), _card("g2", "新款"))
    assert len(env.sent) == 2
    assert "新款" in env.sent[1]["messages"][0]["altText"]
    assert "舊款" not in env.sent[1]["messages"][0]["altText"]


def test_multiple_cards_in_one_push(env):
    """同時多款合併成一次推播"""
    env.crawl(*[_card(f"g{i}") for i in range(13)])
    assert len(env.sent) == 1
    bubbles = [len(m["contents"]["contents"]) for m in env.sent[0]["messages"]]
    assert bubbles == [12, 1]


def test_already_launched_card_is_skipped(env):
    """已到上市日但還掛在預告清單上的款式不通知"""
    env.crawl(_card("g1", issue_date="100/01/01"))
    assert env.sent == []
    assert env.notified_ids() == set()


def test_unknown_issue_date_still_notifies(env):
    """台彩還沒公布上市日也要通知"""
    env.crawl(_card("g1", issue_date=""))
    assert len(env.sent) == 1
    assert "未公布" in str(env.sent[0])


@pytest.mark.parametrize("failure", [500, ConnectionError("boom")])
def test_failed_send_retries_next_run(env, failure):
    """發送失敗：爬蟲照常完成、不留紀錄，下次重試"""
    env.status = failure
    assert env.crawl(_card("g1")) == 1
    assert env.db.query(Scratchcard).count() == 1
    assert env.notified_ids() == set()

    env.status = 200
    env.crawl(_card("g1"))
    assert len(env.sent) == 2
    assert env.notified_ids() == {"g1"}


def test_without_admin_id_nothing_is_sent_or_recorded(env, monkeypatch):
    """沒設定站長 ID 就略過，且不留紀錄（之後設定好才會通知）"""
    monkeypatch.setenv("LINE_ADMIN_USER_ID", "")
    assert env.crawl(_card("g1")) == 1
    assert env.sent == []
    assert env.notified_ids() == set()


def test_notify_crash_does_not_break_crawler(env, monkeypatch):
    """通知程式本身出錯也不影響爬蟲"""
    def _boom(*_):
        raise RuntimeError("boom")
    monkeypatch.setattr(line_notify, "notify_new_previews", _boom)
    assert env.crawl(_card("g1")) == 1
    assert env.db.query(Scratchcard).count() == 1
    assert env.notified_ids() == set()


@pytest.mark.parametrize("image_url,has_hero", [
    ("https://cdn.example.com/a.jpg", True),
    ("http://cdn.example.com/a.jpg", False),
    ("", False),
    (None, False),
])
def test_image_only_when_https(image_url, has_hero):
    """LINE 只收 https 圖片，不合格就不附圖"""
    bubble = line_notify._preview_bubble(_card("g1", imageUrl=image_url))
    assert ("hero" in bubble) is has_hero
