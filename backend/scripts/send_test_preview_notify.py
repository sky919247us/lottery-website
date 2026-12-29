# -*- coding: utf-8 -*-
"""新預告款 LINE 通知：查自己的 LINE User ID、發一則測試通知

用法（在 backend/ 下）：
    python scripts/send_test_preview_notify.py --find 暱稱   # 列出暱稱符合的登入會員與 LINE User ID
    python scripts/send_test_preview_notify.py               # 發一則範例通知到 LINE_ADMIN_USER_ID

測試通知用的是假資料，不會寫入「已通知」紀錄，也不影響正式通知。
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.model.database import SessionLocal  # noqa: E402
from app.model.user import User  # noqa: E402
from app.service.line_notify import notify_new_previews  # noqa: E402

SAMPLE = {
    "name": "測試通知（非真實款式）",
    "price": 200,
    "maxPrize": "NT$2,000,000",
    "issueDate": "115/01/01",
}


def find_users(keyword: str) -> None:
    db = SessionLocal()
    try:
        users = db.query(User).filter(
            User.displayName.contains(keyword) | User.customNickname.contains(keyword)
        ).order_by(User.id).limit(20).all()
        for u in users:
            print(f"{u.lineUserId}  {u.displayName or ''}  {u.customNickname or ''}")
        print(f"共 {len(users)} 筆")
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--find", metavar="暱稱", help="用 LINE 顯示名稱或自訂暱稱查 LINE User ID")
    args = parser.parse_args()

    sys.stdout.reconfigure(encoding="utf-8")
    if args.find:
        find_users(args.find)
        return 0

    admin_id = os.getenv("LINE_ADMIN_USER_ID", "").strip()
    if not admin_id:
        print("❌ .env 沒有設定 LINE_ADMIN_USER_ID")
        return 1
    if not notify_new_previews(admin_id, [SAMPLE]):
        print("❌ 發送失敗，請檢查 LINE_CHANNEL_ACCESS_TOKEN 與 LINE_ADMIN_USER_ID")
        return 1
    print("✅ LINE 已接受訊息。若手機沒收到，請確認這個 LINE 帳號有加官方帳號好友且未封鎖")
    return 0


if __name__ == "__main__":
    sys.exit(main())
