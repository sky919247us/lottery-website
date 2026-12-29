"""
FastAPI 應用程式進入點
註冊路由、CORS、資料庫初始化、APScheduler 每日爬蟲排程
"""

import asyncio
import logging

import os
import sentry_sdk
from datetime import datetime
from sentry_sdk.integrations.fastapi import FastApiIntegration
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api import map, retailer, scratchcard, videos, user, inventory, merchant, festival, auth, rating, admin, upload, payment, payment_slp, store_page, store_public, webhooks, analytics, favorite, wallet, unboxing
from app.middleware.rate_limit import RateLimitMiddleware
from app.model.database import init_db
from app.service.crawler_service import run_crawler, run_preview_crawler
from app.service.scraper_service import sync_jackpot_stores
from app.service.admin_auth_service import init_super_admin
from app.model.database import SessionLocal

import subprocess


# 日誌與監控設定
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# 初始化 Sentry (若環境變數存在)
SENTRY_DSN = os.getenv("SENTRY_DSN_BACKEND")
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[FastApiIntegration()],
        traces_sample_rate=0.2,
        profiles_sample_rate=0.2,
    )
    logger.info("✅ Sentry backend SDK initialized.")

app = FastAPI(
    title="刮刮樂資訊與分析 API",
    description="提供台灣彩券刮刮樂即時資料、獎金結構、中獎打卡等功能",
    version="1.0.0",
)

# CORS 設定
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://lottery-website-3lu.pages.dev",
        "https://i168.win",
        "https://www.i168.win",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rate Limiting
app.add_middleware(RateLimitMiddleware)

# 註冊路由
app.include_router(scratchcard.router)
app.include_router(videos.router)
app.include_router(map.router)
app.include_router(retailer.router)
app.include_router(user.router)
app.include_router(inventory.router)
app.include_router(merchant.router)
app.include_router(festival.router)
app.include_router(auth.router)
app.include_router(rating.router)
app.include_router(admin.router)
app.include_router(upload.router)
app.include_router(payment.router)
app.include_router(payment_slp.router)
app.include_router(store_page.router)
app.include_router(store_public.router)
app.include_router(webhooks.router)
app.include_router(analytics.router)
app.include_router(favorite.router)
app.include_router(wallet.router)
app.include_router(unboxing.router)

# 掛載靜態檔案目錄供讀取圖片
import os
if not os.path.exists("uploads"):
    os.makedirs("uploads")
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")



# APScheduler 排程器（背景執行緒）
scheduler = BackgroundScheduler()


def _run_crawler_job():
    """爬蟲排程任務：在背景執行緒中起動 asyncio 事件迴圈執行爬蟲。
    爬蟲跑完後立即觸發 AI 玩法解析 (只處理尚未解析的新款), 讓新遊戲當天就有玩法資料.
    """
    logger.info("⏰ 排程觸發：開始執行每日爬蟲...")
    try:
        result = asyncio.run(run_crawler())
        logger.info(f"✅ 每日爬蟲完成，共寫入 {result} 筆資料")
    except Exception as e:
        logger.error(f"❌ 每日爬蟲失敗: {e}")
        return

    # 爬蟲完接著跑 AI 玩法解析 (跳過已解析的, 只處理新款)
    try:
        logger.info("⏰ 串接 AI 玩法解析 (新款)...")
        _run_mechanic_parse_job()
    except Exception as e:
        logger.error(f"❌ 玩法解析失敗: {e}")

    # 爬蟲完接著跑「新款自動鋪貨」(上市當天的新款 → 全台台彩店標為充足, 30 天效期)
    try:
        logger.info("⏰ 串接新款自動鋪貨...")
        _run_inventory_seed_job()
    except Exception as e:
        logger.error(f"❌ 新款自動鋪貨失敗: {e}")


def _run_inventory_seed_job():
    """新款上市自動鋪貨：上市當天的新款，為全台台彩店家 (排除運彩) 各建立一筆庫存 (充足)，
    統一 30 天效期 (以 updatedAt 倒數)。已存在同款庫存的店家略過。"""
    from app.service.inventory_seed_service import seed_new_release_inventory
    db = SessionLocal()
    try:
        result = seed_new_release_inventory(db)
        if result["seeded"]:
            logger.info(
                "⏰ 新款自動鋪貨完成: %s 款 %s, 鋪 %s 筆 (略過 %s 筆已存在)",
                result["newCards"], result.get("cardNames"), result["seeded"], result["skipped"],
            )
        else:
            logger.info("⏰ 新款自動鋪貨: 今日 (%s) 無新款上市", result["date"])
    except Exception as e:
        logger.error("新款自動鋪貨任務失敗: %s", e)
        db.rollback()
    finally:
        db.close()


