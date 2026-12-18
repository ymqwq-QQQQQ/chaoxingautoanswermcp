"""Chaoxing client: transport-free business logic (no MCP imports).

Owns everything that touches the network or the LLM:
* login / cookie reuse and re-login
* course list + task-point progress
* chapter list, card attachments (task points)
* work (章节测验) page fetch, font decoding, question extraction
* LLM solving (OpenAI-compatible provider), answer filling, submission and verification
* one-task-point advancement and background multi-task jobs
"""

from __future__ import annotations

import copy
import difflib
import json
import logging
import re
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from auth import AuthError, SessionManager
from config import Settings, load_settings
from font_decoder import FontDecoder
from homework import HomeworkService
from parser import (clean_text, extract_marg, parse_cards_attachments, parse_chapters_html,
                    parse_courses_html, parse_work_page)
from solver import LLMSolver, SolverError

log = logging.getLogger("chaoxing-mcp.client")

MOOC2 = "https://mooc2-ans.chaoxing.com"
MOOC1 = "https://mooc1.chaoxing.com"
MOOC_ANS = f"{MOOC1}/mooc-ans"


class ChaoxingError(RuntimeError):
    pass


class CourseNotFoundError(ChaoxingError):
    def __init__(self, query: str, candidates: list[str]):
        self.query = query
        self.candidates = candidates
        hint = "；".join(candidates[:10])
        super().__init__(f"未找到匹配的课程：{query!r}。可选课程：{hint}")


def normalize_title(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"[()（）\[\]【】《》<>·\-_—~～,，.。:：;；'\"“”‘’]", "", s)
    for w in ("必修", "选修", "课程"):
        pass
    return s


class ChaoxingClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or load_settings()
        self.sm = SessionManager(self.settings)
        self.decoder = FontDecoder(self.settings.font_ref_candidates, self.settings.data_dir,
                                   enabled=self.settings.decode_fonts)
        self.solver = LLMSolver(
            api_key=self.settings.llm_api_key,
            base_url=self.settings.llm_base_url,
            model=self.settings.llm_model,
            timeout=self.settings.llm_timeout,
            max_tokens=self.settings.llm_max_tokens,
        )
        # 作业 (course-level homework) tools live in homework.py, attached here
        self.homework = HomeworkService(self)
        self._courses: list[dict[str, Any]] = []
        self._courses_at: float = 0.0
        self._chapter_cache: dict[str, dict[str, Any]] = {}
        self._utenc: dict[str, str] = {}
        self._cards_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._quiz_probe: dict[tuple[str, str], int] = {}
        self._lock = threading.RLock()
        self._jobs: dict[str, "AdvanceJob"] = {}

    # ==================================================================
    # HTTP helpers
    # ==================================================================
    def ensure_auth(self, force: bool = False) -> str:
        try:
            return self.sm.ensure_auth(force_login=force)
        except AuthError as exc:
            raise ChaoxingError(str(exc)) from exc

    def _request(self, method: str, url: str, *, headers: dict[str, str] | None = None,
                 retry_auth: bool = True, **kwargs) -> httpx.Response:
        self.ensure_auth()
        last_exc: Exception | None = None
        for attempt in range(self.settings.max_retries + 1):
            self.sm.pace()
            try:
                r = self.sm.client.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.settings.max_retries:
                    time.sleep(1.2 * (attempt + 1))
                    continue
                raise ChaoxingError(f"网络请求失败: {url.split('?')[0]} ({exc})") from exc
            if r.status_code in (429, 500, 502, 503, 504) and attempt < self.settings.max_retries:
                time.sleep(1.2 * (attempt + 1))
                continue
            if "passport2.chaoxing.com/login" in str(r.url) and retry_auth:
                log.info("session expired, re-login")
                self.ensure_auth(force=True)
                return self._request(method, url, headers=headers, retry_auth=False, **kwargs)
            return r
        raise ChaoxingError(f"请求失败: {last_exc}")

    def auth_status(self) -> dict[str, Any]:
        ok = True
        source = self.sm.auth_source
        err = ""
        try:
            source = self.ensure_auth()
        except ChaoxingError as exc:
            ok, err = False, str(exc)
        return {
            "logged_in": ok,
            "source": source or self.sm.auth_source,
            "username": self.settings.username,
            "cookie_file": str(self.settings.cookie_file),
            "error": err,
        }

    # ==================================================================
    # courses & progress
    # ==================================================================
    def get_courses(self, refresh: bool = True) -> dict[str, Any]:
        with self._lock:
            if not refresh and self._courses and (time.time() - self._courses_at) < 120:
                courses = copy.deepcopy(self._courses)
            else:
                r = self._request(
                    "POST", f"{MOOC2}/mooc2-ans/visit/courselistdata",
                    data={"courseType": "1", "courseFolderId": "0", "query": "", "pageHeader": "",
                          "single": "0", "superstarClass": "0", "isFirefly": "0",
                          "courseLevelLabelId": "0", "fid": "", "from": ""},
                    headers={"Referer": f"{MOOC2}/visit/interaction"},
                )
                courses = parse_courses_html(r.text)
                # task point progress
                pairs = list(dict.fromkeys(
                    f"{c['clazz_id']}_{c['cpi']}" for c in courses if c.get("clazz_id") and c.get("cpi")
                ))
                progress: dict[str, dict[str, Any]] = {}
                for i in range(0, len(pairs), 20):
                    chunk = pairs[i:i + 20]
                    try:
                        jr = self._request(
                            "GET", f"{MOOC2}/mooc2-ans/mycourse/stu-job-info",
                            params={"clazzPersonStr": ",".join(chunk)},
                            headers={"Referer": f"{MOOC2}/visit/interaction"},
                        )
                        jd = jr.json()
                        for item in jd.get("jobArray") or []:
                            progress[str(item.get("clazzId"))] = item
                    except Exception as exc:
                        log.warning("progress fetch failed: %s", exc)
                for c in courses:
                    p = progress.get(str(c["clazz_id"])) or {}
                    done = p.get("jobFinishCount")
                    total = p.get("jobCount")
                    c["task_done"] = done
                    c["task_total"] = total
                    c["progress_percent"] = p.get("jobRate")
                    if done is None and total is None:
                        c["progress_known"] = False
                    else:
                        c["progress_known"] = True
                        c["finished"] = (total or 0) > 0 and (done or 0) >= (total or 0)
                self._courses = courses
                self._courses_at = time.time()

        unfinished = [c for c in courses if not c.get("ended") and c.get("task_total") and not c.get("finished")]
        return {
            "total_courses": len(courses),
            "total_tasks": sum(c["task_total"] or 0 for c in courses),
            "total_done": sum(c["task_done"] or 0 for c in courses),
            "unfinished_count": len(unfinished),
            "courses": courses,
        }

    def resolve_course(self, query: str) -> dict[str, Any]:
        data = self.get_courses(refresh=False)
        courses = data["courses"]
        q = normalize_title(query)
        scored: list[tuple[float, dict[str, Any]]] = []
        for c in courses:
            t = normalize_title(c["title"])
            if not q:
                continue
            score = 0.0
            if q == t:
                score = 100.0
            elif q in t:
                score = 80.0 + len(q) / max(len(t), 1)
            elif t and t in q:
                score = 60.0 + len(t) / max(len(q), 1)
            else:
                ratio = difflib.SequenceMatcher(None, q, t).ratio()
                # also try ignoring leading "(必修)" markers
                if ratio >= 0.6:
                    score = ratio * 50.0
            if score > 0:
                scored.append((score, c))
        if not scored:
            raise CourseNotFoundError(query, [c["title"] for c in courses if not c.get("ended")][:30])
        scored.sort(key=lambda x: -x[0])
        best = scored[0][1]
        if scored[0][0] < 50:
            raise CourseNotFoundError(query, [c["title"] for _s, c in scored[:10]])
        result = copy.deepcopy(best)
        result["match_score"] = round(scored[0][0], 1)
        return result

    # ==================================================================
    # chapters & task points
    # ==================================================================
    def get_course_chapters(self, course: dict[str, Any], refresh: bool = False) -> dict[str, Any]:
        cid = str(course["course_id"])
        with self._lock:
            cached = self._chapter_cache.get(cid)
            if cached and not refresh and (time.time() - cached["_at"]) < 60:
                return cached
        # follow stucoursemiddle redirect to obtain the current enc
        r = self._request(
            "GET", f"{MOOC1}/visit/stucoursemiddle",
            params={"courseid": cid, "clazzid": course["clazz_id"], "cpi": course["cpi"], "ismooc2": "1"},
            headers={"Referer": "https://i.chaoxing.com/"},
        )
        enc = ""
        q = urlparse(str(r.url)).query
        for part in q.split("&"):
            if part.startswith("enc="):
                enc = part.split("=", 1)[1]
                break
        if not enc:
            import re
            m = re.search(r'name="enc"[^>]*value="([^"]+)"', r.text)
            enc = m.group(1) if m else ""
        r2 = self._request(
            "GET", f"{MOOC2}/mooc2-ans/mycourse/studentcourse",
            params={"courseid": cid, "clazzid": course["clazz_id"], "cpi": course["cpi"],
                    "enc": enc, "ut": "s"},
            headers={"Referer": str(r.url)},
        )
        parsed = parse_chapters_html(r2.text)
        import re
        m = re.search(r'var\s+enc\s*=\s*"([^"]+)"', r2.text)
        study_enc = m.group(1) if m else enc
        m2 = re.search(r'var\s+utEnc\s*=\s*"([^"]+)"', r2.text)
        if m2:
            self._utenc[cid] = m2.group(1)
        out = {
            **parsed,
            "course_id": cid,
            "clazz_id": course["clazz_id"],
            "cpi": course["cpi"],
            "title": course["title"],
            "mid_enc": enc,
            "study_enc": study_enc,
            "study_url": (f"{MOOC1}/mycourse/studentstudy?chapterId={{kid}}&courseId={cid}"
                          f"&clazzid={course['clazz_id']}&cpi={course['cpi']}&enc={study_enc}&mooc2=1"),
            "_at": time.time(),
        }
        with self._lock:
            self._chapter_cache[cid] = out
            self._courses_at = 0  # progress changed -> refresh courses next time
        return out

    def _study_page(self, course: dict[str, Any], chapter: dict[str, Any]) -> tuple[str, str]:
        """Fetch the studentstudy page for a chapter (sets utEnc). Returns (html, url)."""
        cid = str(course["course_id"])
        detail = self.get_course_chapters(course)
        url = detail["study_url"].format(kid=chapter["knowledge_id"])
        r = self._request("GET", url, headers={"Referer": f"{MOOC2}/"})
        m = __import__("re").search(r'var\s+utEnc\s*=\s*"([^"]+)"', r.text)
        if m:
            self._utenc[cid] = m.group(1)
        return r.text, str(r.url)

    def get_chapter_attachments(self, course: dict[str, Any], chapter: dict[str, Any],
                                refresh: bool = False) -> dict[str, Any]:
        cid = str(course["course_id"])
        kid = chapter["knowledge_id"]
        key = (cid, kid)
        with self._lock:
            cached = self._cards_cache.get(key)
            if cached and not refresh:
                return cached
        detail = self.get_course_chapters(course)
        study_url = detail["study_url"].format(kid=kid)
        if not self._utenc.get(cid):
            study_html, study_url = self._study_page(course, chapter)
        # utEnc lives in the study page; fetch utEnc if not yet captured
        attachments: list[dict[str, Any]] = []
        defaults: dict[str, Any] = {}
        title = chapter.get("title", "")
        seen_sig = None
        for num in range(0, 10):
            r = self._request(
                "GET", f"{MOOC_ANS}/knowledge/cards",
                params={"clazzid": course["clazz_id"], "courseid": cid, "knowledgeid": kid,
                        "num": str(num), "ut": "s", "cpi": course["cpi"], "v": "2025-0424-1038-4",
                        "mooc2": "1", "isMicroCourse": "false", "editorPreview": "0"},
                headers={"Referer": study_url},
            )
            marg = extract_marg(r.text)
            if not marg:
                break
            parsed = parse_cards_attachments(r.text)
            atts = parsed["attachments"]
            if not atts:
                break
            sig = json.dumps([a["jobid"] for a in atts])
            if sig == seen_sig:
                break
            seen_sig = sig
            defaults = defaults or parsed["defaults"]
            title = title or parsed["title"]
            for a in atts:
                a["card_num"] = num
                attachments.append(a)
        out = {
            "course_id": cid,
            "knowledge_id": kid,
            "chapter_title": title or chapter.get("title", ""),
            "chapter_number": chapter.get("number", ""),
            "attachments": attachments,
            "defaults": defaults,
            "study_url": study_url,
            "ut_enc": self._utenc.get(cid, ""),
        }
        with self._lock:
            self._cards_cache[key] = out
            self._quiz_probe[key] = sum(1 for a in attachments if self._solvable(a) and self._is_pending(a))
        return out

    @staticmethod
    def _is_pending(a: dict[str, Any]) -> bool:
        if a["kind"] == "quiz":
            return bool(a.get("job")) or not a.get("is_passed")
        if a["is_passed"]:
            return False
        return True

    @staticmethod
    def _solvable(a: dict[str, Any]) -> bool:
        return a["kind"] == "quiz" and bool(a.get("workid"))

    def _invalidate_chapter(self, cid: str, kid: str) -> None:
        with self._lock:
            self._cards_cache.pop((cid, kid), None)
            self._quiz_probe.pop((cid, kid), None)

    def _probe_chapter_quizzes(self, course: dict[str, Any], chapter: dict[str, Any]) -> int:
        """Lightweight probe: how many pending quiz task points does this chapter have?

        Fetches the quiz card (num=1) first; falls back to num=0 / num=2 only when
        needed.  Cached in ``_quiz_probe`` until the chapter is invalidated.
        """
        cid = str(course["course_id"])
        kid = chapter["knowledge_id"]
        key = (cid, kid)
        with self._lock:
            if key in self._cards_cache:
                return sum(1 for a in self._cards_cache[key]["attachments"]
                           if self._solvable(a) and self._is_pending(a))
            if key in self._quiz_probe:
                return self._quiz_probe[key]
        detail = self.get_course_chapters(course)
        study_url = detail["study_url"].format(kid=kid)
        if not self._utenc.get(cid):
            _h, study_url = self._study_page(course, chapter)

        def fetch(num: int) -> list[dict[str, Any]]:
            r = self._request(
                "GET", f"{MOOC_ANS}/knowledge/cards",
                params={"clazzid": course["clazz_id"], "courseid": cid, "knowledgeid": kid,
                        "num": str(num), "ut": "s", "cpi": course["cpi"], "v": "2025-0424-1038-4",
                        "mooc2": "1", "isMicroCourse": "false", "editorPreview": "0"},
                headers={"Referer": study_url},
            )
            if not extract_marg(r.text):
                return []
            return parse_cards_attachments(r.text)["attachments"]

        def count_quiz(atts: list[dict[str, Any]]) -> int:
            return sum(1 for a in atts if self._solvable(a) and self._is_pending(a))

        atts1 = fetch(1)
        n = count_quiz(atts1)
        if n == 0 and (not atts1 or not any(self._solvable(a) for a in atts1)):
            # quiz might be the first card, or a third card
            n += count_quiz(fetch(0))
            if n == 0 and atts1:
                n += count_quiz(fetch(2))
        with self._lock:
            self._quiz_probe[key] = n
        return n

    def _pending_tasks_for_chapter(self, course: dict[str, Any], chapter: dict[str, Any],
                                   refresh: bool = False) -> list[dict[str, Any]]:
        att = self.get_chapter_attachments(course, chapter, refresh=refresh)
        tasks = []
        for a in att["attachments"]:
            if not self._is_pending(a):
                continue
            tasks.append({
                "course_id": str(course["course_id"]),
                "course_title": course["title"],
                "chapter_knowledge_id": chapter["knowledge_id"],
                "chapter_number": chapter.get("number", ""),
                "chapter_title": chapter.get("title", ""),
                "card_num": a.get("card_num", 0),
                "kind": a["kind"],
                "name": a["name"] or f"{chapter.get('number', '')} {chapter.get('title', '')}".strip(),
                "solvable": self._solvable(a),
                "workid": a.get("workid", ""),
                "jobid": a.get("jobid", ""),
                "mid": a.get("mid", ""),
                "enc": a.get("enc", ""),
                "worktype": a.get("worktype", ""),
            })
        return tasks

    def list_task_points(self, course_title: str, include_videos: bool = True,
                         only_pending: bool = True, max_chapters: int = 30) -> dict[str, Any]:
        course = self.resolve_course(course_title)
        detail = self.get_course_chapters(course, refresh=True)
        chapters = detail["chapters"]
        if only_pending:
            chapters = [c for c in chapters if c["has_task"] and (c["pending_task_points"] > 0 or not c["completed"])]
        scanned = chapters[:max_chapters]
        tasks: list[dict[str, Any]] = []
        for ch in scanned:
            try:
                got = self._pending_tasks_for_chapter(course, ch)
            except ChaoxingError as exc:
                tasks.append({"chapter_number": ch.get("number"), "chapter_title": ch.get("title"),
                              "kind": "error", "solvable": False, "name": f"读取失败: {exc}"})
                continue
            if not include_videos:
                got = [t for t in got if t["kind"] == "quiz"]
            tasks.extend(got)
        solvable = [t for t in tasks if t.get("solvable")]
        for i, t in enumerate(solvable, 1):
            t["index"] = i
        return {
            "course": {k: course.get(k) for k in ("course_id", "clazz_id", "cpi", "title", "teacher", "school")},
            "course_progress": {
                "completed_task_points": detail["completed_task_points"],
                "total_task_points": detail["total_task_points"],
                "percent": round(100.0 * detail["completed_task_points"] / max(1, detail["total_task_points"]), 1),
            },
            "chapters_scanned": len(scanned),
            "chapters_total": len(detail["chapters"]),
            "truncated": len(chapters) > len(scanned),
            "pending_solvable_count": len(solvable),
            "pending_unsupported_count": len([t for t in tasks if not t.get("solvable")]),
            "tasks": tasks,
        }

    # ==================================================================
    # work (quiz) page
    # ==================================================================
    def get_work(self, course: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        cid = str(course["course_id"])
        detail = self.get_course_chapters(course)
        chapter = next((c for c in detail["chapters"] if c["knowledge_id"] == task["chapter_knowledge_id"]), None)
        if chapter is None:
            raise ChaoxingError("章节已不在课程目录中")
        att = self.get_chapter_attachments(course, chapter)
        defaults = att.get("defaults") or {}
        ktoken = defaults.get("ktoken", "")
        utenc = att.get("ut_enc") or self._utenc.get(cid, "")
        if not utenc:
            self._study_page(course, chapter)
            utenc = self._utenc.get(cid, "")
        work_id_raw = task["workid"]
        if task.get("jobid", "").startswith("work-") and len(task["jobid"]) > 5:
            # jobid is "work-<workid>"; school-scoped ids are "schoolid-workid"
            pass
        params = {
            "api": "1", "workId": work_id_raw, "jobid": task.get("jobid", ""),
            "originJobId": task.get("jobid", ""), "needRedirect": "true", "skipHeader": "true",
            "knowledgeid": task["chapter_knowledge_id"], "ktoken": ktoken, "cpi": course["cpi"],
            "ut": "s", "clazzId": course["clazz_id"],
            "type": "b" if task.get("worktype") == "workB" else "",
            "enc": task.get("enc", ""), "utenc": utenc, "mooc2": "1", "courseid": cid,
        }
        r = self._request(
            "GET", f"{MOOC_ANS}/api/work", params=params,
            headers={"Referer": f"{MOOC1}/ananas/modules/work/index.html?v=2026-1204-2000&castscreen=0"},
        )
        html = r.text
        final_url = str(r.url)
        if "doHomeWorkNew" not in final_url or "form1" not in html:
            if "3004" in html or "没有此页面访问权限" in html:
                raise ChaoxingError("打开章节测验被拒（错误码 3004，可能是会话/参数失效），请重新登录后重试")
            if "无效的用户" in html:
                raise ChaoxingError("打开章节测验失败：无效的用户（Cookie 或 utenc 失效），请重新登录后重试")
            raise ChaoxingError(f"章节测验页面返回异常（HTTP {r.status_code}），无法解析题目")
        decoded, was_decoded = self.decoder.decode_html(html)
        work = parse_work_page(decoded, final_url)
        from urllib.parse import parse_qs
        qs = parse_qs(urlparse(final_url).query)
        work["resolved_work_id"] = (qs.get("workId") or [""])[0]
        work["work_answer_id"] = (qs.get("workAnswerId") or [""])[0]
        work["page_url"] = final_url
        work["font_decoded"] = was_decoded
        work["task"] = task
        work["course_id"] = cid
        # strip answer-related hidden fields from the public description
        return work

    # ==================================================================
    # solving & submitting
    # ==================================================================
    def solve_work(self, work: dict[str, Any]) -> dict[str, Any]:
        return self.solver.solve(work["questions"], work.get("title", ""))

    def submit_work(self, work: dict[str, Any], answers: dict[str, dict[str, Any]]) -> dict[str, Any]:
        questions = work["questions"]
        missing = [q["qid"] for q in questions if not str((answers.get(q["qid"]) or {}).get("value", "")).strip()]
        if missing:
            return {"submitted": False, "status": "unanswered",
                    "message": f"还有 {len(missing)} 道题没有有效答案，未提交", "missing_qids": missing}
        if not work.get("action_url"):
            return {"submitted": False, "status": "error", "message": "未找到提交表单 action"}
        # validate step (mimics front-end btnBlueSubmit -> /work/validate)
        validate_enc = ""
        try:
            v = self._request(
                "GET", f"{MOOC_ANS}/work/validate",
                params={"classId": work["hidden_fields"].get("classId", ""),
                        "courseId": work["hidden_fields"].get("courseId", ""),
                        "knowledgeId": work["hidden_fields"].get("knowledgeid", ""),
                        "cpi": work["hidden_fields"].get("cpi", "")},
                headers={"Referer": work.get("page_url", ""), "X-Requested-With": "XMLHttpRequest"},
            )
            vj = v.json()
            if vj.get("status") == 1:
                return {"submitted": False, "status": "auth_error", "message": "账号状态异常，需重新登录"}
            validate_enc = vj.get("enc", "") or ""
        except Exception as exc:
            log.warning("work/validate failed: %s", exc)
        data = dict(work["hidden_fields"])
        if "answerwqbid" in data and not data.get("answerwqbid"):
            data.pop("answerwqbid", None)
        for q in questions:
            qid = q["qid"]
            value = str(answers[qid]["value"])
            data[f"answer{qid}"] = value
            data.setdefault(f"answertype{qid}", q.get("answer_type_value", q.get("qtype", "0")))
            qtype = str(q.get("qtype", "0"))
            if qtype == "2":
                # fill-in-the-blank: UEditor textareas are named answerEditor<qid><n>
                parts = [s.strip() for s in value.split("||")] if "||" in value else [value.strip()]
                blanks = int(q.get("blanks") or 1)
                if len(parts) == 1 and blanks > 1:
                    parts = parts * blanks
                for i in range(1, blanks + 1):
                    part = parts[i - 1] if i - 1 < len(parts) else ""
                    data[f"answerEditor{qid}{i}"] = part
            else:
                # text answers: keep any textarea/editor field named answer<qid> in sync
                for ti in q.get("text_inputs") or []:
                    name = ti.get("name") or ti.get("id") or ""
                    if name:
                        data[name] = value
        data["answerwqbid"] = work.get("answer_wqbid") or "".join(f"{q['qid']}," for q in questions)
        data["pyFlag"] = ""
        if validate_enc:
            data["enc"] = validate_enc
        sep = "&" if "?" in work["action_url"] else "?"
        post_url = work["action_url"] + sep + "ua=pc&formType=post&saveStatus=1&version=1"
        r = self._request(
            "POST", post_url, data=data,
            headers={"Referer": work.get("page_url", ""), "X-Requested-With": "XMLHttpRequest",
                     "Origin": MOOC1},
        )
        try:
            resp = r.json()
        except ValueError:
            return {"submitted": False, "status": "error",
                    "message": f"提交接口返回非 JSON（HTTP {r.status_code}）: {r.text[:200]}"}
        ok = bool(resp.get("status"))
        out = {
            "submitted": ok,
            "status": "submitted" if ok else "rejected",
            "response": {k: resp.get(k) for k in ("status", "msg", "stuStatus") if k in resp},
            "message": "提交成功" if ok else f"提交被拒绝：{resp.get('msg') or resp}",
        }
        if resp.get("stuStatus") == 5:
            out["message"] = "提交成功（系统提示核实信息）"
        return out

    # ==================================================================
    # single task point pipeline
    # ==================================================================
    def _find_first_task(self, course: dict[str, Any], *, task_index: int | None = None,
                         chapter: str | None = None, refresh: bool = True) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        """Scan pending chapters and return (chapter, task, all_pending_solvable_seen_so_far)."""
        detail = self.get_course_chapters(course, refresh=refresh)
        chapters = detail["chapters"]
        if chapter:
            cn = normalize_title(chapter)
            matched = [c for c in chapters if cn and (cn in normalize_title(c["full_title"]) or cn == c["knowledge_id"])]
            if not matched:
                raise ChaoxingError(f"未找到章节：{chapter}")
            target_chapter = matched[0]
            tasks = [t for t in self._pending_tasks_for_chapter(course, target_chapter) if t["solvable"]]
            if not tasks:
                raise ChaoxingError(f"章节「{target_chapter['full_title']}」没有待完成的测验任务点")
            tasks[0]["index"] = 1
            return target_chapter, tasks[0], tasks
        seen: list[dict[str, Any]] = []
        for ch in chapters:
            if not ch["has_task"]:
                continue
            if ch["pending_task_points"] <= 0 and ch["completed"]:
                continue
            if self._probe_chapter_quizzes(course, ch) == 0:
                continue
            tasks = [t for t in self._pending_tasks_for_chapter(course, ch) if t["solvable"]]
            for t in tasks:
                t["index"] = len(seen) + 1
                seen.append(t)
            if task_index and len(seen) >= task_index:
                t = seen[task_index - 1]
                return ch, t, seen
            if not task_index and tasks:
                return ch, tasks[0], seen
        raise ChaoxingError("课程中已没有待完成的可做题任务点（章节测验）")

    def run_task_point(self, course: dict[str, Any], task: dict[str, Any],
                       auto_submit: bool = True, dry_run: bool = False) -> dict[str, Any]:
        t0 = time.time()
        detail_before = self.get_course_chapters(course, refresh=True)
        progress_before = {
            "completed_task_points": detail_before["completed_task_points"],
            "total_task_points": detail_before["total_task_points"],
        }
        result: dict[str, Any] = {
            "course_title": course["title"],
            "task": {"chapter_number": task.get("chapter_number"), "chapter_title": task.get("chapter_title"),
                     "name": task.get("name"), "kind": task.get("kind")},
            "status": "error",
        }
        try:
            work = self.get_work(course, task)
            result["work"] = {"title": work["title"], "question_count": work["question_count"],
                              "full_score": work["full_score"], "status_text": work["status_text"],
                              "font_decoded": work["font_decoded"]}
            result["questions"] = work["questions"]
            if work["completed"]:
                result["status"] = "already_done"
                result["message"] = "该任务点已完成，无需作答"
                    # refresh caches
                self._cards_cache.pop((str(course["course_id"]), task["chapter_knowledge_id"]), None)
            else:
                solved = self.solve_work(work)
                answers = solved["answers"]
                result["answers"] = answers
                result["answer_images"] = solved.get("images", [])
                valid = all(str(v.get("value", "")).strip() for v in answers.values())
                result["all_answered"] = valid
                if dry_run or not auto_submit:
                    result["status"] = "solved" if valid else "solve_incomplete"
                    result["message"] = "已解题但未提交（dry_run / auto_submit=false）"
                elif not valid:
                    result["status"] = "solve_incomplete"
                    result["message"] = "部分题目未能得到可识别答案，未提交"
                else:
                    sub = self.submit_work(work, answers)
                    result["submit"] = sub
                    if not sub.get("submitted"):
                        result["status"] = "submit_failed"
                        result["message"] = sub.get("message", "提交失败")
                    else:
                        # verify by reloading cards & chapter list
                        self._invalidate_chapter(str(course["course_id"]), task["chapter_knowledge_id"])
                        pending_after = self._pending_tasks_for_chapter(course, {
                            "knowledge_id": task["chapter_knowledge_id"],
                            "title": task.get("chapter_title", ""),
                            "number": task.get("chapter_number", ""),
                        }, refresh=True)
                        still = [t for t in pending_after if t.get("workid") == task.get("workid")]
                        result["verify"] = {"task_point_passed": not still,
                                            "remaining_pending_in_chapter": len(pending_after)}
                        result["status"] = "submitted" if not still else "submitted_unverified"
                        result["message"] = ("提交成功并已验证任务点完成" if not still
                                             else "提交接口返回成功，但任务点仍显示未完成，请稍后复查")
        except (ChaoxingError, SolverError) as exc:
            result["status"] = "error"
            result["message"] = str(exc)
        except Exception as exc:  # noqa: BLE001
            log.exception("run_task_point unexpected error")
            result["status"] = "error"
            result["message"] = f"未预期错误: {exc}"
        # fresh progress
        try:
            after = self.get_course_chapters(course, refresh=True)
            done, total = after["completed_task_points"], after["total_task_points"]
        except Exception:
            done, total = progress_before["completed_task_points"], progress_before["total_task_points"]
        result["progress"] = {
            "completed_task_points": done,
            "total_task_points": total,
            "percent": round(100.0 * done / max(1, total), 1),
            "delta": done - progress_before["completed_task_points"],
        }
        result["elapsed_seconds"] = round(time.time() - t0, 1)
        return result

    def advance_one(self, course_title: str, *, task_index: int | None = None,
                    chapter: str | None = None, auto_submit: bool = True,
                    dry_run: bool = False) -> dict[str, Any]:
        """Process exactly ONE pending solvable task point and report progress."""
        course = self.resolve_course(course_title)
        try:
            # probe/count first so _find_first_task and remaining count share the cache
            total_pending = self._count_pending_solvable(course)
            ch, task, seen_so_far = self._find_first_task(course, task_index=task_index, chapter=chapter)
        except ChaoxingError as exc:
            detail = self.get_course_chapters(course, refresh=True)
            return {"status": "no_task", "course_title": course["title"], "message": str(exc),
                    "progress": {"completed_task_points": detail["completed_task_points"],
                                 "total_task_points": detail["total_task_points"]},
                    "remaining_pending_solvable": 0}
        result = self.run_task_point(course, task, auto_submit=auto_submit, dry_run=dry_run)
        remaining = self._count_pending_solvable(course)
        idx = task.get("index", 1)
        result["task_index"] = idx
        result["task_total"] = max(total_pending, idx)
        result["remaining_pending_solvable"] = remaining
        status_cn = {
            "submitted": "已提交并验证通过",
            "submitted_unverified": "已提交但待复查",
            "already_done": "已完成（跳过）",
            "solved": "已解答但未提交",
            "solve_incomplete": "解答不完整，未提交",
            "submit_failed": "提交失败",
            "error": "执行失败",
        }.get(result["status"], result["status"])
        result["progress_line"] = (
            f"已完成第 {idx}/{result['task_total']} 个任务点：「{task.get('chapter_number', '')} {task.get('chapter_title', '')}」"
            f"— {result.get('message') or status_cn}；课程任务点进度 "
            f"{result['progress']['completed_task_points']}/{result['progress']['total_task_points']}；"
            f"剩余未完成可做题任务点 {remaining} 个"
        )
        return result

    def _count_pending_solvable(self, course: dict[str, Any]) -> int:
        """Count pending solvable (quiz) task points across the course.

        Chapters whose cards are already cached are answered from cache; the
        rest are fetched with a small thread pool (throttled by SessionManager).
        """
        detail = self.get_course_chapters(course, refresh=False)
        pending_chapters = [ch for ch in detail["chapters"]
                            if ch["has_task"] and not (ch["completed"] and ch["pending_task_points"] == 0)]
        count = 0
        todo = []
        for ch in pending_chapters:
            cached = self._cards_cache.get((str(course["course_id"]), ch["knowledge_id"]))
            if cached is not None:
                count += sum(1 for a in cached["attachments"] if self._solvable(a) and self._is_pending(a))
            elif self._quiz_probe.get((str(course["course_id"]), ch["knowledge_id"])) is not None:
                count += self._quiz_probe[(str(course["course_id"]), ch["knowledge_id"])]
            else:
                todo.append(ch)
        if not todo:
            return count

        def one(ch: dict[str, Any]) -> int:
            try:
                return self._probe_chapter_quizzes(course, ch)
            except ChaoxingError:
                return 0

        with ThreadPoolExecutor(max_workers=4) as pool:
            for n in pool.map(one, todo):
                count += n
        return count

    # ==================================================================
    # background jobs (one task point at a time)
    # ==================================================================
    def start_job(self, course_title: str, *, limit: int | None = None,
                  auto_submit: bool = True, dry_run: bool = False) -> dict[str, Any]:
        course = self.resolve_course(course_title)
        job = AdvanceJob(self, course, limit=limit, auto_submit=auto_submit, dry_run=dry_run)
        with self._lock:
            self._jobs[job.job_id] = job
        job.start()
        return job.snapshot()

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
        if job:
            return job.snapshot()
        # fall back to persisted state (survives server restart for status viewing)
        path = self.settings.state_dir / f"{job_id}.json"
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
        raise ChaoxingError(f"未找到任务 {job_id}")

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [j.summary() for j in self._jobs.values()]

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
        if not job:
            raise ChaoxingError(f"未找到任务 {job_id}")
        job.cancel()
        return job.snapshot()


@dataclass
class AdvanceJob:
    client: ChaoxingClient
    course: dict[str, Any]
    limit: int | None = None
    auto_submit: bool = True
    dry_run: bool = False
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "queued"          # queued|running|completed|failed|cancelled
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    total_planned: int = 0
    completed_count: int = 0
    failed_count: int = 0
    remaining_pending_solvable: int | None = None
    course_progress: dict[str, Any] = field(default_factory=dict)
    current_task: dict[str, Any] | None = None
    progress_line: str = ""
    results: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    _thread: threading.Thread | None = field(default=None, repr=False)
    _lock: Any = field(default_factory=threading.RLock, repr=False)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "job_id": self.job_id,
                "course_title": self.course["title"],
                "status": self.status,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "auto_submit": self.auto_submit,
                "dry_run": self.dry_run,
                "limit": self.limit,
                "total_planned": self.total_planned,
                "completed_count": self.completed_count,
                "failed_count": self.failed_count,
                "remaining_pending_solvable": self.remaining_pending_solvable,
                "course_progress": self.course_progress,
                "current_task": self.current_task,
                "progress_line": self.progress_line,
                "error": self.error,
                "results": [
                    {k: r.get(k) for k in ("status", "task", "message", "task_index", "task_total",
                                            "progress_line", "progress", "submit", "verify", "elapsed_seconds")
                     if k in r}
                    for r in self.results
                ],
            }

    def summary(self) -> dict[str, Any]:
        s = self.snapshot()
        s.pop("results", None)
        return s

    def _persist(self) -> None:
        try:
            self.client.settings.state_dir.mkdir(parents=True, exist_ok=True)
            path = self.client.settings.state_dir / f"{self.job_id}.json"
            path.write_text(json.dumps(self.snapshot(), ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as exc:
            log.warning("job persist failed: %s", exc)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"cx-job-{self.job_id}", daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()
        with self._lock:
            if self.status in ("queued", "running"):
                self.status = "cancelled"
        self._persist()

    def _run(self) -> None:
        with self._lock:
            self.status = "running"
        try:
            try:
                total = self.client._count_pending_solvable(self.course)
                with self._lock:
                    self.total_planned = min(total, self.limit) if self.limit else total
                    self.remaining_pending_solvable = total
            except ChaoxingError as exc:
                log.warning("count pending failed: %s", exc)
            processed = 0
            while not self._cancel.is_set():
                if self.limit is not None and processed >= self.limit:
                    break
                self.client._cards_cache.clear()
                try:
                    _ch, task, _seen = self.client._find_first_task(self.course, refresh=True)
                except ChaoxingError as exc:
                    if "没有待完成" in str(exc):
                        break
                    with self._lock:
                        self.error = str(exc)
                    break
                with self._lock:
                    self.current_task = {"chapter_number": task.get("chapter_number"),
                                         "chapter_title": task.get("chapter_title"),
                                         "name": task.get("name")}
                    self.progress_line = f"正在处理：{task.get('chapter_number', '')} {task.get('chapter_title', '')} …"
                    self._persist()
                result = self.client.run_task_point(self.course, task, auto_submit=self.auto_submit, dry_run=self.dry_run)
                processed += 1
                try:
                    remaining = self.client._count_pending_solvable(self.course)
                except Exception:
                    remaining = None
                idx = result.get("task_index") or processed
                result["task_index"] = processed
                result["task_total"] = self.total_planned or max(processed, idx)
                if remaining is not None:
                    result["remaining_pending_solvable"] = remaining
                line = (f"已完成第 {processed}/{result['task_total']} 个任务点："
                        f"「{task.get('chapter_number', '')} {task.get('chapter_title', '')}」— {result.get('message')}；"
                        f"课程进度 {result['progress']['completed_task_points']}/{result['progress']['total_task_points']}；"
                        f"剩余未完成可做题任务点 {remaining}")
                result["progress_line"] = line
                with self._lock:
                    self.results.append(result)
                    self.current_task = None
                    self.progress_line = line
                    self.completed_count = sum(1 for r in self.results if r.get("status") in ("submitted", "submitted_unverified", "already_done"))
                    self.failed_count = sum(1 for r in self.results if r.get("status") not in ("submitted", "submitted_unverified", "already_done"))
                    self.remaining_pending_solvable = remaining if remaining is not None else self.remaining_pending_solvable
                    self.course_progress = result.get("progress", {})
                    self._persist()
                if result.get("status") in ("error", "submit_failed", "solve_incomplete"):
                    # stop on hard failure to avoid burning through the course with a broken session
                    if result.get("status") == "error":
                        with self._lock:
                            self.error = result.get("message", "")
                        break
            with self._lock:
                if self.status == "running":
                    self.status = "completed"
        except Exception as exc:  # noqa: BLE001
            log.exception("advance job failed")
            with self._lock:
                self.status = "failed"
                self.error = str(exc)
        finally:
            with self._lock:
                self.updated_at = time.time()
            self._persist()
