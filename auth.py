"""Session / authentication helpers for Chaoxing (transport-free, no MCP imports).

Supports three sign-in sources, in order:
1. Cookie string in env ``CHAOXING_COOKIE`` ("UID=...; _d=...; uf=...")
2. Saved cookie jar (``CX_COOKIE_FILE`` or default data dir / cookies.json),
   e.g. exported from a logged-in browser.
3. Account + password from .env via passport2 ``/fanyalogin``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from config import Settings

log = logging.getLogger("chaoxing-mcp.auth")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/136.0 Safari/537.36")

DEFAULT_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


class AuthError(RuntimeError):
    """Raised when no usable login can be established."""


def parse_cookie_string(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                out[k] = v
    return out


class SessionManager:
    """Owns the httpx.Client, cookies and re-login logic."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = httpx.Client(
            timeout=settings.timeout,
            follow_redirects=True,
            headers=dict(DEFAULT_HEADERS),
        )
        self._auth_lock = threading.Lock()
        self._authed = False
        self._auth_checked_at = 0.0
        self.auth_source: str = "none"
        self._last_request = 0.0
        self._throttle_lock = threading.Lock()
        self._cookie_file = Path(settings.cookie_file)

    # ------------------------------------------------------------------
    # throttle
    def pace(self) -> None:
        interval = self.settings.min_interval
        if interval <= 0:
            return
        with self._throttle_lock:
            wait = self._last_request + interval - time.monotonic()
            if wait > 0:
                time.sleep(min(wait, 5.0))
            self._last_request = time.monotonic()

    # ------------------------------------------------------------------
    # cookie persistence
    def _save_cookies(self) -> None:
        try:
            self._cookie_file.parent.mkdir(parents=True, exist_ok=True)
            data = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                    for c in self.client.cookies.jar]
            self._cookie_file.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            try:
                os.chmod(self._cookie_file, 0o600)
            except OSError:
                pass
        except OSError as exc:
            log.warning("could not persist cookies: %s", exc)

    def _load_cookies_file(self) -> bool:
        path = self._cookie_file
        if not path.is_file():
            return False
        try:
            raw = path.read_text(encoding="utf-8").strip()
            if not raw:
                return False
            if raw.startswith("{") or raw.startswith("["):
                data = json.loads(raw)
            else:  # cookie header string
                data = [{"name": k, "value": v, "domain": ".chaoxing.com", "path": "/"}
                        for k, v in parse_cookie_string(raw).items()]
            if isinstance(data, dict):
                items = data.get("cookies", data)
                if isinstance(items, dict):
                    data = [{"name": k, "value": v, "domain": ".chaoxing.com", "path": "/"}
                            for k, v in items.items()]
            for c in data:
                self.client.cookies.set(
                    c.get("name", ""), c.get("value", ""),
                    domain=c.get("domain") or ".chaoxing.com", path=c.get("path") or "/",
                )
            return bool(data)
        except Exception as exc:
            log.warning("cookie file unreadable: %s", exc)
            return False

    def _apply_inline_cookie(self) -> bool:
        raw = self.settings.cookie_inline
        if not raw:
            return False
        cookies = parse_cookie_string(raw)
        for k, v in cookies.items():
            self.client.cookies.set(k, v, domain=".chaoxing.com", path="/")
        return bool(cookies)

    # ------------------------------------------------------------------
    # auth checks
    def check_auth(self) -> bool:
        """Cheap check: i.chaoxing.com/base must render the personal space."""
        try:
            r = self.client.get("https://i.chaoxing.com/base", headers={"Referer": "https://i.chaoxing.com/"})
        except httpx.HTTPError as exc:
            log.warning("auth check network error: %s", exc)
            return False
        final = str(r.url)
        if "passport" in final or "/login" in final:
            return False
        return r.status_code == 200 and ("个人空间" in r.text or "我学的课" in r.text or "课程" in r.text)

    def login_with_password(self) -> dict[str, Any]:
        username, password = self.settings.username, self.settings.password
        if not username or not password:
            raise AuthError("未配置账号密码（.env 中缺少 CHAOXING_USERNAME / CHAOXING_PASSWORD）")
        self.client.get("https://passport2.chaoxing.com/login?fid=&refer=https%3A%2F%2Fi.chaoxing.com")
        t = str(int(time.time() * 1000))
        r = self.client.post(
            "https://passport2.chaoxing.com/fanyalogin",
            data={"fid": "-1", "uname": username, "password": password,
                  "refer": "https://i.chaoxing.com", "t": t, "vc3": ""},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://passport2.chaoxing.com/login?fid=&refer=https%3A%2F%2Fi.chaoxing.com",
                "Origin": "https://passport2.chaoxing.com",
            },
        )
        try:
            data = r.json()
        except ValueError:
            text = r.text
            hint = "页面要求验证码或滑块校验" if ("验证码" in text or "captcha" in text.lower() or "滑块" in text) else "登录接口返回了非 JSON 响应"
            raise AuthError(f"账号密码登录失败：{hint}（HTTP {r.status_code}）。可在 .env 设置 CHAOXING_COOKIE 或导出浏览器 Cookie 兜底。")
        if not data.get("status"):
            msg = data.get("msg") or data.get("message") or str(data)[:200]
            raise AuthError(f"账号密码登录被拒绝：{msg}。若是验证码/风控所致，请改用 CHAOXING_COOKIE 或 cookies.json 兜底。")
        self._save_cookies()
        self.auth_source = "password"
        self._authed = True
        return data

    def ensure_auth(self, force_login: bool = False) -> str:
        """Make sure the session is logged in. Returns the auth source."""
        with self._auth_lock:
            if (self._authed and not force_login
                    and (time.time() - self._auth_checked_at) < 300):
                return self.auth_source
            if self._authed and not force_login and self.check_auth():
                self._auth_checked_at = time.time()
                return self.auth_source
            self._authed = False
            # 1. inline cookie string
            if not force_login and self._apply_inline_cookie():
                if self.check_auth():
                    self._authed = True
                    self._auth_checked_at = time.time()
                    self.auth_source = "env-cookie"
                    return self.auth_source
                log.warning("CHAOXING_COOKIE present but invalid/expired")
            # 2. cookie file
            if self._load_cookies_file() and self.check_auth():
                self._authed = True
                self._auth_checked_at = time.time()
                self.auth_source = f"cookie-file:{self._cookie_file}"
                return self.auth_source
            # 3. password login
            self.login_with_password()
            if not self.check_auth():
                raise AuthError("登录接口返回成功，但会话校验未通过（可能需要验证码/风控）。请改用 Cookie 兜底。")
            self._auth_checked_at = time.time()
            return self.auth_source

    def save_current_cookies(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path else self._cookie_file
        target.parent.mkdir(parents=True, exist_ok=True)
        data = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                for c in self.client.cookies.jar]
        target.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        return target