def _run_inventory_cleanup_job():
    """每日清理超過 30 天未更新的庫存記錄 (含店家手動設定者, 無永久記錄), 維持全表滾動不堆積。"""
    from app.service.inventory_seed_service import cleanup_expired_inventory
    db = SessionLocal()
    try:
        n = cleanup_expired_inventory(db)
        if n:
            logger.info("⏰ 庫存效期清理: 刪除 %s 筆 (>30 天未更新)", n)
    except Exception as e:
        logger.error("庫存效期清理失敗: %s", e)
        db.rollback()
    finally:
        db.close()

def _run_checkin_ttl_cleanup():
    """每日清理 90 天前的中獎打卡紀錄, 避免 checkins 表無限累加.
    注意: PnL 錢包紀錄不受影響 (PnLRecord.userId 仍保留, 只是 checkinId 對應的 row 沒了)
    """
    from app.model.database import Checkin
    from datetime import timedelta as _td
    db = SessionLocal()
    try:
        cutoff = datetime.utcnow() - _td(days=90)
        deleted = db.query(Checkin).filter(Checkin.createdAt < cutoff).delete()
        if deleted:
            db.commit()
            logger.info("⏰ checkins TTL 清理: 刪除 %s 筆 (>90 天)", deleted)
    except Exception as e:
        logger.error("checkins TTL 清理失敗: %s", e)
    finally:
        db.close()


def _run_pro_expire_downgrade():
    """每小時掃描 tier=pro 但已過期的店家，自動物理降級為 basic"""
    from app.service.tier_service import expire_overdue_pro
    db = SessionLocal()
    try:
        n = expire_overdue_pro(db)
        if n:
            logger.info("⏰ 過期 PRO 自動降級: %s 筆", n)
    except Exception as e:
        logger.error("過期降級任務失敗: %s", e)
    finally:
        db.close()


def _run_pro_expiry_reminder():
    """每日掃描 PRO 即將到期的商家。
    提醒節奏: 30 / 21 / 14 / 7 / 3 / 1 天前各推一次 LINE 通知 (一個月內每週 + 最後 3 天加強)。
    """
    from app.model.merchant import MerchantClaim
    from app.model.retailer import Retailer
    from app.model.user import User
    from app.service.line_notify import notify_pro_expiring
    from datetime import datetime, timedelta

    db = SessionLocal()
    try:
        now = datetime.utcnow()
        for days_left in [30, 21, 14, 7, 3, 1]:
            target_date = now + timedelta(days=days_left)
            claims = db.query(MerchantClaim).filter(
                MerchantClaim.tier == "pro",
                MerchantClaim.proExpiresAt >= target_date.replace(hour=0, minute=0, second=0),
                MerchantClaim.proExpiresAt < target_date.replace(hour=23, minute=59, second=59),
            ).all()

            for claim in claims:
                # 永久 PRO 跳過
                if claim.proExpiresAt and claim.proExpiresAt.year >= 9999:
                    continue
                user = db.query(User).filter(User.id == claim.userId).first()
                retailer = db.query(Retailer).filter(Retailer.id == claim.retailerId).first()
                if user and user.lineUserId and retailer:
                    expires_str = claim.proExpiresAt.strftime("%Y/%m/%d")
                    notify_pro_expiring(user.lineUserId, retailer.name, days_left, expires_str)
                    logger.info(f"[LINE] PRO 到期提醒已發送: {retailer.name}，剩 {days_left} 天")
    except Exception as e:
        logger.error(f"❌ PRO 到期提醒失敗: {e}")
    finally:
        db.close()


def _run_preview_crawler_job():
    """預告刮刮樂爬蟲排程任務"""
    logger.info("⏰ 排程觸發：開始執行預告刮刮樂爬蟲...")
    try:
        result = asyncio.run(run_preview_crawler())
        logger.info(f"✅ 預告爬蟲完成，共寫入 {result} 筆資料")
    except Exception as e:
        logger.error(f"❌ 預告爬蟲失敗: {e}")


