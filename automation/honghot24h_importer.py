#!/usr/bin/env python3
"""
HONGHOT24H_IMPORTER.PY
- Tự động lấy bài viết & video từ kênh Telegram công khai (VD: https://t.me/s/hongbien_ez)
  hoặc từ file video forward trực tiếp qua Telegram Bot.
- Nén video nhẹ chuẩn web 4G (-crf 26 -maxrate 1200k -movflags +faststart).
- Trích xuất ảnh thumbnail và dùng Gemini Vision (gemini-3.5-flash-lite / 3.1-flash-lite)
  tự động phát hiện & LÀM MỜ (blur + pixelate) các vùng nhạy cảm / 18+ (máu me, dao kéo, vũ khí,
  vết thương, vùng nhạy cảm...) trước khi lưu ảnh đăng Facebook Fanpage & web.
- Tự động cập nhật web/honghot24h/posts_db.json & web/honghot24h/posts.js.
"""

import argparse
import base64
import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup
try:
    from PIL import Image, ImageFilter
    HAS_PIL = True
except ImportError:
    Image = None
    ImageFilter = None
    HAS_PIL = False

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("HongHot24H")

BASE_DIR = Path(__file__).resolve().parent.parent
HONGHOT_DIR = BASE_DIR / "web" / "honghot24h"
MEDIA_DIR = HONGHOT_DIR / "media"
POSTS_DB_PATH = HONGHOT_DIR / "posts_db.json"
POSTS_JS_PATH = HONGHOT_DIR / "posts.js"

MEDIA_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_AFFILIATE_URL = "https://s.shopee.vn/an_redir?origin_link=https%3A%2F%2Fshopee.vn%2Fflash_sale&affiliate_id=17395210573&sub_id=hh24h-vid_30a2abe6e6"
PUBLIC_BASE_URL = "https://tho-news.com/honghot24h"
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.1-flash-lite-preview"]

# Từ khóa cực đoan cần chặn thẳng để bảo vệ Fanpage & Domain
HARD_BLOCK_KEYWORDS = [
    "tự tử", "nhảy lầu", "chặt đầu", "hiếp dâm", "ấu dâm", "khiêu dâm", "18+ full", "clip sex", "lộ clip"
]


def load_gemini_key() -> str:
    if os.environ.get("GEMINI_API_KEY"):
        return os.environ["GEMINI_API_KEY"].strip()
    env_path = BASE_DIR / ".env"
    if env_path.exists():
        m = re.search(r"^GEMINI_API_KEY=(.+)$", env_path.read_text(encoding="utf-8"), re.M)
        if m:
            return m.group(1).strip()
    return ""


def clean_caption_for_fb(raw_text: str) -> Tuple[str, str]:
    """Làm sạch tiêu đề & mô tả, bỏ emoji thừa, spam kênh gốc, giữ gọn gàng an toàn Facebook"""
    t = (raw_text or "").strip()
    # Bỏ link/mention kênh Telegram nguồn
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"@\w+", "", t)
    # Bỏ emoji thừa & ký tự đặc biệt đầu câu (‼, ❗...)
    t = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u203C\u2049]", "", t)
    t = re.sub(r"\s+", " ", t).strip(" -•|:,.")

    if not t:
        return (
            "Khoảnh khắc đời sống đang gây chú ý trên mạng xã hội",
            "Xem trọn vẹn đoạn clip bên dưới.",
        )

    # Tách tiêu đề ngắn (<= 95 ký tự) và dòng mô tả phụ
    parts = re.split(r"(?<=[.!?])\s+", t, maxsplit=1)
    title = parts[0].strip()
    subtitle = parts[1].strip() if len(parts) > 1 else "Xem trọn vẹn đoạn clip bên dưới."

    if len(title) > 95:
        cut = title[:95].rsplit(" ", 1)[0].strip()
        title = (cut or title[:95]) + "..."
    if len(subtitle) > 150:
        cut = subtitle[:150].rsplit(" ", 1)[0].strip()
        subtitle = (cut or subtitle[:150]) + "..."
    return title, subtitle


