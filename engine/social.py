"""Share each day's Web Stories to Instagram and Pinterest.

Runs a few times each evening (see .github/workflows/social.yml):
- Every new Web Story becomes an Instagram Story (1080x1920 image) and a Pinterest Pin (1000x1500,
  linking to the article).
- The strongest stories of the day (up to `social.ig_feed_per_day`, one per run) also go to the
  Instagram feed as a swipeable carousel (1080x1350 pages).

Only stories made from articles an editor has published are shared. Nothing is posted for a
network until its secrets exist, so this is safe to install before the accounts are ready.

Photo rights: photos credited as CC BY-SA / GFDL (share-alike) are never put on social images,
because the overlay would be an adaptation that must carry the same licence. Those pages fall back
to a plain branded background. Credits for the photos used go in the caption.

Secrets (GitHub > Settings > Secrets):
  IG_USER_ID, IG_ACCESS_TOKEN                       Instagram (Business account, Facebook Login)
  PINTEREST_APP_ID, PINTEREST_APP_SECRET, PINTEREST_REFRESH_TOKEN   Pinterest
"""
from __future__ import annotations

import argparse
import base64
import io
import logging
import os
import re
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .config import ROOT, load_config, load_secrets
from .run import edition_url, enabled_editions, summary
from .store import Store
from .wordpress import WordPress, upload_media

log = logging.getLogger("engine.social")
IST = ZoneInfo("Asia/Kolkata")
FONTS = Path(__file__).parent / "assets" / "fonts"
GRAPH = "https://graph.facebook.com/v25.0"
PIN_API = "https://api.pinterest.com/v5"
SHARE_ALIKE = re.compile(r"CC[ -]?BY[ -]?SA|GFDL|share[ -]?alike", re.I)

YELLOW = (252, 211, 77)
NAVY = (15, 23, 42)


# ------------------------------------------------------------------ state
def ensure_table(store: Store) -> None:
    store.db.execute("""CREATE TABLE IF NOT EXISTS social (
        site TEXT, story_id INTEGER, title TEXT, day TEXT, score REAL,
        ig_story TEXT, ig_feed TEXT, pin TEXT, tries INTEGER DEFAULT 0, created_at TEXT,
        PRIMARY KEY (site, story_id))""")
    store.db.commit()


# ------------------------------------------------------------------ images
def font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / ("Inter-Bold.otf" if bold else "Inter-SemiBold.otf")), size)


def photo_ok(photo: dict | None) -> bool:
    return bool(photo and photo.get("src")) and not SHARE_ALIKE.search(photo.get("credit") or "")


_img_cache: dict[str, Image.Image] = {}


def fetch_image(url: str, ua: str) -> Image.Image | None:
    if url in _img_cache:
        return _img_cache[url]
    try:
        r = requests.get(url, timeout=60, headers={"User-Agent": ua})
        r.raise_for_status()
        im = Image.open(io.BytesIO(r.content))
        im = ImageOps.exif_transpose(im).convert("RGB")
        _img_cache[url] = im
        return im
    except Exception as exc:  # noqa: BLE001
        log.warning("image %s: %s", url, exc)
        return None


def background(photo: dict | None, size: tuple[int, int], ua: str) -> Image.Image:
    """The photo cropped to fill `size` with a dark gradient for legible text, or a plain dark background."""
    w, h = size
    im = fetch_image(photo["src"], ua) if photo_ok(photo) else None
    if im is None:
        base = Image.new("RGB", size, NAVY)
        return base
    base = ImageOps.fit(im, size, method=Image.LANCZOS, centering=(0.5, 0.45))
    shade = Image.new("L", (1, h))
    for y in range(h):
        t = y / h
        a = 90 * max(0.0, 0.28 - t) / 0.28 if t < 0.28 else (0 if t < 0.45 else int(225 * (t - 0.45) / 0.55))
        shade.putpixel((0, y), int(min(230, a)))
    shade = shade.resize(size)
    black = Image.new("RGB", size, (0, 0, 0))
    return Image.composite(black, base, shade)


