"""Chaoxing MCP server (stdio): thin wrappers over client.ChaoxingClient.

Rules:
* stdout is reserved for MCP protocol frames -- logs go to stderr (ASCII only).
* All business logic lives in client.py / parser.py / solver.py / auth.py.
* Every tool returns a JSON string; errors are returned as {"ok": false, "error": ...}.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from client import ChaoxingClient, ChaoxingError
from config import load_settings

_settings = load_settings()
logging.basicConfig(
    level=getattr(logging, _settings.log_level, logging.INFO),
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# httpx logs every request at INFO; keep stderr quieter and ASCII.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("chaoxing-mcp")

INSTRUCTIONS = """\
超星学习通（i.chaoxing.com / mooc1 / mooc2）课程、章节任务点与章节测验工具。

标准用法：
1. 用户发来课程标题（如「高等数学」或完整课程名）时，直接用该标题调用工具，工具会自动模糊匹配课程。
2. 查进度：调用 get_courses（全部课程及任务点进度）或 get_course_progress（单门课的章节与未完成任务点）。
3. 做题：调用 solve_task_point(course_title=...) 每次只处理「一个」未完成任务点（提取题目→大模型解题→填答→提交→验证），
   返回 progress_line 字段（含已完成第 X/Y 个、任务点名称、提交状态、课程进度、剩余未完成数）。
4. 多个任务点：循环调用 solve_task_point，或调用 start_advance_job 启动后台逐个推进任务，再轮询 get_advance_job 查看结果。
5. 强制汇报规则：每完成一个任务点，必须立即把该任务点的 progress_line（已完成第 X/Y 个、名称、状态、剩余数）转告用户，
   不要等全部任务点结束后才汇报。遇到失败/不支持的任务点（如视频、文档）要如实说明原因。
6. 仅想先看题不提交：get_quiz 或 solve_task_point(auto_submit=false)。
7. 作业（与章节同级的「作业」栏目）：查未完成情况用 list_homework（course_title 留空=扫描全部未结束课程；
   每条作业状态为 completed=已完成/待批阅、pending=未完成仍可提交、expired=未完成但时间已结束）。
8. 自动做作业用 solve_homework：只自动作答选择题与填空题（单选/多选/判断/填空）。若作业含大题/主观题，
   不会自动作答，结果里的 big_questions / big_questions_text 是标准回传的题目要求，必须转告用户并说明需手动完成
   （如写作业纸、拍照上传）。默认 submit='auto'：全是客观题则自动提交；含大题时只暂存客观题答案，由用户完成后提交。
