import html
import json
import os
import re
import time

try:
    from curl_cffi import requests
    USE_IMPERSONATE = True
except ImportError:
    import requests
    USE_IMPERSONATE = False

WEB_BASE = "https://realmnovel.com"
DATA_DIR = os.path.join("data", "realmnovel")
CATALOG_FILE = os.path.join(DATA_DIR, "catalog.json")
GLOBAL_NEW_FILE = os.path.join("data", "new.json")

DETAILS_SYNC_LIMIT = 1000   # تجهيز وتحديث ملفات فصول أحدث 20 رواية فقط
MAX_DELTA_PAGES = 1000       # فحص أول 5 صفحات (حوالي 120 رواية محدثة)

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs("data", exist_ok=True)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
    "Referer": f"{WEB_BASE}/",
}

def get_session():
    if USE_IMPERSONATE:
        s = requests.Session(impersonate="chrome124", headers=HEADERS)
    else:
        s = requests.Session()
        s.headers.update(HEADERS)
    return s

def clean_genres(raw_genres) -> list:
    genres = []
    if not raw_genres or not isinstance(raw_genres, list):
        return genres

    for g in raw_genres:
        if isinstance(g, dict):
            name = g.get("arabic") or g.get("name") or g.get("title") or ""
            if name and name.strip():
                genres.append(name.strip())
        elif isinstance(g, str) and g.strip():
            genres.append(g.strip())

    return list(dict.fromkeys(genres))

