"""OpenAI-compatible LLM question solver for Chaoxing quizzes.

Works with any provider exposing ``POST {base_url}/chat/completions``
(OpenAI, DeepSeek, Zhipu GLM, Qwen/DashScope compatible mode, Kimi,
OpenRouter, local Ollama / vLLM / LM Studio, ...).  Configuration comes from
``config.Settings`` (``LLM_BASE_URL`` / ``LLM_API_KEY`` / ``LLM_MODEL``).
"""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any

import httpx

log = logging.getLogger("chaoxing-mcp.solver")

SYSTEM_PROMPT = (
    "你是一位严谨的中国高校课程助教，负责解答线上章节测验。\n"
    "规则：\n"
    "1. 单选题：返回正确选项的 value 字段（通常是 A/B/C/D）。\n"
    "2. 多选题：返回所有正确选项的 value，按字母升序拼接（如 \"ABD\"）。\n"
    "3. 判断题：只返回 \"true\"（对）或 \"false\"（错）。\n"
    "4. 填空题：若只有一个空，直接返回答案文本；若有多个空，按空的顺序用 \"||\" 分隔各空答案。\n"
    "5. 简答题/论述题等文字题：返回简洁、准确的作答文本（不要带解释）。\n"
    "6. 若题目附有图片，请结合图片内容作答。\n"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块或其它文字，格式：\n"
    '{"answers":[{"qid":"题目ID","answer":"提交值","reason":"不超过60字的理由"}]}'
)


class SolverError(RuntimeError):
    pass


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if m:
        obj = json.loads(m.group(0))
        if isinstance(obj, dict):
            return obj
    raise ValueError("model response is not valid JSON")


