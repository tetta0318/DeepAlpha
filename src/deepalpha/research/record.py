"""Build next.json content and the decision.md text. Entries: plan_next, render_decision_record.

Standard library only; saving the files belongs to workspace.
"""

from collections.abc import Mapping, Sequence
import re
from urllib.parse import quote
from uuid import UUID

from .spec import BRIEF_LABEL, SliceSpecError

_JUDGMENT = {"spawn": "子の問いを作る", "answer": "問いに答える", "stop": "続行できない"}
_KIND_TEXT = {"research": "調査", "thought": "思考", "acquire": "取得"}
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _is_uuid4(value: object) -> bool:
    try:
        return isinstance(value, str) and UUID(value).version == 4 and str(UUID(value)) == value
    except ValueError:
        return False


def plan_next(
    spec: Mapping[str, object], decision: Mapping[str, object], *, artifact_sha256: str,
    child_slice_ids: Sequence[str] = (),
) -> dict[str, object]:
    """Return next.json content; child_slice_ids hold one UUID v4 per child, in order."""
    if not isinstance(artifact_sha256, str) or not _SHA256.fullmatch(artifact_sha256):
        raise ValueError("artifact_sha256 must be 64 lowercase hex digits.")
    action = decision["action"]
    children = decision.get("children", []) if action == "spawn" else []
    ids = list(child_slice_ids)
    if (
        len(ids) != len(children) or not all(_is_uuid4(i) for i in ids)
        or len(set(ids)) != len(ids) or spec["slice_id"] in ids
    ):
        raise ValueError("Provide one distinct UUID v4 per child.")
    plan: dict[str, object] = {
        "next_version": spec.get("spec_version", 1), "task_id": spec["task_id"], "cycle": spec["cycle"],
        "slice_id": spec["slice_id"], "artifact_sha256": artifact_sha256, "action": action,
    }
    if action == "spawn":
        plan["children"] = [
            {
                "slice_id": slice_id, "parent_slice_id": spec["slice_id"],
                **{key: child[key] for key in (
                    "key", "kind", "question", "expected_output", "completion_criteria", "inputs",
                )},
                **({"request": child["request"]} if child["kind"] == "acquire" else {}),
            }
            for slice_id, child in zip(ids, children)
        ]
    elif action == "answer":
        plan.update(answer=decision["answer"], answer_to=spec["parent_slice_id"])
    else:
        plan.update(stop_reason=decision["stop_reason"], answer_to=spec["parent_slice_id"])
    return plan


def _link(spec: Mapping[str, object], path: str) -> str:
    roles = {item["path"]: item["role"] for item in spec["inputs"]}
    if path not in roles:
        raise SliceSpecError(f"Path is not an input of the slice: {path!r}")
    text = BRIEF_LABEL if roles[path] == "brief" else path.rsplit("/", 1)[-1]
    text = re.sub(r"([\\\[\]])", r"\\\1", text)
    return f"[{text}](../../../../{quote(path)})"


def _line(text: str) -> str:
    return " ".join(text.split())


def _claim_lines(claims: Sequence[Mapping[str, object]]) -> list[str]:
    lines = ["## 主張"]
    for claim in claims:
        basis = "事実" if claim["basis"] == "fact" else "推定"
        sources = "、".join(claim["sources"])
        suffix = f"（根拠：{sources}）" if sources else ""
        lines.append(f"- [{basis}] {_line(claim['statement'])}{suffix}")
    return [*lines, ""]


def render_decision_record(
    spec: Mapping[str, object], decision: Mapping[str, object], plan: Mapping[str, object]
) -> str:
    """Render decision.md; decision is parse_decision's result and plan is plan_next's."""
    action = decision["action"]
    lines = [
        f"# {decision['title']}", "",
        f"- 種類: 思考 / サイクル {spec['cycle']} / スライス {spec['slice_id']}",
        f"- 問い: {_line(spec['question'])}",
        f"- 判断: {_JUDGMENT[action]}", "",
        decision["reasoning"], "",
        *(_claim_lines(decision["claims"]) if spec.get("spec_version", 1) == 2 and action == "answer" else []),
        "## 根拠",
        *([f"- {_link(spec, e['source'])}: {_line(e['note'])}" for e in decision["evidence"]] or ["- なし"]),
        "", "## 未確認点",
        *([f"- {_line(q)}" for q in decision["open_questions"]] or ["- なし"]),
        "", "## 次の行動", "",
    ]
    if action == "spawn":
        for number, child in enumerate(plan["children"], 1):
            shown = [_link(spec, p) for p in child["inputs"]]
            lines.append(f"{number}. {_KIND_TEXT[child['kind']]}: {_line(child['question'])}")
            if child["kind"] == "acquire":
                request = child["request"]
                detail = (f"page {request['url']}" if request["type"] == "page"
                          else f"search「{request['query']}」（{request['source']}）")
                lines.append(f"   - 取得：{detail}")
            lines += [
                f"   - 期待する成果: {_line(child['expected_output'])}",
                f"   - 完了条件: {_line(child['completion_criteria'])}",
                f"   - 渡す資料: {'、'.join(shown) or 'なし'}",
                f"   - スライスID: {child['slice_id']}",
            ]
    elif action == "answer":
        lines += ["### 回答", "", decision["answer"], "",
                  "報告に進む。" if spec["parent_slice_id"] is None else "親の問いに返す。"]
    else:
        lines += ["### 続行できない理由", "", decision["stop_reason"]]
    return "\n".join(lines) + "\n"