def wrap(draw: ImageDraw.ImageDraw, text: str, fnt: ImageFont.FreeTypeFont, width: int, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for wd in words:
        trial = (cur + " " + wd).strip()
        if draw.textlength(trial, font=fnt) <= width:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = wd
        if len(lines) == max_lines:
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if len(lines) == max_lines and " ".join(lines) != " ".join(words):
        last = lines[-1]
        while last and draw.textlength(last + "…", font=fnt) > width:
            last = last.rsplit(" ", 1)[0] if " " in last else last[:-1]
        lines[-1] = last + "…"
    return lines


def render_page(page: dict, size: tuple[int, int], brand: str, ua: str, footer: str = "") -> bytes:
    """One story page as a JPEG: photo, kicker, headline, text, credit, brand."""
    w, h = size
    im = background(page.get("photo"), size, ua)
    d = ImageDraw.Draw(im)
    pad = int(w * 0.07)
    scale = w / 1080
    # brand, top-left
    d.text((pad, int(60 * scale)), brand, font=font(int(38 * scale)), fill="white")
    # bottom block, built upwards
    blocks: list[tuple[str, ImageFont.FreeTypeFont, tuple, int]] = []
    is_cover = page.get("type") == "cover"
    if is_cover and page.get("kicker"):
        blocks.append((page["kicker"].upper(), font(int(30 * scale)), YELLOW, 1))
    title_font = font(int((70 if is_cover else 60) * scale))
    blocks.append((page.get("title", ""), title_font, "white", 5 if is_cover else 4))
    if page.get("text"):
        blocks.append((page["text"], font(int(36 * scale), bold=False), (235, 235, 235), 6 if not is_cover else 4))
    credit = (page.get("photo") or {}).get("credit") if photo_ok(page.get("photo")) else ""
    if credit:
        blocks.append((credit, font(int(22 * scale), bold=False), (200, 200, 200), 2))
    if footer:
        blocks.append((footer, font(int(30 * scale)), YELLOW, 1))

    laid = []
    for text, fnt, colour, max_lines in blocks:
        lines = wrap(d, text, fnt, w - 2 * pad, max_lines)
        lh = int(fnt.size * 1.22)
        laid.append((lines, fnt, colour, lh))
    total = sum(len(l) * lh + int(18 * scale) for l, _, _, lh in laid)
    y = h - int(90 * scale) - total
    for lines, fnt, colour, lh in laid:
        for line in lines:
            d.text((pad, y), line, font=fnt, fill=colour)
            y += lh
        y += int(18 * scale)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88, optimize=True, progressive=True)
    return buf.getvalue()


def same_photo(a: str, b: str) -> bool:
    """True for the same picture in different WordPress sizes (photo.jpg, photo-1024x614.webp)."""
    def base(u: str) -> str:
        n = u.split("?")[0].rsplit("/", 1)[-1].lower()
        return re.sub(r"(-\d+x\d+|-scaled)?\.(jpe?g|png|webp|avif|gif)$", "", n)
    return base(a) == base(b)


def with_photos(story: dict) -> list[dict]:
    """Give every page a usable photo: the featured image for the cover, the article's own photos for
    the rest. A page whose photo can't be used (share-alike licence, missing) borrows the next usable
    one from the article, so a plain background appears only if the article has no usable photo at all."""
    pages = [dict(p) for p in (story.get("pages") or [])]
    if not pages:
        return []
    featured = story.get("featured")
    pool: list[dict] = []
    for ph in [featured] + [p.get("photo") for p in pages]:
        if photo_ok(ph) and not any(same_photo(ph["src"], q["src"]) for q in pool):
            pool.append(ph)
    if not pool:
        return pages
    if photo_ok(featured):
        pages[0]["photo"] = featured
    used = {p["photo"]["src"] for p in pages if photo_ok(p.get("photo"))}
    i = 0
    for p in pages:
        if photo_ok(p.get("photo")):
            continue
        # prefer a photo not shown yet, otherwise cycle through the pool
        fresh = [q for q in pool if not any(same_photo(q["src"], u) for u in used)]
        p["photo"] = fresh[0] if fresh else pool[i % len(pool)]
        used.add(p["photo"]["src"])
        i += 1
    return pages


# ------------------------------------------------------------------ captions
def hashtags(story: dict, edition_key: str) -> str:
    tags = []
    for b in story.get("brands") or []:
        tags.append(re.sub(r"[^A-Za-z0-9]", "", b))
    cat = re.sub(r"[^A-Za-z0-9]", "", story.get("category") or "")
    if cat:
        tags.append(cat if cat.lower() != "ev" else "ElectricVehicles")
    tags += ["CarNews", "Automotive"]
    if edition_key != "global":
        tags += ["IndianCars", "AutoNewsIndia"]
    seen, out = set(), []
    for t in tags:
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append("#" + t)
    return " ".join(out[:8])


def credits(pages: list[dict]) -> str:
    seen = []
    for p in pages:
        c = (p.get("photo") or {}).get("credit") if photo_ok(p.get("photo")) else ""
        c = re.sub(r"^(photo|image|picture)s?\s*(credit)?\s*[:\-]\s*", "", c or "", flags=re.I).strip()
        if c and c not in seen:
            seen.append(c)
    return "; ".join(seen)


