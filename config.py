import os
import sys
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else BASE_DIR
ENV_PATH = APP_DIR / ".env"
load_dotenv(ENV_PATH, override=True)
LLM_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
LLM_BASE_URL = os.getenv("OPENAI_BASE_URL", "").strip() or GEMINI_BASE_URL
LLM_MODEL = os.getenv("OPENAI_MODEL", "").strip() or "gemini-2.5-flash"
LLM_MAX_TOOL_ROUNDS = 4
SESSION_MEMORY_MESSAGES = 8
SESSION_RESET_SECONDS = 180
LOG_DIR = APP_DIR / "logs"
INPUT_DEVICE = os.getenv("NEXUS_INPUT_DEVICE", "").strip()

APP_PATHS = {
    "chrome": os.getenv("NEXUS_APP_CHROME", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    "edge": os.getenv("NEXUS_APP_EDGE", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    "telegram": os.getenv("NEXUS_APP_TELEGRAM", str(Path.home() / "AppData/Local/Programs/Telegram Desktop/Telegram.exe")),
    "vscode": os.getenv("NEXUS_APP_VSCODE", str(Path.home() / "AppData/Local/Programs/Microsoft VS Code/Code.exe")),
    "explorer": os.getenv("NEXUS_APP_EXPLORER", "explorer.exe"),
    "terminal": os.getenv("NEXUS_APP_TERMINAL", "wt.exe"),
    "notepad": os.getenv("NEXUS_APP_NOTEPAD", "notepad.exe"),
    "calculator": os.getenv("NEXUS_APP_CALCULATOR", "calc.exe"),
}
WHISPER_MODEL = "tiny"
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
OFFLINE_STT = os.getenv("NEXUS_OFFLINE_STT", "").strip().casefold() in {"1", "true", "yes"}
WHISPER_DEVICE = "cpu"
WHISPER_COMPUTE_TYPE = "int8"
WHISPER_LANGUAGE = "ru"
VOSK_MODEL_NAME = "vosk-model-small-ru-0.22"
VOSK_MODEL_DIR = BASE_DIR / "models" / VOSK_MODEL_NAME
VOSK_MODEL_URL = f"https://alphacephei.com/vosk/models/{VOSK_MODEL_NAME}.zip"
WAKE_WORDS = {"нексус", "нэксус", "nexus"}
SAMPLE_RATE = 16_000
CHANNELS = 1
FRAME_DURATION_MS = 30
SILENCE_DURATION_SECONDS = 0.65
MIN_SPEECH_SECONDS = 0.25
SILENCE_RMS_THRESHOLD = 0.001
MAX_RECORDING_SECONDS = 10
COMMAND_START_TIMEOUT_SECONDS = 5
TTS_VOICE = "ru-RU-DmitryNeural"
