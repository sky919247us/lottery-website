"""
預告款清理服務

同一款刮刮樂在 scratchcards 有兩筆：預告時一筆（gameId 是台彩 scratchId），
上市後主爬蟲再建一筆正式版（gameId 是期數）。刪除預告那筆之前，
要先把掛在上面的庫存、收藏、錢包紀錄轉到正式版，否則會被外鍵擋下或連帶消失。
"""

from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, aliased

from app.model.database import PrizeStructure, Scratchcard
from app.model.favorite import Favorite
from app.model.merchant_inventory import MerchantInventory
from app.model.pnl_record import PnLRecord

SEEDED_STATUS = "充足"  # 自動鋪貨的預設狀態
UNSET_STATUS = "未設定"
# 店家後台存檔會一次送出全部品項，兩筆重複庫存的更新時間只差幾毫秒
SAME_SAVE = timedelta(minutes=1)


class _Stock(NamedTuple):
    status: str
    createdAt: datetime | None
    updatedAt: datetime | None

    @property
    def edited(self) -> bool:
        """店家動過沒有。自動鋪貨寫入時兩個時間完全相同。"""
        return self.updatedAt != self.createdAt


def _pick_stock(official: _Stock, old: _Stock) -> _Stock:
    """同一間店的兩筆重複庫存留哪一筆，分不出高下時留正式版。"""
    # 「未設定」不帶資訊（常是店家為了藏起重複的那筆），讓給有狀態的
    if (official.status == UNSET_STATUS) != (old.status == UNSET_STATUS):
        return old if official.status == UNSET_STATUS else official
    if official.edited != old.edited:
        return old if old.edited else official
    official_time = official.updatedAt or datetime.min
    old_time = old.updatedAt or datetime.min
    if abs(old_time - official_time) >= SAME_SAVE:
        return old if old_time > official_time else official
    # 同一次存檔：還停在預設狀態的那筆，多半是店家沒去改的
    return old if official.status == SEEDED_STATUS else official


def _find_official(db: Session, preview: Scratchcard) -> Scratchcard | None:
    """找預告款對應的正式版。台彩會重複使用款名，所以發行日也要相同。"""
    if not preview.issueDate:
        return None
    return (
        db.query(Scratchcard)
        .filter(
            Scratchcard.name == preview.name,
            Scratchcard.issueDate == preview.issueDate,
            Scratchcard.isPreview.isnot(True),
            Scratchcard.isHistory.isnot(True),
        )
        .first()
    )


def _merge_inventory(db: Session, preview_id: int, official_id: int) -> None:
    """把預告款的庫存併到正式版，每間店只留一筆，店家改過的狀態優先保留。"""
    old = aliased(MerchantInventory)
    # 兩筆都沒被店家動過的（鋪貨時間與狀態完全相同）不必逐筆比對
    pairs = (
        db.query(
            MerchantInventory.id,
            MerchantInventory.status, MerchantInventory.createdAt, MerchantInventory.updatedAt,
            old.status, old.createdAt, old.updatedAt,
        )
        .join(old, old.retailerId == MerchantInventory.retailerId)
        .filter(
            MerchantInventory.scratchcardId == official_id,
            old.scratchcardId == preview_id,
            or_(old.status != MerchantInventory.status, old.updatedAt > MerchantInventory.updatedAt),
        )
        .all()
    )
    merged: dict[int, _Stock] = {}
    for row_id, *values in pairs:
        official = merged.get(row_id) or _Stock(*values[:3])
        preview = _Stock(*values[3:])
        times = [t for t in (official.updatedAt, preview.updatedAt) if t]
        merged[row_id] = _pick_stock(official, preview)._replace(updatedAt=max(times, default=None))

    # 以下更新都明確帶上 updatedAt，否則 onupdate 會刷新成現在，等於平白延長 30 天效期
    for row_id, stock in merged.items():
        db.query(MerchantInventory).filter(MerchantInventory.id == row_id).update(
            {"status": stock.status, "updatedAt": stock.updatedAt}, synchronize_session=False
        )

    has_official = select(MerchantInventory.retailerId).where(
        MerchantInventory.scratchcardId == official_id
    )
    leftovers = db.query(MerchantInventory).filter(MerchantInventory.scratchcardId == preview_id)
    leftovers.filter(MerchantInventory.retailerId.in_(has_official)).delete(synchronize_session=False)
    leftovers.update(
        {"scratchcardId": official_id, "updatedAt": MerchantInventory.updatedAt},
        synchronize_session=False,
    )


def _merge_favorites(db: Session, preview_id: int, official_id: int) -> None:
    """收藏轉到正式版；已經收藏正式版的人不重複。"""
    has_official = select(Favorite.userId).where(Favorite.scratchcardId == official_id)
    leftovers = db.query(Favorite).filter(Favorite.scratchcardId == preview_id)
    leftovers.filter(Favorite.userId.in_(has_official)).delete(synchronize_session=False)
    leftovers.update({"scratchcardId": official_id}, synchronize_session=False)


def _is_referenced(db: Session, preview_id: int) -> bool:
    return any(
        db.query(model.id).filter(model.scratchcardId == preview_id).first()
        for model in (MerchantInventory, Favorite, PnLRecord)
    )


def remove_preview_card(db: Session, preview: Scratchcard) -> bool:
    """
    刪除一筆預告款，並把關聯資料轉到正式版（不 commit，由呼叫端決定）。
    找不到正式版、但還有資料掛在上面時保留不刪，回傳 False，等正式版出現後再處理。
    """
    official = _find_official(db, preview)
    if official:
        _merge_inventory(db, preview.id, official.id)
        _merge_favorites(db, preview.id, official.id)
        db.query(PnLRecord).filter(PnLRecord.scratchcardId == preview.id).update(
            {"scratchcardId": official.id}, synchronize_session=False
        )
    elif _is_referenced(db, preview.id):
        return False

    db.query(PrizeStructure).filter(PrizeStructure.scratchcardId == preview.id).delete()
    db.delete(preview)
    db.flush()
    return True
