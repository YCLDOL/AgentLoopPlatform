"""memory.py v3.0 切片A（记忆候选审核后端）自测。

运行：python3 test_memory_v30.py
打印 PASS/FAIL 计数，全部通过 exit 0，否则 exit 1。
全部用临时目录隔离，不碰真实 memory/。
"""
import json
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import memory  # noqa: E402

RESULTS = []


def check(name, cond):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    return bool(cond)


def expect_error(name, fn):
    try:
        fn()
    except ValueError as err:
        return check(f"{name}（报错：{err}）", True)
    except Exception as err:  # noqa: BLE001 - 报错类型不对也算失败
        return check(f"{name}（报错类型不对：{type(err).__name__}: {err}）", False)
    return check(f"{name}（未报错）", False)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def project_record(id_, text, priority=50, confidence=0.9, status="verified",
                   category="lesson"):
    return {
        "id": id_, "category": category, "text": text, "source": "test",
        "createdAt": "2026-12-16T00:00:00Z", "confidence": confidence,
        "kind": "fact", "status": status, "priority": priority,
    }


def candidate_record(id_, title, goal, **extra):
    record = {
        "id": id_, "taskId": id_, "title": title, "goal": goal,
        "outcome": "completed",
        "actualChanges": ["memory.py"],
        "artifacts": [{"path": "memory.py", "exists": True}],
        "reviewFindings": [], "openIssues": [],
        "source": f"task:{id_}", "createdBy": "executor-a",
        "createdAt": "2026-12-16T01:00:00Z", "confidence": 0.6,
        "kind": "inference", "status": "candidate",
    }
    record.update(extra)
    return record


def by_id(records, id_):
    return next((r for r in records if r.get("id") == id_), None)


# ---------------------------------------------------------------------------
def test_conflicts(tmp):
    root = Path(tmp) / "mem"
    memory.ensure_project_memory(root)  # 种子含已否决 Electron 等

    conflict = candidate_record(
        "c-electron", "换 Electron 前端",
        "应该使用 Electron 作为前端，引入 Electron 提升开发效率")
    hits = memory.check_conflicts(root, conflict)
    check("冲突检出：应该使用 Electron vs 已否决种子",
          any(h["id"] == "no-electron-qt" for h in hits))
    check("冲突条目字段 {id,text,score,reason}",
          bool(hits) and all(
              set(h) >= {"id", "text", "score", "reason"}
              and h["text"] and 0 < h["score"] <= 1 and h["reason"]
              for h in hits))

    ban_stack = candidate_record(
        "c-ban-stack", "换掉现行前端",
        "禁止使用 pywebview，应该换掉 WebView2 前端")
    check("冲突检出：禁止使用现行技术栈 vs 中性 verified",
          any(h["id"] == "arch-stack"
              for h in memory.check_conflicts(root, ban_stack)))

    unrelated = candidate_record(
        "c-python", "蓝桥杯训练", "Python 列表与循环练习，每天三道题")
    check("无冲突：无关候选返回 []",
          memory.check_conflicts(root, unrelated) == [])

    agreeing = candidate_record(
        "c-agree", "维持前端选型", "不再引入 Electron 前端，继续用 pywebview")
    check("无冲突：与已否决结论同极性不误报",
          memory.check_conflicts(root, agreeing) == [])

    # overview 附 conflicts 且不落盘
    write_json(root / "task_memory.json", [conflict, unrelated])
    task_before = (root / "task_memory.json").read_bytes()
    overview = memory.memory_overview(root)
    cand = by_id(overview["task"], "c-electron")
    check("overview candidate 附 conflicts",
          bool(cand) and any(h["id"] == "no-electron-qt"
                             for h in cand["conflicts"]))
    check("overview 无冲突 candidate conflicts=[]",
          by_id(overview["task"], "c-python")["conflicts"] == [])
    check("overview verified conflicts=[]",
          all(r["conflicts"] == [] for r in overview["project"]))
    check("overview conflicts 不落盘",
          (root / "task_memory.json").read_bytes() == task_before
          and "conflicts" not in json.loads(task_before)[0])