def ig_caption(story: dict, edition_key: str, host: str) -> str:
    parts = [story["title"], "", story.get("excerpt") or "", "", f"Full story: link in bio · {host}"]
    c = credits(story.get("pages") or [])
    if c:
        parts += ["", "Photos: " + c]
    parts += ["", hashtags(story, edition_key)]
    return "\n".join(parts)[:2150]


# ------------------------------------------------------------------ ranking
HOT = re.compile(r"\b(launch|launched|price|prices|unveil|unveiled|revealed|debut|bookings?|first look|spied|range|recall|"
                 r"sales|record|new)\b", re.I)


def score(story: dict) -> float:
    s = len(story.get("pages") or []) * 0.5
    s += 2.0 if HOT.search(story["title"]) else 0.0
    s += 1.0 if story.get("brands") else 0.0
    s += 1.0 if photo_ok(story.get("featured")) else 0.0
    s += {"EV": 1.0, "SUVs": 1.0, "Motorcycles": 0.6}.get(story.get("category"), 0.0)
    return s


# ------------------------------------------------------------------ Instagram
class Instagram:
    def __init__(self, user_id: str, token: str):
        self.user, self.token = user_id, token

    def _post(self, path: str, data: dict) -> dict:
        r = requests.post(f"{GRAPH}/{path}", data={**data, "access_token": self.token}, timeout=90)
        j = r.json() if r.content else {}
        if r.status_code >= 300 or "error" in j:
            raise RuntimeError(f"Instagram {path}: {r.status_code} {str(j.get('error', j))[:300]}")
        return j

    def _wait(self, container: str) -> None:
        for _ in range(30):
            r = requests.get(f"{GRAPH}/{container}", params={"fields": "status_code", "access_token": self.token}, timeout=30)
            st = (r.json() or {}).get("status_code")
            if st == "FINISHED":
                return
            if st in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Instagram container {container}: {st}")
            time.sleep(4)
        raise RuntimeError(f"Instagram container {container}: not ready")

    def _publish(self, container: str) -> str:
        self._wait(container)
        return self._post(f"{self.user}/media_publish", {"creation_id": container})["id"]

    def story(self, image_url: str, ai: bool) -> str:
        data = {"image_url": image_url, "media_type": "STORIES"}
        if ai:
            data["is_ai_generated"] = "true"
        return self._publish(self._post(f"{self.user}/media", data)["id"])

    def carousel(self, image_urls: list[str], caption: str, ai: bool) -> str:
        children = []
        for u in image_urls[:10]:
            c = self._post(f"{self.user}/media", {"image_url": u, "is_carousel_item": "true"})["id"]
            self._wait(c)
            children.append(c)
        data = {"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption}
        if ai:
            data["is_ai_generated"] = "true"
        return self._publish(self._post(f"{self.user}/media", data)["id"])


# ------------------------------------------------------------------ Pinterest
class Pinterest:
    def __init__(self, app_id: str, secret: str, refresh: str):
        r = requests.post(f"{PIN_API}/oauth/token", auth=(app_id, secret), timeout=60,
                          data={"grant_type": "refresh_token", "refresh_token": refresh})
        if r.status_code >= 300:
            raise RuntimeError(f"Pinterest token: {r.status_code} {r.text[:300]}")
        self.s = requests.Session()
        self.s.headers["Authorization"] = "Bearer " + r.json()["access_token"]
        self._boards: dict[str, str] | None = None

    def board(self, name: str) -> str:
        if self._boards is None:
            self._boards = {}
            bookmark = None
            for _ in range(10):
                r = self.s.get(f"{PIN_API}/boards", params={"page_size": 100, **({"bookmark": bookmark} if bookmark else {})}, timeout=60)
                r.raise_for_status()
                j = r.json()
                for b in j.get("items", []):
                    self._boards[b["name"].lower()] = b["id"]
                bookmark = j.get("bookmark")
                if not bookmark:
                    break
        if name.lower() in self._boards:
            return self._boards[name.lower()]
        r = self.s.post(f"{PIN_API}/boards", json={"name": name, "privacy": "PUBLIC",
                                                   "description": f"{name} from press.autos: news from official sources, checked by our editor."}, timeout=60)
        if r.status_code >= 300:
            raise RuntimeError(f"Pinterest board: {r.status_code} {r.text[:300]}")
        self._boards[name.lower()] = r.json()["id"]
        return self._boards[name.lower()]

    def pin(self, board_id: str, title: str, description: str, link: str, alt: str, jpeg: bytes) -> str:
        r = self.s.post(f"{PIN_API}/pins", timeout=90, json={
            "board_id": board_id, "title": title[:100], "description": description[:500], "link": link,
            "alt_text": alt[:500],
            "media_source": {"source_type": "image_base64", "content_type": "image/jpeg",
                             "data": base64.b64encode(jpeg).decode()}})
        if r.status_code >= 300:
            raise RuntimeError(f"Pinterest pin: {r.status_code} {r.text[:300]}")
        return r.json()["id"]


# ------------------------------------------------------------------ main
def host_of(url: str) -> str:
    return re.sub(r"^https?://", "", url).split("/")[0]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="make the images into ./social-preview, post nothing")
    ap.add_argument("--hours", type=int, default=30, help="look at stories published in the last N hours")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    scfg = cfg.get("social") or {}
    secrets = load_secrets()
    ua = cfg["site"]["user_agent"]
    store = Store(ROOT / "state" / "engine.db")
    ensure_table(store)
    report = ["## press.autos social sharing", ""]
    preview = Path("social-preview")
    if args.dry_run:
        preview.mkdir(exist_ok=True)

    ig = None
    if os.environ.get("IG_USER_ID") and os.environ.get("IG_ACCESS_TOKEN") and scfg.get("instagram", True):
        ig = Instagram(os.environ["IG_USER_ID"], os.environ["IG_ACCESS_TOKEN"])
    pin = None
    if all(os.environ.get(k) for k in ("PINTEREST_APP_ID", "PINTEREST_APP_SECRET", "PINTEREST_REFRESH_TOKEN")) \
            and scfg.get("pinterest", True) and not args.dry_run:
        try:
            pin = Pinterest(os.environ["PINTEREST_APP_ID"], os.environ["PINTEREST_APP_SECRET"], os.environ["PINTEREST_REFRESH_TOKEN"])
        except Exception as exc:  # noqa: BLE001
            report.append(f"- Pinterest: not connected ({str(exc)[:200]})")
    if not ig:
        report.append("- Instagram: not set up yet (secrets IG_USER_ID, IG_ACCESS_TOKEN)")
    if not pin and not args.dry_run:
        report.append("- Pinterest: not set up yet (secrets PINTEREST_APP_ID, PINTEREST_APP_SECRET, PINTEREST_REFRESH_TOKEN)")

    since = int((datetime.now(timezone.utc) - timedelta(hours=args.hours)).timestamp())
    today = datetime.now(IST).strftime("%Y-%m-%d")
    feed_max = int(scfg.get("ig_feed_per_day", 3))
    candidates = []   # for the feed

    try:
        for ed_key, ed in enabled_editions(cfg).items():
            base = edition_url(cfg, ed_key, secrets.wp_url)
            wp = WordPress(base, secrets.wp_user, secrets.wp_app_password, ua)
            try:
                r = wp.s.get(base.rstrip("/") + "/wp-json/pa/v1/stories", params={"since": since, "_": int(time.time())}, timeout=60)
                r.raise_for_status()
                data = r.json()
            except Exception as exc:  # noqa: BLE001
                report.append(f"- {ed.get('name', ed_key)}: could not read stories ({str(exc)[:160]}). Is Core 0.7.1+ installed?")
                continue
            brand = data.get("site") or "press.autos"
            host = host_of(data.get("home") or base)
            stories = data.get("stories") or []
            report.append(f"### {ed.get('name', ed_key)}: {len(stories)} stories in the last {args.hours} h")

            for st in stories:
                key = (ed_key, int(st["id"]))
                row = store.db.execute("SELECT * FROM social WHERE site=? AND story_id=?", key).fetchone()
                day = datetime.fromisoformat(st["date_gmt"].replace("Z", "+00:00")).astimezone(IST).strftime("%Y-%m-%d")
                if not row:
                    store.db.execute("INSERT INTO social (site, story_id, title, day, score, created_at) VALUES (?,?,?,?,?,?)",
                                     (*key, st["title"], day, score(st), datetime.now(timezone.utc).isoformat()))
                    store.db.commit()
                    row = store.db.execute("SELECT * FROM social WHERE site=? AND story_id=?", key).fetchone()
                if (row["tries"] or 0) >= 3:
                    continue
                if (st.get("category") or "").lower() == "uncategorized":
                    st["category"] = "News"
                pages = with_photos(st)
                if pages and (pages[0].get("kicker") or "").lower() == "uncategorized":
                    pages[0]["kicker"] = "News"
                st["pages"] = pages
                if not pages:
                    continue
                cover = pages[0]
                slug = re.sub(r"[^a-z0-9]+", "-", st["title"].lower()).strip("-")[:60]
                errors = []

                # Instagram Story
                if (ig or args.dry_run) and not row["ig_story"]:
                    try:
                        jpg = render_page(cover, (1080, 1920), brand, ua, footer=f"Full story: link in bio · {host}")
                        if args.dry_run:
                            (preview / f"{ed_key}-{slug}-ig-story.jpg").write_bytes(jpg)
                        else:
                            m = upload_media(wp, jpg, "image/jpeg", f"{slug}-ig-story.jpg", st["title"], "")
                            mid = ig.story(m["source_url"], bool(st.get("ai_generated")))
                            store.db.execute("UPDATE social SET ig_story=? WHERE site=? AND story_id=?", (mid, *key))
                            report.append(f"- Instagram Story: {st['title']}")
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"IG story: {str(exc)[:200]}")

                # Pinterest Pin
                if (pin or args.dry_run) and not row["pin"]:
                    try:
                        jpg = render_page(cover, (1000, 1500), brand, ua, footer=host)
                        if args.dry_run:
                            (preview / f"{ed_key}-{slug}-pin.jpg").write_bytes(jpg)
                        else:
                            region = "" if ed_key == "global" else (ed.get("name", "").replace("press.autos", "").strip() or ed_key)
                            board = pin.board(f"{st.get('category') or 'Car'} news" + (f" · {region}" if region else ""))
                            desc = f"{st.get('excerpt') or st['title']} {hashtags(st, ed_key)}"
                            pid = pin.pin(board, st["title"], desc, st.get("article_url") or st["url"], st["title"], jpg)
                            store.db.execute("UPDATE social SET pin=? WHERE site=? AND story_id=?", (pid, *key))
                            report.append(f"- Pinterest Pin: {st['title']}")
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"Pin: {str(exc)[:200]}")

                if errors:
                    store.db.execute("UPDATE social SET tries=COALESCE(tries,0)+1 WHERE site=? AND story_id=?", key)
                    report.append(f"- ⚠ {st['title']}: " + "; ".join(errors))
                store.db.commit()
                if not row["ig_feed"] and day == today:
                    candidates.append((row["score"] or score(st), ed_key, st, wp, brand, host, cover))

        # Instagram feed: one carousel per run, up to feed_max a day, strongest first.
        posted_today = store.db.execute("SELECT COUNT(*) FROM social WHERE day=? AND ig_feed IS NOT NULL AND ig_feed!=''",
                                        (today,)).fetchone()[0]
        if candidates and (ig or args.dry_run) and posted_today < feed_max:
            candidates.sort(key=lambda c: c[0], reverse=True)
            sc, ed_key, st, wp, brand, host, cover = candidates[0]
            slug = re.sub(r"[^a-z0-9]+", "-", st["title"].lower()).strip("-")[:60]
            try:
                pages = [cover] + list(st["pages"][1:])
                urls = []
                for i, pg in enumerate(pages[:10]):
                    foot = f"Full story: link in bio · {host}" if pg.get("type") == "end" else ""
                    if pg.get("type") == "end":
                        pg = {**pg, "text": "Full details, photos and sources on our website."}
                    jpg = render_page(pg, (1080, 1350), brand, ua, footer=foot)
                    if args.dry_run:
                        (preview / f"{ed_key}-{slug}-feed-{i + 1}.jpg").write_bytes(jpg)
                    else:
                        urls.append(upload_media(wp, jpg, "image/jpeg", f"{slug}-ig-{i + 1}.jpg", st["title"], "")["source_url"])
                if not args.dry_run:
                    if len(urls) >= 2:
                        mid = ig.carousel(urls, ig_caption(st, ed_key, host), bool(st.get("ai_generated")))
                    else:
                        mid = ig._publish(ig._post(f"{ig.user}/media", {"image_url": urls[0], "caption": ig_caption(st, ed_key, host)})["id"])
                    store.db.execute("UPDATE social SET ig_feed=? WHERE site=? AND story_id=?", (mid, ed_key, int(st["id"])))
                    store.db.commit()
                    report.append(f"- Instagram feed ({posted_today + 1}/{feed_max} today): {st['title']}")
                else:
                    report.append(f"- (preview) Instagram feed carousel: {st['title']}")
            except Exception as exc:  # noqa: BLE001
                report.append(f"- ⚠ Instagram feed: {st['title']}: {str(exc)[:200]}")
    finally:
        store.db.commit()
        summary(report)


if __name__ == "__main__":
    main()
