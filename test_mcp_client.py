"""Real MCP stdio client test: lists tools and calls a few of them.

Usage:
  uv run python test_mcp_client.py                  # login_status + get_courses
  uv run python test_mcp_client.py quiz "课程名"     # + get_quiz for that course (no submit)
  uv run python test_mcp_client.py step "课程名"     # + solve_task_point dry_run (no submit)
  uv run python test_mcp_client.py job "课程名"      # + start_advance_job(limit=1, dry_run)
  uv run python test_mcp_client.py homework "课程名" # + list_homework (作业 status)

When no course title is given for quiz/step/job, the first unfinished course is used.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent


def parse_result(res) -> str:
    parts = []
    for c in res.content:
        text = getattr(c, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts)


async def main() -> None:
    args = sys.argv[1:]
    mode = args[0] if args else "basic"
    course = " ".join(args[1:]) if len(args) > 1 else ""
    # Emulate Hermes' filtered environment (no USERPROFILE / APPDATA).
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "TEMP": os.environ.get("TMPDIR", os.environ.get("TEMP", "")),
        "TMP": os.environ.get("TMPDIR", os.environ.get("TEMP", "")),
        "CX_DATA_DIR": str(ROOT / ".mcp-test-data"),
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "server.py")],
        env=env,
        cwd=str(Path(env["TEMP"] or ROOT)),  # foreign cwd on purpose
    )
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            print("server:", init.server_info.name)
            tools = await s.list_tools()
            print("tools:", len(tools.tools), [t.name for t in tools.tools])

            async def call(name: str, arguments: dict) -> dict:
                res = await s.call_tool(name, arguments)
                txt = parse_result(res)
                try:
                    data = json.loads(txt)
                except ValueError:
                    data = {"raw": txt[:500]}
                print(f"\n--- {name} is_error={res.is_error} ---")
                compact = json.dumps(data, ensure_ascii=False)
                print(compact[:4000] + (" ...[truncated]" if len(compact) > 4000 else ""))
                return data

            await call("login_status", {})
            courses = await call("get_courses", {})
            unfinished = [c["title"] for c in courses.get("unfinished_courses", [])]
            print("unfinished:", unfinished[:8])
            if not course:
                course = unfinished[0] if unfinished else ""
            if mode == "quiz" and course:
                await call("get_quiz", {"course_title": course})
            if mode == "status":
                await call("list_advance_jobs", {})
            if mode == "homework" and course:
                await call("list_homework", {"course_title": course})
            if mode == "step" and course:
                await call("solve_task_point", {"course_title": course, "dry_run": True, "auto_submit": False})
            if mode == "job" and course:
                j = await call("start_advance_job", {"course_title": course, "limit": 1, "dry_run": True,
                                                     "auto_submit": False})
                job_id = j.get("job_id")
                if job_id:
                    for _ in range(60):
                        await asyncio.sleep(2)
                        st = await call("get_advance_job", {"job_id": job_id})
                        if st.get("status") in ("completed", "failed", "cancelled"):
                            break


if __name__ == "__main__":
    asyncio.run(main())