"""

mcp = MCPServer(name="chaoxing", instructions=INSTRUCTIONS)

_client: ChaoxingClient | None = None


def get_client() -> ChaoxingClient:
    global _client
    if _client is None:
        _client = ChaoxingClient()
        log.info("client init: model=%s base_url=%s min_interval=%s cookie_file=%s",
                 _client.settings.llm_model, _client.settings.llm_base_url,
                 _client.settings.min_interval, _client.settings.cookie_file)
    return _client


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _error(message: str, **extra: Any) -> str:
    payload = {"ok": False, "error": message}
    payload.update(extra)
    return _dumps(payload)


# ----------------------------------------------------------------------
# auth / progress
# ----------------------------------------------------------------------
@mcp.tool(description="检查超星登录状态（Cookie 文件 / 环境变量 Cookie / 账号密码登录）。返回 logged_in、source、cookie_file。")
async def login_status(refresh: bool = False) -> str:
    try:
        c = get_client()
        if refresh:
            c.ensure_auth(force=True)
        status = await asyncio.to_thread(c.auth_status)
        status["ok"] = bool(status.get("logged_in"))
        return _dumps(status)
    except Exception as exc:
        return _error(str(exc))


@mcp.tool(description=(
    "获取「我学的课」全部课程及每门课的任务点完成情况（task_done/task_total/progress_percent），"
    "并给出未完成课程列表。refresh=true 时强制重新抓取。"
))
async def get_courses(refresh: bool = False) -> str:
    try:
        c = get_client()
        data = await asyncio.to_thread(c.get_courses, refresh)
        unfinished = []
        for x in data["courses"]:
            if x.get("ended"):
                continue
            if x.get("task_total") and not x.get("finished"):
                unfinished.append({
                    "title": x["title"],
                    "task_done": x.get("task_done"),
                    "task_total": x.get("task_total"),
                    "progress_percent": x.get("progress_percent"),
                    "remaining": (x.get("task_total") or 0) - (x.get("task_done") or 0),
                })
        return _dumps({
            "ok": True,
            "total_courses": data["total_courses"],
            "unfinished_count": len(unfinished),
            "unfinished_courses": unfinished,
            "courses": [{
                "title": x["title"], "teacher": x.get("teacher"), "school": x.get("school"),
                "course_id": x["course_id"], "clazz_id": x["clazz_id"], "cpi": x["cpi"],
                "task_done": x.get("task_done"), "task_total": x.get("task_total"),
                "progress_percent": x.get("progress_percent"),
                "finished": x.get("finished", False), "ended": x.get("ended", False),
                "progress_known": x.get("progress_known", False),
            } for x in data["courses"]],
        })
    except Exception as exc:
        return _error(str(exc))


@mcp.tool(description="按课程标题（支持模糊匹配，如「高等数学」或课程全名）查看该课程的章节列表、整体任务点进度和未完成任务点概况。")
async def get_course_progress(course_title: str, max_chapters: int = 30) -> str:
    try:
        if not course_title or not course_title.strip():
            return _error("course_title 不能为空")
        c = get_client()
        n = int(max_chapters or 30)
        data = await asyncio.to_thread(c.list_task_points, course_title, True, True, max(1, min(n, 200)))
        data["ok"] = True
        return _dumps(data)
    except Exception as exc:
        return _error(str(exc))


@mcp.tool(description=(
    "列出某门课的待完成任务点（按章节顺序，含类型：quiz=章节测验可自动做题；video/document/read 等暂不支持自动完成）。"
    "include_videos=false 时只返回可做题的测验任务点。"
))
async def list_task_points(course_title: str, include_videos: bool = True, max_chapters: int = 30) -> str:
    try:
        if not course_title or not course_title.strip():
            return _error("course_title 不能为空")
        c = get_client()
        n = int(max_chapters or 30)
        data = await asyncio.to_thread(c.list_task_points, course_title, bool(include_videos), True, max(1, min(n, 200)))
        data["ok"] = True
        return _dumps(data)
    except Exception as exc:
        return _error(str(exc))


# ----------------------------------------------------------------------
# quiz extraction / solving
# ----------------------------------------------------------------------
@mcp.tool(description=(
    "按课程标题定位一个未完成章节测验并只「提取题目」（不调用大模型、不提交）。"
    "返回题目文字、题型、选项、图片 URL。默认取第一个待完成测验；可用 chapter（如 '2.3' 或章节名）或 task_index（第几个待完成测验）指定。"
))
async def get_quiz(course_title: str, chapter: str = "", task_index: int = 0) -> str:
    try:
        if not course_title or not course_title.strip():
            return _error("course_title 不能为空")
        c = get_client()

        def work() -> dict[str, Any]:
            course = c.resolve_course(course_title)
            ti = int(task_index) if task_index and int(task_index) > 0 else None
            _ch, task, _seen = c._find_first_task(course, task_index=ti, chapter=chapter or None)
            w = c.get_work(course, task)
            return {
                "ok": True,
                "course_title": course["title"],
                "task": {"chapter_number": task.get("chapter_number"), "chapter_title": task.get("chapter_title"),
                         "name": task.get("name"), "workid": task.get("workid")},
                "work": {"title": w["title"], "question_count": w["question_count"],
                         "full_score": w["full_score"], "status_text": w["status_text"],
                         "completed": w["completed"], "font_decoded": w["font_decoded"]},
                "questions": w["questions"],
            }

        return _dumps(await asyncio.to_thread(work))
    except Exception as exc:
        return _error(str(exc))


@mcp.tool(description=(
    "【核心】按课程标题处理「一个」未完成任务点：定位章节测验→提取题目(含图片)→调用大模型解题(OpenAI 兼容接口)→填答→提交→验证完成。"
    "默认取第一个未完成测验，可用 task_index（第几个待完成测验）或 chapter（如 '2.4'）指定。"
    "auto_submit=false 或 dry_run=true 时只解题不提交。"
    "返回的 progress_line 必须立刻转告用户（已完成第 X/Y 个任务点、名称、状态、剩余未完成数）。"
))
async def solve_task_point(course_title: str, task_index: int = 0, chapter: str = "",
                           auto_submit: bool = True, dry_run: bool = False) -> str:
    try:
        if not course_title or not course_title.strip():
            return _error("course_title 不能为空")
        c = get_client()
        ti = int(task_index) if task_index and int(task_index) > 0 else None
        result = await asyncio.to_thread(
            c.advance_one, course_title, task_index=ti, chapter=chapter or None,
            auto_submit=bool(auto_submit), dry_run=bool(dry_run),
        )
        result["ok"] = result.get("status") in ("submitted", "submitted_unverified", "already_done", "solved")
        return _dumps(result)
    except Exception as exc:
        return _error(str(exc))


# ----------------------------------------------------------------------
# background job tools (async step-by-step)
# ----------------------------------------------------------------------
@mcp.tool(description=(
    "启动后台任务：按顺序逐个推进某课程的未完成章节测验任务点（一次只做一个任务点，避免整批失败）。"
    "立即返回 job_id；用 get_advance_job 轮询，results 中每新增一条就立刻向用户汇报该条的 progress_line。"
    "limit 可限制最多处理几个任务点；dry_run=true 只解题不提交。"
))
async def start_advance_job(course_title: str, limit: int = 0, auto_submit: bool = True, dry_run: bool = False) -> str:
    try:
        if not course_title or not course_title.strip():
            return _error("course_title 不能为空")
        c = get_client()
        lim = int(limit) if limit and int(limit) > 0 else None
        job = await asyncio.to_thread(c.start_job, course_title, limit=lim,
                                      auto_submit=bool(auto_submit), dry_run=bool(dry_run))
        job["ok"] = True
        return _dumps(job)
    except Exception as exc:
        return _error(str(exc))


@mcp.tool(description=(
    "查询后台推进任务的实时状态（status、total_planned、completed_count、failed_count、course_progress、"
    "剩余未完成数、current_task、progress_line、results 列表）。每完成一个任务点会新增一条带 progress_line 的结果。"
))
async def get_advance_job(job_id: str) -> str:
    try:
        c = get_client()
        data = await asyncio.to_thread(c.get_job, job_id)
        data["ok"] = True
        return _dumps(data)
    except Exception as exc:
        return _error(str(exc))


@mcp.tool(description="列出当前进程内所有后台推进任务及其状态摘要。")
async def list_advance_jobs() -> str:
    try:
        c = get_client()
        jobs = await asyncio.to_thread(c.list_jobs)
        return _dumps({"ok": True, "jobs": jobs})
    except Exception as exc:
        return _error(str(exc))


@mcp.tool(description="取消一个正在运行的后台推进任务（已完成的保留，不再处理下一个任务点）。")
async def cancel_advance_job(job_id: str) -> str:
    try:
        c = get_client()
        data = await asyncio.to_thread(c.cancel_job, job_id)
        data["ok"] = True
        return _dumps(data)
    except Exception as exc:
        return _error(str(exc))


# ----------------------------------------------------------------------
# homework (作业) tools
# ----------------------------------------------------------------------
@mcp.tool(description=(
    "检查某门课或全部未结束课程「作业」栏目（与章节同级）的完成情况：每条作业分为 "
    "completed=已完成/待批阅、pending=未完成（仍可提交）、expired=未完成但时间已结束（已截止）。"
    "course_title 留空 = 扫描全部课程；传入课程标题（支持模糊匹配）= 只查该课程。"
    "include_completed=false 时 items 只列出未完成与已截止的作业（counts 仍包含全部数量）。"
))
async def list_homework(course_title: str = "", include_completed: bool = False, refresh: bool = False) -> str:
    try:
        c = get_client()
        data = await asyncio.to_thread(c.homework.list_homework, course_title, bool(include_completed), bool(refresh))
        return _dumps(data)
    except Exception as exc:
        return _error(str(exc))


@mcp.tool(description=(
    "【作业自动作答】自动完成某门课「作业」中的选择题与填空题（单选/多选/判断/填空）："
    "提取题目(含图片)→大模型解题→填答。若作业含大题/主观题（简答、计算、论述、拍照上传等），"
    "不会自动作答，而是把题目要求放在 big_questions / big_questions_text 中标准回传，必须转告用户。"
    "可用 work_id（来自 list_homework）或 title_keyword 指定作业；都不传则取第一份仍可提交的未完成作业。"
    "submit='auto'（默认）：全部是客观题时自动提交，含大题时只暂存（暂时保存）客观题答案；"
    "'always'=含大题也提交（大题留空）；'never'=只暂存不提交。dry_run=true 只解题返回答案，不保存不提交。"
))
async def solve_homework(course_title: str, work_id: str = "", title_keyword: str = "",
                         dry_run: bool = False, submit: str = "auto") -> str:
    try:
        if not course_title or not course_title.strip():
            return _error("course_title 不能为空")
        c = get_client()
        data = await asyncio.to_thread(c.homework.solve_homework, course_title, work_id or "",
                                       title_keyword or "", bool(dry_run), submit or "auto")
        return _dumps(data)
    except Exception as exc:
        return _error(str(exc))


def main() -> None:
    log.info("starting chaoxing-mcp (stdio)")
    mcp.run("stdio")


if __name__ == "__main__":
    main()
