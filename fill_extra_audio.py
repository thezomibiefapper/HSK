# -*- coding: utf-8 -*-
"""
Generate local Mandarin MP3 audio (Microsoft Edge neural voice via edge-tts) for the
three extra decks: Pinyin, Top 500 Words and Core Characters.

Every record points at media/tts_zh_<sha1(audioText)[:12]>.mp3, so identical texts
(e.g. a character that is also a pinyin example, or a top word) share one file.

Usage:  python -X utf8 fill_extra_audio.py [--workers 6]
The script is resumable: existing valid MP3s are skipped.
"""
import argparse
import asyncio
import hashlib
import io
import json
import os
import sys
import time

import edge_tts

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)

HERE = os.path.dirname(os.path.abspath(__file__))
MEDIA_DIR = os.path.join(HERE, "media")
DECK_FILES = ["pinyin_data.json", "top_words_data.json", "core_chars_data.json"]
REPORT_JSON = os.path.join(HERE, "extra_audio_report.json")
VOICE = "zh-CN-XiaoxiaoNeural"
RATE = "-8%"


def audio_file_ok(path):
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 500:
            return False
        with open(path, "rb") as fh:
            head = fh.read(4)
        return head[:3] == b"ID3" or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    except Exception:
        return False


def collect_targets():
    targets = {}
    for fn in DECK_FILES:
        path = os.path.join(HERE, fn)
        if not os.path.isfile(path):
            continue
        for rec in json.load(open(path, encoding="utf-8")):
            key = rec.get("audioHanziKey")
            text = rec.get("audioText") or rec.get("simplified", "")
            if key and text:
                targets[key] = text
            # Pinyin sound cards keep every tone variant (and its example audio) under `tones`.
            for tone in rec.get("tones") or []:
                tkey = tone.get("audioKey")
                ttext = tone.get("audioText") or ""
                if tkey and ttext:
                    targets[tkey] = ttext
    return targets


async def synth(text, dest, sem, stats):
    async with sem:
        for attempt in range(4):
            tmp = dest + ".part"
            try:
                comm = edge_tts.Communicate(text, VOICE, rate=RATE)
                await comm.save(tmp)
                if audio_file_ok(tmp):
                    os.replace(tmp, dest)
                    stats["ok"] += 1
                    return True
                raise RuntimeError("empty audio")
            except Exception as e:  # noqa: BLE001
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                if attempt == 3:
                    stats["fails"].append((text, os.path.basename(dest), f"{type(e).__name__}: {e}"))
                    return False
                await asyncio.sleep(1.2 * (attempt + 1))
    return False


async def main_async(workers):
    targets = collect_targets()
    todo = []
    for key, text in sorted(targets.items(), key=lambda kv: kv[1]):
        dest = os.path.join(HERE, key.replace("/", os.sep))
        if not audio_file_ok(dest):
            todo.append((text, dest))
    print(f"unique audio keys: {len(targets)} | already valid: {len(targets) - len(todo)} | to generate: {len(todo)}")
    if not todo:
        return {"ok": 0, "fails": []}
    sem = asyncio.Semaphore(workers)
    stats = {"ok": 0, "fails": []}
    t0 = time.time()
    tasks = []
    for i, (text, dest) in enumerate(todo):
        tasks.append(asyncio.create_task(synth(text, dest, sem, stats)))
        if len(tasks) % 60 == 0:
            await asyncio.sleep(0)
            done = sum(1 for t in tasks if t.done())
            print(f"  progress {i + 1}/{len(todo)} queued, {stats['ok']} ok, {len(stats['fails'])} failed, {time.time() - t0:.0f}s elapsed")
    await asyncio.gather(*tasks)
    print(f"done in {time.time() - t0:.1f}s: generated {stats['ok']}, failed {len(stats['fails'])}")
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    stats = asyncio.run(main_async(args.workers))
    targets = collect_targets()
    valid = sum(1 for key in targets if audio_file_ok(os.path.join(HERE, key.replace("/", os.sep))))
    report = {
        "unique_audio_keys": len(targets),
        "valid_audio_files": valid,
        "missing_audio_keys": [k for k in targets if not audio_file_ok(os.path.join(HERE, k.replace("/", os.sep)))],
        "fails": stats.get("fails", []),
    }
    with open(REPORT_JSON, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print(f"audio coverage: {valid}/{len(targets)} keys valid; report -> {REPORT_JSON}")


if __name__ == "__main__":
    main()
