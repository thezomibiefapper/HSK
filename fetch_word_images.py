# -*- coding: utf-8 -*-
"""
Fetch illustrative images for HSK 1-3 words (and HSK 4 words that have no or a broken image)
using Bing Images, save normalized JPEGs into ./media/, and update words_data.json.

- Caches per-word results so it can be resumed safely.
- Usage:
    python fetch_word_images.py               # fetch all missing images
    python fetch_word_images.py --limit 24    # test on first 24 targets
    python fetch_word_images.py --workers 5
"""
import argparse
import collections
import concurrent.futures
import hashlib
import html
import io
import json
import os
import random
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

from PIL import Image, ImageOps

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)

HERE = os.path.dirname(os.path.abspath(__file__))
MEDIA_DIR = os.path.join(HERE, "media")
WORDS_JSON = os.path.join(HERE, "words_data.json")
CACHE_JSON = os.path.join(HERE, "image_fetch_cache.json")
REPORT_TXT = os.path.join(HERE, "build_report.txt")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# Stock-photo sites (watermarked) and video thumbnails to avoid when possible.
STOCK = (
    "699pic", "nximg", "shetu66", "58pic", "huitu", "tuchong", "gettyimages", "shutterstock",
    "dreamstime", "alamy", "istockphoto", "vcg", "123rf", "depositphotos", "veer", "zcool",
    "quanjing", "hippopx", "pikbest", "lovepik", "hellorf", "sucai", "ibaotu", "ooopic",
    "bigstock", "stock.adobe", "freepik", "vecteezy", "colourbox", "agefotostock", "redocn",
    "nipic", "zhulong", "51miz", "qiantu", "sccnn", "16pic", "888pic", "90sheji", "616pic",
    "tukuppt", "588ku", "shipin520", "mksucai", "ibaotu", "soogif", "puxiang", "pngsucai",
    "51wendang", "docin", "doc88", "book118", "tukuppt", "51jiaoxi", "qinxue", "mbalib",
)
VIDEO_HOSTS = ("i.ytimg.com", "puui.qpic.cn", "i.gtimg.cn", "sinakd", "bilibili", "hdslb.com",
               "youku", "iqiyi", "mgtv", "sohu.com/v", "ixigua", "douyin", "kuaishou")

# Function words / grammar items: a plain image search mostly returns random media, so ask
# for the character itself; those results are at least about the word being learned.
GRAMMAR_HINTS = (
    "particle", "conjunction", "preposition", "auxiliary", "measure word", "classifier",
    "modal verb", "interjection", "adverb", "pronoun", "prefix", "suffix", "numeral",
    "used to", "used after", "used before", "marker", "structural", "complement",
    "(marks", "indicating", "indicating", "a suffix", "a prefix", "sentence-final",
    "rhetorical", "exclamation", "ending sentence",
)

HTTP_TIMEOUT = 15
MAX_BYTES = 25 * 1024 * 1024


def log(*a):
    print(*a, flush=True)


def http_get(url, headers=None, timeout=HTTP_TIMEOUT):
    h = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("too large")
        return data, (r.headers.get("Content-Type") or "").lower()


def bing_candidates(query, count=35, retries=2):
    last_err = None
    for attempt in range(retries + 1):
        try:
            url = ("https://www.bing.com/images/async?q=" + urllib.parse.quote(query) +
                   f"&first=0&count={count}&mmasync=1&adlt=strict&setlang=zh-hans&cc=cn")
            raw, _ = http_get(url, {"Referer": "https://www.bing.com/images/search?q=" + urllib.parse.quote(query)})
            txt = raw.decode("utf-8", "replace")
            cands = []
            seen = set()
            for m in re.finditer(r'\sm="([^"]+)"', txt):
                try:
                    j = json.loads(html.unescape(m.group(1)))
                except Exception:
                    continue
                if not isinstance(j, dict) or not j.get("murl"):
                    continue
                if j["murl"] in seen:
                    continue
                seen.add(j["murl"])
                cands.append({"murl": j.get("murl", ""), "turl": j.get("turl", ""),
                              "purl": j.get("purl", ""), "t": j.get("t", "")})
            if cands:
                return cands
        except Exception as e:
            last_err = e
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"search failed for {query!r}: {last_err}")