def load_existing_catalog() -> dict:
    if not os.path.exists(CATALOG_FILE):
        return {}
    try:
        with open(CATALOG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {item["id"]: item for item in data if "id" in item}
    except Exception as e:
        print(f"⚠️ تعذر قراءة الكتالوج القديم: {e}")
        return {}

def update_global_new_releases(new_releases: list):
    if not new_releases:
        return

    existing_releases = []
    if os.path.exists(GLOBAL_NEW_FILE):
        try:
            with open(GLOBAL_NEW_FILE, "r", encoding="utf-8") as f:
                existing_releases = json.load(f)
        except Exception:
            existing_releases = []

    combined = new_releases + existing_releases
    seen = set()
    deduped = []
    for item in combined:
        key = (item.get("id"), item.get("chapter"))
        if key not in seen:
            seen.add(key)
            deduped.append(item)

    with open(GLOBAL_NEW_FILE, "w", encoding="utf-8") as f:
        json.dump(deduped[:15], f, ensure_ascii=False, indent=2)
    print(f"🔔 تم تسجيل {len(new_releases)} تحديث جديد لعالم الروايات في {GLOBAL_NEW_FILE}")

def parse_cards_from_html(page_html: str) -> list:
    """استخراج بطاقات الروايات من HTML الصفحة الرئيسية عند الحاجة"""
    docs = []
    btn_pattern = re.compile(r'<button[^>]*class="favbtn"[^>]*>', re.I)
    attr_pattern = re.compile(r'data-([a-z]+)="([^"]*)"', re.I)

    for tag in btn_pattern.findall(page_html):
        attrs = {k.lower(): html.unescape(v).strip() for k, v in attr_pattern.findall(tag)}
        nid = attrs.get("id", "")
        title = attrs.get("title", "")
        if not nid or not title:
            continue
        try:
            chaps = int(attrs.get("chapters", "0"))
        except ValueError:
            chaps = 0
        docs.append({
            "id": nid,
            "title": title,
            "titleEn": attrs.get("titleen", ""),
            "category": attrs.get("cat", "مترجمة"),
            "status": attrs.get("status", "مستمرة"),
            "chapters": chaps,
        })
    return docs

def fetch_latest_page(session, page: int) -> tuple[list, bool]:
    """جلب صفحة من /_more (JSON) مع احتياطي HTML لصفحة البداية"""
    try:
        res = session.get(
            f"{WEB_BASE}/_more?page={page}",
            headers={"Accept": "application/json", "Referer": f"{WEB_BASE}/"},
            timeout=20,
        )
        if res.status_code == 200:
            payload = res.json()
            docs = payload.get("docs") or []
            if docs:
                return docs, bool(payload.get("hasMore", False))
    except Exception as e:
        print(f"⚠️ تعذر جلب /_more?page={page}: {e}")

    # احتياطي: قراءة الصفحة HTML مباشرة
    try:
        url = f"{WEB_BASE}/" if page == 1 else f"{WEB_BASE}/?page={page}"
        res = session.get(url, timeout=20)
        if res.status_code == 200:
            docs = parse_cards_from_html(res.text)
            has_more = f"?page={page + 1}" in res.text or 'hasMore = true' in res.text
            return docs, has_more
    except Exception as e:
        print(f"❌ فشل جلب HTML صفحة {page}: {e}")

    return [], False

def fetch_novel_web_details(session, novel_id: str) -> dict:
    """استخراج تفاصيل الرواية الكاملة من ld+json و HTML الصفحة الرسمية"""
    url = f"{WEB_BASE}/novel/{novel_id}"
    try:
        res = session.get(url, timeout=20)
        if res.status_code != 200:
            print(f"⚠️ HTTP {res.status_code} لتفاصيل {novel_id}")
            return {}

        page_html = res.text
        details = {}

        # 1. استخراج بيانات Book من application/ld+json (تحتوي التصنيفات والوصف وعدد الفصول وتاريخ التحديث)
        for raw_ld in re.findall(
            r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            page_html,
            re.S | re.I,
        ):
            try:
                obj = json.loads(raw_ld.strip())
                if isinstance(obj, dict) and obj.get("@type") == "Book":
                    details["title"] = (obj.get("name") or "").strip()
                    details["description"] = (obj.get("description") or "").strip()
                    details["genres"] = clean_genres(obj.get("genre"))
                    details["chapters"] = int(obj.get("numberOfPages") or 0)
                    raw_date = obj.get("dateModified") or ""
                    details["last_update"] = raw_date.split("T")[0].strip() if raw_date else ""
                    if obj.get("image"):
                        details["cover_url"] = obj["image"].strip()
                    break
            except Exception:
                continue

        # 2. استخراج الحالة وعدد الفصول من window.__RN_TRACK كداعم إضافي
        status_match = re.search(r'status\s*:\s*"([^"]+)"', page_html)
        if status_match:
            details["status"] = html.unescape(status_match.group(1)).strip()

        chaps_match = re.search(r'chapters\s*:\s*(\d+)', page_html)
        if chaps_match and not details.get("chapters"):
            details["chapters"] = int(chaps_match.group(1))

        # 3. احتياطي للوصف والتصنيفات من HTML إذا لم تتوفر في ld+json
        if not details.get("description"):
            desc_match = re.search(r'<p\s+class="desc">(.*?)</p>', page_html, re.S | re.I)
            if desc_match:
                details["description"] = html.unescape(re.sub(r"<[^>]+>", "", desc_match.group(1))).strip()

        if not details.get("genres"):
            tags = re.findall(r'<a\s+class="tag"[^>]*>(.*?)</a>', page_html, re.S | re.I)
            details["genres"] = clean_genres([html.unescape(t) for t in tags])

        return details
    except Exception as e:
        print(f"❌ خطأ أثناء جلب تفاصيل {novel_id}: {e}")
        return {}

def sync_realmnovel():
    session = get_session()
    print(f"🚀 بدء المزامنة الخاطفة لعالم الروايات (عبر الموقع الرسمي /_more)...")

    catalog_dict = load_existing_catalog()
    ordered_recent_slugs = []

    # 1. سحب أحدث 5 صفحات من الموقع
    for page in range(1, MAX_DELTA_PAGES + 1):
        docs, has_more = fetch_latest_page(session, page)
        if not docs:
            print(f"توقف الفهرس عند صفحة {page}: لا توجد عناصر.")
            break

        new_in_page = 0
        for item in docs:
            nid = (item.get("id") or item.get("_id") or "").strip()
            if not nid:
                continue

            title = (item.get("title") or item.get("titleEn") or nid).strip()
            cover = f"{WEB_BASE}/img/novel/{nid}.jpg"
            web_url = f"{WEB_BASE}/novel/{nid}"

            try:
                api_chaps = int(item.get("chapters") or item.get("chaptersCount") or 0)
            except (ValueError, TypeError):
                api_chaps = 0

            status = (item.get("status") or "مستمرة").strip()

            if nid in catalog_dict:
                catalog_dict[nid]["title"] = title
                catalog_dict[nid]["url"] = web_url
                catalog_dict[nid]["cover_url"] = cover
                catalog_dict[nid]["status"] = status
                if api_chaps > 0:
                    catalog_dict[nid]["total_chapters"] = api_chaps
            else:
                catalog_dict[nid] = {
                    "id": nid,
                    "title": title,
                    "url": web_url,
                    "cover_url": cover,
                    "type": "رواية",
                    "status": status,
                    "rating": "",
                    "total_chapters": api_chaps,
                    "genres": []
                }

            if nid not in ordered_recent_slugs:
                ordered_recent_slugs.append(nid)

            new_in_page += 1

        print(f"عالم الروايات [صفحة {page}]: رصد {new_in_page} رواية محدثة.")
        if not has_more:
            break
        time.sleep(0.15)

    # 2. تحديث التفاصيل والتصنيفات والفصول لأحدث 20 رواية
    targets_slugs = ordered_recent_slugs[:DETAILS_SYNC_LIMIT]
    new_releases = []

    print(f"\n⚡ تحديث ملفات الفصول لأحدث {len(targets_slugs)} رواية...")

    for idx, nid in enumerate(targets_slugs, 1):
        item = catalog_dict[nid]
        file_path = os.path.join(DATA_DIR, f"{nid}.json")

        existing_chapters_count = 0
        existing_data = {}

        if os.path.exists(file_path):
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    existing_data = json.load(f)
                    existing_chapters_count = len(existing_data.get("chapters", {}))
            except Exception:
                pass

        try:
            details = fetch_novel_web_details(session, nid)
            total_chapters = int(
                details.get("chapters")
                or item.get("total_chapters")
                or existing_chapters_count
                or 0
            )

            real_genres = clean_genres(
                details.get("genres")
                or existing_data.get("genres")
                or item.get("genres")
            )

            prev_chaps = existing_chapters_count or item.get("total_chapters", 0)
            item["total_chapters"] = total_chapters
            item["genres"] = real_genres
            if details.get("status"):
                item["status"] = details["status"]

            if total_chapters > prev_chaps and total_chapters > 0:
                new_releases.append({
                    "id": nid,
                    "title": item["title"],
                    "chapter": f"الفصل {total_chapters}" if prev_chaps > 0 else "رواية جديدة",
                    "type": "رواية",
                    "cover_url": item["cover_url"]
                })

            needs_write = (
                existing_chapters_count != total_chapters
                or not os.path.exists(file_path)
                or (real_genres and not existing_data.get("genres"))
            )

            if needs_write:
                chapters_map = existing_data.get("chapters", {})
                for ch in range(1, total_chapters + 1):
                    ch_url = f"{WEB_BASE}/novel/{nid}/chapter/{ch}"
                    if ch_url not in chapters_map:
                        chapters_map[ch_url] = {
                            "name": str(ch),
                            "images": []
                        }

                novel_payload = {
                    "id": nid,
                    "title": details.get("title") or item["title"],
                    "cover_url": details.get("cover_url") or item["cover_url"],
                    "description": details.get("description") or existing_data.get("description", "لا يوجد وصف"),
                    "type": "رواية",
                    "status": details.get("status") or item["status"],
                    "last_update": details.get("last_update") or existing_data.get("last_update", ""),
                    "rating": str(existing_data.get("rating") or item.get("rating", "")),
                    "favorites": "",
                    "genres": real_genres,
                    "is_novel": True,
                    "chapters": chapters_map
                }

                with open(file_path, "w", encoding="utf-8") as f:
                    json.dump(novel_payload, f, ensure_ascii=False, indent=2)

                print(f"✓ [{idx}/{len(targets_slugs)}] تم التحديث: {novel_payload['title']} ({len(chapters_map)} فصل) - تصنيفات: {real_genres}")
            else:
                print(f"⚡ [{idx}/{len(targets_slugs)}] متطابق مسبقاً: {item['title']} ({total_chapters} فصل)")

            time.sleep(0.15)
        except Exception as e:
            print(f"❌ خطأ أثناء تجهيز {nid}: {e}")

    # 3. حفظ الكتالوج المدمج
    seen_slugs = set(ordered_recent_slugs)
    final_merged_catalog = [catalog_dict[s] for s in ordered_recent_slugs] + [
        item for s, item in catalog_dict.items() if s not in seen_slugs
    ]

    with open(CATALOG_FILE, "w", encoding="utf-8") as f:
        json.dump(final_merged_catalog, f, ensure_ascii=False, indent=2)

    if new_releases:
        update_global_new_releases(new_releases)

    print(f"\n💾 تم حفظ الكتالوج المدمج بنجاح: {len(final_merged_catalog)} رواية.")
    print("⚡ اكتملت مزامنة عالم الروايات بنجاح تام!")

if __name__ == "__main__":
    sync_realmnovel()