def _run_mechanic_parse_job():
    """每日解析尚未取得玩法資料的刮刮樂（自動重試直到 Gemini 額度允許）。

    流程：
      1. 重抓 INSTANT_LIST 玩法文字（current 31 款 + name 套用同名歷史）
      2. 對 rawText 已存在但尚未 AI 解析的款式，呼叫 Gemini text 解析
      3. 7 秒間隔避開 10 RPM 限制；遇 429 直接停止，明日再試
    """
    from app.api.analytics import (
        _fetch_sale_name_to_guid,
        _fetch_play_method_text,
    )
    from app.model.database import Scratchcard
    from app.model.game_mechanic import GameMechanic
    from app.service.mechanic_parser_service import get_parser, normalize
    import time

    logger.info("⏰ 排程觸發：開始補抓玩法文字 + AI 解析...")
    db = SessionLocal()
    try:
        # Step 1: 重抓玩法文字（不呼叫 AI）
        name_to_guid = _fetch_sale_name_to_guid()
        name_to_text: dict[str, tuple[str, str]] = {}
        for name, guid in name_to_guid.items():
            text = _fetch_play_method_text(guid)
            if text:
                name_to_text[name] = (text, guid)

        cards = db.query(Scratchcard).filter(Scratchcard.isPreview == False).all()
        for c in cards:
            entry = name_to_text.get(c.name)
            if not entry:
                continue
            text, guid = entry
            m = db.query(GameMechanic).filter(GameMechanic.scratchcardId == c.id).first()
            if m and (m.rawText or "").strip():
                continue
            if not m:
                m = GameMechanic(scratchcardId=c.id)
                db.add(m)
            m.rawText = text
            m.sourceType = "text"
            m.sourceUrl = f"https://api.taiwanlottery.com/TLCAPIWeB/Instant/Detail?ScratchId={guid}"
            db.commit()

        # Step 2: AI 解析
        parser = get_parser()
        if parser is None:
            logger.warning("⚠️ Gemini parser 未設定，跳過 AI 解析")
            return

        parsed = 0
        name_cache: dict[str, dict] = {}
        for c in cards:
            m = db.query(GameMechanic).filter(GameMechanic.scratchcardId == c.id).first()
            if m and m.parsedTags:  # 已解析過
                continue
            has_text = bool(m and (m.rawText or "").strip())
            has_image = bool(c.imageUrl)
            if not has_text and not has_image:
                continue
            try:
                if c.name in name_cache:
                    data = name_cache[c.name]
                    from_cache = True
                    source_type = "cache"
                elif has_text:
                    raw = parser.parse_text(m.rawText)
                    data = normalize(raw)
                    name_cache[c.name] = data
                    from_cache = False
                    source_type = "text"
                else:
                    raw = parser.parse_image_url(c.imageUrl)
                    data = normalize(raw)
                    name_cache[c.name] = data
                    from_cache = False
                    source_type = "image"
                if not m:
                    m = GameMechanic(scratchcardId=c.id)
                    db.add(m)
                if source_type == "image" and not m.sourceType:
                    m.sourceType = "image"
                    m.sourceUrl = c.imageUrl
                m.mechanicTypes = data.get("mechanicTypes")
                m.parsedTags = data.get("parsedTags")
                m.layoutTags = data.get("layoutTags")
                m.complexityScore = data.get("complexityScore")
                m.resultSpeed = data.get("resultSpeed")
                m.aiDescription = data.get("aiDescription")
                m.parseProvider = "gemini"
                m.parseModel = data.get("_model") or "gemini-2.5-flash"
                m.parsedAt = datetime.utcnow()
                db.commit()
                parsed += 1
                if not from_cache:
                    time.sleep(7.0)
            except Exception as e:
                msg = str(e)
                if "429" in msg or "quota" in msg.lower():
                    logger.warning(f"⚠️ Gemini 額度耗盡，今日已解析 {parsed} 款，明日續跑")
                    return
                logger.error(f"❌ 解析失敗 {c.name}: {msg[:100]}")
        logger.info(f"✅ 玩法解析完成，新增 {parsed} 款")
    except Exception as e:
        logger.error(f"❌ 玩法解析任務失敗: {e}")
    finally:
        db.close()


