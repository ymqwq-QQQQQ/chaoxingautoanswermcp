"""Direct client test (no MCP transport).

Usage:
  uv run python test_client.py                    # auth, courses, chapters, pending tasks
  uv run python test_client.py solve              # additionally solve next quiz WITHOUT submitting
  uv run python test_client.py submit             # process ONE task point WITH submission
  uv run python test_client.py solve "高等数学"    # use a specific course title

When no course title is given, the first unfinished course (or first course)
returned by ``get_courses`` is used.
"""

from __future__ import annotations

import json
import logging
import sys

logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

from client import ChaoxingClient  # noqa: E402


def pick_course(client: ChaoxingClient, data: dict) -> str:
    for c in data["courses"]:
        if not c.get("ended") and c.get("task_total") and not c.get("finished"):
            return c["title"]
    for c in data["courses"]:
        if not c.get("ended"):
            return c["title"]
    return data["courses"][0]["title"] if data["courses"] else ""


def main() -> None:
    args = sys.argv[1:]
    mode = "basic"
    course_query = ""
    if args:
        if args[0] in ("basic", "solve", "submit"):
            mode = args[0]
            if len(args) > 1:
                course_query = " ".join(args[1:])
        else:
            course_query = " ".join(args)

    client = ChaoxingClient()
    print("== auth ==")
    print(json.dumps(client.auth_status(), ensure_ascii=False, indent=1))

    print("\n== courses ==")
    data = client.get_courses(refresh=True)
    print(f"total={data['total_courses']} unfinished={data['unfinished_count']} "
          f"tasks={data['total_done']}/{data['total_tasks']}")
    for c in data["courses"]:
        if c.get("ended"):
            continue
        print(f"  {c['title']} | {c['teacher']} | {c.get('task_done')}/{c.get('task_total')} "
              f"({c.get('progress_percent')}%) | course={c['course_id']} clazz={c['clazz_id']}")

    if not course_query:
        course_query = pick_course(client, data)
    if not course_query:
        print("no course available")
        return
    print(f"\n== resolve {course_query!r} ==")
    course = client.resolve_course(course_query)
    print(json.dumps({k: course[k] for k in ("title", "course_id", "clazz_id", "cpi", "task_done", "task_total")},
                     ensure_ascii=False, indent=1))

    print("\n== chapters ==")
    detail = client.get_course_chapters(course, refresh=True)
    print(f"任务点 {detail['completed_task_points']}/{detail['total_task_points']} "
          f"chapters={len(detail['chapters'])} utEnc={'yes' if client._utenc.get(course['course_id']) else 'no'}")
    pending = [c for c in detail["chapters"] if c["has_task"] and not c["completed"]]
    print(f"pending chapters: {len(pending)}; first 6:")
    for ch in pending[:6]:
        print(f"  {ch['number']:>5} {ch['title']} pending={ch['pending_task_points']} kid={ch['knowledge_id']}")

    print("\n== task points (first pending chapter) ==")
    if pending:
        att = client.get_chapter_attachments(course, pending[0], refresh=True)
        for a in att["attachments"]:
            print(f"  card={a['card_num']} kind={a['kind']} name={a['name']} job={a['job']} "
                  f"passed={a['is_passed']} workid={a['workid']}")

    print("\n== first pending solvable task ==")
    try:
        ch, task, seen = client._find_first_task(course, refresh=True)
        print(json.dumps(task, ensure_ascii=False, indent=1))
        print("pending solvable (scanned so far):", len(seen))
    except Exception as exc:
        print("no task:", exc)
        return

    if mode in ("solve", "submit"):
        print(f"\n== advance_one ({mode}) ==")
        res = client.advance_one(course["title"], auto_submit=(mode == "submit"), dry_run=(mode == "solve"))
        summary = {k: v for k, v in res.items() if k != "questions"}
        print(json.dumps(summary, ensure_ascii=False, indent=2)[:6000])
        if res.get("questions"):
            print("\nquestions:")
            for q in res["questions"]:
                print(f"  [{q['qtype']}:{q['type_label']}] {q['stem']}")
                for o in q["options"]:
                    print(f"     {o['label']}/{o['value']}: {o['text']}")


if __name__ == "__main__":
    main()
