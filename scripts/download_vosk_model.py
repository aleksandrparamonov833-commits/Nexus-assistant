"""Download the Vosk Russian wake-word model before launching NEXUS."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.listener import ensure_vosk_model

if __name__ == "__main__":
    try:
        print(f"Модель готова: {ensure_vosk_model()}")
    except Exception as exc:
        print(f"Не удалось подготовить модель Vosk: {exc}")
        raise SystemExit(1)