def _run_backup_job():
    """資料庫備份排程任務"""
    logger.info("⏰ 排程觸發：開始執行資料庫備份...")
    try:
        # 呼叫獨立的指令碼
        script_path = os.path.join(os.path.dirname(__file__), "..", "scripts", "backup_db.py")
        subprocess.run(["uv", "run", "python", script_path], check=True)
    except Exception as e:
        logger.error(f"❌ 資料庫備份失敗: {e}")



@app.on_event("startup")
def on_startup():
    """應用程式啟動時初始化資料庫並啟動排程器"""
    logger.info("🚀 初始化資料庫...")
    init_db()
    logger.info("✅ 資料庫就緒")

    # 初始化超級管理員帳號（首次啟動時自動建立）
    db = SessionLocal()
    try:
        init_super_admin(db)
    finally:
        db.close()

    # 每日台灣早上 9:00 (UTC 1:00) 自動執行爬蟲
    scheduler.add_job(
        _run_crawler_job,
        trigger=CronTrigger(hour=1, minute=10),
        id="daily_crawler",
        replace_existing=True,
    )
    # 每天台灣凌晨 3:00 (UTC 19:00) 自動執行頭獎店家同步
    scheduler.add_job(
        sync_jackpot_stores,
        trigger=CronTrigger(hour=19, minute=0),
        id="daily_jackpot_sync",
        replace_existing=True,
    )
    # 每天台灣早上 10:00 (UTC 2:00) 掃描 PRO 到期提醒
    scheduler.add_job(
        _run_pro_expiry_reminder,
        trigger=CronTrigger(hour=2, minute=0),
        id="daily_pro_expiry_reminder",
        replace_existing=True,
    )
    # 每小時掃描已過期的 PRO 店家自動降級 (tier=pro AND tierExpireAt<now)
    scheduler.add_job(
        _run_pro_expire_downgrade,
        trigger=CronTrigger(minute=15),  # 每小時 15 分執行
        id="hourly_pro_expire_downgrade",
        replace_existing=True,
    )
    # 每日台灣早上 10:05 (UTC 2:05) 自動執行預告刮刮樂爬蟲
    scheduler.add_job(
        _run_preview_crawler_job,
        trigger=CronTrigger(hour=2, minute=5),
        id="daily_preview_crawler",
        replace_existing=True,
    )
    # 台灣 11:00 (UTC 3:00) 補爬一次預告款，接住台彩較晚公布的情況
    scheduler.add_job(
        _run_preview_crawler_job,
        trigger=CronTrigger(hour=3, minute=0),
        id="daily_preview_crawler_late",
        replace_existing=True,
    )
    # 每天台灣 04:30 (UTC 20:30) 清理 90 天前的中獎打卡紀錄
    scheduler.add_job(
        _run_checkin_ttl_cleanup,
        trigger=CronTrigger(hour=20, minute=30),
        id="daily_checkin_ttl_cleanup",
        replace_existing=True,
    )
    # 每天台灣凌晨 4:00 (UTC 20:00) 自動執行資料庫備份
    scheduler.add_job(
        _run_backup_job,
        trigger=CronTrigger(hour=20, minute=0),
        id="daily_db_backup",
        replace_existing=True,
    )
    # 每天台灣 09:15 (UTC 01:15) 補抓玩法文字 + AI 解析 (緊接主爬蟲 09:10 之後 5 分鐘)
    scheduler.add_job(
        _run_mechanic_parse_job,
        trigger=CronTrigger(hour=1, minute=15),
        id="daily_mechanic_parse",
        replace_existing=True,
    )
    # 每天台灣 05:00 (UTC 21:00) 清理超過 30 天未更新的庫存記錄 (滾動瘦身)
    scheduler.add_job(
        _run_inventory_cleanup_job,
        trigger=CronTrigger(hour=21, minute=0),
        id="daily_inventory_cleanup",
        replace_existing=True,
    )

    scheduler.start()
    logger.info("⏰ APScheduler 已啟動，每日 09:10 (台灣時間) 自動爬取")


@app.on_event("shutdown")
def on_shutdown():
    """應用程式關閉時停止排程器"""
    scheduler.shutdown(wait=False)
    logger.info("⏰ APScheduler 已停止")


@app.get("/api/health", tags=["系統"])
def health_check():
    """健康檢查端點"""
    return {"status": "ok", "service": "scratchcard-api"}


