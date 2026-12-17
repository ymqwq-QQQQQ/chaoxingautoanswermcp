"""HTML parsers for Chaoxing pages (pure functions, no network, no MCP)."""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

QTYPE_NAMES = {
    "0": "single_choice",
    "1": "multiple_choice",
    "2": "fill_blank",
    "3": "true_false",
    "4": "short_answer",
    "5": "term_explain",
    "6": "essay",
    "7": "calculation",
    "8": "other",
    "9": "other",
    "10": "cloze",
    "11": "reading",
    "15": "match",
    "16": "sort",
    "18": "other",
    "19": "other",
    "20": "other",
    "26": "writing",
}


def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(s or "")).strip()


def _url_param(url: str, name: str, default: str = "") -> str:
    try:
        return parse_qs(urlparse(url).query).get(name, [default])[0]
    except Exception:
        return default


# ----------------------------------------------------------------------
# courses list (POST /mooc2-ans/visit/courselistdata -> HTML)
# ----------------------------------------------------------------------
def parse_courses_html(html: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "lxml")
    courses: list[dict[str, Any]] = []
    for li in soup.select("div.course, li.course"):
        if not li.select_one(".course-name") and not li.select_one("input.courseId"):
            continue
        course_id = ""
        clazz_id = ""
        for inp in li.select("input.hidden, input[type=hidden]"):
            cls = " ".join(inp.get("class") or [])
            if "courseId" in cls or inp.get("name") == "courseId":
                course_id = inp.get("value", "")
            elif "clazzId" in cls or inp.get("name") == "clazzId":
                clazz_id = inp.get("value", "")
        info = li.get("info", "")
        cpi = (info.split("_")[1] if "_" in info else "") or ""
        link = li.select_one("a[href*='stucoursemiddle'], a[href*='studentcourse']")
        href = link.get("href", "") if link else ""
        if not course_id:
            course_id = _url_param(href, "courseid")
        if not clazz_id:
            clazz_id = _url_param(href, "clazzid")
        if not cpi:
            cpi = _url_param(href, "cpi")
        name_el = li.select_one(".course-name")
        title = (name_el.get("title") if name_el and name_el.get("title") else (name_el.get_text(" ", strip=True) if name_el else ""))
        ps = li.select(".course-info p")
        school, teacher, period, clazz_name = "", "", "", ""
        p_school = li.select_one(".course-info p.color2")
        p_teacher = li.select_one(".course-info p.color3")
        if p_school:
            school = clean_text(p_school.get("title") or p_school.get_text(" ", strip=True))
        if p_teacher:
            teacher = clean_text(p_teacher.get("title") or p_teacher.get_text(" ", strip=True))
        for p in ps:
            t = clean_text(p.get_text(" ", strip=True))
            if t.startswith("开课时间"):
                period = t.split("：", 1)[-1].strip()
            elif t.startswith("班级"):
                clazz_name = t.split("：", 1)[-1].strip()
        img = li.select_one(".course-cover img")
        ended = "课程已结束" in clean_text(li.get_text(" ", strip=True)) or ("not-open-tip" in str(li) and not img)
        courses.append({
            "course_id": course_id,
            "clazz_id": clazz_id,
            "cpi": cpi,
            "title": clean_text(title),
            "school": clean_text(school),
            "teacher": clean_text(teacher),
            "period": period,
            "class_name": clazz_name,
            "cover": img.get("src", "") if img else "",
            "ended": bool(ended),
            "url": href,
        })
    return courses