def is_stock(c):
    hay = (c.get("murl", "") + " " + c.get("purl", "") + " " + c.get("t", "")).lower()
    return any(s in hay for s in STOCK)


def is_video(c):
    hay = (c.get("murl", "") + " " + c.get("purl", "")).lower()
    if any(h in hay for h in VIDEO_HOSTS):
        return True
    return any(ext in hay.split("?")[0].lower() for ext in (".mp4", ".flv", ".m3u8", ".webm"))


def query_for(w):
    text = (w.get("defText") or "").lower()
    hz = w["simplified"]
    if any(h in text for h in GRAMMAR_HINTS) or (len(hz) == 1 and w.get("partOfSpeech", "").startswith("particle")):
        return f"{hz} 汉字"
    return hz


def validate_and_normalize(raw):
    """Return (jpeg_bytes, (w, h)) for a valid static image, else None."""
    if len(raw) < 1200:
        return None
    head = raw[:512].lstrip().lower()
    if head.startswith(b"<svg") or head.startswith(b"<?xml") and b"svg" in raw[:2000].lower() or head.startswith(b"<!doctype") or head.startswith(b"<html"):
        return None
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception:
        return None
    try:
        w, h = im.size
        if w < 200 or h < 130:
            return None
        if w / h < 0.38 or w / h > 3.4:
            return None
        if getattr(im, "n_frames", 1) > 1 and getattr(im, "is_animated", False):
            return None
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")
        w, h = im.size
        max_side = 900
        if max(w, h) > max_side:
            scale = max_side / max(w, h)
            im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=82, optimize=True, progressive=True)
        data = out.getvalue()
        if len(data) < 1500:
            return None
        return data, im.size
    except Exception:
        return None


def try_download(url, referer=""):
    try:
        raw, ct = http_get(url, {"Referer": referer or "https://www.bing.com/",
                                 "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"})
    except Exception:
        return None
    if ct and not (ct.startswith("image/") or ct.startswith("application/octet-stream") or ct.startswith("binary/")):
        return None
    return validate_and_normalize(raw)


def rank_candidates(cands, word):
    hz = word["simplified"]

    def score(item):
        i, c = item
        hay = (c.get("t", "") + " " + c.get("purl", "")).lower()
        s = i
        if is_stock(c):
            s += 1000
        if is_video(c):
            s += 4000
        if c.get("murl", "").lower().split("?")[0].endswith((".gif", ".svg")):
            s += 3000
        # slight preference for titles that mention the word itself
        if hz.lower() not in c.get("t", "").lower():
            s += 3
        return s

    ranked = [c for _, c in sorted(enumerate(cands), key=score)]
    return ranked


def fetch_one(word, existing_names):
    """Return (word_id, filename or None, info)."""
    last_err = ""
    for attempt in range(2):
        try:
            q = query_for(word)
            cands = bing_candidates(q)
            ranked = rank_candidates(cands, word)
            tried = 0
            for c in ranked:
                if tried >= 8:
                    break
                if is_video(c):
                    continue
                tried += 1
                res = try_download(c["murl"], c.get("purl") or "")
                how = "murl"
                if not res and c.get("turl"):
                    res = try_download(c["turl"], c.get("purl") or "")
                    how = "turl"
                if res:
                    data, (w, h) = res
                    name = "w_%s_%s.jpg" % (word["level"], hashlib.sha1(word["simplified"].encode("utf-8")).hexdigest()[:12])
                    if name in existing_names and existing_names[name] != word["id"]:
                        name = "w_%s_%s_%s.jpg" % (word["level"], hashlib.sha1(word["simplified"].encode("utf-8")).hexdigest()[:8], word["id"].__hash__() & 0xffff)
                    dest = os.path.join(MEDIA_DIR, name)
                    tmp = dest + ".part"
                    with open(tmp, "wb") as fh:
                        fh.write(data)
                    os.replace(tmp, dest)
                    return word["id"], name, {"query": q, "title": c.get("t", "")[:120], "src": (c.get("purl") or c.get("murl"))[:160], "how": how, "size": [w, h]}
            last_err = "no valid candidate"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        time.sleep(1.2 * (attempt + 1) + random.random() * 0.6)
    return word["id"], None, {"error": last_err}


