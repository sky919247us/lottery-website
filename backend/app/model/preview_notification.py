"""
預告款 LINE 通知紀錄
每一款預告只通知站長一次。不能用「scratchcards 裡有沒有這款」判斷新舊：
台彩 API 偶發失敗時預告款會被整批清掉、下次再寫回來，會被誤認成新款。
"""

from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String

from app.model.database import Base


class PreviewNotification(Base):
    """已通知過的預告款（發送成功才會留下紀錄）"""
    __tablename__ = "preview_notifications"

    id = Column(Integer, primary_key=True, autoincrement=True)
    gameId = Column(String(64), unique=True, nullable=False, index=True, comment="台彩 scratchId")
    name = Column(String(100), default="", comment="遊戲名稱（查紀錄用）")
    notifiedAt = Column(DateTime, default=datetime.utcnow)
