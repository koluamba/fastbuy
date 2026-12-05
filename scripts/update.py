"""
Ежедневный сбор просмотров для мини-приложения FASTBUY (только просмотры, без продаж).

Источники:
  • Instagram, TikTok, VK — через Apify (секрет APIFY_TOKEN)
  • YouTube — официальный YouTube Data API (секрет YOUTUBE_API_KEY)

Аккаунты, команды и даты старта — в config.json. Ролик учитывается, если он опубликован
не раньше даты старта своего аккаунта.

Результат — data.json рядом с index.html. В нём же хранится история замеров (поле "raw"),
поэтому файл коммитится в репозиторий после каждого запуска.
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "data.json")
with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
    CFG = json.load(f)

MSK = dt.timezone(dt.timedelta(hours=3))
TODAY = dt.datetime.now(MSK).date()
SNAP = TODAY - dt.timedelta(days=1)          # утренний замер = итог вчерашнего дня (МСК)
WINDOW_DAYS = int(CFG.get("dailyWindowDays", 14))   # каждый день обновляем ролики за последние N дней
FULL_EVERY = int(CFG.get("fullRefreshDays", 7))     # раз в N дней — все ролики целиком
LIMIT = 300                                          # потолок роликов на профиль — защита от перерасхода
FULL = True

# аккаунты из config.json → плоский список
ACCOUNTS = []
for team in CFG["teams"]:
    for a in team["accounts"]:
        ACCOUNTS.append(dict(a, team=team["name"], start=dt.date.fromisoformat(a["start"])))
START = min(a["start"] for a in ACCOUNTS)

ERRORS, DEBUG = [], []
SECRETS = []
for _k in ("APIFY_TOKEN", "YOUTUBE_API_KEY", "WB_TOKEN"):
    if os.environ.get(_k):
        os.environ[_k] = os.environ[_k].strip()
        SECRETS.append(os.environ[_k])


def log(*a):
    print(*a, flush=True)


def fail(where, e):
    msg = f"{where}: {e}"
    for s in SECRETS:
        msg = msg.replace(s, "***")
    msg = msg[:300]
    ERRORS.append(msg)
    log("⚠️ ", msg)


def http(method, url, body=None, timeout=120, retries=2, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"} if body is not None else {}
    h.update(headers or {})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h, method=method),
                                        timeout=timeout) as r:
                txt = r.read().decode()
                return json.loads(txt) if txt else None
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == retries:
                raise
            time.sleep(10 * (attempt + 1))
        except urllib.error.URLError:
            if attempt == retries:
                raise
            time.sleep(10 * (attempt + 1))


def d(s):
    """ISO-строка / unix → дата по МСК (или None)."""
    if s in (None, ""):
        return None
    try:
        if isinstance(s, (int, float)):
            return dt.datetime.fromtimestamp(s, MSK).date()
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(MSK).date()
    except Exception:
        try:
            return dt.date.fromisoformat(str(s)[:10])
        except Exception:
            return None


def title_of(s, n=80):
    lines = [l.strip() for l in (s or "").splitlines() if l.strip() and not l.strip().startswith("#")]
    s = lines[0] if lines else ""
    return (s[: n - 1] + "…") if len(s) > n else (s or "Ролик без описания")


def since_of(acc):
    """С какой даты брать ролики аккаунта в этом запуске."""
    if FULL:
        return acc["start"]
    return max(acc["start"], TODAY - dt.timedelta(days=WINDOW_DAYS))


def video(acc, vid, url, text, pub, views):
    return dict(id=vid, platform=acc["platform"], team=acc["team"], account=acc["handle"],
                url=url, title=title_of(text), published=str(pub or SNAP), views=int(views or 0))


# ───────────────────────── Apify ─────────────────────────
def apify(actor, inp):
    tok = os.environ.get("APIFY_TOKEN")
    if not tok:
        raise RuntimeError("APIFY_TOKEN не задан в Secrets")
    base = "https://api.apify.com/v2"
    try:
        run = http("POST", f"{base}/acts/{actor}/runs?token={tok}", inp)["data"]
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Apify {actor}: HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}")
    rid = run["id"]
    log(f"Apify {actor}: запуск {rid}")
    for _ in range(40):
        run = http("GET", f"{base}/actor-runs/{rid}?token={tok}&waitForFinish=60", timeout=90)["data"]
        if run["status"] in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
            break
    if run["status"] not in ("SUCCEEDED", "TIMED-OUT"):
        raise RuntimeError(f"Apify {actor}: запуск завершился со статусом {run['status']}")
    items = http("GET", f"{base}/datasets/{run['defaultDatasetId']}/items?token={tok}&clean=true&format=json")
    log(f"Apify {actor}: {len(items or [])} записей")
    return items or []


def collect_instagram(acc):
    items = apify("apify~instagram-scraper", {
        "directUrls": [f"https://www.instagram.com/{acc['handle']}/"],
        "resultsType": "posts", "resultsLimit": LIMIT,
        "onlyPostsNewerThan": str(since_of(acc)), "addParentData": False})
    out = []
    for x in items:
        views = x.get("videoPlayCount") or x.get("videoViewCount")
        if x.get("error") or views is None:          # фото/карусели без видео не считаем
            continue
        pub = d(x.get("timestamp"))
        if pub and pub < acc["start"]:
            continue
        out.append(video(acc, "ig_" + str(x.get("shortCode") or x.get("id")), x.get("url"),
                         x.get("caption"), pub, views))
    return out


def collect_tiktok(acc):
    items = apify("clockworks~tiktok-scraper", {
        "profiles": [acc["handle"]], "resultsPerPage": LIMIT, "oldestPostDate": str(since_of(acc)),
        "profileSorting": "latest", "shouldDownloadVideos": False, "shouldDownloadCovers": False,
        "shouldDownloadSubtitles": False, "shouldDownloadSlideshowImages": False})
    bad = [x.get("errorCode") or x.get("error") for x in items if x.get("errorCode") or x.get("playCount") is None]
    out = []
    for x in items:
        if x.get("errorCode") or x.get("playCount") is None:
            continue
        pub = d(x.get("createTimeISO") or x.get("createTime"))
        if pub and pub < acc["start"]:
            continue
        out.append(video(acc, "tt_" + str(x.get("id")), x.get("webVideoUrl"), x.get("text"), pub, x["playCount"]))
    if not out and bad:
        raise RuntimeError(f"TikTok не отдал профиль: {bad[0]}")
    return out


def collect_vk(acc):
    h = acc["handle"]
    m = re.fullmatch(r"(id|club|public)(\d+)", h)
    author = (f"https://vk.com/clips{m.group(2)}" if m.group(1) == "id" else f"https://vk.com/clips-{m.group(2)}") \
        if m else f"https://vk.com/{h}"
    items = apify("automation-lab~vk-clips-scraper", {"mode": "author", "authors": [author], "maxItems": 200 if FULL else 30})
    out = []
    for x in items:
        url = x.get("clipUrl") or x.get("url") or ""
        mm = re.search(r"(?:clip|video)(-?\d+)_(\d+)", url)
        if not mm or x.get("views") is None:
            continue
        pub = d(x.get("publishedAt"))
        if pub and pub < acc["start"]:
            continue
        out.append(video(acc, f"vk_{mm.group(1)}_{mm.group(2)}", url, x.get("caption") or x.get("title"),
                         pub, x.get("views")))
    return out


def collect_vk_links():
    """Запасной путь: клипы VK по ссылкам из vk.txt (если по профилю VK что-то не находится)."""
    path = os.path.join(ROOT, "vk.txt")
    if not os.path.exists(path):
        return []
    links = []
    with open(path, encoding="utf-8") as f:
        for l in f:
            mm = re.search(r"(clip|video)(-?\d+_\d+)", l)
            if mm and not l.strip().startswith("#"):
                links.append({"url": f"https://vk.com/{mm.group(1)}{mm.group(2)}"})
    if not links:
        return []
    owner_acc = {}
    for a in ACCOUNTS:
        m = re.fullmatch(r"(id|club|public)(\d+)", a["handle"])
        if a["platform"] == "vk" and m:
            owner_acc[m.group(2) if m.group(1) == "id" else "-" + m.group(2)] = a
    items = apify("automation-lab~vk-clips-scraper", {"mode": "clips", "clipUrls": links, "maxItems": len(links)})
    out = []
    for x in items:
        url = x.get("clipUrl") or x.get("url") or ""
        mm = re.search(r"(?:clip|video)(-?\d+)_(\d+)", url)
        if not mm or x.get("views") is None:
            continue
        acc = owner_acc.get(mm.group(1)) or dict(platform="vk", team="—", handle=f"vk{mm.group(1)}", start=START)
        pub = d(x.get("publishedAt"))
        if pub and pub < acc["start"]:
            continue
        out.append(video(acc, f"vk_{mm.group(1)}_{mm.group(2)}", url, x.get("caption") or x.get("title"),
                         pub, x.get("views")))
    return out


def collect_youtube(acc):
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        raise RuntimeError("YOUTUBE_API_KEY не задан в Secrets")
    api = "https://www.googleapis.com/youtube/v3"
    h = acc["handle"].strip()
    q = f"id={h}" if h.startswith("UC") else f"forHandle={urllib.parse.quote(h)}"
    ch = http("GET", f"{api}/channels?part=contentDetails&{q}&key={key}")
    if not (ch or {}).get("items"):
        raise RuntimeError(f"канал {h} не найден")
    uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, token, since = [], "", since_of(acc)
    for _ in range(6):
        pl = http("GET", f"{api}/playlistItems?part=contentDetails&maxResults=50&playlistId={uploads}&key={key}"
                         + (f"&pageToken={token}" if token else ""))
        stop = False
        for it in pl.get("items", []):
            pub = d(it["contentDetails"].get("videoPublishedAt"))
            if pub and pub < since:
                stop = True
                continue
            ids.append(it["contentDetails"]["videoId"])
        token = pl.get("nextPageToken")
        if stop or not token:
            break
    out = []
    for i in range(0, len(ids), 50):
        v = http("GET", f"{api}/videos?part=statistics,snippet&id={','.join(ids[i:i + 50])}&key={key}")
        for x in v.get("items", []):
            pub = d(x["snippet"].get("publishedAt"))
            if pub and pub < acc["start"]:
                continue
            out.append(video(acc, "yt_" + x["id"], f"https://youtu.be/{x['id']}", x["snippet"].get("title"),
                             pub, x.get("statistics", {}).get("viewCount", 0)))
    return out


# ───────────────────────── WB: поисковые запросы карточек ─────────────────────────
def collect_wb_search(raw):
    """По каким поисковым запросам покупатели находят карточки из config.json → wb.products.
    Период: с даты старта по вчера против такого же периода до старта."""
    tok = os.environ.get("WB_TOKEN")
    prods = (CFG.get("wb") or {}).get("products") or []
    if not tok or not prods:
        return
    n = (SNAP - START).days + 1
    cur_p = {"start": str(START), "end": str(SNAP)}
    past_p = {"start": str(START - dt.timedelta(days=n)), "end": str(START - dt.timedelta(days=1))}
    keep = ("frequency", "weekFrequency", "openCard", "addToCart", "orders", "medianPosition", "avgPosition", "visibility")

    def slim(v):
        return {k: v.get(k) for k in ("current", "dynamics") if k in v} if isinstance(v, dict) else v

    body = {"currentPeriod": cur_p, "pastPeriod": past_p, "nmIds": [int(p["nmId"]) for p in prods],
            "topOrderBy": "openCard", "orderBy": {"field": "openCard", "mode": "desc"},
            "limit": 30, "includeSubstitutedSKUs": False, "includeSearchTexts": True}
    try:
        j = http("POST", "https://seller-analytics-api.wildberries.ru/api/v2/search-report/product/search-texts",
                 body, headers={"Authorization": tok})
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"WB HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}")
    rows = []
    for it in ((j or {}).get("data") or {}).get("items") or []:
        r = {"text": it.get("text"), "nmId": it.get("nmId")}
        for k in keep:
            if k in it:
                r[k] = slim(it[k])
        rows.append(r)
    raw["wbSearch"] = {"date": str(SNAP), "current": cur_p, "past": past_p, "rows": rows}
    log(f"WB поисковые запросы: {len(rows)} строк ({cur_p['start']}…{cur_p['end']} против {past_p['start']}…{past_p['end']})")


COLLECT = {"instagram": collect_instagram, "tiktok": collect_tiktok, "youtube": collect_youtube, "vk": collect_vk}


# ───────────────────────── сборка data.json ─────────────────────────
def round_keep_total(xs):
    out, acc, prev = [], 0.0, 0
    for x in xs:
        acc += x
        r = round(acc)
        out.append(r - prev)
        prev = r
    return out


def build(raw):
    dates, x = [], START
    while x <= max(SNAP, START):
        dates.append(str(x))
        x += dt.timedelta(days=1)
    idx = {s: i for i, s in enumerate(dates)}
    videos = []
    for vid, v in raw.get("videos", {}).items():
        daily, prev, prev_s = [0.0] * len(dates), None, None
        for s in sorted(v["snap"]):
            views = v["snap"][s]
            if prev is None:
                at = max(v["published"], dates[0])          # всё, что набрано до первого замера, — ко дню публикации
                daily[idx.get(at, idx.get(s, len(dates) - 1))] += views
            else:
                inc = max(0, views - prev)
                gap = [x for x in dates if prev_s < x <= s]   # пропуск замеров — прирост делим поровну по дням
                for x in gap or [s]:
                    if x in idx:
                        daily[idx[x]] += inc / max(1, len(gap))
            prev, prev_s = views, s
        videos.append(dict(id=vid, platform=v["platform"], team=v["team"], account=v["account"],
                           title=v["title"], url=v["url"], published=v["published"],
                           daily=round_keep_total(daily)))
    teams = [dict(name=t["name"], note=t.get("note", ""),
                  accounts=[dict(platform=a["platform"], handle=a["handle"], start=a["start"], note=a.get("note", ""))
                            for a in t["accounts"]]) for t in CFG["teams"]]
    return {"updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "brand": CFG.get("brand", ""), "dates": dates, "teams": teams, "videos": videos,
            "errors": ERRORS, "debug": DEBUG, "raw": raw}


def main():
    global FULL
    raw = {}
    if os.path.exists(DATA_PATH):
        try:
            with open(DATA_PATH, encoding="utf-8") as f:
                raw = json.load(f).get("raw", {})
        except Exception as e:
            fail("data.json", e)
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and raw.get("lastOk") == str(TODAY):
        log("Сегодня данные уже собраны — запасной запуск пропускаю")
        return
    vids = raw.setdefault("videos", {})
    last_full = raw.get("lastFull")
    FULL = (os.environ.get("FULL_REFRESH") == "1" or not last_full
            or (TODAY - dt.date.fromisoformat(last_full)).days >= FULL_EVERY)
    log("Режим:", "полный прогон всех роликов" if FULL else f"ролики за последние {WINDOW_DAYS} дн.")
    # Instagram / TikTok / VK (Apify, платно) — раз в socialEveryDays дней; YouTube — каждый день.
    # Ручной запуск (Run workflow) собирает всё сразу.
    every = int(CFG.get("socialEveryDays", 2))
    last_social = raw.get("lastSocial")
    social_due = (os.environ.get("GITHUB_EVENT_NAME") != "schedule" or not last_social
                  or (TODAY - dt.date.fromisoformat(last_social)).days >= every)
    if not social_due:
        log(f"Instagram/TikTok/VK: раз в {every} дн., последний сбор {last_social} — сегодня только YouTube")
    social_got = 0

    ok_all, got_vk = True, set()
    for acc in ACCOUNTS:
        name = f"{acc['platform']} {acc['handle']}"
        if acc["platform"] != "youtube" and not social_due:
            continue
        try:
            got = COLLECT[acc["platform"]](acc)
        except Exception as e:
            fail(name, e)
            DEBUG.append({"account": name, "fail": str(e)[:200]})
            ok_all = False
            continue
        DEBUG.append({"account": name, "videos": len(got), "since": str(since_of(acc))})
        log(f"{name}: {len(got)} роликов с {since_of(acc)}")
        if acc["platform"] != "youtube":
            social_got += len(got)
        for v in got:
            if v["platform"] == "vk":
                got_vk.add(v["id"])
            rec = vids.setdefault(v["id"], {"snap": {}})
            rec.update({k: v[k] for k in ("platform", "team", "account", "url", "title", "published")})
            rec["snap"][str(SNAP)] = max(v["views"], rec["snap"].get(str(SNAP), 0))
    try:
        for v in (collect_vk_links() if social_due else []):
            if v["id"] in got_vk:
                continue
            rec = vids.setdefault(v["id"], {"snap": {}})
            rec.update({k: v[k] for k in ("platform", "team", "account", "url", "title", "published")})
            rec["snap"][str(SNAP)] = max(v["views"], rec["snap"].get(str(SNAP), 0))
    except Exception as e:
        fail("VK ссылки (vk.txt)", e)

    try:
        collect_wb_search(raw)
    except Exception as e:
        fail("WB поисковые запросы", e)

    if social_due and social_got:
        raw["lastSocial"] = str(TODAY)
    if FULL and ok_all and social_due:
        raw["lastFull"] = str(TODAY)
    if ok_all:
        raw["lastOk"] = str(TODAY)
    out = build(raw)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    log(f"Готово: {len(out['videos'])} роликов, ошибок: {len(ERRORS)}")


if __name__ == "__main__":
    main()
    sys.exit(0)