def image_file_ok(name):
    if not name:
        return False
    p = os.path.join(MEDIA_DIR, name)
    if not os.path.isfile(p):
        return False
    try:
        if os.path.getsize(p) < 1500:
            return False
        with Image.open(p) as im:
            im.verify()
        with Image.open(p) as im:
            return im.size[0] >= 120 and im.size[1] >= 80
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--only-ids", default="")
    ap.add_argument("--no-cache", action="store_true")
    args = ap.parse_args()

    words = json.load(open(WORDS_JSON, encoding="utf-8"))
    cache = {}
    if os.path.exists(CACHE_JSON) and not args.no_cache:
        try:
            cache = json.load(open(CACHE_JSON, encoding="utf-8"))
        except Exception:
            cache = {}

    targets = []
    only = set(x for x in args.only_ids.split(",") if x)
    for w in words:
        if only and w["id"] not in only:
            continue
        if not image_file_ok(w.get("image", "")):
            targets.append(w)
    log(f"Words total: {len(words)} | missing/broken images: {len(targets)}")
    if args.limit:
        targets = targets[:args.limit]
    if not targets:
        log("Nothing to fetch.")
        return

    # Remove broken image references before fetching so the JSON reflects reality.
    lock = threading.Lock()
    existing_names = {}
    cache_lock = threading.Lock()

    def worker(w):
        res = fetch_one(w, existing_names)
        with cache_lock:
            cache[res[0]] = {"image": res[1], **res[2]}
            tmp = CACHE_JSON + ".part"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cache, fh, ensure_ascii=False, indent=1)
            # On Windows os.replace can transiently fail if another process is reading the file.
            for attempt in range(6):
                try:
                    os.replace(tmp, CACHE_JSON)
                    break
                except PermissionError:
                    time.sleep(0.25 * (attempt + 1))
            else:
                os.replace(tmp, CACHE_JSON)
        return res

    done = 0
    ok = 0
    fails = []
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(worker, w): w for w in targets}
        for fut in concurrent.futures.as_completed(futs):
            w = futs[fut]
            wid, name, info = fut.result()
            done += 1
            if name:
                ok += 1
                w["image"] = name
                cache[wid] = {"image": name, **info}
            else:
                fails.append((w["simplified"], info.get("error", "")))
            if done % 10 == 0 or done == len(targets):
                el = time.time() - t0
                log(f"  [{done}/{len(targets)}] ok={ok} fail={len(fails)} elapsed={el:.0f}s ({el/max(done,1):.1f}s/word)")

    # apply cached/fetched filenames to the deck and save
    by_id = {w["id"]: w for w in words}
    for wid, info in cache.items():
        if wid in by_id and info.get("image") and image_file_ok(info["image"]):
            by_id[wid]["image"] = info["image"]

    with open(WORDS_JSON, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(words, fh, ensure_ascii=False, indent=1)

    if not args.limit and not only:
        # refresh report summary
        counts = collections.Counter(w["level"] for w in words)
        with_img = collections.Counter(w["level"] for w in words if image_file_ok(w.get("image", "")))
        log("Image coverage per level:", {k: f"{with_img[k]}/{counts[k]}" for k in sorted(counts)})
        if os.path.exists(REPORT_TXT):
            lines = [l for l in open(REPORT_TXT, encoding="utf-8").read().splitlines()
                     if not l.startswith("IMAGE COVERAGE")]
            for k in sorted(counts):
                lines.append(f"IMAGE COVERAGE HSK {k}: {with_img[k]}/{counts[k]}")
            open(REPORT_TXT, "w", encoding="utf-8", newline="\n").write("\n".join(lines) + "\n")
    if fails:
        log("Failures:", fails[:20])


if __name__ == "__main__":
    main()