# ----------------------------------------------------------------------
# chapter list (GET /mooc2-ans/mycourse/studentcourse -> HTML)
# ----------------------------------------------------------------------
def parse_chapters_html(html: str) -> dict[str, Any]:
    total = done = 0
    m = re.search(r"已完成任务点:\s*<span[^>]*>\s*(\d+)\s*</span>\s*/\s*(\d+)", html)
    if m:
        done, total = int(m.group(1)), int(m.group(2))
    soup = BeautifulSoup(html, "lxml")
    chapters: list[dict[str, Any]] = []
    for item in soup.select(".chapter_item"):
        oc = item.get("onclick", "")
        km = re.search(r"toOld\(\s*['\"]?(\d+)['\"]?\s*,\s*['\"]?(\d+)['\"]?\s*,\s*['\"]?(\d+)['\"]?", oc)
        knowledge_id = km.group(2) if km else ""
        title = item.get("title") or ""
        name_el = item.select_one(".catalog_name")
        number = ""
        sbar = item.select_one(".catalog_sbar")
        if sbar:
            number = clean_text(sbar.get_text())
        name_text = clean_text(name_el.get_text(" ", strip=True)) if name_el else title
        if number and name_text.startswith(number):
            name_text = clean_text(name_text[len(number):])
        task_el = item.select_one(".catalog_task")
        job_total = 0
        jc = item.select_one("input.knowledgeJobCount")
        if jc and (jc.get("value") or "").isdigit():
            job_total = int(jc.get("value"))
        pending = 0
        completed = False
        if task_el:
            if task_el.select_one(".icon_yiwanc") or "已完成" in clean_text(task_el.get_text(" ", strip=True)):
                completed = True
            yi = task_el.select_one(".catalog_points_yi")
            if yi and clean_text(yi.get_text()).isdigit():
                pending = int(clean_text(yi.get_text()))
            tip = task_el.select_one(".bntHoverTips")
            if tip:
                tm = re.search(r"(\d+)\s*个待完成", clean_text(tip.get_text()))
                if tm:
                    pending = int(tm.group(1))
        chapters.append({
            "knowledge_id": knowledge_id,
            "number": number,
            "title": clean_text(name_text or title),
            "full_title": clean_text(f"{number} {name_text or title}"),
            "pending_task_points": pending,
            "job_total": job_total or (pending if pending else (1 if completed else 0)),
            "completed": completed and pending == 0,
            "has_task": task_el is not None,
        })
    return {"completed_task_points": done, "total_task_points": total, "chapters": chapters}


# ----------------------------------------------------------------------
# knowledge/cards page: mArg JSON with attachments
# ----------------------------------------------------------------------
def extract_marg(html: str) -> dict[str, Any] | None:
    """Return the first decodable ``mArg = {...}`` JSON object in ``html``."""
    dec = json.JSONDecoder()
    for m in re.finditer(r"mArg\s*=\s*(\{)", html):
        start = m.start(1)
        try:
            obj, _ = dec.raw_decode(html[start:])
        except ValueError:
            continue
        if isinstance(obj, dict) and "attachments" in obj:
            return obj
    return None


def parse_cards_attachments(html: str) -> dict[str, Any]:
    marg = extract_marg(html) or {}
    defaults = marg.get("defaults") or {}
    attachments: list[dict[str, Any]] = []
    for a in marg.get("attachments") or []:
        prop = a.get("property") or {}
        atype = a.get("type") or ""
        if atype == "workid" or prop.get("module") == "work":
            kind = "quiz"
            name = prop.get("title") or "章节测验"
        elif atype == "video" or prop.get("module") == "insertvideo":
            kind = "video"
            name = prop.get("name") or "视频"
        elif atype in ("document", "insertdoc", "insertdoc-online") or prop.get("module") in ("insertdoc", "insertdoc-online"):
            kind = "document"
            name = prop.get("name") or prop.get("title") or "文档"
        elif atype in ("read", "insertread"):
            kind = "read"
            name = prop.get("name") or prop.get("title") or "阅读"
        else:
            kind = atype or "unknown"
            name = prop.get("name") or prop.get("title") or kind
        passed = a.get("isPassed")
        pending_flag = a.get("job")
        if passed is None:
            passed = not bool(pending_flag) if kind == "quiz" else None
        attachments.append({
            "kind": kind,
            "type": atype,
            "jobid": a.get("jobid", ""),
            "job": bool(pending_flag),
            "is_passed": bool(passed) if passed is not None else False,
            "name": clean_text(name),
            "workid": prop.get("workid", ""),
            "worktype": prop.get("worktype", ""),
            "mid": a.get("mid") or prop.get("mid", ""),
            "enc": a.get("enc", ""),
            "objectid": a.get("objectId") or prop.get("objectid", ""),
        })
    return {
        "title": marg.get("knowledgename", ""),
        "attachments": attachments,
        "defaults": {
            "knowledgeid": defaults.get("knowledgeid", ""),
            "cpi": defaults.get("cpi", ""),
            "clazz_id": defaults.get("clazzId", ""),
            "course_id": defaults.get("courseid", ""),
            "ktoken": defaults.get("ktoken", ""),
            "ut": marg.get("ut", "s"),
        },
    }


