"""
預告款清理與新款自動鋪貨測試
SQLite 預設不檢查外鍵，這裡特別打開，才重現得了正式站 (PostgreSQL) 的刪除錯誤
"""

import asyncio
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.model.database import Base, PrizeStructure, Scratchcard
from app.model.favorite import Favorite
from app.model.merchant_inventory import MerchantInventory
from app.model.pnl_record import PnLRecord
from app.model.retailer import Retailer
from app.model.ticket_snapshot import TicketSnapshot
from app.model.user import User
from app.service import crawler_service
from app.service.inventory_seed_service import seed_new_release_inventory

LAUNCHED = "115/12/01"
SEEDED_AT = datetime(2026, 12, 1, 1, 10)


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'cleanup.db'}")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(crawler_service, "SessionLocal", session_factory)
    monkeypatch.setattr(crawler_service, "_today_roc_tuple", lambda: (115, 12, 29))
    monkeypatch.delenv("LINE_ADMIN_USER_ID", raising=False)

    async def _no_previews():
        return []
    monkeypatch.setattr(crawler_service, "fetch_preview_scratchcards", _no_previews)

    session = session_factory()
    yield session
    session.close()
    engine.dispose()


def _add(db, *rows):
    db.add_all(rows)
    db.commit()
    return rows[0]


def _card(db, game_id, *, preview, name="財氣旺旺旺", issue_date=LAUNCHED):
    card = _add(db, Scratchcard(gameId=game_id, name=name, price=200, issueDate=issue_date, isPreview=preview))
    _add(db, PrizeStructure(scratchcardId=card.id, prizeName="頭獎", prizeAmount=2000000))
    return card


def _store(db, name="好運彩券行", source="台灣彩券"):
    return _add(db, Retailer(name=name, address=name, city="台北市", source=source, isActive=True))


def _stock(db, store, card, status="充足", updated=SEEDED_AT):
    row = _add(db, MerchantInventory(
        retailerId=store.id, scratchcardId=card.id, itemName=card.name, itemPrice=200,
        status=status, createdAt=SEEDED_AT, updatedAt=updated,
    ))
    if updated is None:  # 新增時給 None 會被 default 補成現在，要用 UPDATE 才寫得進空值
        db.query(MerchantInventory).filter_by(id=row.id).update({"updatedAt": None})
        db.commit()
    return row


def _crawl(db):
    asyncio.run(crawler_service.run_preview_crawler())
    db.expire_all()


def _stock_rows(db):
    return [(i.scratchcardId, i.status, i.updatedAt) for i in db.query(MerchantInventory)]


def _game_ids(db):
    return {c.gameId for c in db.query(Scratchcard)}


def test_seed_skips_preview_row(db):
    """上市當天只鋪正式版，不鋪預告那筆"""
    _card(db, "guid", preview=True)
    official = _card(db, "5174", preview=False)
    _store(db)
    _store(db, "運彩店", source="台灣運彩")

    result = seed_new_release_inventory(db, target_roc_date=LAUNCHED)

    assert result["seeded"] == 1
    assert [i.scratchcardId for i in db.query(MerchantInventory)] == [official.id]


def test_duplicate_seeded_stock_is_merged(db):
    """正式站現況：兩筆都鋪了貨。清理後每間店只剩正式版一筆，效期不變"""
    preview, official = _card(db, "guid", preview=True), _card(db, "5174", preview=False)
    for name in ("甲店", "乙店"):
        store = _store(db, name)
        _stock(db, store, preview)
        _stock(db, store, official)
    official_id = official.id

    _crawl(db)

    assert _game_ids(db) == {"5174"}
    assert _stock_rows(db) == [(official_id, "充足", SEEDED_AT)] * 2
    assert db.query(PrizeStructure).count() == 1


T = datetime(2026, 12, 10, 8, 0)
MS = timedelta(milliseconds=5)
DAY = timedelta(days=1)


