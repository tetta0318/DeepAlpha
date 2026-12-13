"""Digest node wording and spec. Entries: digest_fields, digest_spec. Standard library and
research modules only.
"""

from .cycle import CLAIMS_V2, EVIDENCE_V2
from .spec import resume_spec, validate_spec

DIGEST_COMPLETION = [
    "問いと親の判断記録を読み、各結果がその問いについて示すことをまとめる。資料にない事実を補わない。",
    "多くの結果に共通する結論と、それに当てはまらない例外・反例・外れ値・結果どうしの矛盾を分けて書く。例外は1件だけでも省略せず、該当する結果ごとに具体的に書く。",
    "answer は「共通点」「例外・反例」「失敗・停止した結果」「未確認点」の見出しをこの順に持ち、該当がなければ「なし」と書く。",
    "例外・反例・矛盾を示す結果は必ず evidence に挙げ、note に要点を書く。evidence の上限を超えるときは例外を優先する。",
    "失敗・停止した結果は成果として扱わず、理由だけを挙げる。",
    "新しい問いは作らない。足りない点は open_questions に書く。",
]


def _completion(spec_version):
    """The six fixed sentences, plus the evidence and claims sentences for version 2."""
    return [*DIGEST_COMPLETION, EVIDENCE_V2, CLAIMS_V2] if spec_version == 2 else list(DIGEST_COMPLETION)


def digest_fields(parent_question, *, level, index, count, size, spec_version=1):
    """Return the question and fixed completion texts of one digest node."""
    return {
        "question": f"中間まとめ（第{level}段 {index}/{count}）：問い「{parent_question}」に向けて、{size}件の結果をまとめる。",
        "completion": _completion(spec_version),
    }


def digest_spec(node, inputs, *, task_id, cycle, slice_id, spec_version=1):
    """Return the validated answer-only thought spec of a digest slice."""
    spec = resume_spec(node, inputs, task_id=task_id, cycle=cycle, slice_id=slice_id, spec_version=spec_version)
    spec.update(allowed_actions=["answer"], allowed_child_kinds=[])
    if spec_version == 2:
        spec["completion"] = [*(c for c in spec["completion"] if c not in (EVIDENCE_V2, CLAIMS_V2)), EVIDENCE_V2, CLAIMS_V2]
    return validate_spec(spec)
