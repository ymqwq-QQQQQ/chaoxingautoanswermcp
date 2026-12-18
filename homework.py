"""Homework (作业) support for the Chaoxing MCP server.

This module is intentionally self-contained so the chapter-quiz code in
``client.py`` / ``parser.py`` stays almost untouched:

* pure HTML parsers for the 作业 list page (``/mooc-ans/mooc2/work/list``) and
  the 作业 pages (``/work/dowork`` = editable, ``/work/preview`` and
  ``/work/view`` = read-only);
* :class:`HomeworkService` which is attached to ``ChaoxingClient`` as
  ``client.homework`` and implements the two MCP tools:

  - ``list_homework``  – check 作业 status for one course or all courses
    (completed / pending / expired);
  - ``solve_homework`` – auto-solve choice & fill-in-the-blank questions,
    submit (or save draft) and return the big/subjective questions as a
    standard requirement list instead of answering them.

No MCP imports and no network code outside of ``client._request`` calls.
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

from parser import QTYPE_NAMES, clean_text

log = logging.getLogger("chaoxing-mcp.homework")

MOOC1 = "https://mooc1.chaoxing.com"
WORK_LIST_API = f"{MOOC1}/mooc-ans/mooc2/work/list"

# question types that can be answered automatically
OBJECTIVE_QTYPES = ("0", "1", "2", "3")  # single / multiple / fill-blank / true-false

TYPENAME_TO_QTYPE = {
    "单选题": "0", "单选": "0", "选择题": "0",
    "多选题": "1", "多选": "1",
    "填空题": "2", "填空": "2",
    "判断题": "3", "判断": "3",
    "简答题": "4", "名词解释": "5", "论述题": "6", "计算题": "7",
    "其他": "8", "阅读理解": "11", "连线题": "15", "排序题": "16",
    "编程题": "17", "写作题": "26",
}


class HomeworkError(RuntimeError):
    """Raised when a homework operation cannot be performed."""


# ======================================================================
# small helpers
# ======================================================================
def _abs_url(src: str) -> str:
    if not src:
        return ""
    if src.startswith("//"):
        return "https:" + src
    return urljoin(MOOC1 + "/", src)


def _query_param(url: str, name: str) -> str:
    try:
        return (parse_qs(urlparse(url).query).get(name) or [""])[0]
    except Exception:
        return ""


def _qtype_from_typename(name: str) -> str:
    name = (name or "").strip()
    for key, val in TYPENAME_TO_QTYPE.items():
        if name.startswith(key):
            return val
    return "8"


def _extract_text_and_images(node: Any) -> tuple[str, list[str]]:
    """Return (text with ``[图N]`` placeholders, image URL list)."""
    images: list[str] = []
    for img in list(node.find_all("img")):
        src = _abs_url(img.get("src") or img.get("data-src") or img.get("data-original") or "")
        if src:
            images.append(src)
            img.replace_with(f" [图{len(images)}] ")
        else:
            img.decompose()
    text = clean_text(node.get_text(" ", strip=True))
    return text, images


def _strip_leading_number(text: str) -> str:
    return re.sub(r"^\s*\d+\s*[\.、．]\s*", "", text or "").strip()


def _parse_score(text: str) -> str:
    m = re.search(r"(\d+(?:\.\d+)?)\s*分", text or "")
    return f"{m.group(1)}分" if m else ""


def _parse_typename_from_label(label: str) -> tuple[str, str]:
    """``"(单选题, 6分)"`` -> ("单选题", "6分")."""
    raw = clean_text(label or "").strip("()（） ")
    parts = [p.strip() for p in re.split(r"[,，]", raw) if p.strip()]
    typename = parts[0] if parts else ""
    score = ""
    for p in parts[1:]:
        if "分" in p:
            score = p if p.endswith("分") else p + "分"
    return typename, score


def _parse_mmdd_datetime(raw: str, now: datetime) -> datetime | None:
    """Parse ``12-24 09:55`` (no year) or ``2026-12-24 09:55`` into a datetime."""
    m = re.match(r"(?:(\d{4})-)?(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})", (raw or "").strip())
    if not m:
        return None
    year = int(m.group(1)) if m.group(1) else now.year
    month, day, hour, minute = (int(x) for x in m.groups()[1:])
    try:
        dt = datetime(year, month, day, hour, minute)
    except ValueError:
        return None
    if not m.group(1):
        # no year in the source text: pick the year closest to "now"
        if dt - now > timedelta(days=180):
            try:
                dt = dt.replace(year=year - 1)
            except ValueError:
                pass
        elif now - dt > timedelta(days=180):
            try:
                dt = dt.replace(year=year + 1)
            except ValueError:
                pass
    return dt


def _infer_year(dt: datetime, now: datetime, mode: str) -> datetime:
    """Pick the most plausible year for a ``MM-DD HH:MM`` timestamp without a year.

    mode="future" – the page is still editable (dowork): allow a small grace window
                    in the past (e.g. late submission) but roll to next year for far-past dates;
    mode="past"   – the page is read-only (expired / viewed): the end time is in the past;
    mode="auto"   – closest date to now.
    """
    def _shift(year: int) -> datetime:
        try:
            return dt.replace(year=year)
        except ValueError:  # Feb 29
            return dt

    if mode == "future":
        if now - dt > timedelta(days=60) and (_shift(dt.year + 1) - now) < timedelta(days=400):
            return _shift(dt.year + 1)
    elif mode == "past":
        if dt > now:
            return _shift(dt.year - 1)
    else:
        if dt - now > timedelta(days=180):
            return _shift(dt.year - 1)
        if now - dt > timedelta(days=180):
            return _shift(dt.year + 1)
    return dt


def parse_deadline(start_raw: str, end_raw: str, now: datetime | None = None,
                   mode: str = "auto") -> dict[str, Any]:
    now = now or datetime.now()
    start_dt = _parse_mmdd_datetime(start_raw, now)
    end_dt = _parse_mmdd_datetime(end_raw, now)
    if start_dt is not None:
        start_dt = _infer_year(start_dt, now, mode)
    if end_dt is not None:
        end_dt = _infer_year(end_dt, now, mode)
        if start_dt is not None and end_dt < start_dt and mode != "future":
            # e.g. course spanning New Year: make sure end >= start
            try:
                end_dt = end_dt.replace(year=end_dt.year + 1)
            except ValueError:
                pass
    out: dict[str, Any] = {
        "start_raw": start_raw or "",
        "end_raw": end_raw or "",
        "start": start_dt.strftime("%Y-%m-%d %H:%M") if start_dt else "",
        "end": end_dt.strftime("%Y-%m-%d %H:%M") if end_dt else "",
        "raw": f"{start_raw} 至 {end_raw}" if (start_raw or end_raw) else "",
        "remaining_seconds": None,
    }
    if end_dt:
        out["remaining_seconds"] = int((end_dt - now).total_seconds())
        out["passed"] = out["remaining_seconds"] < 0
    else:
        out["passed"] = None
    return out


# ======================================================================
# parsers – course home hidden fields & 作业 list page
# ======================================================================
def parse_course_home_hidden(html: str) -> dict[str, str]:
    """Extract the hidden enc tokens from the course "stu" page."""
    out: dict[str, str] = {}
    soup = BeautifulSoup(html, "lxml")
    wanted = {"workEnc", "examEnc", "enc", "oldenc", "enc2", "openc", "showAIEnc", "courseid", "knowledgeEnc"}
    for el in soup.select("input[type=hidden]"):
        key = el.get("id") or el.get("name") or ""
        if key in wanted and key not in out:
            out[key] = el.get("value", "") or ""
    return out


def parse_work_list_page(html: str) -> dict[str, Any]:
    """Parse one page of ``/mooc-ans/mooc2/work/list``."""
    soup = BeautifulSoup(html, "lxml")
    prog_el = soup.select_one(".work-progress-box")
    progress_text = clean_text(prog_el.get_text(" ", strip=True)) if prog_el else ""
    done = total = None
    m = re.search(r"(\d+)\s*/\s*(\d+)", progress_text)
    if m:
        done, total = int(m.group(1)), int(m.group(2))
    m = re.search(r"pageNum\s*:\s*(\d+)", html)
    page_count = int(m.group(1)) if m else 1
    header_el = soup.select_one("div.top-back h2")
    items: list[dict[str, Any]] = []
    for li in soup.select("div.bottomList ul li"):
        url = li.get("data") or ""
        title_el = li.select_one("p.overHidden2")
        status_el = li.select_one("p.status")
        time_el = li.select_one("div.time")
        items.append({
            "work_id": _query_param(url, "workId"),
            "answer_id": _query_param(url, "answerId"),
            "title": clean_text(title_el.get_text(" ", strip=True)) if title_el else "",
            "status_label": clean_text(status_el.get_text(" ", strip=True)) if status_el else "",
            "labels": [clean_text(x.get_text(" ", strip=True)) for x in li.select("i.label")],
            "remaining": clean_text(time_el.get_text(" ", strip=True)) if time_el else "",
            "time_class": " ".join(time_el.get("class") or []) if time_el else "",
            "url": url,
            "is_eval": "/work/eval-list" in url,
        })
    return {
        "class_name": clean_text(header_el.get_text(" ", strip=True)) if header_el else "",
        "progress_text": progress_text,
        "progress_done": done,
        "progress_total": total,
        "page_count": max(1, page_count),
        "items": items,
    }


# ======================================================================
# parsers – 作业 pages (dowork / preview / view)
# ======================================================================
def parse_work_meta(soup: BeautifulSoup, deadline_mode: str = "auto") -> dict[str, Any]:
    title_el = soup.select_one("h2.mark_title")
    title = clean_text(title_el.get_text(" ", strip=True)) if title_el else ""
    info = soup.select_one("div.infoHead")
    info_text = clean_text(info.get_text(" ", strip=True)) if info else ""
    m = re.search(r"题量[:：]\s*(\d+)", info_text)
    question_count = int(m.group(1)) if m else 0
    m = re.search(r"满分[:：]\s*([\d.]+)", info_text)
    full_score = m.group(1) if m else ""
    start_raw = end_raw = ""
    if info:
        ems = [clean_text(e.get_text(" ", strip=True)) for e in info.select("p em")]
        if len(ems) >= 2:
            start_raw, end_raw = ems[0], ems[1]
    status_el = soup.select_one("span.work-unsubmitted-label")
    status_label = clean_text(status_el.get_text(" ", strip=True)) if status_el else ""
    return {
        "title": title,
        "question_count": question_count,
        "full_score": full_score,
        "time_start_raw": start_raw,
        "time_end_raw": end_raw,
        "deadline": parse_deadline(start_raw, end_raw, mode=deadline_mode),
        "status_label": status_label,
        "info_text": info_text,
    }


def _parse_dowork_question(div: Any, index: int) -> dict[str, Any]:
    qid = div.get("data") or (div.get("id") or "").replace("question", "")
    typename = clean_text(div.get("typename") or "")
    h3 = div.select_one("h3.mark_name")
    header_text = clean_text(h3.get_text(" ", strip=True)) if h3 else ""
    score = _parse_score(header_text)
    if not typename and h3:
        sp = h3.select_one("span.colorShallow")
        if sp:
            typename, sp_score = _parse_typename_from_label(sp.get_text(" ", strip=True))
            score = score or sp_score
    hidden = {i.get("name"): (i.get("value") or "") for i in div.select("input[type=hidden]") if i.get("name")}
    qtype = str(hidden.get(f"answertype{qid}", "") or "").strip()
    if not qtype:
        qtype = _qtype_from_typename(typename)

    # options (choice / true-false)
    stem_answer = div.select_one("div.stem_answer")
    options: list[dict[str, Any]] = []
    if stem_answer is not None:
        for opt in stem_answer.select("div.answerBg, li[qid], div.option-item"):
            span = opt.select_one("span[class*='num_option']")
            label = clean_text(span.get_text(" ", strip=True)) if span else ""
            value = (span.get("data") or "") if span else ""
            content = opt.select_one(".answer_p")
            if content is not None:
                opt_text, opt_imgs = _extract_text_and_images(BeautifulSoup(str(content), "lxml"))
            else:
                link = opt.select_one("a")
                if link is not None:
                    opt_text, opt_imgs = _extract_text_and_images(BeautifulSoup(str(link), "lxml"))
                else:
                    _, opt_imgs = _extract_text_and_images(BeautifulSoup(str(opt), "lxml"))
                    opt_text = clean_text(opt.get_text(" ", strip=True))
                    if label and opt_text.startswith(label):
                        opt_text = opt_text[len(label):].strip()
            options.append({"label": label, "value": value, "text": opt_text, "images": opt_imgs})

    # text inputs / blank editors
    text_inputs = [{"id": ta.get("id", ""), "name": ta.get("name", "")} for ta in div.select("textarea")]
    blanks = 0
    tk = div.select_one(f"input[name=tiankongsize{qid}]")
    if tk and str(tk.get("value") or "").isdigit():
        blanks = int(tk.get("value"))
    if not blanks and qtype == "2":
        blanks = sum(1 for ti in text_inputs
                     if (ti["name"] or ti["id"]).startswith(f"answerEditor{qid}"))
    if qtype == "2" and not blanks:
        blanks = 1

    # stem: everything in the question block except header / hidden inputs / answer area
    clone = BeautifulSoup(str(div), "lxml")
    root = clone.select_one("div.singleQuesId") or clone.find("div") or clone
    for sel in ("div.stem_answer", "input", "script", "style", "h3.mark_name"):
        for el in root.select(sel):
            el.decompose()
    stem, stem_images = _extract_text_and_images(root)
    if not stem and header_text:
        stem = _strip_leading_number(re.sub(r"\([^)]*\)", "", header_text))

    if qtype in ("0", "1", "3"):
        objective = bool(options)
    elif qtype == "2":
        objective = True
    else:
        objective = False

    return {
        "index": index,
        "qid": qid,
        "qtype": qtype,
        "qtype_name": QTYPE_NAMES.get(qtype, "unknown"),
        "type_label": typename or QTYPE_NAMES.get(qtype, "unknown"),
        "typename": typename,
        "score": score,
        "stem": stem,
        "stem_images": stem_images,
        "options": options,
        "blanks": blanks,
        "text_inputs": text_inputs,
        "objective": objective,
        "answer_field": f"answer{qid}",
        "answer_type_field": f"answertype{qid}",
        "answer_type_value": hidden.get(f"answertype{qid}", qtype),
    }


def _parse_readonly_question(div: Any, index: int) -> dict[str, Any]:
    qid = div.get("data") or (div.get("id") or "").replace("question", "")
    h3 = div.select_one("h3.mark_name")
    typename = score = ""
    header_tail = ""
    if h3 is not None:
        sp = h3.select_one("span.colorShallow")
        if sp is not None:
            typename, score = _parse_typename_from_label(sp.get_text(" ", strip=True))
            sp.extract()
        # remaining text after the leading "N." is the header stem (view page keeps stem here)
        header_tail = clean_text(h3.get_text(" ", strip=True))
        header_tail = _strip_leading_number(header_tail)
    # options (view page: ul.mark_letter li)
    options: list[dict[str, Any]] = []
    for li in div.select("ul.mark_letter li"):
        txt, imgs = _extract_text_and_images(BeautifulSoup(str(li), "lxml"))
        m = re.match(r"^\s*([A-Za-z])\s*[\.、．:：]?\s*(.*)$", txt, re.S)
        label = m.group(1).upper() if m else ""
        text = m.group(2).strip() if m else txt
        options.append({"label": label, "value": label, "text": text, "images": imgs})
    # stem: clone without options / answer block / scripts
    clone = BeautifulSoup(str(div), "lxml")
    root = clone.select_one("div.questionLi") or clone.find("div") or clone
    for sel in ("ul.mark_letter", "div.mark_answer", "script", "style", "input"):
        for el in root.select(sel):
            el.decompose()
    stem, stem_images = _extract_text_and_images(root)
    stem = _strip_leading_number(stem)
    if not stem and header_tail:
        stem = header_tail
    qtype = _qtype_from_typename(typename)
    objective = bool(qtype in ("0", "1", "3") and options) or qtype == "2"
    return {
        "index": index,
        "qid": qid,
        "qtype": qtype,
        "qtype_name": QTYPE_NAMES.get(qtype, "unknown"),
        "type_label": typename or QTYPE_NAMES.get(qtype, "unknown"),
        "typename": typename,
        "score": score,
        "stem": stem,
        "stem_images": stem_images,
        "options": options,
        "blanks": 1 if qtype == "2" else 0,
        "text_inputs": [],
        "objective": objective,
        "answer_field": f"answer{qid}",
        "answer_type_field": f"answertype{qid}",
        "answer_type_value": qtype,
    }


def parse_homework_page(html: str, base_url: str) -> dict[str, Any]:
    """Parse a 作业 page in any of its three flavours: dowork / preview / view."""
    soup = BeautifulSoup(html, "lxml")
    page_title = clean_text(soup.title.get_text()) if soup.title else ""
    form = soup.select_one("form#submitForm")
    if form is not None:
        kind, page_type = "dowork", "dowork"
        action = urljoin(base_url, form.get("action") or "")
        hidden_fields = {i.get("name"): (i.get("value") or "")
                         for i in form.select("input[type=hidden]") if i.get("name")}
        for ta in form.select("textarea"):
            name = ta.get("name")
            if name:
                hidden_fields.setdefault(name, ta.get_text() or "")
        q_divs = form.select("div.singleQuesId")
        questions = [_parse_dowork_question(d, i) for i, d in enumerate(q_divs, 1)]
        meta = parse_work_meta(soup, deadline_mode="future")
    else:
        kind = "readonly"
        page_type = "preview" if "查看详情" in page_title else "view"
        action = ""
        hidden_fields = {}
        q_divs = soup.select("div.questionLi")
        questions = [_parse_readonly_question(d, i) for i, d in enumerate(q_divs, 1)]
        meta = parse_work_meta(soup, deadline_mode="past")
    return {
        "kind": kind,
        "page_type": page_type,
        "page_title": page_title,
        "url": base_url,
        "title": meta["title"],
        "question_count": meta["question_count"] or len(questions),
        "full_score": meta["full_score"],
        "deadline": meta["deadline"],
        "status_label": meta["status_label"],
        "action_url": action,
        "hidden_fields": hidden_fields,
        "questions": questions,
    }


# ======================================================================
# service attached to ChaoxingClient
# ======================================================================
class HomeworkService:
    def __init__(self, client: Any):
        self.client = client
        self._list_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._item_info_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._lock = threading.RLock()
        self._cache_ttl = 120.0

    # ------------------------------------------------------------------
    # low-level fetch
    # ------------------------------------------------------------------
    def _invalidate(self, course_id: str | None = None, work_id: str | None = None) -> None:
        with self._lock:
            if course_id is not None:
                self._list_cache.pop(str(course_id), None)
            if work_id is not None:
                self._item_info_cache.pop(str(work_id), None)

    def _course_home(self, course: dict[str, Any]) -> tuple[str, dict[str, str], str]:
        r = self.client._request(
            "GET", f"{MOOC1}/visit/stucoursemiddle",
            params={"courseid": course["course_id"], "clazzid": course["clazz_id"],
                    "cpi": course["cpi"], "ismooc2": "1"},
            headers={"Referer": "https://i.chaoxing.com/"},
        )
        html = r.text
        return str(r.url), parse_course_home_hidden(html), html

    def _fetch_course_list(self, course: dict[str, Any], refresh: bool = False) -> dict[str, Any]:
        cid = str(course["course_id"])
        with self._lock:
            cached = self._list_cache.get(cid)
            if cached and not refresh and (time.time() - cached[0]) < self._cache_ttl:
                return copy.deepcopy(cached[1])
        stu_url, hidden, stu_html = self._course_home(course)
        work_enc = hidden.get("workEnc", "")
        if not work_enc:
            # the course "stu" page occasionally returns a transient interstitial; retry once
            stu_url, hidden, stu_html = self._course_home(course)
            work_enc = hidden.get("workEnc", "")
        if not work_enc:
            if any(k in stu_html for k in ("无权限", "长时间没有操作", "重新进入", "请尝试重新进入")):
                raise HomeworkError("打开课程主页失败（超星返回了权限/会话提示页），请稍后重试或重新登录后再查")
            out = {
                "available": False, "class_name": "", "progress_text": "", "progress_done": None,
                "progress_total": None, "page_count": 0, "items": [], "work_enc": "",
                "note": "该课程未开启或未显示「作业」栏目",
            }
            with self._lock:
                self._list_cache[cid] = (time.time(), copy.deepcopy(out))
            return out
        base = (f"{WORK_LIST_API}?courseId={course['course_id']}&classId={course['clazz_id']}"
                f"&cpi={course['cpi']}&enc={work_enc}")
        r = self.client._request("GET", base + "&status=0&pageNum=1", headers={"Referer": stu_url})
        first = parse_work_list_page(r.text)
        items = list(first["items"])
        for page_no in range(2, min(first["page_count"], 20) + 1):
            rp = self.client._request("GET", base + f"&status=0&pageNum={page_no}", headers={"Referer": stu_url})
            items.extend(parse_work_list_page(rp.text)["items"])
        out = {
            "available": True,
            "class_name": first["class_name"],
            "progress_text": first["progress_text"],
            "progress_done": first["progress_done"],
            "progress_total": first["progress_total"],
            "page_count": first["page_count"],
            "items": items,
            "work_enc": work_enc,
            "note": "",
        }
        with self._lock:
            self._list_cache[cid] = (time.time(), copy.deepcopy(out))
        return out

    def _fetch_task(self, url: str) -> dict[str, Any]:
        """GET a ``/work/task`` url (follows redirect to dowork / preview / view)."""
        r = self.client._request(
            "GET", url,
            headers={"Referer": f"{MOOC1}/mooc-ans/mooc2/work/list"},
        )
        final = str(r.url)
        html = r.text
        if "/work/dowork" in final:
            page_type = "dowork"
        elif "/work/preview" in final:
            page_type = "preview"
        elif "/work/view" in final:
            page_type = "view"
        else:
            # some accounts / edge cases land on a differently-rewritten URL: sniff the page
            if 'id="submitForm"' in html and "singleQuesId" in html:
                page_type = "dowork"
            elif "<title>查看详情</title>" in html:
                page_type = "preview"
            elif "<title>作业详情</title>" in html:
                page_type = "view"
            else:
                page_type = "unknown"
        return {"response": r, "html": html, "final_url": final, "page_type": page_type}

    def _probe_item(self, item: dict[str, Any]) -> dict[str, Any]:
        key = str(item.get("work_id") or item.get("url") or "")
        now = time.time()
        with self._lock:
            cached = self._item_info_cache.get(key)
            if cached and (now - cached[0]) < self._cache_ttl:
                return copy.deepcopy(cached[1])
        info: dict[str, Any] = {"reachable": False}
        try:
            got = self._fetch_task(item["url"])
            meta = parse_work_meta(
                BeautifulSoup(got["html"], "lxml"),
                deadline_mode="future" if got["page_type"] == "dowork" else "past",
            )
            info = {
                "reachable": True,
                "page_type": got["page_type"],
                "final_url": got["final_url"],
                "deadline": meta["deadline"],
                "question_count": meta["question_count"],
                "full_score": meta["full_score"],
            }
        except Exception as exc:  # noqa: BLE001
            info = {"reachable": False, "error": str(exc)[:200]}
        with self._lock:
            self._item_info_cache[key] = (time.time(), copy.deepcopy(info))
        return info

    # ------------------------------------------------------------------
    # item merging / classification
    # ------------------------------------------------------------------
    @staticmethod
    def _dedupe_items(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Merge duplicate rows (the list shows a separate 互评 row for the same workId)."""
        order: list[str] = []
        by_id: dict[str, dict[str, Any]] = {}
        for it in raw_items:
            wid = str(it.get("work_id") or it.get("url") or "")
            if wid not in by_id:
                row = dict(it)
                by_id[wid] = row
                order.append(wid)
                continue
            cur = by_id[wid]
            labels = sorted(set(cur.get("labels", [])) | set(it.get("labels", [])))
            if cur.get("is_eval") and not it.get("is_eval"):
                row = dict(it)
                row["labels"] = labels
                if not row.get("remaining") and cur.get("remaining"):
                    row["remaining"] = cur["remaining"]
                    row["time_class"] = cur.get("time_class", "")
                by_id[wid] = row
            else:
                cur["labels"] = labels
                if not cur.get("remaining") and it.get("remaining"):
                    cur["remaining"] = it["remaining"]
                    cur["time_class"] = it.get("time_class", "")
        return [by_id[w] for w in order]

    @staticmethod
    def _is_completed_raw(raw: str) -> bool:
        return any(k in (raw or "") for k in ("已完成", "已批阅", "待批阅", "已提交", "已互评", "已批改"))

    def _classify_item(self, item: dict[str, Any], probe: bool = True) -> dict[str, Any]:
        raw = item.get("status_label", "")
        info: dict[str, Any] = {}
        out: dict[str, Any] = {
            "work_id": str(item.get("work_id", "")),
            "title": item.get("title", ""),
            "status_label": raw,
            "labels": item.get("labels", []),
            "peer_review": ("互评" in (item.get("labels") or [])) or bool(item.get("is_eval")),
            "remaining": item.get("remaining", ""),
            "url": item.get("url", ""),
        }
        if self._is_completed_raw(raw) and not item.get("is_eval"):
            out["status"] = "completed"
            return out
        if item.get("is_eval") and "未交" not in raw:
            out["status"] = "completed"
            return out
        has_remaining = bool(item.get("time_class") and "notOver" in item["time_class"])
        info = self._probe_item(item) if probe else {}
        page_type = info.get("page_type") if info.get("reachable") else ""
        if page_type in ("view", "preview"):
            out["status"] = "expired"
        elif page_type == "dowork":
            out["status"] = "pending"
        elif has_remaining:
            out["status"] = "pending"
        elif probe and not info.get("reachable"):
            out["status"] = "unknown"
            out["error"] = info.get("error", "")
        elif probe:
            # unexpected page (e.g. "无权限的操作" / prompt page): don't assume it is submittable
            out["status"] = "unknown"
            out["error"] = "无法识别作业页面（可能会话失效或作业页异常，可 refresh=true 重试）"
        else:
            out["status"] = "pending"
        if info.get("reachable"):
            dl = info.get("deadline") or {}
            out["deadline"] = dl
            out["deadline_passed"] = dl.get("passed")
            out["question_count"] = info.get("question_count")
            out["full_score"] = info.get("full_score")
            out["page_type"] = info.get("page_type")
        return out

    # ------------------------------------------------------------------
    # tool 1: list_homework
    # ------------------------------------------------------------------
    def list_homework(self, course_title: str = "", include_completed: bool = False,
                      refresh: bool = False) -> dict[str, Any]:
        query = (course_title or "").strip()
        if query:
            course = self.client.resolve_course(query)
            courses = [course]
            scope = "course"
        else:
            data = self.client.get_courses(refresh=False)
            courses = [c for c in data["courses"] if not c.get("ended")]
            scope = "all"

        def scan(course: dict[str, Any]) -> dict[str, Any]:
            out: dict[str, Any] = {
                "course_title": course["title"],
                "teacher": course.get("teacher", ""),
                "course_id": str(course["course_id"]),
                "homework_available": True,
                "progress_text": "",
                "counts": {"total": 0, "completed": 0, "pending": 0, "expired": 0, "unknown": 0},
                "items": [],
                "note": "",
            }
            try:
                listing = self._fetch_course_list(course, refresh=refresh)
            except Exception as exc:  # noqa: BLE001
                out["homework_available"] = False
                out["error"] = str(exc)[:200]
                return out
            if not listing.get("available"):
                out["homework_available"] = False
                out["note"] = listing.get("note", "")
                return out
            unique = self._dedupe_items(listing["items"])
            classified = [self._classify_item(it) for it in unique]
            counts = {"total": len(classified), "completed": 0, "pending": 0, "expired": 0, "unknown": 0}
            for it in classified:
                st = it.get("status", "unknown")
                counts[st] = counts.get(st, 0) + 1
            out["counts"] = counts
            out["progress_text"] = listing.get("progress_text", "")
            out["items"] = [it for it in classified if include_completed or it.get("status") != "completed"]
            return out

        workers = 1 if scope == "course" else 3
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(scan, courses))

        summary = {"courses_scanned": len(results), "courses_with_homework": 0,
                   "courses_without_homework": 0, "courses_with_unfinished": 0,
                   "total": 0, "completed": 0, "pending": 0, "expired": 0, "unknown": 0}
        for r in results:
            if not r.get("homework_available"):
                summary["courses_without_homework"] += 1
            if r.get("homework_available") and r["counts"]["total"] > 0:
                summary["courses_with_homework"] += 1
            if (r["counts"].get("pending", 0) + r["counts"].get("expired", 0) + r["counts"].get("unknown", 0)) > 0:
                summary["courses_with_unfinished"] += 1
            for k in ("total", "completed", "pending", "expired", "unknown"):
                summary[k] += r["counts"].get(k, 0)
        if scope == "all":
            results = [r for r in results if (r.get("homework_available") and r["counts"]["total"] > 0)
                       or r.get("error")]
        return {
            "ok": True,
            "scope": scope,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "summary": summary,
            "courses": results,
        }

    # ------------------------------------------------------------------
    # tool 2: solve_homework
    # ------------------------------------------------------------------
    @staticmethod
    def _big_payload(q: dict[str, Any]) -> dict[str, Any]:
        return {
            "index": q["index"],
            "qid": q["qid"],
            "type": q["type_label"],
            "score": q.get("score", ""),
            "stem": q.get("stem", ""),
            "images": q.get("stem_images", []),
            "is_big_question": True,
            "auto_answered": False,
            "requirement": (
                f"第{q['index']}题（{q['type_label']}{('，' + q['score']) if q.get('score') else ''}）："
                f"{q.get('stem', '') or '（题干为图片，见 images）'}"
            ),
        }

    @staticmethod
    def _question_requirement(q: dict[str, Any]) -> dict[str, Any]:
        return {
            "index": q["index"],
            "qid": q["qid"],
            "type": q["type_label"],
            "score": q.get("score", ""),
            "stem": q.get("stem", ""),
            "images": q.get("stem_images", []),
            "options": [{"label": o.get("label", ""), "text": o.get("text", ""),
                         "images": o.get("images", [])} for o in q.get("options", [])],
            "is_big_question": not q.get("objective"),
            "auto_answered": False,
        }

    @staticmethod
    def _all_requirements_text(title: str, questions: list[dict[str, Any]]) -> str:
        """Read-only requirement text covering every question (objective + big)."""
        if not questions:
            return ""
        obj_n = sum(1 for q in questions if q.get("objective"))
        big_n = len(questions) - obj_n
        lines = [f"《{title}》共 {len(questions)} 题（选择/填空题 {obj_n} 题，大题/主观题 {big_n} 题）："]
        for q in questions:
            lines.append("")
            lines.append(f"【第{q['index']}题｜{q['type_label']}｜{q.get('score') or '分值未标注'}】")
            lines.append(f"题目：{q.get('stem') or '（题干为图片，见下方图片链接）'}")
            for i, u in enumerate(q.get("stem_images") or [], 1):
                lines.append(f"图{i}：{u}")
            for o in q.get("options") or []:
                opt_text = o.get("text") or ("（见选项图片）" if o.get("images") else "")
                lines.append(f"选项{o.get('label', '')}：{opt_text}")
                for u in o.get("images") or []:
                    lines.append(f"   选项图：{u}")
            if q.get("objective"):
                lines.append("类型：选择/填空题（客观题）。")
            else:
                lines.append("要求：本题为大题/主观题（可能需要写在作业纸上并拍照上传），未自动作答，请手动完成。")
        return "\n".join(lines)

    @staticmethod
    def _requirements_text(title: str, big: list[dict[str, Any]], objective_count: int) -> str:
        if not big:
            return ""
        lines = [f"《{title}》中需要手动完成的大题共 {len(big)} 道"
                 + (f"（另有 {objective_count} 道选择/填空题可自动作答）：" if objective_count else "：")]
        for b in big:
            lines.append("")
            lines.append(f"【第{b['index']}题｜{b['type']}｜{b['score'] or '分值未标注'}】")
            lines.append(f"题目：{b['stem'] or '（题干为图片，见下方图片链接）'}")
            for i, u in enumerate(b.get("images") or [], 1):
                lines.append(f"图{i}：{u}")
            lines.append("要求：本题为大题/主观题（可能需要写在作业纸上并拍照上传），未自动作答，请手动完成。")
        return "\n".join(lines)

    def _select_target(self, course: dict[str, Any], work_id: str, title_keyword: str) -> dict[str, Any]:
        """Pick the target homework row (and its fetched task page when needed)."""
        listing = self._fetch_course_list(course, refresh=True)
        if not listing.get("available"):
            raise HomeworkError(f"《{course['title']}》未开启或未显示「作业」栏目")
        items = self._dedupe_items(listing["items"])
        if not items:
            raise HomeworkError(f"《{course['title']}》的作业列表为空")
        if work_id:
            target = next((it for it in items if str(it.get("work_id")) == str(work_id)), None)
            if target is None:
                raise HomeworkError(f"在《{course['title']}》中未找到 work_id={work_id} 的作业")
            return {"item": target}
        if title_keyword:
            kw = re.sub(r"\s+", "", title_keyword).lower()
            target = next((it for it in items
                           if kw and kw in re.sub(r"\s+", "", it.get("title", "")).lower()), None)
            if target is None:
                raise HomeworkError(f"在《{course['title']}》中未找到标题包含「{title_keyword}」的作业")
            return {"item": target}
        # default: first submittable (dowork) unfinished homework, newest first
        first_expired: dict[str, Any] | None = None
        completed = 0
        for it in items:
            raw = it.get("status_label", "")
            if HomeworkService._is_completed_raw(raw) and not it.get("is_eval"):
                completed += 1
                continue
            if it.get("is_eval") and "未交" not in raw:
                completed += 1
                continue
            got = self._fetch_task(it["url"])
            if got["page_type"] == "dowork":
                return {"item": it, "fetched": got}
            if first_expired is None:
                first_expired = it
        if first_expired is not None:
            raise HomeworkError(
                f"《{course['title']}》没有仍可提交的未完成作业；最新的未交作业「{first_expired.get('title','')}」已截止"
                f"（作业详情页只读）。可传入该作业的 work_id/title_keyword 查看题目要求；已完成 {completed} 个。")
        raise HomeworkError(f"《{course['title']}》里没有未完成的作业（已完成 {completed} 个）")

    def _solve_objective(self, questions: list[dict[str, Any]], title: str,
                         batch_size: int = 3) -> tuple[dict[str, Any], list[str]]:
        """Solve objective questions in small batches (reasoning models need token budget).

        A failing batch is split in half recursively; a single failing question is
        reported in ``errors`` and left unanswered instead of aborting the whole homework.
        """
        answers: dict[str, Any] = {}
        errors: list[str] = []

        def solve_chunk(chunk: list[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
            try:
                solved = self.client.solver.solve(chunk, title)
                return (solved.get("answers") or {}), []
            except Exception as exc:  # noqa: BLE001
                if len(chunk) > 1:
                    mid = len(chunk) // 2
                    a1, e1 = solve_chunk(chunk[:mid])
                    a2, e2 = solve_chunk(chunk[mid:])
                    merged = dict(a1)
                    merged.update(a2)
                    return merged, e1 + e2
                return {}, [f"qid {chunk[0].get('qid')}: {exc}"]

        for i in range(0, len(questions), batch_size):
            got, errs = solve_chunk(questions[i:i + batch_size])
            answers.update(got)
            errors.extend(errs)
        return answers, errors

    def _validate(self, page: dict[str, Any]) -> dict[str, Any]:
        h = page.get("hidden_fields") or {}
        try:
            v = self.client._request(
                "GET", f"{MOOC1}/mooc-ans/work/validate",
                params={"classId": h.get("classId", ""), "courseId": h.get("courseId", ""),
                        "knowledgeId": h.get("knowledgeid", "0"), "cpi": h.get("cpi", "")},
                headers={"Referer": page.get("url", ""), "X-Requested-With": "XMLHttpRequest"},
            )
            vj = v.json()
        except Exception as exc:  # noqa: BLE001
            log.warning("homework work/validate failed: %s", exc)
            return {"ok": True, "status": None}
        st = vj.get("status")
        if st == 1:
            return {"ok": False, "status": "auth_error", "message": "账号状态异常，需重新登录"}
        if st == 2:
            return {"ok": False, "status": "needs_captcha", "message": "超星要求输入验证码，无法自动提交；请打开作业页手动提交"}
        return {"ok": True, "status": st}

    def _build_payload(self, page: dict[str, Any], objective: list[dict[str, Any]],
                       answers: dict[str, Any], py_flag: str) -> dict[str, str]:
        data: dict[str, str] = {k: str(v) for k, v in (page.get("hidden_fields") or {}).items() if k}
        qids = [q["qid"] for q in page.get("questions", [])]
        for qid in qids:
            data.setdefault(f"answer{qid}", "")
        for q in objective:
            qid = q["qid"]
            value = str((answers.get(qid) or {}).get("value", ""))
            data[f"answer{qid}"] = value
            data.setdefault(f"answertype{qid}", str(q.get("qtype", "0")))
            if str(q.get("qtype")) == "2":
                parts = [s.strip() for s in value.split("||")] if "||" in value else [value.strip()]
                blanks = int(q.get("blanks") or 1)
                for i in range(1, blanks + 1):
                    data[f"answerEditor{qid}{i}"] = parts[i - 1] if i - 1 < len(parts) else ""
        data["answerwqbid"] = "".join(f"{qid}," for qid in qids)
        data["pyFlag"] = py_flag
        data.pop("", None)
        return data

    def _post(self, page: dict[str, Any], payload: dict[str, str], submit: bool) -> dict[str, Any]:
        action = page.get("action_url") or ""
        if not action:
            return {"ok": False, "status": "submit_failed", "message": "未找到作业提交表单 action"}
        sep = "&" if "?" in action else "?"
        url = action + sep + "ua=pc&formType=post&saveStatus=1&version=1"
        if not submit:
            url += "&pyFlag=1"
        r = self.client._request(
            "POST", url, data=payload,
            headers={"Referer": page.get("url", ""), "X-Requested-With": "XMLHttpRequest", "Origin": MOOC1},
        )
        try:
            resp = r.json()
        except ValueError:
            return {"ok": False, "status": "submit_failed",
                    "message": f"提交接口返回非 JSON（HTTP {r.status_code}）: {r.text[:200]}"}
        ok = bool(resp.get("status"))
        return {
            "ok": ok,
            "status": ("submitted" if submit else "saved") if ok else "rejected",
            "response": {k: resp.get(k) for k in ("status", "msg", "stuStatus") if k in resp},
            "message": ("提交成功" if submit else "保存成功") if ok else f"操作被拒绝：{resp.get('msg') or resp}",
        }

    def _verify(self, course: dict[str, Any], item: dict[str, Any], page: dict[str, Any],
                objective: list[dict[str, Any]], answers: dict[str, Any], submitted: bool) -> dict[str, Any]:
        verify: dict[str, Any] = {"submitted": None, "saved": None}
        try:
            if submitted:
                self._invalidate(course_id=str(course["course_id"]), work_id=item.get("work_id"))
                listing = self._fetch_course_list(course, refresh=True)
                rows = [it for it in listing.get("items", [])
                        if str(it.get("work_id")) == str(item.get("work_id"))]
                raw_status = " / ".join(sorted({r.get("status_label", "") for r in rows}))
                verify["submitted"] = any(self._is_completed_raw(r.get("status_label", "")) for r in rows)
                verify["status_after"] = raw_status
                verify["status_after_list"] = [r.get("status_label", "") for r in rows]
            else:
                got = self._fetch_task(item["url"])
                fresh = parse_homework_page(got["html"], got["final_url"])
                found: dict[str, str] = {}
                hidden = fresh.get("hidden_fields") or {}
                for q in objective:
                    qid = q["qid"]
                    val = hidden.get(f"answer{qid}")
                    if val is None and str(q.get("qtype")) == "2":
                        parts = [hidden.get(f"answerEditor{qid}{i}", "") for i in range(1, int(q.get("blanks") or 1) + 1)]
                        val = "||".join(parts)
                    found[qid] = val or ""
                expected = {q["qid"]: str((answers.get(q["qid"]) or {}).get("value", "")) for q in objective}
                verify["saved"] = all(found.get(k, "").strip() == v.strip() for k, v in expected.items())
                verify["answers_found"] = found
                verify["page_type_after"] = got["page_type"]
        except Exception as exc:  # noqa: BLE001
            verify["error"] = str(exc)[:200]
        return verify

    def solve_homework(self, course_title: str, work_id: str = "", title_keyword: str = "",
                       dry_run: bool = False, submit: str = "auto") -> dict[str, Any]:
        if not course_title or not course_title.strip():
            raise HomeworkError("course_title 不能为空")
        submit_mode = (submit or "auto").strip().lower()
        if submit_mode in ("true", "yes", "1"):
            submit_mode = "always"
        if submit_mode in ("false", "no", "0"):
            submit_mode = "never"
        if submit_mode not in ("auto", "always", "never"):
            raise HomeworkError("submit 只能是 auto / always / never")

        course = self.client.resolve_course(course_title)
        picked = self._select_target(course, work_id or "", title_keyword or "")
        item = picked["item"]
        if picked.get("fetched"):
            got = picked["fetched"]
        else:
            got = self._fetch_task(item["url"])
        page = parse_homework_page(got["html"], got["final_url"])
        page["url"] = got["final_url"]

        questions = page["questions"]
        objective = [q for q in questions if q.get("objective")]
        big = [q for q in questions if not q.get("objective")]
        big_out = [self._big_payload(q) for q in big]
        big_text = self._requirements_text(page.get("title") or item.get("title", ""), big_out, len(objective))
        deadline = page.get("deadline") or {}
        if self._is_completed_raw(item.get("status_label", "")) and not item.get("is_eval"):
            before_status = "completed"
        elif got["page_type"] == "dowork":
            before_status = "pending"
        elif got["page_type"] in ("view", "preview"):
            before_status = "expired"
        else:
            before_status = "unknown"
        hw_meta = {
            "work_id": str(item.get("work_id", "")),
            "title": page.get("title") or item.get("title", ""),
            "url": item.get("url", ""),
            "page_type": page.get("page_type", got["page_type"]),
            "status_before": before_status,
            "status_label": item.get("status_label", ""),
            "question_count": page.get("question_count") or len(questions),
            "full_score": page.get("full_score", ""),
            "objective_count": len(objective),
            "big_count": len(big),
            "deadline": deadline if deadline.get("raw") else None,
        }
        result: dict[str, Any] = {
            "ok": True,
            "status": "",
            "message": "",
            "progress_line": "",
            "course_title": course["title"],
            "homework": hw_meta,
            "objective_questions": [],
            "big_questions": big_out,
            "big_questions_text": big_text,
            "submit": None,
            "verify": None,
        }

        # ---- read-only page (already submitted or past deadline) ----
        if got["page_type"] != "dowork" or page["kind"] != "dowork":
            before = "completed" if self._is_completed_raw(item.get("status_label", "")) else "expired"
            result["status"] = "already_submitted" if before == "completed" else "expired"
            result["message"] = ("该作业已提交（仅可查看详情），未重复作答。"
                                 if before == "completed"
                                 else "该作业已截止，无法再提交；以下返回题目要求，可手动完成/查看。")
            result["requirements"] = [self._question_requirement(q) for q in questions]
            result["requirements_text"] = self._all_requirements_text(
                page.get("title") or item.get("title", ""), questions)
            result["progress_line"] = (f"作业《{hw_meta['title']}》"
                                       f"{'已提交' if before == 'completed' else '已截止（未提交）'}，"
                                       f"共 {len(questions)} 题，未自动作答")
            return result

        # ---- only big questions: nothing to auto-solve ----
        if not objective:
            result["status"] = "manual_required"
            result["message"] = (f"该作业共 {len(big)} 道题，全是大题/主观题（无选择题或填空题），"
                                 f"未自动作答；题目要求见 big_questions / big_questions_text，请手动完成。")
            result["progress_line"] = f"作业《{hw_meta['title']}》共 {len(big)} 道大题，需手动完成（未自动作答）"
            return result

        # ---- solve objective questions with the configured LLM ----
        answers, solve_errors = self._solve_objective(objective, page.get("title", ""))
        if solve_errors:
            result["solve_errors"] = solve_errors[:5]
        obj_out: list[dict[str, Any]] = []
        all_ok = True
        for q in objective:
            a = answers.get(q["qid"]) or {}
            value = str(a.get("value", "") or "")
            ok = bool(a.get("ok")) and bool(value.strip())
            all_ok = all_ok and ok
            chosen_label = chosen_text = ""
            for opt in q.get("options", []):
                if str(opt.get("value")) == value:
                    chosen_label = opt.get("label", "")
                    chosen_text = opt.get("text", "")
                    break
            obj_out.append({
                "index": q["index"],
                "qid": q["qid"],
                "type": q["type_label"],
                "score": q.get("score", ""),
                "stem": q.get("stem", ""),
                "options": [{"label": o.get("label"), "text": o.get("text") or ("（见选项图片）" if o.get("images") else "")}
                            for o in q.get("options", [])],
                "answer": {"value": value, "chosen_label": chosen_label,
                           "chosen_text": chosen_text, "reason": a.get("reason", ""),
                           "raw_answer": a.get("raw_answer", ""), "ok": ok},
            })
        result["objective_questions"] = obj_out
        if not all_ok:
            result["status"] = "solve_incomplete"
            result["message"] = "部分客观题未得到有效答案，未保存/未提交；请查看 objective_questions 中 ok=false 的项。"
            result["progress_line"] = f"作业《{hw_meta['title']}》解题不完整（{len(objective)} 道客观题），未提交"
            return result
        if dry_run:
            result["status"] = "solved"
            result["message"] = "已解题（dry_run=true，仅返回答案，未保存、未提交）。"
            result["progress_line"] = (f"作业《{hw_meta['title']}》已解答 {len(objective)} 道选择/填空题（dry_run，未提交）"
                                       + (f"；另有 {len(big)} 道大题需手动完成" if big else ""))
            return result

        want_submit = submit_mode == "always" or (submit_mode == "auto" and not big)
        py_flag = "" if want_submit else "1"
        payload = self._build_payload(page, objective, answers, py_flag)
        val = self._validate(page)
        if not val.get("ok"):
            result["status"] = val.get("status", "validate_failed")
            result["message"] = val.get("message", "提交前校验未通过")
            result["progress_line"] = f"作业《{hw_meta['title']}》未提交：{result['message']}"
            return result
        post = self._post(page, payload, submit=want_submit)
        result["submit"] = post
        if not post.get("ok"):
            result["status"] = "submit_failed"
            result["message"] = post.get("message", "提交失败")
            result["progress_line"] = f"作业《{hw_meta['title']}》{'提交' if want_submit else '暂存'}失败：{result['message']}"
            return result
        verify = self._verify(course, item, page, objective, answers, submitted=want_submit)
        result["verify"] = verify
        if want_submit:
            verified = verify.get("submitted")
            result["status"] = "submitted" if verified else "submitted_unverified"
            if verified:
                result["message"] = (f"已自动作答 {len(objective)} 道选择/填空题并提交成功"
                                     + (f"；仍有 {len(big)} 道大题未作答（留空提交）" if big else ""))
            else:
                result["message"] = "提交接口返回成功，但重新拉取作业列表未看到已提交状态，请稍后复查。"
            result["progress_line"] = (
                f"作业《{hw_meta['title']}》{'已提交' if verified else '已提交(待复查)'}：自动作答 {len(objective)} 题"
                + (f"，{len(big)} 道大题需手动完成" if big else ""))
        else:
            saved = verify.get("saved")
            result["status"] = "saved_draft" if saved else "saved_unverified"
            result["message"] = (
                (f"已自动作答 {len(objective)} 道选择/填空题并暂时保存；还有 {len(big)} 道大题需要你手动完成"
                 "（见 big_questions / big_questions_text），完成后请在作业页面提交。")
                if saved else
                (f"已自动作答 {len(objective)} 道选择/填空题并调用暂存接口，但复查页面未确认已保存；"
                 "请打开作业页确认。"))
            result["progress_line"] = (
                f"作业《{hw_meta['title']}》已暂存 {len(objective)} 道客观题答案"
                + (f"；还有 {len(big)} 道大题需手动完成" if big else "")
                + "（未提交）")
        return result