def test_approve(tmp):
    root = Path(tmp) / "mem"
    write_json(root / "project_memory.json",
               [project_record("old-fact", "既有已核实事实。")])
    cand = candidate_record("cand-1", "设置窗口修复经验",
                            "WebView2 设置窗口空白是文件路径问题",
                            category="lesson")
    write_json(root / "task_memory.json", [cand])

    approved = memory.review_candidate(root, "cand-1", "approve",
                                       actor="boss")
    project = memory.load_project_memory(root)
    task = memory.load_task_memories(root)
    stored = by_id(project, "cand-1")
    check("approve 入库 project_memory", stored is not None)
    check("approve 后从 task 移除", by_id(task, "cand-1") is None)
    check("approve status=verified 且返回同记录",
          stored["status"] == "verified" and approved["status"] == "verified")
    check("approve reviewedBy/reviewedAt",
          stored["reviewedBy"] == "boss" and bool(stored["reviewedAt"]))
    check("approve kind 保留", stored["kind"] == "inference")
    check("approve confidence 提升并说明",
          stored["confidence"] == 0.9
          and stored["previousConfidence"] == 0.6
          and "0.60" in stored["confidenceNote"]
          and "0.90" in stored["confidenceNote"])
    check("approve 保留来源/创建者/时间/关联文件",
          stored["source"] == "task:cand-1"
          and stored["createdBy"] == "executor-a"
          and stored["createdAt"] == "2026-12-16T01:00:00Z"
          and stored["artifacts"] == [{"path": "memory.py", "exists": True}]
          and stored["actualChanges"] == ["memory.py"])
    check("approve 补 text/category/priority",
          "设置窗口修复经验" in stored["text"]
          and stored["category"] == "lesson" and stored["priority"] == 50)

    audit = memory.load_audit(root)
    check("approve audit 落盘一行",
          len(audit) == 1 and (root / "audit.jsonl").is_file())
    check("audit 字段 时间/actor/action/recordId/supersedes/结果",
          audit[0]["actor"] == "boss" and audit[0]["action"] == "approve"
          and audit[0]["recordId"] == "cand-1"
          and audit[0]["supersedes"] is None
          and audit[0]["result"] == "verified"
          and bool(audit[0]["timestamp"]))


def test_reject(tmp):
    root = Path(tmp) / "mem"
    write_json(root / "project_memory.json", [])
    write_json(root / "task_memory.json",
               [candidate_record("cand-2", "不可靠推断", "也许应该这样")])

    rejected = memory.review_candidate(
        root, "cand-2", "reject", actor="boss", reject_reason="证据不足")
    task = memory.load_task_memories(root)
    stored = by_id(task, "cand-2")
    check("reject 保留在 task 且 deprecated",
          stored is not None and stored["status"] == "deprecated"
          and rejected["status"] == "deprecated")
    check("reject reviewedBy/reviewedAt/rejectReason",
          stored["reviewedBy"] == "boss" and bool(stored["reviewedAt"])
          and stored["rejectReason"] == "证据不足")
    check("reject 不入 project",
          by_id(memory.load_project_memory(root), "cand-2") is None)
    audit = memory.load_audit(root)
    check("reject audit 落盘",
          len(audit) == 1 and audit[0]["action"] == "reject"
          and audit[0]["result"] == "deprecated"
          and audit[0]["rejectReason"] == "证据不足")
    overview = memory.memory_overview(root)
    check("overview counts 含 deprecated",
          overview["counts"]["deprecated"] == 1
          and overview["counts"]["candidate"] == 0)