# ----------------------------------------------------------------------
# work page (doHomeWorkNew after redirect -> HTML)
# ----------------------------------------------------------------------
def _question_type_name(qtype: str, label_text: str) -> str:
    m = re.search(r"【([^】]+)】", label_text)
    if m:
        return clean_text(m.group(1))
    return QTYPE_NAMES.get(str(qtype), "unknown")


def parse_work_page(html: str, base_url: str) -> dict[str, Any]:
    from urllib.parse import urljoin

    soup = BeautifulSoup(html, "lxml")
    status_text = clean_text(soup.select_one(".testTit_status").get_text(" ", strip=True)) if soup.select_one(".testTit_status") else ""
    title_el = soup.select_one(".ceyan_name h3")
    title = clean_text(title_el.get_text(" ", strip=True)) if title_el else ""
    meta_p = soup.select_one(".ceyan_name p")
    meta_text = clean_text(meta_p.get_text(" ", strip=True)) if meta_p else ""
    qcount = 0
    full_score = ""
    mc = re.search(r"题量[:：]\s*(\d+)", meta_text)
    if mc:
        qcount = int(mc.group(1))
    ms = re.search(r"满分[:：]\s*([\d.]+)", meta_text)
    if ms:
        full_score = ms.group(1)

    form = soup.select_one("form#form1") or soup.select_one("form[name=form1]")
    action = urljoin(base_url, form.get("action", "")) if form else ""
    hidden: dict[str, str] = {}
    if form:
        for inp in form.select("input[type=hidden]"):
            name = inp.get("name")
            if name:
                hidden[name] = inp.get("value", "") or ""

    questions: list[dict[str, Any]] = []
    for idx, div in enumerate(soup.select("div.singleQuesId"), 1):
        qid = (div.get("id") or "").replace("question", "")
        timu = div.select_one(".TiMu")
        qtype = (timu.get("data") if timu else None) or (div.get("data") or "")
        title_div = div.select_one(".Zy_TItle")
        type_span = title_div.select_one(".newZy_TItle") if title_div else None
        type_label = clean_text(type_span.get_text()) if type_span else ""
        stem = ""
        if title_div:
            if type_span:
                type_span.extract()
            stem = clean_text(title_div.get_text(" ", strip=True))
        stem_imgs = [img.get("src", "") for img in (div.select(".Zy_TItle img")) if img.get("src")]
        options: list[dict[str, Any]] = []
        for li in div.select("li[qid]"):
            span = li.select_one("span.num_option, span.num_option_dx, span[class*='num_option']")
            a = li.select_one("a")
            options.append({
                "label": clean_text(span.get_text()) if span else "",
                "value": (span.get("data") if span else "") or "",
                "text": clean_text(a.get_text(" ", strip=True)) if a else clean_text(li.get_text(" ", strip=True)),
                "images": [img.get("src", "") for img in li.select("img") if img.get("src")],
            })
        text_inputs = []
        for ta in div.select("textarea"):
            text_inputs.append({"tag": "textarea", "id": ta.get("id", ""), "name": ta.get("name", "")})
        blanks = 0
        for hi in div.select("input[type=hidden]"):
            if (hi.get("name") or "").startswith("tiankongsize"):
                try:
                    blanks = int(hi.get("value") or 0)
                except ValueError:
                    blanks = 0
        qtype_name = QTYPE_NAMES.get(str(qtype), "unknown")
        q = {
            "index": idx,
            "qid": qid,
            "qtype": str(qtype),
            "qtype_name": qtype_name,
            "type_label": type_label or _question_type_name(str(qtype), type_label),
            "stem": stem,
            "stem_images": stem_imgs,
            "options": options,
            "blanks": blanks or (1 if str(qtype) == "2" else 0),
            "answer_field": f"answer{qid}",
            "answer_type_field": f"answertype{qid}",
            "answer_type_value": hidden.get(f"answertype{qid}", str(qtype)),
            "text_inputs": text_inputs,
        }
        if not options and str(qtype) not in ("0", "1", "3"):
            q["text_answer"] = True
        questions.append(q)

    answer_wqbid = hidden.get("answerwqbid") or "".join(f"{q['qid']}," for q in questions)
    return {
        "title": title,
        "status_text": status_text,
        "completed": "已完成" in status_text,
        "question_count": qcount or len(questions),
        "full_score": full_score,
        "action_url": action,
        "hidden_fields": hidden,
        "questions": questions,
        "answer_wqbid": answer_wqbid,
        "meta_text": meta_text,
    }