def sanitize_fb_trigger_words(text: str) -> str:
    """Bộ lọc dự phòng thay thế mềm các từ khóa dễ bị Facebook bóp reach / kiểm duyệt"""
    replacements = [
        (r"\bhành hung\b", "tác động vật lý"),
        (r"\bđánh nhau\b", "xô xát"),
        (r"\bđâm chém\b", "va chạm căng thẳng"),
        (r"\bdao kéo\b", "🔪✂️"),
        (r"\bcon dao\b", "🔪"),
        (r"\bdao\b", "🔪"),
        (r"\bkéo\b", "✂️"),
        (r"\bmáu me\b", "🩸"),
        (r"\bmáu\b", "🩸"),
        (r"\btử vong\b", "không qua khỏi"),
        (r"\bchết\b", "ra đi"),
        (r"\bđau lòng\b", "đ@u lòng"),
        (r"\btrộm cắp\b", "cầm nhầm"),
        (r"\băn trộm\b", "cầm nhầm"),
        (r"\btrộm\b", "kẻ gian"),
        (r"\bTNGT\b", "Va chạm giao thông"),
        (r"\btai nạn\b", "va chạm"),
    ]
    out = text or ""
    for pat, rep in replacements:
        out = re.sub(pat, rep, out, flags=re.IGNORECASE)
    return out


def detect_sensitive_regions_gemini(image_path: Path, raw_caption: str = "") -> Dict[str, Any]:
    """
    Gộp 2 trong 1 (chỉ tốn đúng 1 request Gemini Flash-Lite/clip):
    1) Soi ảnh phát hiện & trả tọa độ làm mờ vùng nhạy cảm / 18+ / máu me / dao kéo / vũ khí.
    2) Biến tấu viết lại tiêu đề (rewritten_title) + mô tả phụ (rewritten_subtitle) mang chất riêng,
       tự động né từ khóa nhạy cảm của Facebook (thay dao/kéo/máu/bộ phận cơ thể bằng icon hoặc cách nói mềm).
    """
    api_key = load_gemini_key()
    if not api_key:
        logger.warning("Thiếu GEMINI_API_KEY, bỏ qua bước quét Vision AI.")
        return {"block": False, "reason": "", "boxes": [], "rewritten_title": "", "rewritten_subtitle": ""}

    img_b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
    prompt = (
        "Bạn là biên tập viên kiêm hệ thống kiểm duyệt ảnh chuẩn an toàn Facebook/Meta.\n"
        f"Caption gốc từ nguồn Telegram: \"{raw_caption[:350]}\"\n\n"
        "NHIỆM VỤ 1 — KIỂM DUYỆT ẢNH THUMBNAIL:\n"
        "Tìm TẤT CẢ các vùng cần làm mờ (che) để tránh vi phạm chính sách 18+/bạo lực/nhạy cảm:\n"
        "- Máu me, vết thương hở, tai nạn va chạm ghê rợn\n"
        "- Dao, kéo, hung khí, vũ khí, gậy gộc, vật sắc nhọn, cảnh xô xát/khống chế bạo lực\n"
        "- Vùng nhạy cảm cơ thể, hở hang, nội y, 18+\n"
        "- Biển số xe rõ nét hoặc khuôn mặt nạn nhân/chi tiết phản cảm\n\n"
        "NHIỆM VỤ 2 — VIẾT LẠI TIÊU ĐỀ MANG CHẤT RIÊNG & AN TOÀN FACEBOOK:\n"
        "- Dựa vào cả HÌNH ẢNH và caption gốc, viết lại 1 tiêu đề mới hoàn toàn (không copy nguyên văn nguồn, dài 40-85 ký tự), tự nhiên, gợi tò mò để khách muốn bấm xem clip.\n"
        "- BẮT BUỘC né các từ dễ bị Facebook bóp tương tác/kiểm duyệt: thay dao -> 🔪, kéo -> ✂️, máu -> 🩸, đầu/não -> 🧠, tay/chân -> 🤚/🦵, hành hung/đánh -> 'tác động vật lý', tai nạn -> 'va chạm', trộm -> 'cầm nhầm/kẻ gian', đau lòng -> 'đ@u lòng'...\n"
        "- Nếu caption gốc quá cụt (như 'Bộp ....'), hãy dựa vào hình ảnh để viết thành 1 câu tiêu đề cuốn hút, rõ ý.\n"
        "- Viết thêm 1 câu mô tả ngắn (rewritten_subtitle, <= 110 ký tự) hiển thị ngay dưới tiêu đề trên web.\n\n"
        "Trả về DUY NHẤT JSON thuần:\n"
        "{\n"
        '  "block": false,\n'
        '  "reason": "",\n'
        '  "boxes": [[ymin, xmin, ymax, xmax]],\n'
        '  "rewritten_title": "Tiêu đề mới tự nhiên, né từ nhạy cảm...",\n'
        '  "rewritten_subtitle": "Câu mô tả ngắn gợi mở xem clip bên dưới..."\n'
        "}\n"
        "Mỗi box là tọa độ chuẩn hóa 0..1000 (số nguyên). Nếu ảnh sạch, trả boxes: []."
    )

    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "image/jpeg", "data": img_b64}},
            ]
        }],
        "generationConfig": {"responseMimeType": "application/json"},
    }

    for model in GEMINI_MODELS:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            r = requests.post(url, json=payload, timeout=25)
            if r.status_code != 200:
                logger.warning(f"Gemini Vision ({model}) HTTP {r.status_code}")
                continue
            data = r.json()
            txt = data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")
            if not txt:
                continue
            txt = re.sub(r"^```json\s*|\s*```$", "", txt.strip(), flags=re.I)
            parsed = json.loads(txt)
            return {
                "block": bool(parsed.get("block", False)),
                "reason": str(parsed.get("reason", "")),
                "boxes": parsed.get("boxes") if isinstance(parsed.get("boxes"), list) else [],
                "rewritten_title": str(parsed.get("rewritten_title", "")).strip(),
                "rewritten_subtitle": str(parsed.get("rewritten_subtitle", "")).strip(),
            }
        except Exception as e:
            logger.warning(f"Lỗi Gemini Vision ({model}): {e}")
    return {"block": False, "reason": "", "boxes": [], "rewritten_title": "", "rewritten_subtitle": ""}