@app.get("/api/stats/public", tags=["系統"])
def public_stats():
    """公開的資料統計端點 (用於驗證同步結果)"""
    from app.model.database import Scratchcard, Retailer
    db = SessionLocal()
    try:
        scratchcard_count = db.query(Scratchcard).count()
        retailer_count = db.query(Retailer).count()
        return {
            "scratchcards": scratchcard_count,
            "retailers": retailer_count,
            "timestamp": datetime.now().isoformat()
        }
    finally:
        db.close()


def _require_super_admin():
    from app.model.admin import ROLE_SUPER_ADMIN
    from app.service.admin_auth_service import require_role
    return require_role(ROLE_SUPER_ADMIN)


@app.post("/api/admin/crawl", tags=["管理"])
async def trigger_crawl(admin=Depends(_require_super_admin())):
    """手動觸發爬蟲（僅超級管理員）"""
    logger.info("🔧 手動觸發爬蟲...")
    try:
        result = await run_crawler()
        return {"status": "ok", "count": result}
    except Exception as e:
        logger.error(f"❌ 爬蟲失敗: {e}")
        return {"status": "error", "message": str(e)}


@app.post("/api/admin/crawl-preview", tags=["管理"])
async def trigger_preview_crawl(admin=Depends(_require_super_admin())):
    """手動觸發預告刮刮樂爬蟲（僅超級管理員）"""
    logger.info("🔧 手動觸發預告爬蟲...")
    try:
        result = await run_preview_crawler()
        return {"status": "ok", "count": result}
    except Exception as e:
        logger.error(f"❌ 預告爬蟲失敗: {e}")
        return {"status": "error", "message": str(e)}


@app.post("/api/admin/seed-inventory", tags=["管理"])
async def trigger_seed_inventory(date: str | None = None, admin=Depends(_require_super_admin())):
    """手動觸發新款自動鋪貨（僅超級管理員）。

    :param date: 指定民國日期 (例 '115/05/19') 補鋪該日上市款；省略則用今日。
    """
    from app.service.inventory_seed_service import seed_new_release_inventory
    logger.info("🔧 手動觸發新款自動鋪貨 (date=%s)...", date or "今日")
    db = SessionLocal()
    try:
        result = seed_new_release_inventory(db, target_roc_date=date)
        return {"status": "ok", **result}
    except Exception as e:
        db.rollback()
        logger.error(f"❌ 手動鋪貨失敗: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


@app.post("/api/admin/cleanup-inventory", tags=["管理"])
async def trigger_cleanup_inventory(admin=Depends(_require_super_admin())):
    """手動觸發庫存效期清理（刪除 >30 天未更新者，僅超級管理員）。"""
    from app.service.inventory_seed_service import cleanup_expired_inventory
    db = SessionLocal()
    try:
        n = cleanup_expired_inventory(db)
        return {"status": "ok", "deleted": n}
    except Exception as e:
        db.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


@app.get("/sitemap.xml", tags=["SEO"])
def sitemap_xml():
    """
    動態生成 sitemap.xml
    列出所有靜態頁面 + 每個刮刮樂詳情頁
    """
    from fastapi.responses import Response
    from app.model.database import Scratchcard

    BASE_URL = os.getenv("SITE_URL", "https://scratchcard.tw")
    db = SessionLocal()
    try:
        cards = db.query(Scratchcard.id, Scratchcard.gameId).all()
    finally:
        db.close()

    # 靜態頁面
    static_pages = [
        {"loc": "/", "priority": "1.0", "changefreq": "daily"},
        {"loc": "/map", "priority": "0.9", "changefreq": "daily"},
        {"loc": "/videos", "priority": "0.7", "changefreq": "weekly"},
        {"loc": "/calculator", "priority": "0.7", "changefreq": "monthly"},
        {"loc": "/wallet", "priority": "0.6", "changefreq": "monthly"},
    ]

    urls = ""
    for page in static_pages:
        urls += f"""  <url>
    <loc>{BASE_URL}{page['loc']}</loc>
    <changefreq>{page['changefreq']}</changefreq>
    <priority>{page['priority']}</priority>
  </url>\n"""

    # 刮刮樂詳情頁
    for card_id, _ in cards:
        urls += f"""  <url>
    <loc>{BASE_URL}/detail/{card_id}</loc>
    <changefreq>weekly</changefreq>
    <priority>0.8</priority>
  </url>\n"""

    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{urls}</urlset>"""

    return Response(content=xml, media_type="application/xml")
