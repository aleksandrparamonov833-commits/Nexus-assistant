"""Prepare the short DmitryNeural voice clips before a local build."""
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.speaker import Speaker, prepare_cache


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    speaker = Speaker()
    ready, total = asyncio.run(prepare_cache(speaker.cache_dir, speaker.voice))
    print(f"{ready}/{total} MP3: {speaker.cache_dir}")
    raise SystemExit(0 if ready == total else 1)
