# -*- coding: utf-8 -*-
"""
Builds the cumulative HSK 1-4 deck for HSK 4 Studio.

- Reads the existing HSK 4 deck (words_data.json) and keeps its 1,180 entries.
- Parses the three HSKStory Anki decks (HSK 1, 2, 3) from Downloads:
    hskstory-hsk1-anki-v11.apkg
    HSK_30_2026_HSK_2_-_197_New_Words_Audio__Sentences.apkg
    HSK_30_2026_HSK_3_493_New_Words_Audio__Examples.apkg
- Extracts word + example-sentence audio into ./media/
- Enriches traditional characters from the public HSK 3.0 list
  (same list the site already used for HSK 4).
- Writes the merged deck to ./words_data.json and a summary to ./build_report.txt.

Usage:  python build_deck.py
"""
import collections
import html
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import urllib.request
import zipfile

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
MEDIA_DIR = os.path.join(HERE, "media")
WORDS_JSON = os.path.join(HERE, "words_data.json")
REPORT_TXT = os.path.join(HERE, "build_report.txt")
DATASET_URL = "https://raw.githubusercontent.com/bezlant/hsk-3-vocabulary/main/hsk-3.0-vocabulary.json"
DATASET_CACHE = os.path.join(tempfile.gettempdir(), "opencode", "hsk_dataset.json")

DOWNLOADS_CANDIDATES = [
    os.path.join(os.path.expanduser("~"), "Downloads"),
    r"C:\Users\zrave\Downloads",
]

DECKS = [
    ("1", "hskstory-hsk1-anki-v11.apkg"),
    ("2", "HSK_30_2026_HSK_2_-_197_New_Words_Audio__Sentences.apkg"),
    ("3", "HSK_30_2026_HSK_3_493_New_Words_Audio__Examples.apkg"),
]


