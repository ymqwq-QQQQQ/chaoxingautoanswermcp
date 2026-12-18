"""Direct test for the 作业 (homework) tools – no MCP transport.

Usage:
  uv run python test_homework.py list [course_title]        # list one course's homework status
  uv run python test_homework.py listall                    # scan all active courses (summary)
  uv run python test_homework.py parse <course> <work_id>   # parse a homework page offline (no LLM)
  uv run python test_homework.py dry <course> [work_id]     # solve without saving/submitting
  uv run python test_homework.py solve <course> <work_id> [auto|always|never]
"""

from __future__ import annotations

import json
import logging
import sys

logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

from client import ChaoxingClient  # noqa: E402


def _print(obj, limit=8000):
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    print(text[:limit] + ("\n...[truncated]" if len(text) > limit else ""))


def main() -> None:
    args = sys.argv[1:]
    mode = args[0] if args else "list"
    client = ChaoxingClient()
    hw = client.homework

    if mode == "listall":
        data = hw.list_homework("", include_completed=False)
        _print({"summary": data["summary"], "generated_at": data["generated_at"]}, 2000)
        for c in data["courses"]:
            print(f"\n== {c['course_title']}  progress={c.get('progress_text')} counts={c['counts']}"
                  + (f"  note={c.get('note')}" if c.get("note") else ""))
            for it in c["items"]:
                dl = (it.get("deadline") or {}).get("end", "")
                print(f"   [{it['status']:8}] {it['title'][:44]:46} end={dl or it.get('remaining','')}")
        return

    if mode == "parse":
        course = client.resolve_course(args[1] if len(args) > 1 else "普通物理")
        listing = hw.list_homework(course["title"], include_completed=True)
        items = listing["courses"][0]["items"]
        wid = args[2] if len(args) > 2 else ""
        target = next((it for it in items if str(it.get("work_id")) == str(wid)), None)
        if target is None:
            print("work_id not found; items:", [(it["work_id"], it["status"], it["title"][:20]) for it in items])
            return
        got = hw._fetch_task(target["url"])
        from homework import parse_homework_page
        page = parse_homework_page(got["html"], got["final_url"])
        print(json.dumps({k: v for k, v in page.items() if k not in ("hidden_fields",)}, ensure_ascii=False, indent=2)[:9000])
        return

    if mode == "dry":
        course = args[1] if len(args) > 1 else "普通物理"
        wid = args[2] if len(args) > 2 else ""
        res = hw.solve_homework(course, work_id=wid, dry_run=True)
        _print(res, 9000)
        return

    if mode == "solve":
        course = args[1] if len(args) > 1 else "普通物理"
        wid = args[2] if len(args) > 2 else ""
        submit = args[3] if len(args) > 3 else "auto"
        res = hw.solve_homework(course, work_id=wid, submit=submit)
        _print(res, 9000)
        return

    # default: list one course
    course = args[1] if len(args) > 1 else "普通物理"
    data = hw.list_homework(course, include_completed=True)
    _print(data, 12000)


if __name__ == "__main__":
    main()