@pytest.mark.parametrize("preview_stock,official_stock,expected", [
    # 同一次存檔（只差幾毫秒）：保留店家改過、不是預設「充足」的那筆
    (("售完", T), ("充足", T + MS), ("售完", T + MS)),
    (("售完", T + MS), ("充足", T), ("售完", T + MS)),
    (("售完", T), ("充足", T), ("售完", T)),
    (("充足", T + MS), ("售完", T), ("售完", T + MS)),
    # 兩筆都改過：以正式版為準
    (("少量", T + MS), ("售完", T), ("售完", T + MS)),
    # 不同次存檔：較新的為準
    (("少量", T + DAY), ("售完", T), ("少量", T + DAY)),
    (("充足", T + DAY), ("售完", T), ("充足", T + DAY)),
    # 「未設定」不帶資訊，不可蓋掉有狀態的那筆
    (("未設定", T), ("充足", T + MS), ("充足", T + MS)),
    (("未設定", T + DAY), ("充足", T), ("充足", T + DAY)),
    (("充足", T), ("未設定", T + DAY), ("充足", T + DAY)),
    # 店家改過的，不可被較晚鋪貨、沒人動過的蓋掉（SEEDED_AT＝鋪貨時間）
    (("售完", SEEDED_AT - DAY), ("充足", SEEDED_AT), ("售完", SEEDED_AT)),
    (("充足", SEEDED_AT), ("售完", SEEDED_AT - DAY), ("售完", SEEDED_AT)),
    # 更新時間是空值：不可寫成西元 1 年，否則會被當過期刪掉
    (("售完", None), ("充足", None), ("售完", None)),
    (("售完", None), ("充足", T), ("充足", T)),
])
def test_merchant_edits_survive_merge(db, preview_stock, official_stock, expected):
    preview, official = _card(db, "guid", preview=True), _card(db, "5174", preview=False)
    store = _store(db)
    _stock(db, store, preview, *preview_stock)
    _stock(db, store, official, *official_stock)
    official_id = official.id

    _crawl(db)

    assert _stock_rows(db) == [(official_id, *expected)]


def test_stock_only_on_preview_moves_without_renewal(db):
    """店家只留預告那筆：改掛正式版，且不可刷新更新時間（否則平白多 30 天效期）"""
    preview, official = _card(db, "guid", preview=True), _card(db, "5174", preview=False)
    _stock(db, _store(db), preview, "少量", T)
    official_id = official.id
    _crawl(db)
    assert _stock_rows(db) == [(official_id, "少量", T)]


def test_favorites_and_wallet_move_to_official(db):
    preview, official = _card(db, "guid", preview=True), _card(db, "5174", preview=False)
    only_preview = _add(db, User(lineUserId="U1"))
    both = _add(db, User(lineUserId="U2"))
    _add(db,
         Favorite(userId=only_preview.id, scratchcardId=preview.id),
         Favorite(userId=both.id, scratchcardId=preview.id),
         Favorite(userId=both.id, scratchcardId=official.id),
         PnLRecord(userId=both.id, scratchcardId=preview.id, spent=200))
    official_id, users = official.id, {only_preview.id, both.id}

    _crawl(db)

    assert _game_ids(db) == {"5174"}
    assert sorted((f.userId, f.scratchcardId) for f in db.query(Favorite)) == sorted((u, official_id) for u in users)
    assert db.query(PnLRecord).one().scratchcardId == official_id


def test_referenced_preview_waits_for_official(db):
    """正式版還沒出現、但已有庫存掛著：先保留，等正式版出現再合併"""
    preview = _card(db, "guid", preview=True)
    _card(db, "5000", preview=False, issue_date="113/01/01")  # 同名但不同期，不可誤併
    _stock(db, _store(db), preview, "少量", T)
    _crawl(db)
    assert _game_ids(db) == {"guid", "5000"}

    official_id = _card(db, "5174", preview=False).id
    _crawl(db)
    assert _game_ids(db) == {"5000", "5174"}
    assert _stock_rows(db) == [(official_id, "少量", T)]


def test_blank_issue_date_never_matches_by_name_only(db):
    """預告款沒有發行日時，不可只憑款名併到別款"""
    preview = _card(db, "guid", preview=True, issue_date="")
    _card(db, "5000", preview=False, issue_date="")
    _stock(db, _store(db), preview, "少量", T)
    preview_id = preview.id

    async def _others():  # 清單非空且不含這款 → 進入「不在預告列表」的清理
        return [{"gameId": "other", "name": "別款", "price": 100, "issueDate": "", "isPreview": True}]
    crawler_service.fetch_preview_scratchcards = _others  # db fixture 的 monkeypatch 會還原
    _crawl(db)

    assert _game_ids(db) == {"guid", "5000", "other"}
    assert _stock_rows(db) == [(preview_id, "少量", T)]


def test_unreferenced_preview_is_deleted_without_official(db):
    _card(db, "guid", preview=True)
    _crawl(db)
    assert _game_ids(db) == set()


def test_one_failure_does_not_block_others(db):
    """第一款刪不掉（被快照外鍵擋住）時，後面的照樣清掉"""
    stuck = _card(db, "guid-stuck", preview=True, name="卡住款")
    _add(db, TicketSnapshot(scratchcardId=stuck.id, snapshotDate=date(2026, 12, 1)))
    _card(db, "guid", preview=True)
    _card(db, "5174", preview=False)

    _crawl(db)

    assert _game_ids(db) == {"guid-stuck", "5174"}
    assert db.query(PrizeStructure).filter_by(scratchcardId=stuck.id).count() == 1