def strip_html(value):
    text = re.sub(r"<[^>]*>", "", value or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def strip_tones(value):
    import unicodedata
    text = unicodedata.normalize("NFD", value or "")
    text = "".join(ch for ch in text if not ("\u0300" <= ch <= "\u036f"))
    return text.lower().strip()


def find_downloads():
    for folder in DOWNLOADS_CANDIDATES:
        if all(os.path.exists(os.path.join(folder, f)) for _, f in DECKS):
            return folder
    raise FileNotFoundError("Could not locate the three HSKStory .apkg files in Downloads")


def load_dataset():
    os.makedirs(os.path.dirname(DATASET_CACHE), exist_ok=True)
    if not os.path.exists(DATASET_CACHE):
        req = urllib.request.Request(DATASET_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as res:
            open(DATASET_CACHE, "wb").write(res.read())
    return json.load(open(DATASET_CACHE, encoding="utf-8"))


def read_apkg(path):
    """Return (notes, media_map: {filename: zip_entry_name}) for an Anki package."""
    z = zipfile.ZipFile(path)
    coll_name = next((n for n in ("collection.anki21", "collection.anki2") if n in z.namelist()), None)
    if not coll_name:
        raise RuntimeError(f"No collection database in {path}")
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    tmp.write(z.read(coll_name))
    tmp.close()
    try:
        con = sqlite3.connect(tmp.name)
        cur = con.cursor()
        models = json.loads(cur.execute("SELECT models FROM col LIMIT 1").fetchone()[0])
        mid = next(iter(models))
        field_names = [f["name"] for f in models[mid]["flds"]]
        rows = cur.execute("SELECT id, flds FROM notes ORDER BY id").fetchall()
        con.close()
    finally:
        os.unlink(tmp.name)

    media = json.loads(z.read("media")) if "media" in z.namelist() else {}
    # Anki's media map is {"0": "file.mp3", ...} where the zip entry is the index key.
    return z, field_names, rows, {fname: idx for idx, fname in media.items()}


def main():
    downloads = find_downloads()
    dataset = load_dataset()
    ds_by_level = collections.defaultdict(dict)
    for w in dataset:
        ds_by_level[str(w["level"])][w["simplified"]] = w

    current = json.load(open(WORDS_JSON, encoding="utf-8"))
    existing_new = [w for w in current if str(w.get("level")) in ("1", "2", "3")]
    existing_l4 = [w for w in current if str(w.get("level")) == "4"]
    if existing_new:
        raise RuntimeError("words_data.json already contains HSK 1-3 words; restore the backup first.")
    print(f"Existing HSK 4 words: {len(existing_l4)}")

    os.makedirs(MEDIA_DIR, exist_ok=True)
    new_words = []
    report = collections.OrderedDict()
    copied = 0
    skipped_media = 0
    word_audio = 0
    sent_audio = 0
    no_sentence_audio = []

    for level, filename in DECKS:
        path = os.path.join(downloads, filename)
        z, field_names, rows, rev_media = read_apkg(path)
        count = 0
        for note_id, flds in rows:
            vals = flds.split("\x1f")
            rec = dict(zip(field_names, vals))

            hanzi = strip_html(rec.get("Hanzi", ""))
            pinyin = strip_html(rec.get("TonePinyin", ""))
            meaning = strip_html(rec.get("Meaning", ""))
            sent_hanzi = strip_html(rec.get("ExampleHanzi", ""))
            sent_pinyin = strip_html(rec.get("ExamplePinyin", ""))
            sent_meaning = strip_html(rec.get("ExampleEnglish", ""))
            if not hanzi:
                continue

            ds = ds_by_level[level].get(hanzi)
            if not ds:
                raise RuntimeError(f"HSK {level} word not found in HSK 3.0 list: {hanzi!r}")
            traditional = (ds.get("traditional") or hanzi).strip()

            def media_name(field_value, css_class):
                m = re.search(r'class="' + re.escape(css_class) + r'"[^>]*src="([^"]+)"', field_value or "")
                return m.group(1).strip() if m else ""

            word_file = media_name(rec.get("Audio", ""), "word-audio")
            sent_file = media_name(rec.get("StoryTitle", ""), "example-audio")

            def extract_media(fname):
                nonlocal copied, skipped_media
                if not fname or fname not in rev_media:
                    return ""
                dest = os.path.join(MEDIA_DIR, fname)
                if not os.path.exists(dest):
                    with open(dest, "wb") as out:
                        out.write(z.read(rev_media[fname]))
                    copied += 1
                else:
                    skipped_media += 1
                return f"media/{fname}"

            word_key = extract_media(word_file)
            sent_key = extract_media(sent_file)
            if word_key:
                word_audio += 1
            if sent_key:
                sent_audio += 1
            elif sent_hanzi:
                no_sentence_audio.append(f"{level}:{hanzi}")

            definitions = [meaning] if meaning else []
            new_words.append(collections.OrderedDict([
                ("id", f"{level}_{hanzi}_{strip_tones(pinyin).replace(' ', '')}"),
                ("simplified", hanzi),
                ("traditional", traditional),
                ("pinyin", pinyin),
                ("toneless", strip_tones(pinyin).replace(" ", "")),
                ("level", level),
                ("definitions", definitions),
                ("defText", meaning),
                ("partOfSpeech", ""),
                ("sentenceHanzi", sent_hanzi),
                ("sentencePinyin", sent_pinyin),
                ("sentenceMeaning", sent_meaning),
                ("audioHanziKey", word_key),
                ("audioSentenceKey", sent_key),
                ("image", ""),
                ("source", "apkg-hskstory"),
            ]))
            count += 1
        report[level] = count
        print(f"HSK {level}: parsed {count} words")

    merged = new_words + existing_l4

    # Sanity checks
    ids = [w["id"] for w in merged]
    assert len(ids) == len(set(ids)), "duplicate ids generated"
    for lvl in ("1", "2", "3"):
        assert report[lvl] == len(ds_by_level[lvl]), f"HSK {lvl} count mismatch with official list"
    for w in new_words:
        assert w["simplified"] and w["pinyin"] and w["defText"], f"missing core field: {w}"
        assert w["sentenceHanzi"] and w["sentencePinyin"] and w["sentenceMeaning"], f"missing example: {w}"
        assert w["audioHanziKey"], f"missing word audio: {w}"

    with open(WORDS_JSON, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(merged, fh, ensure_ascii=False, indent=1)

    level_counts = collections.Counter(str(w["level"]) for w in merged)
    media_on_disk = len([n for n in os.listdir(MEDIA_DIR) if os.path.isfile(os.path.join(MEDIA_DIR, n))])
    lines = [
        f"FINAL DECK WORDS: {len(merged)}",
        f"HSK 1 WORDS: {level_counts['1']}",
        f"HSK 2 WORDS: {level_counts['2']}",
        f"HSK 3 WORDS: {level_counts['3']}",
        f"HSK 4 WORDS: {level_counts['4']}",
        f"LEVEL 1-3 SOURCE: HSKStory Anki decks (parsed {len(new_words)} notes)",
        f"WORD AUDIO LINKED: {word_audio}",
        f"SENTENCE AUDIO LINKED: {sent_audio}",
        f"NEW MEDIA EXTRACTED THIS RUN: {copied}",
        f"MEDIA FILES ON DISK: {media_on_disk}",
    ]
    with open(REPORT_TXT, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"Words with no sentence audio ({len(no_sentence_audio)}): {', '.join(no_sentence_audio)}")


if __name__ == "__main__":
    main()
