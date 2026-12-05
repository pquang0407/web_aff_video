"""
HONGHOT_SERVICE.PY - Quản lý luồng đăng bài riêng cho Hóng Hớt 24H (/honghot24h)
- Tách biệt 100% với luồng 3D Thỏ & Gấu
- Hỗ trợ chọn NHIỀU Fanpage Facebook, xoay vòng công bằng (round-robin)
- Bắn đồng loạt N bài KHÁC NHAU cho N Fanpage (0% trùng bài vĩnh viễn qua posted_post_ids)
- Mỗi bài tự động bình luận đúng link: https://tho-news.com/honghot24h/?p=<post_id>
- Hỗ trợ Auto-Scheduler 24/7 theo khung giờ vàng riêng
"""

import json
import logging
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

SOCIAL_DIR = Path(__file__).resolve().parent
AUTOMATION_DIR = SOCIAL_DIR.parent
BASE_DIR = AUTOMATION_DIR.parent
DATA_DIR = SOCIAL_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

if str(AUTOMATION_DIR) not in sys.path:
    sys.path.insert(0, str(AUTOMATION_DIR))
import honghot24h_importer

logger = logging.getLogger("HongHotService")

HONGHOT_CONFIG_FILE = DATA_DIR / "honghot_config.json"


def _load_json_file(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return dict(default)


def _save_json_file(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_fb_service():
    """Tải fb_service an toàn mà không đụng tên module 'config' của 1_telegram_collector"""
    import importlib.util
    if str(SOCIAL_DIR) not in sys.path:
        sys.path.insert(0, str(SOCIAL_DIR))
    old_cfg = sys.modules.get("config")
    # Nếu sys.modules['config'] đang là của 1_telegram_collector (thiếu DATA_DIR), tạm nạp config của 4_social_poster
    if old_cfg is None or not hasattr(old_cfg, "DATA_DIR"):
        spec = importlib.util.spec_from_file_location("social_poster_config", SOCIAL_DIR / "config.py")
        sp_cfg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sp_cfg)
        sys.modules["config"] = sp_cfg
        try:
            import fb_service
            return fb_service
        finally:
            if old_cfg is not None:
                sys.modules["config"] = old_cfg
    import fb_service
    return fb_service


def get_honghot_config() -> Dict[str, Any]:
    default_cfg = {
        "auto_enabled": False,
        "daily_time_slots": ["08:30", "12:00", "18:00", "21:00"],
        "selected_page_ids": [],
        "rr_cursor": 0,
        "comment_template": "Xem trọn vẹn đoạn clip tại đây: {url}",
        "last_auto_run": "",
        "posted_post_ids": {},
    }
    cfg = _load_json_file(HONGHOT_CONFIG_FILE, default_cfg)
    for k, v in default_cfg.items():
        if k not in cfg:
            cfg[k] = v
    return cfg


def save_honghot_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    cfg = get_honghot_config()
    if "auto_enabled" in updates:
        cfg["auto_enabled"] = bool(updates["auto_enabled"])
    if "daily_time_slots" in updates and isinstance(updates["daily_time_slots"], list):
        slots = [str(s).strip() for s in updates["daily_time_slots"] if str(s).strip()]
        if slots:
            cfg["daily_time_slots"] = slots
    if "selected_page_ids" in updates and isinstance(updates["selected_page_ids"], list):
        cfg["selected_page_ids"] = [str(x).strip() for x in updates["selected_page_ids"] if str(x).strip()]
    if "comment_template" in updates and str(updates["comment_template"]).strip():
        cfg["comment_template"] = str(updates["comment_template"]).strip()
    if "rr_cursor" in updates:
        cfg["rr_cursor"] = int(updates["rr_cursor"])
    if "last_auto_run" in updates:
        cfg["last_auto_run"] = str(updates["last_auto_run"])
    if "posted_post_ids" in updates and isinstance(updates["posted_post_ids"], dict):
        cfg["posted_post_ids"] = updates["posted_post_ids"]
    _save_json_file(HONGHOT_CONFIG_FILE, cfg)
    return cfg


def _pick_next_hh_page_id(cfg: Dict[str, Any]) -> Optional[str]:
    sel_ids = cfg.get("selected_page_ids") or []
    if not sel_ids:
        fb_service = _load_fb_service()
        return fb_service.pick_next_round_robin_page_id()
    cursor = int(cfg.get("rr_cursor", 0)) % len(sel_ids)
    chosen = sel_ids[cursor]
    save_honghot_config({"rr_cursor": (cursor + 1) % len(sel_ids)})
    return chosen


def get_pending_posts() -> List[Dict[str, Any]]:
    cfg = get_honghot_config()
    posted_map = cfg.get("posted_post_ids") or {}
    db = honghot24h_importer.load_posts_db()
    posts = list((db.get("posts") or {}).values())
    pending = []
    for p in posts:
        pid = p.get("id", "")
        if not pid or p.get("posted_fb") or pid in posted_map:
            continue
        pending.append(p)
    return pending


def post_single_honghot_to_fb(
    post_id: str,
    page_id: Optional[str] = None,
    allow_duplicate: bool = False,
) -> Dict[str, Any]:
    cfg = get_honghot_config()
    posted_map = cfg.get("posted_post_ids") or {}
    db = honghot24h_importer.load_posts_db()
    post = (db.get("posts") or {}).get(post_id)
    if not post:
        return {"ok": False, "error": f"Không tìm thấy bài viết '{post_id}'!"}

    if not allow_duplicate and (post.get("posted_fb") or post_id in posted_map):
        prev_page = post.get("fb_page_name") or (posted_map.get(post_id) or {}).get("page_name", "Fanpage")
        return {
            "ok": False,
            "skipped_duplicate": True,
            "error": f"Bài '{post_id}' đã đăng lên {prev_page} trước đó — khóa chống đăng trùng!",
        }

    target_pid = (page_id or "").strip() or _pick_next_hh_page_id(cfg)
    poster_path = BASE_DIR / "web" / "honghot24h" / "media" / f"{post_id}_poster.jpg"
    web_url = f"https://tho-news.com/honghot24h/?p={post_id}"
    cmt_tpl = cfg.get("comment_template") or "Xem trọn vẹn đoạn clip tại đây: {url}"
    comment_text = cmt_tpl.replace("{url}", web_url)

    fb_service = _load_fb_service()
    fb_res = fb_service.publish_photo_with_auto_comment(
        photo_path=poster_path,
        caption=post.get("title", ""),
        comment_text=comment_text,
        page_id=target_pid,
    )
    if fb_res.get("ok"):
        post["posted_fb"] = True
        post["fb_page_id"] = fb_res.get("page_id", "")
        post["fb_page_name"] = fb_res.get("page_name", "")
        post["fb_post_url"] = fb_res.get("post_url", "")
        honghot24h_importer.save_posts_db_and_js(db)

        posted_map[post_id] = {
            "page_id": fb_res.get("page_id", ""),
            "page_name": fb_res.get("page_name", ""),
            "posted_at": datetime.now().isoformat(),
            "web_url": web_url,
        }
        save_honghot_config({"posted_post_ids": posted_map})
    return fb_res


def post_batch_distinct_to_selected_pages(stagger_minutes: int = 30) -> Dict[str, Any]:
    """
    Đăng N bài KHÁC NHAU cho N Fanpage đã tích chọn (0% trùng lặp),
    GIÃN CÁCH 30 PHÚT giữa từng Fanpage (Page 1 đăng ngay, Page 2 sau +30p, Page 3 sau +60p...) ở luồng nền.
    """
    cfg = get_honghot_config()
    sel_ids = cfg.get("selected_page_ids") or []
    if not sel_ids:
        return {"ok": False, "error": "Chưa tích chọn Fanpage nào cho luồng Hóng Hớt 24H!"}

    # Lấy bài chưa đăng theo thứ tự FIFO (cũ nhất lên trước)
    pending = list(reversed(get_pending_posts()))
    if not pending:
        return {"ok": False, "error": "Không còn bài viết nào chưa đăng trong kho Hóng Hớt 24H!"}

    num_to_post = min(len(sel_ids), len(pending))
    delay_mins = max(0, int(cfg.get("stagger_minutes", stagger_minutes)))

    assignments = []
    for i in range(num_to_post):
        p = pending[i]
        target_pid = _pick_next_hh_page_id(get_honghot_config())
        assignments.append((p["id"], p.get("title", ""), target_pid))

    # Page 1 đăng ngay lập tức để trả kết quả tức thì
    first_pid, first_title, first_page = assignments[0]
    logger.info(f"[HONGHOT BATCH] [1/{num_to_post}] Đăng ngay '{first_pid}' lên Page {first_page}")
    first_res = post_single_honghot_to_fb(first_pid, page_id=first_page, allow_duplicate=False)

    # Các Page còn lại chạy nền giãn cách mỗi Page 30 phút
    remaining = assignments[1:]
    if remaining:
        def _run_remaining_staggered(items, gap_mins):
            for idx, (post_id, _, page_id) in enumerate(items, start=2):
                if gap_mins > 0:
                    logger.info(f"⏳ [HONGHOT GIÃN CÁCH {gap_mins}P] Đợi {gap_mins} phút trước khi đăng bài {idx}/{len(items) + 1} ('{post_id}') lên Page {page_id}...")
                    time.sleep(gap_mins * 60)
                logger.info(f"[HONGHOT BATCH] [{idx}/{len(items) + 1}] Đăng '{post_id}' lên Page {page_id}")
                try:
                    post_single_honghot_to_fb(post_id, page_id=page_id, allow_duplicate=False)
                except Exception as exc:
                    logger.error(f"❌ Lỗi đăng giãn cách '{post_id}' lên Page {page_id}: {exc}")

        t = threading.Thread(target=_run_remaining_staggered, args=(remaining, delay_mins), daemon=True)
        t.start()

    return {
        "ok": bool(first_res.get("ok")),
        "posted_count": 1 if first_res.get("ok") else 0,
        "scheduled_remaining": len(remaining),
        "stagger_minutes": delay_mins,
        "attempted_count": num_to_post,
        "message": (
            f"Đã đăng bài 1 ngay! {len(remaining)} Page còn lại sẽ tự động đăng giãn cách {delay_mins} phút/Page ở luồng nền."
            if remaining else "Đã đăng thành công!"
        ),
        "results": [{"post_id": first_pid, "title": first_title, "result": first_res}],
    }


def check_and_run_due_honghot_posts() -> Optional[Dict[str, Any]]:
    """Kiểm tra khung giờ vàng riêng của luồng Hóng Hớt 24H (gọi định kỳ từ scheduler_daemon)"""
    cfg = get_honghot_config()
    if not cfg.get("auto_enabled", False):
        return None
    if not (cfg.get("selected_page_ids") or []):
        return None
    if not get_pending_posts():
        return None

    now = datetime.now()
    current_hhmm = now.strftime("%H:%M")
    slots = cfg.get("daily_time_slots") or []
    if current_hhmm not in slots:
        return None

    last_run_str = cfg.get("last_auto_run", "")
    if last_run_str:
        try:
            last_dt = datetime.fromisoformat(last_run_str)
            if last_dt.strftime("%Y-%m-%d %H:%M") == now.strftime("%Y-%m-%d %H:%M"):
                return None
        except Exception:
            pass

    save_honghot_config({"last_auto_run": now.isoformat()})
    logger.info(f"[HONGHOT AUTO 24/7] Tới khung giờ {current_hhmm} -> Bắn đồng loạt bài khác nhau cho các Page đã chọn!")
    return post_batch_distinct_to_selected_pages()