def test_supersede(tmp):
    root = Path(tmp) / "mem"
    write_json(root / "project_memory.json",
               [project_record("old-rule", "旧规则：使用方案甲。")])
    write_json(root / "task_memory.json",
               [candidate_record("cand-3", "新规则", "改用方案乙，替代旧规则")])

    approved = memory.review_candidate(root, "cand-3", "approve",
                                       supersedes="old-rule")
    project = memory.load_project_memory(root)
    old, new = by_id(project, "old-rule"), by_id(project, "cand-3")
    check("supersede 旧条目 deprecated 并链 supersededBy",
          old["status"] == "deprecated" and old["supersededBy"] == "cand-3"
          and bool(old.get("deprecatedAt")))
    check("supersede 新条目 verified 并记 supersedes",
          new["status"] == "verified" and new["supersedes"] == "old-rule"
          and approved["supersedes"] == "old-rule")
    audit = memory.load_audit(root)
    check("supersede audit 记 supersedes",
          len(audit) == 1 and audit[0]["supersedes"] == "old-rule")


def test_undo(tmp):
    # undo approve
    root = Path(tmp) / "undo-approve"
    write_json(root / "project_memory.json", [])
    cand = candidate_record("cand-a", "待撤销批准", "目标甲")
    write_json(root / "task_memory.json", [cand])
    memory.review_candidate(root, "cand-a", "approve")
    restored = memory.undo_review(root, "cand-a")
    check("undo approve：回 task candidate 原样",
          restored == cand
          and by_id(memory.load_task_memories(root), "cand-a") == cand)
    check("undo approve：project 中移除",
          by_id(memory.load_project_memory(root), "cand-a") is None)
    audit = memory.load_audit(root)
    check("undo approve audit 记 undo",
          len(audit) == 2 and audit[1]["action"] == "undo"
          and audit[1]["result"] == "candidate"
          and audit[1]["undoes"] == audit[0]["auditId"])
    expect_error("undo 同一审核第二次明确报错",
                 lambda: memory.undo_review(root, "cand-a"))

    # undo reject
    root = Path(tmp) / "undo-reject"
    write_json(root / "project_memory.json", [])
    cand = candidate_record("cand-r", "待撤销拒绝", "目标乙")
    write_json(root / "task_memory.json", [cand])
    memory.review_candidate(root, "cand-r", "reject", reject_reason="先否掉")
    restored = memory.undo_review(root, "cand-r", actor="boss")
    stored = by_id(memory.load_task_memories(root), "cand-r")
    check("undo reject：恢复 candidate 原样（无 rejectReason 残留）",
          restored == cand and stored == cand
          and stored["status"] == "candidate")
    check("undo reject audit 记 undo",
          memory.load_audit(root)[-1]["action"] == "undo")

    # undo supersede
    root = Path(tmp) / "undo-supersede"
    old = project_record("old-rule", "旧规则：使用方案甲。")
    write_json(root / "project_memory.json", [old])
    cand = candidate_record("cand-s", "新规则", "改用方案乙")
    write_json(root / "task_memory.json", [cand])
    memory.review_candidate(root, "cand-s", "approve", supersedes="old-rule")
    restored = memory.undo_review(root, "cand-s")
    project = memory.load_project_memory(root)
    check("undo supersede：旧条目恢复 verified 原样",
          by_id(project, "old-rule") == old)
    check("undo supersede：新条目回 task candidate 原样",
          restored == cand
          and by_id(memory.load_task_memories(root), "cand-s") == cand
          and by_id(project, "cand-s") is None)
    audit = memory.load_audit(root)
    check("undo supersede audit 记 supersedes 与 undo",
          audit[-1]["action"] == "undo"
          and audit[-1]["supersedes"] == "old-rule")