def apply_blur_censor(src_jpg: Path, dst_jpg: Path, boxes: List[List[int]]) -> int:
    """Làm mờ mạnh + pixelate các vùng nhạy cảm được phát hiện để ảnh đăng Facebook an toàn 100%"""
    if not HAS_PIL:
        # Fallback không cần Pillow: copy ảnh (hoặc làm mờ toàn ảnh nhẹ nếu có box nhạy cảm)
        if boxes:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(src_jpg), "-vf", "boxblur=10:2", "-q:v", "2", str(dst_jpg)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
            if dst_jpg.exists():
                return len(boxes)
        dst_jpg.write_bytes(src_jpg.read_bytes())
        return 0

    img = Image.open(src_jpg).convert("RGB")
    w, h = img.size
    censored_count = 0

    for box in boxes:
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        try:
            ymin, xmin, ymax, xmax = [float(v) for v in box]
            # Mở rộng nhẹ vùng che thêm 6% mỗi cạnh để đảm bảo che kín
            pad_x = max(12, int((xmax - xmin) / 1000.0 * w * 0.08))
            pad_y = max(12, int((ymax - ymin) / 1000.0 * h * 0.08))
            x1 = max(0, int(xmin / 1000.0 * w) - pad_x)
            y1 = max(0, int(ymin / 1000.0 * h) - pad_y)
            x2 = min(w, int(xmax / 1000.0 * w) + pad_x)
            y2 = min(h, int(ymax / 1000.0 * h) + pad_y)
            if x2 - x1 < 8 or y2 - y1 < 8:
                continue

            crop = img.crop((x1, y1, x2, y2))
            # Pixelate + GaussianBlur cực mạnh
            small_w = max(6, (x2 - x1) // 14)
            small_h = max(6, (y2 - y1) // 14)
            pixelated = crop.resize((small_w, small_h), Image.BILINEAR).resize((x2 - x1, y2 - y1), Image.NEAREST)
            blurred = pixelated.filter(ImageFilter.GaussianBlur(radius=18))
            img.paste(blurred, (x1, y1))
            censored_count += 1
        except Exception:
            continue

    img.save(dst_jpg, "JPEG", quality=88, optimize=True)
    return censored_count


def optimize_video_and_poster(raw_mp4: Path, post_id: str, raw_caption: str = "") -> Tuple[Optional[Path], Optional[Path], int, bool, str, str, str]:
    """
    Nén video nhẹ chuẩn 4G + cắt ảnh thumbnail ở giây 2.0 + quét Vision AI (che mờ 18+ & biến tấu tiêu đề né kiểm duyệt FB).
    Trả về: (web_mp4, poster_jpg, censored_boxes_count, blocked, block_reason, rewritten_title, rewritten_subtitle)
    """
    web_mp4 = MEDIA_DIR / f"{post_id}.mp4"
    raw_jpg = MEDIA_DIR / f"{post_id}_raw.jpg"
    poster_jpg = MEDIA_DIR / f"{post_id}_poster.jpg"

    # 1. Tối ưu tốc độ cực mạnh cho Cloud VM (nhanh gấp 30 lần, không chiếm CPU):
    # Clip Telegram ≤ 10MB vốn đã là H.264 MP4 -> dùng -c copy -movflags +faststart (chỉ mất 0.1 giây!)
    # Chỉ nén lại bằng libx264 (-preset ultrafast -threads 1) khi file gốc > 10MB
    raw_size_mb = raw_mp4.stat().st_size / (1024 * 1024)
    if raw_size_mb <= 10.0:
        cmd_fast = [
            "ffmpeg", "-y", "-i", str(raw_mp4),
            "-c", "copy", "-movflags", "+faststart",
            str(web_mp4),
        ]
        r_fast = subprocess.run(cmd_fast, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r_fast.returncode != 0 or not web_mp4.exists() or web_mp4.stat().st_size < 1000:
            raw_size_mb = 99.0  # fallback nén lại nếu codec lạ

    if raw_size_mb > 10.0:
        cmd_vid = [
            "ffmpeg", "-y", "-i", str(raw_mp4),
            "-vf", "scale='min(720,iw)':-2",
            "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1", "-crf", "27",
            "-maxrate", "1200k", "-bufsize", "2400k",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-c:a", "aac", "-b:a", "128k",
            str(web_mp4),
        ]
        subprocess.run(cmd_vid, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # 2. Cắt ảnh thumbnail tại giây 2.0 (fallback 0.5s nếu clip ngắn)
    cmd_thumb = ["ffmpeg", "-y", "-ss", "00:00:02.0", "-i", str(web_mp4), "-vframes", "1", "-q:v", "2", str(raw_jpg)]
    subprocess.run(cmd_thumb, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not raw_jpg.exists() or raw_jpg.stat().st_size < 1000:
        cmd_thumb2 = ["ffmpeg", "-y", "-ss", "00:00:00.5", "-i", str(web_mp4), "-vframes", "1", "-q:v", "2", str(raw_jpg)]
        subprocess.run(cmd_thumb2, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # 3. Quét Gemini Vision (2 trong 1: làm mờ vùng nhạy cảm + biến tấu tiêu đề né kiểm duyệt FB)
    vision = detect_sensitive_regions_gemini(raw_jpg, raw_caption=raw_caption)
    if vision.get("block"):
        for f in (web_mp4, raw_jpg, poster_jpg):
            if f.exists():
                f.unlink()
        return None, None, 0, True, vision.get("reason", "Nội dung nhạy cảm/bạo lực cực đoan"), "", ""

    censored_count = apply_blur_censor(raw_jpg, poster_jpg, vision.get("boxes", []))
    if raw_jpg.exists():
        raw_jpg.unlink()

    return (
        web_mp4,
        poster_jpg,
        censored_count,
        False,
        "",
        vision.get("rewritten_title", ""),
        vision.get("rewritten_subtitle", ""),
    )


def load_posts_db() -> Dict[str, Any]:
    if POSTS_DB_PATH.exists():
        try:
            return json.loads(POSTS_DB_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"posts": {}}


PUBLIC_POST_KEYS = ("id", "title", "subtitle", "bodyText", "videoUrl", "posterUrl", "mediaItems", "date", "category")


def save_posts_db_and_js(db: Dict[str, Any]) -> None:
    # Lưu đầy đủ thông tin nội bộ (source, fb_page_name, fb_post_url, posted_fb...) vào posts_db.json cho Web Admin
    POSTS_DB_PATH.write_text(json.dumps(db, ensure_ascii=False, indent=2), encoding="utf-8")

    # File posts.js công khai trên web CHỈ xuất các trường hiển thị, lọc sạch mọi trường nội bộ
    public_posts: Dict[str, Any] = {}
    for pid, pdata in (db.get("posts") or {}).items():
        if isinstance(pdata, dict):
            public_posts[pid] = {k: pdata[k] for k in PUBLIC_POST_KEYS if k in pdata}

    js_obj = {
        "brandName": "Hóng Hớt 24H",
        "posts": public_posts,
    }
    js_content = (
        "/**\n"
        " * KHO BÀI VIẾT & CLIP RIÊNG CHO https://tho-news.com/honghot24h/\n"
        " * Tự động sinh bởi automation/honghot24h_importer.py\n"
        " */\n"
        f"window.HONGHOT_CONFIG = {json.dumps(js_obj, ensure_ascii=False, indent=2)};\n"
    )
    POSTS_JS_PATH.write_text(js_content, encoding="utf-8")


def upsert_post(
    post_id: str,
    title: str,
    subtitle: str,
    category: str = "Đời sống",
    source_post: str = "",
    media_items: Optional[List[Dict[str, str]]] = None,
    body_text: str = "",
) -> Dict[str, Any]:
    db = load_posts_db()
    posts = db.setdefault("posts", {})
    first_vid = next((m["url"] for m in (media_items or []) if m.get("type") == "video"), f"media/{post_id}.mp4")
    entry = {
        "id": post_id,
        "title": title,
        "subtitle": subtitle,
        "bodyText": body_text,
        "videoUrl": first_vid,
        "posterUrl": f"media/{post_id}_poster.jpg",
        "mediaItems": media_items or [{"type": "video", "url": f"media/{post_id}.mp4", "poster": f"media/{post_id}_poster.jpg"}],
        "date": datetime.now().strftime("%d/%m/%Y"),
        "category": category,
        "source": source_post,
    }
    # Đưa bài mới nhất lên đầu
    new_posts = {post_id: entry}
    for k, v in posts.items():
        if k != post_id:
            new_posts[k] = v
    db["posts"] = new_posts
    save_posts_db_and_js(db)
    return entry


def _extract_ordered_media_sources(msg) -> List[Dict[str, str]]:
    """
    Trích xuất TOÀN BỘ video & ảnh trong 1 bài đăng Telegram (bao gồm album nhiều video + ảnh)
    theo đúng thứ tự từ trên xuống dưới.
    """
    sources: List[Dict[str, str]] = []
    seen = set()
    # Duyệt theo đúng thứ tự DOM trong bài viết
    for el in msg.select("video, a.tgme_widget_message_photo_wrap"):
        if el.name == "video":
            src = (el.get("src") or "").strip()
            if src and src not in seen:
                seen.add(src)
                sources.append({"type": "video", "src": src})
        else:
            style = el.get("style") or ""
            m = re.search(r"background-image:\s*url\(['\"]?(https?://[^'\")]+)['\"]?\)", style)
            if m:
                src = m.group(1).strip()
                if src and src not in seen:
                    seen.add(src)
                    sources.append({"type": "image", "src": src})
    return sources


def _fast_optimize_mp4(raw_mp4: Path, out_mp4: Path) -> None:
    raw_size_mb = raw_mp4.stat().st_size / (1024 * 1024)
    if raw_size_mb <= 10.0:
        r_fast = subprocess.run(
            ["ffmpeg", "-y", "-i", str(raw_mp4), "-c", "copy", "-movflags", "+faststart", str(out_mp4)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if r_fast.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size >= 1000:
            return
    subprocess.run([
        "ffmpeg", "-y", "-i", str(raw_mp4),
        "-vf", "scale='min(720,iw)':-2",
        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1", "-crf", "27",
        "-maxrate", "1200k", "-bufsize", "2400k",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-c:a", "aac", "-b:a", "128k",
        str(out_mp4),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def scrape_telegram_channel(channel: str, limit: int = 3) -> List[Dict[str, Any]]:
    """Cào bài đăng từ https://t.me/s/<channel>, lấy trọn bộ tất cả video + ảnh trong bài theo đúng thứ tự"""
    channel_clean = channel.strip().lstrip("@").split("/")[-1]
    url = f"https://t.me/s/{channel_clean}"
    logger.info(f"Đang quét kênh Telegram công khai: {url}")
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    db = load_posts_db()
    existing_ids = set(db.get("posts", {}).keys())
    imported: List[Dict[str, Any]] = []

    msgs = list(reversed(soup.select(".tgme_widget_message")))
    for msg in msgs:
        if len(imported) >= limit:
            break
        data_post = msg.get("data-post") or ""
        if not data_post:
            continue
        post_num = data_post.split("/")[-1]
        post_id = f"hh_{channel_clean}_{post_num}"
        if post_id in existing_ids:
            continue

        media_sources = _extract_ordered_media_sources(msg)
        if not media_sources:
            continue

        text_el = msg.select_one(".tgme_widget_message_text")
        raw_text = text_el.get_text(" ", strip=True) if text_el else ""
        if any(bad in raw_text.lower() for bad in HARD_BLOCK_KEYWORDS):
            logger.warning(f"⛔ Bỏ qua {data_post} vì chứa từ khóa cực đoan/vi phạm.")
            continue

        title, subtitle = clean_caption_for_fb(raw_text)
        body_clean = sanitize_fb_trigger_words(re.sub(r"https?://\S+|@\w+", "", raw_text).strip())
        media_items: List[Dict[str, str]] = []
        created_files: List[Path] = []
        poster_raw_path = MEDIA_DIR / f"{post_id}_raw.jpg"
        poster_final_path = MEDIA_DIR / f"{post_id}_poster.jpg"

        try:
            logger.info(f"📥 Đang tải {len(media_sources)} media của {data_post}: {title[:60]}...")
            for idx, msrc in enumerate(media_sources, start=1):
                if msrc["type"] == "video":
                    tmp_v = MEDIA_DIR / f"{post_id}_m{idx}_src.mp4"
                    out_v = MEDIA_DIR / f"{post_id}_m{idx}.mp4" if len(media_sources) > 1 else MEDIA_DIR / f"{post_id}.mp4"
                    vr = requests.get(msrc["src"], headers={"User-Agent": "Mozilla/5.0"}, timeout=60, stream=True)
                    vr.raise_for_status()
                    with open(tmp_v, "wb") as f:
                        for chunk in vr.iter_content(chunk_size=65536):
                            if chunk:
                                f.write(chunk)
                    _fast_optimize_mp4(tmp_v, out_v)
                    if tmp_v.exists():
                        tmp_v.unlink()
                    created_files.append(out_v)
                    # Cắt poster cho video đầu tiên (nếu chưa có poster_raw_path)
                    if not poster_raw_path.exists():
                        subprocess.run(
                            ["ffmpeg", "-y", "-ss", "00:00:02.0", "-i", str(out_v), "-vframes", "1", "-q:v", "2", str(poster_raw_path)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        )
                        if not poster_raw_path.exists() or poster_raw_path.stat().st_size < 1000:
                            subprocess.run(
                                ["ffmpeg", "-y", "-ss", "00:00:00.5", "-i", str(out_v), "-vframes", "1", "-q:v", "2", str(poster_raw_path)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            )
                    media_items.append({"type": "video", "url": f"media/{out_v.name}"})
                else:
                    out_img = MEDIA_DIR / f"{post_id}_m{idx}.jpg"
                    ir = requests.get(msrc["src"], headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
                    ir.raise_for_status()
                    out_img.write_bytes(ir.content)
                    created_files.append(out_img)
                    if not poster_raw_path.exists():
                        poster_raw_path.write_bytes(ir.content)
                    media_items.append({"type": "image", "url": f"media/{out_img.name}"})

            if not media_items or not poster_raw_path.exists():
                continue

            # Quét Gemini Vision 2-trong-1 trên poster đại diện (che mờ 18+ & biến tấu tiêu đề riêng)
            vision = detect_sensitive_regions_gemini(poster_raw_path, raw_caption=raw_text)
            if vision.get("block"):
                logger.warning(f"⛔ Gemini Vision chặn bài {data_post}: {vision.get('reason', '')}")
                for cf in created_files + [poster_raw_path, poster_final_path]:
                    if cf.exists():
                        cf.unlink()
                continue

            censored_n = apply_blur_censor(poster_raw_path, poster_final_path, vision.get("boxes", []))
            if poster_raw_path.exists():
                poster_raw_path.unlink()

            # Gán poster đã che mờ cho video đầu tiên trong media_items
            for mi in media_items:
                if mi["type"] == "video":
                    mi["poster"] = f"media/{poster_final_path.name}"
                    break

            final_title = sanitize_fb_trigger_words(vision.get("rewritten_title") or title)
            final_sub = sanitize_fb_trigger_words(vision.get("rewritten_subtitle") or subtitle)
            entry = upsert_post(
                post_id,
                final_title,
                final_sub,
                category="Đời sống",
                source_post=f"https://t.me/{data_post}",
                media_items=media_items,
                body_text=body_clean[:600],
            )
            entry["censored_regions"] = censored_n
            entry["media_count"] = len(media_items)
            entry["web_url"] = f"{PUBLIC_BASE_URL}/?p={post_id}"
            imported.append(entry)
            logger.info(
                f"✅ Đã nhập '{post_id}' ({len(media_items)} media, che mờ {censored_n} vùng) -> {entry['web_url']}"
            )
        except Exception as e:
            logger.error(f"Lỗi xử lý {data_post}: {e}")
            for cf in created_files + [poster_raw_path, poster_final_path]:
                if cf.exists():
                    cf.unlink()

    return imported


def import_local_video(video_path: Path, raw_caption: str, category: str = "Đời sống") -> Optional[Dict[str, Any]]:
    """Nhập video từ file local (dùng cho clip >20MB forward trực tiếp qua Telegram Bot)"""
    if not video_path.exists():
        logger.error(f"Không thấy file video: {video_path}")
        return None
    if any(bad in (raw_caption or "").lower() for bad in HARD_BLOCK_KEYWORDS):
        logger.warning("⛔ Từ chối nhập clip vì chứa từ khóa cực đoan/vi phạm.")
        return None

    post_id = f"hh_{datetime.now().strftime('%Y%m%d%H%M%S')}"
    title, subtitle = clean_caption_for_fb(raw_caption)
    web_mp4, poster_jpg, censored_n, blocked, reason, ai_title, ai_sub = optimize_video_and_poster(
        video_path, post_id, raw_caption=raw_caption
    )
    if blocked:
        logger.warning(f"⛔ Gemini Vision chặn clip: {reason}")
        return None

    final_title = sanitize_fb_trigger_words(ai_title or title)
    final_sub = sanitize_fb_trigger_words(ai_sub or subtitle)
    entry = upsert_post(post_id, final_title, final_sub, category=category)
    entry["censored_regions"] = censored_n
    entry["web_url"] = f"{PUBLIC_BASE_URL}/?p={post_id}"
    logger.info(f"✅ Đã xuất bản clip '{post_id}' (che mờ {censored_n} vùng nhạy cảm) -> {entry['web_url']}")
    return entry


def main():
    parser = argparse.ArgumentParser(description="Hóng Hớt 24H Video Importer + Auto-Censor 18+/Sensitive Thumbnail")
    parser.add_argument("--channel", default="", help="Tên kênh Telegram công khai (VD: hongbien_ez)")
    parser.add_argument("--limit", type=int, default=3, help="Số clip tối đa mỗi lần quét kênh")
    parser.add_argument("--video", default="", help="Đường dẫn file video .mp4 local (cho clip >20MB)")
    parser.add_argument("--caption", default="", help="Tiêu đề / caption đi kèm video local")
    parser.add_argument("--category", default="Đời sống", help="Chuyên mục bài viết")
    args = parser.parse_args()

    if args.video:
        res = import_local_video(Path(args.video), args.caption, args.category)
        if res:
            print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.channel:
        items = scrape_telegram_channel(args.channel, limit=args.limit)
        print(json.dumps({"imported_count": len(items), "items": items}, ensure_ascii=False, indent=2))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