class LLMSolver:
    def __init__(self, api_key: str = "", base_url: str = "", model: str = "",
                 timeout: float = 120.0, max_tokens: int = 2048):
        self.api_key = api_key or ""
        self.base_url = (base_url or "").rstrip("/")
        self.model = model or ""
        self.timeout = timeout
        self.max_tokens = max_tokens

    # ------------------------------------------------------------------
    def _download_image(self, url: str, client: httpx.Client) -> str | None:
        try:
            r = client.get(url, timeout=20)
            if r.status_code != 200 or not r.content or len(r.content) > 6 * 1024 * 1024:
                return None
            ctype = (r.headers.get("content-type") or "image/jpeg").split(";")[0]
            if not ctype.startswith("image/"):
                ctype = "image/jpeg"
            b64 = base64.b64encode(r.content).decode()
            return f"data:{ctype};base64,{b64}"
        except Exception as exc:
            log.warning("image download failed: %s (%s)", url[:80], exc)
            return None

    def _build_user_content(self, questions: list[dict[str, Any]], work_title: str,
                            include_images: bool) -> tuple[list[dict[str, Any]] | str, list[str]]:
        """Returns (content, image_urls_seen)."""
        payload = []
        image_urls: list[str] = []
        for q in questions:
            opts = [{"value": o.get("value", ""), "label": o.get("label", ""), "text": o.get("text", "")}
                    for o in q.get("options", [])]
            payload.append({
                "qid": q["qid"],
                "type": q.get("type_label") or q.get("qtype_name"),
                "stem": q.get("stem", ""),
                "blanks": q.get("blanks", 0) or None,
                "options": opts,
            })
            for u in (q.get("stem_images") or []):
                image_urls.append(u)
            for o in q.get("options", []):
                for u in (o.get("images") or []):
                    image_urls.append(u)
        text = (f"课程测验：{work_title}\n" if work_title else "") + \
               "请解答以下题目：\n" + json.dumps(payload, ensure_ascii=False, indent=1)
        if not include_images or not image_urls:
            return text, image_urls
        parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
        with httpx.Client(headers={"User-Agent": "Mozilla/5.0", "Referer": "https://mooc1.chaoxing.com/"}) as c:
            for i, u in enumerate(image_urls[:12], 1):
                data = self._download_image(u, c)
                if data:
                    parts.append({"type": "text", "text": f"题目图片 {i}（对应上面的题目）:"})
                    parts.append({"type": "image_url", "image_url": {"url": data}})
        if len(parts) == 1:
            return text, image_urls
        return parts, image_urls

    # ------------------------------------------------------------------
    def _check_config(self) -> None:
        missing = []
        if not self.base_url:
            missing.append("LLM_BASE_URL")
        if not self.model:
            missing.append("LLM_MODEL")
        if missing:
            raise SolverError(
                "未配置大模型接口：请在 .env 或环境变量中设置 "
                + "、".join(missing)
                + "（OpenAI 兼容接口，例如 LLM_BASE_URL=https://api.openai.com/v1、"
                  "LLM_MODEL=gpt-4o-mini、LLM_API_KEY=sk-...）。"
            )

    def _call(self, messages: list[dict[str, Any]]) -> str:
        self._check_config()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": 0.2,
        }
        try:
            r = httpx.post(f"{self.base_url}/chat/completions", headers=headers,
                           json=payload, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise SolverError(f"无法连接大模型接口 {self.base_url}: {exc}") from exc
        if r.status_code >= 400:
            raise SolverError(f"LLM API HTTP {r.status_code}: {r.text[:300]}")
        try:
            data = r.json()
            return data["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise SolverError(f"LLM API 返回格式异常: {r.text[:200]}") from exc

    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_choice(answer: str, q: dict[str, Any], multi: bool) -> str | None:
        opts = q.get("options") or []
        if not opts:
            return None
        valid = {str(o.get("value", "")).strip() for o in opts if str(o.get("value", "")).strip()}
        raw = str(answer or "").strip()
        if not raw:
            return None
        if multi:
            letters = [c for c in re.sub(r"[^A-Za-z]", "", raw).upper()]
            vals = []
            for c in letters:
                if c in valid:
                    vals.append(c)
                else:
                    for o in opts:
                        if str(o.get("label", "")).upper() == c and o.get("value"):
                            vals.append(str(o["value"]))
                            break
            return "".join(sorted(set(vals))) if vals else None
        # single choice
        up = raw.upper()
        if raw in valid:
            return raw
        if up in valid:
            return up
        if len(up) == 1:
            for o in opts:
                if str(o.get("label", "")).upper() == up:
                    return str(o.get("value", "")) or up
        for o in opts:
            if str(o.get("text", "")).strip() and str(o.get("text", "")).strip() == raw:
                return str(o.get("value", ""))
        return None

    @staticmethod
    def _normalize_judge(answer: str, q: dict[str, Any]) -> str | None:
        opts = q.get("options") or []
        by_text = {str(o.get("text", "")).strip(): str(o.get("value", "")) for o in opts}
        raw = str(answer or "").strip()
        low = raw.lower()
        if low in ("true", "false"):
            return low
        if raw in ("对", "正确", "√", "T", "t", "是", "A", "a"):
            return by_text.get("对", "true")
        if raw in ("错", "错误", "×", "F", "f", "否", "B", "b"):
            return by_text.get("错", "false")
        if raw in by_text:
            return by_text[raw]
        return None

    # ------------------------------------------------------------------
    def solve(self, questions: list[dict[str, Any]], work_title: str = "") -> dict[str, Any]:
        """Returns {"answers": {qid: {"value":..., "reason":...}}, "raw": str, "images": [...], "model": str}"""
        if not questions:
            return {"answers": {}, "raw": "", "images": [], "model": self.model}
        content, images = self._build_user_content(questions, work_title, include_images=True)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]
        raw = ""
        data: dict[str, Any] | None = None
        last_err: Exception | None = None
        tried_text_only = not isinstance(content, list)
        for _attempt in range(3):
            try:
                raw = self._call(messages)
                data = _extract_json(raw)
                break
            except SolverError as exc:
                # Many OpenAI-compatible providers reject multimodal payloads
                # (or the chosen model is text-only): retry once without images.
                if not tried_text_only:
                    tried_text_only = True
                    log.warning("multimodal call failed (%s); retrying text-only", exc)
                    text, _ = self._build_user_content(questions, work_title, include_images=False)
                    messages[1]["content"] = text
                    continue
                last_err = exc
                break
            except Exception as exc:
                last_err = exc
                messages.append({"role": "user", "content": "上一条回复不是合法 JSON，请只输出 JSON 对象。"})
        if data is None:
            raise SolverError(f"大模型解题失败：{last_err}")
        raw_answers = {}
        for item in (data.get("answers") or []):
            raw_answers[str(item.get("qid"))] = (str(item.get("answer", "")), str(item.get("reason", "") or ""))
        out: dict[str, Any] = {}
        for q in questions:
            qid = q["qid"]
            val, reason = raw_answers.get(qid, ("", ""))
            qtype = str(q.get("qtype", ""))
            norm: str | None
            if qtype == "0":
                norm = self._normalize_choice(val, q, multi=False)
            elif qtype == "1":
                norm = self._normalize_choice(val, q, multi=True)
            elif qtype == "3":
                norm = self._normalize_judge(val, q)
            else:
                norm = val.strip() or None
            if norm is None:
                out[qid] = {"value": "", "reason": reason, "raw_answer": val, "ok": False,
                            "error": "模型未给出可识别的答案"}
            else:
                out[qid] = {"value": norm, "reason": reason, "raw_answer": val, "ok": True}
        return {"answers": out, "raw": raw, "images": images, "model": self.model}


# Backwards-compatible alias for code written before the generic refactor.
DeepSeekSolver = LLMSolver