def test_freeze_excludes_deprecated(tmp):
    root = Path(tmp) / "mem"
    write_json(root / "project_memory.json", [
        project_record("p-verified", "alpha verified project fact"),
        project_record("p-deprecated", "alpha deprecated project fact",
                       status="deprecated", priority=99),
        project_record("p-candidate", "alpha candidate project fact",
                       status="candidate", priority=98),
    ])
    write_json(root / "task_memory.json", [
        candidate_record("t-candidate", "alpha candidate task", "alpha"),
        candidate_record("t-verified", "alpha verified task", "alpha",
                         status="verified"),
        candidate_record("t-deprecated", "alpha deprecated task", "alpha",
                         status="deprecated"),
        candidate_record("t-rejected", "alpha rejected task", "alpha",
                         status="rejected"),
    ])
    task_dir = Path(tmp) / "task"
    task_dir.mkdir(parents=True)
    snap = memory.freeze_snapshot(task_dir, root, brief="alpha",
                                  acceptance="alpha")
    check("freeze 项目段只 verified",
          [r["id"] for r in snap["project"]] == ["p-verified"])
    check("freeze 任务段 candidate/verified，deprecated/rejected 不注入",
          sorted(r["id"] for r in snap["task"])
          == ["t-candidate", "t-verified"])
    section = memory.format_memory_section(snap)
    check("format 不含 deprecated/rejected 文本",
          "deprecated" not in section and "rejected task" not in section)
    check("快照 version=3.0", snap["version"] == "3.0")


def test_errors(tmp):
    root = Path(tmp) / "mem"
    write_json(root / "project_memory.json", [
        project_record("dup", "已入库条目。"),
        project_record("old-deprecated", "已废弃条目。", status="deprecated"),
    ])
    write_json(root / "task_memory.json", [
        candidate_record("cand-e", "待审条目", "目标"),
        candidate_record("dup", "同 id 候选", "目标"),
        candidate_record("already", "已审条目", "目标", status="deprecated"),
    ])
    project_before = (root / "project_memory.json").read_bytes()
    task_before = (root / "task_memory.json").read_bytes()

    expect_error("错误 id approve 报错",
                 lambda: memory.review_candidate(root, "nope", "approve"))
    expect_error("错误 id reject 报错",
                 lambda: memory.review_candidate(root, "nope", "reject"))
    expect_error("非法 action 报错",
                 lambda: memory.review_candidate(root, "cand-e", "maybe"))
    expect_error("非 candidate 重复审核报错",
                 lambda: memory.review_candidate(root, "already", "approve"))
    expect_error("supersedes 不存在报错",
                 lambda: memory.review_candidate(
                     root, "cand-e", "approve", supersedes="ghost"))
    expect_error("supersedes 非 verified 报错",
                 lambda: memory.review_candidate(
                     root, "cand-e", "approve", supersedes="old-deprecated"))
    expect_error("supersedes 与 reject 同用报错",
                 lambda: memory.review_candidate(
                     root, "cand-e", "reject", supersedes="dup"))
    expect_error("approve 与 project 同 id 报错",
                 lambda: memory.review_candidate(root, "dup", "approve"))
    expect_error("undo 无审核记录报错",
                 lambda: memory.undo_review(root, "cand-e"))
    expect_error("undo 错误 id 报错",
                 lambda: memory.undo_review(root, "nope"))
    check("报错不改记忆文件",
          (root / "project_memory.json").read_bytes() == project_before
          and (root / "task_memory.json").read_bytes() == task_before)
    check("报错不写 audit", memory.load_audit(root) == [])


def main():
    check("VERSION=3.0", memory.VERSION == "3.0")
    groups = [
        ("conflicts", test_conflicts),
        ("approve", test_approve),
        ("reject", test_reject),
        ("supersede", test_supersede),
        ("undo", test_undo),
        ("freeze", test_freeze_excludes_deprecated),
        ("errors", test_errors),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        for name, fn in groups:
            try:
                fn(Path(tmp) / name)
            except Exception:  # noqa: BLE001 - 记录失败并继续跑其它组
                traceback.print_exc()
                check(f"{name} 组未抛异常", False)
    passed = sum(1 for _, ok in RESULTS if ok)
    failed = len(RESULTS) - passed
    print(f"\nPASS {passed} / FAIL {failed} / TOTAL {len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
