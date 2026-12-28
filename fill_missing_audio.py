# -*- coding: utf-8 -*-
"""
Generate high-quality Mandarin audio (Microsoft Edge neural voice, via edge-tts)
for deck words that have no bundled .apkg audio file, so every deck word can be played
from a local MP3 instead of relying on browser/online TTS.

Usage:  python fill_missing_audio.py
"""
import asyncio
import hashlib
import io
import json
import os
import sys

import edge_tts

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)

HERE = os.path.dirname(os.path.abspath(__file__))
MEDIA_DIR = os.path.join(HERE, "media")
WORDS_JSON = os.path.join(HERE, "words_data.json")
REPORT_TXT = os.path.join(HERE, "build_report.txt")

VOICE = "zh-CN-XiaoxiaoNeural"
RATE = "-8%"
CONCURRENCY = 4


def audio_file_ok(key):
    if not key or not isinstance(key, str):
        return False
    name = key.split("/")[-1]
    p = os.path.join(MEDIA_DIR, name)
    try:
        if not os.path.isfile(p) or os.path.getsize(p) < 500:
            return False
        with open(p, "rb") as fh:
            head = fh.read(4)
        return head[:3] == b"ID3" or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    except Exception:
        return False


async def synth(text, dest, sem, results, wid):
    async with sem:
        for attempt in range(3):
            try:
                tmp = dest + ".part"
                comm = edge_tts.Communicate(text, VOICE, rate=RATE)
                await comm.save(tmp)
                if os.path.getsize(tmp) > 500 and os.path.exists(tmp):
                    os.replace(tmp, dest)
                    results[wid] = True
                    return
            except Exception as e:
                if attempt == 2:
                    results[wid] = f"{type(e).__name__}: {e}"
                await asyncio.sleep(1.5 * (attempt + 1))


async def main():
    words = json.load(open(WORDS_JSON, encoding="utf-8"))
    targets = [w for w in words if not audio_file_ok(w.get("audioHanziKey"))]
    print(f"Words total: {len(words)} | missing/broken word audio: {len(targets)}")
    if not targets:
        return
    sem = asyncio.Semaphore(CONCURRENCY)
    results = {}
    tasks = []
    for w in targets:
        hsh = hashlib.sha1(w["simplified"].encode("utf-8")).hexdigest()[:12]
        fname = f"tts_hsk{w['level']}_{hsh}_word.mp3"
        w["_tts_file"] = fname
        tasks.append(asyncio.create_task(synth(w["simplified"], os.path.join(MEDIA_DIR, fname), sem, results, w["id"])))
    await asyncio.gather(*tasks)

    ok = 0
    fails = []
    for w in targets:
        fname = w.pop("_tts_file")
        r = results.get(w["id"])
        if r is True:
            w["audioHanziKey"] = "media/" + fname
            ok += 1
        else:
            fails.append((w["simplified"], r))
    with open(WORDS_JSON, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(words, fh, ensure_ascii=False, indent=1)
    with_audio = sum(1 for w in words if audio_file_ok(w.get("audioHanziKey")))
    print(f"Generated: {ok} | failed: {len(fails)} | words with working word audio: {with_audio}/{len(words)}")
    if fails:
        print("Failures:", fails[:15])
    if os.path.exists(REPORT_TXT):
        lines = [l for l in open(REPORT_TXT, encoding="utf-8").read().splitlines()
                 if not l.startswith("WORD AUDIO COVERAGE")]
        lines.append(f"WORD AUDIO COVERAGE: {with_audio}/{len(words)} (missing generated with edge-tts: {ok})")
        open(REPORT_TXT, "w", encoding="utf-8", newline="\n").write("\n".join(lines) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
