"""Configuration hub for the Chaoxing MCP server.

Priority: real environment variable > .env file > default.
The .env parser accepts both ``KEY=VALUE`` and ``KEY: VALUE`` style lines,
and both lower case and upper case keys are recognised.

LLM settings follow the generic OpenAI-compatible convention::

    LLM_BASE_URL   e.g. https://api.openai.com/v1
    LLM_API_KEY    provider key (optional for local servers such as Ollama)
    LLM_MODEL      model name as expected by the provider

Legacy variable names (``OPENAI_API_KEY``, ``DEEPSEEK_API_KEY``,
``DEEPSEEK_BASE_URL``, ``AGENTLY_*``, ``CX_LLM_*``) are still accepted as
fallbacks so existing local ``.env`` files keep working.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent


def _parse_env_line(line: str) -> tuple[str, str] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[len("export "):].strip()
    eq = line.find("=")
    colon = line.find(":")
    # Use the earliest separator; "=" and ":" are both accepted.
    idx = min(i for i in (eq, colon) if i >= 0) if (eq >= 0 or colon >= 0) else -1
    if idx <= 0:
        return None
    key = line[:idx].strip()
    value = line[idx + 1:].strip().strip('"').strip("'")
    return (key, value) if key else None


def load_dotenv(path: Path | None = None) -> None:
    """Load KEY=VALUE / KEY: VALUE pairs into os.environ without overriding."""
    env_path = path or Path(os.environ.get("CX_ENV_FILE", PROJECT_DIR / ".env"))
    try:
        if not env_path.is_file():
            return
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            parsed = _parse_env_line(raw)
            if not parsed:
                continue
            key, value = parsed
            # Lower case aliases such as chaoxing_username are mapped to the
            # canonical upper-case names as well.
            if key.split("_", 1)[0] in ("chaoxing", "deepseek", "agently", "llm", "openai", "cx"):
                if parsed[0] not in os.environ:
                    os.environ.setdefault(parsed[0], value)
                key = key.upper()
            if key not in os.environ:
                os.environ[key] = value
    except OSError:
        return


def _user_home() -> Path | None:
    # Never use Path.home(): Hermes spawns stdio servers with a filtered env
    # that may lack USERPROFILE on Windows.
    for key in ("USERPROFILE", "HOME"):
        val = os.environ.get(key)
        if val:
            return Path(val)
    return None


def default_data_dir() -> Path:
    env = os.environ.get("CX_DATA_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg) / "chaoxing-mcp"
    home = _user_home()
    if home:
        return home / ".chaoxing-mcp"
    return PROJECT_DIR / ".data"


def default_cookie_file() -> Path:
    env = os.environ.get("CX_COOKIE_FILE", "").strip()
    if env:
        return Path(env).expanduser()
    data_dir = default_data_dir()
    # Prefer an existing cookie file the user may have exported locally.
    for name in ("cookies.json", "chaoxing_cookies.json"):
        cand = data_dir / name
        if cand.is_file():
            return cand
    return data_dir / "cookies.json"


def _get(*names: str, default: str = "") -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    return default


@dataclass(frozen=True)
class Settings:
    username: str = ""
    password: str = ""
    cookie_inline: str = ""          # "UID=...; _d=...; uf=..." copied from a browser
    # --- generic OpenAI-compatible LLM settings ---
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_model: str = ""
    llm_timeout: float = 120.0
    llm_max_tokens: int = 16384       # reasoning models count reasoning tokens here
    # --- Chaoxing request pacing ---
    min_interval: float = 0.25       # seconds between upstream page requests
    max_retries: int = 3
    timeout: float = 25.0
    data_dir: Path = field(default_factory=default_data_dir)
    cookie_file: Path = field(default_factory=default_cookie_file)
    state_dir: Path = field(default_factory=lambda: default_data_dir() / "jobs")
    image_cache_dir: Path = field(default_factory=lambda: default_data_dir() / "images")
    font_ref_candidates: tuple[str, ...] = (
        "C:/Windows/Fonts/Noto Sans SC (TrueType).otf",
        "C:/Windows/Fonts/NotoSansSC-VF.ttf",
        "C:/Windows/Fonts/SourceHanSansCN-Normal.otf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansSC-Regular.otf",
        "/System/Library/Fonts/PingFang.ttc",
    )
    decode_fonts: bool = True
    log_level: str = "INFO"


def load_settings() -> Settings:
    load_dotenv()

    def num(name: str, default: float, cast=float):
        try:
            return cast(_get(name, default=str(default)))
        except ValueError:
            return cast(default)

    data_dir = default_data_dir()
    return Settings(
        username=_get("CHAOXING_USERNAME", "CHAOXING_USER", "chaoxing_username"),
        password=_get("CHAOXING_PASSWORD", "CHAOXING_PASS", "chaoxing_password"),
        cookie_inline=_get("CHAOXING_COOKIE", "CX_COOKIE"),
        llm_api_key=_get("LLM_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "CX_LLM_API_KEY"),
        llm_base_url=_get("LLM_BASE_URL", "OPENAI_BASE_URL", "DEEPSEEK_BASE_URL",
                          "AGENTLY_BASE_URL", "CX_LLM_BASE_URL").rstrip("/"),
        llm_model=_get("LLM_MODEL", "DEEPSEEK_MODEL", "AGENTLY_MODEL", "CX_LLM_MODEL"),
        llm_timeout=max(10.0, num("LLM_TIMEOUT", max(10.0, num("CX_LLM_TIMEOUT", 120.0)))),
        llm_max_tokens=int(max(64, num("LLM_MAX_TOKENS", 16384, int))),
        min_interval=max(0.0, num("CX_MIN_INTERVAL", 0.25)),
        max_retries=int(max(0, num("CX_MAX_RETRIES", 3, int))),
        timeout=max(5.0, num("CX_TIMEOUT", 25.0)),
        data_dir=data_dir,
        cookie_file=default_cookie_file(),
        state_dir=data_dir / "jobs",
        image_cache_dir=data_dir / "images",
        decode_fonts=_get("CX_DECODE_FONTS", default="1").lower() not in ("0", "false", "no"),
        log_level=_get("CX_LOG_LEVEL", default="INFO").upper(),
    )
