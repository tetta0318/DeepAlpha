"""Adapt a generated slice spec to its single-cycle role with cycle_spec.
Role selection and workflow state belong to the caller.
"""

from .spec import SliceSpecError, validate_spec


_EFFORT = {
    "overview": "主要な問いへの短い答えと直接の出典、最大の留保。資料内に明白な反例があれば結論に反映する。",
    "standard": "各主要な問いに答えまたは判定不能の理由があり、代替説明・反証を検討して採否と影響を示す。",
    "detailed": "重要な数値・比較条件の年度、単位、対象を原資料間で照合し、結論を覆し得る反証を追う。単一資料なら照合不能の項目と結論への影響を明記する。",
}
_FORMAT = {
    "report": "要旨、主要な問い別の結論、根拠、反証・限界の順で読める。",
    "list": "項目ごとに対象、判断、根拠、留保を対にする。該当項目がなければ確認した範囲と理由を書く。",
    "ranking": "比較軸と対象範囲を先に示し、比較可能な候補に順位、理由、根拠を付ける。同点は同順位、比較不能は理由付きで別記し、候補ゼロでも架空の順位を作らない。",
}
_EVIDENCE = "事実の根拠には添付、または添付に到達する子の結果を evidence に挙げ、brief、失敗理由、前回の方針だけを事実の出典にしない。"
_BRANCH = "回答に結論、反証とその影響、根拠、未確認点を入れる。"
# Version 2 sentences E (evidence), A (acquisition) and C (claims).
_EVIDENCE_V2 = "事実の根拠には添付か取得したページ、またはそれらに到達する子の結果を evidence に挙げる。brief、検索結果、失敗理由、前回の方針だけを事実の出典にしない。"
_ACQUIRE = "資料が足りなければ、種類 acquire の子で情報源から1件ずつ取得する。手掛かりがなければ検索か起点の URL から始め、取得したページのリンクをたどる。取得したページの内容を確かめるには、そのページを inputs に持つ調査の葉を作る。取得できなかった資料は理由とともに未確認点に残す。"
_CLAIMS = "回答では主張ごとに claims を書く。取得資料か添付に書かれた事実は basis を fact にして資料を sources に挙げ、それ以外の推論・評価は inference にする。検索結果だけを事実の根拠にしない。"
_OPEN = "open_questions には、結論・順位・採否を左右し、次の周で調べるべき問いだけを置く。軽微な留保は answer に書き、重要な問いが残らなければ空にする。"
EVIDENCE_V2, CLAIMS_V2 = _EVIDENCE_V2, _CLAIMS
_PLANNING = [
    "順序、比較軸、使える資料、結果で何を判断するかを reasoning に書く。",
    "主要な問いごとに枝の思考を作り、各子に問い、期待する成果、完了条件、必要な原資料を指定する。同じ回の兄弟に順序依存を作らず、後段は結果を読んだ次の回で作る。",
    "前調査が失敗・停止しても計画できるなら不足を最初の問いに含め、続行できなければ理由を示す。",
]
_SUMMARY = [
    "主要な問いごとに枝の答えと反対の証拠を突き合わせ、指定形式の回答を作る。失敗した試行や枝は反証・否定の根拠に使わない。",
    "主要な結論・候補の採否・順位が変わり得る不足に、読める資料と具体的な問いがあれば子を作る。解決したときの判定を子の完了条件に書き、結果を再統合する。",
    "測定値自体がなければ影響と必要な追加資料を未確認点に書く。続行できなければ確認範囲と終了理由を残す。",
]


def _v2(spec: dict, role: str, effort: str, output_format: str, multi: bool = False) -> dict:
    """Apply a role of the acquisition cycle (spec_version 2); the order follows the design table."""
    def kinds(*names):
        return [k for k in names if k != "research" or spec["child_inputs"]]

    if role == "research_leaf":
        return spec
    if role == "root_preliminary":
        spec.update(allowed_actions=["spawn"], allowed_child_kinds=["thought"], completion=[
            "前調査の思考を1件だけ作り、inputs に全添付を同じ順で渡す（添付がなければ空）。その子には、背景（対象・範囲・用語・前提）を添付と情報源から確かめ、未確認点とともに出典付きで短く返すよう指定する。",
        ])
    elif role == "preliminary_start":
        spec.update(allowed_actions=["spawn"], allowed_child_kinds=kinds("research", "acquire"), completion=[
            "背景（対象・範囲・用語・前提）を確かめる子を1件以上作る。添付で確かめられる問いは調査の葉にし、資料が足りなければ acquire の子で取得する。",
            _ACQUIRE,
        ])
    elif role == "preliminary_resume":
        spec.update(allowed_actions=["spawn", "answer", "stop"], allowed_child_kinds=kinds("research", "acquire"), completion=[
            "確認できた対象・範囲・用語・方法選択の前提を短い回答にし、出典を evidence、持越しを open_questions に置く。",
            _ACQUIRE, _CLAIMS, _EVIDENCE_V2, "続行できなければ確認できた範囲と終了理由を示す。",
        ])
    elif role in ("root_planning", "root_summary"):
        if effort not in _EFFORT or output_format not in _FORMAT:
            raise SliceSpecError("Planning and summary require a known effort and output format.")
        common = [_EFFORT[effort], _FORMAT[output_format], _EVIDENCE_V2]
        if role == "root_planning":
            spec.update(allowed_actions=["spawn", "stop"], allowed_child_kinds=["thought"], completion=[
                *_PLANNING, "各枝の完了条件に、必要な資料を情報源から取得して調べることを含める。", *common])
        else:
            spec.update(allowed_actions=["spawn", "answer", "stop"],
                        allowed_child_kinds=kinds("research", "thought", "acquire"),
                        completion=[*_SUMMARY, *common, _ACQUIRE, _CLAIMS, *([_OPEN] if multi else [])])
    elif role == "branch":
        done = list(spec["completion"])
        if _BRANCH not in done:
            done.append(_BRANCH)
        spec.update(allowed_child_kinds=kinds("research", "thought", "acquire"),
                    completion=[*done, _EVIDENCE_V2, _ACQUIRE, _CLAIMS])
    else:
        raise SliceSpecError(f"Unknown single-cycle role: {role!r}")
    return spec


def cycle_spec(base: dict, *, role: str, effort: str, output_format: str, multi: bool = False) -> dict:
    """Return a validated role-specific spec from root_thought_spec, child_spec or resume_spec.

    ``multi`` (a counted or continuous task) appends the open-questions rule to the root summary.
    """
    spec = dict(base)
    expected_kind = "research" if role == "research_leaf" else "thought"
    if spec["kind"] != expected_kind:
        raise SliceSpecError(f"The {role} role requires a {expected_kind} slice.")
    if spec["spec_version"] == 2:
        return validate_spec(_v2(spec, role, effort, output_format, multi))

    if role == "root_preliminary":
        spec.update(allowed_actions=["spawn"], allowed_child_kinds=["thought"], completion=[
            "全添付を渡す前調査の思考を1件だけ作り、その子に背景の問いを調査の葉で確認し、対象・範囲・用語・前提・未確認点を出典付きで短く返すよう指定する。",
        ])
    elif role == "preliminary_start":
        spec.update(allowed_actions=["spawn"], allowed_child_kinds=["research"], completion=[
            "背景（対象・範囲・用語・前提）を確かめる具体的な調査の葉を1件以上作る。葉には条件と推測、用語、不明点を summary に書き、提出範囲内の source_references を返すよう指定する。",
        ])
    elif role == "preliminary_resume":
        spec.update(allowed_actions=["answer", "stop"], allowed_child_kinds=[], completion=[
            "確認できた対象・範囲・用語・方法選択の前提を短い回答にし、出典を evidence、持越しを open_questions に置く。",
            "続行できなければ確認できた範囲と終了理由を示す。",
        ])
    elif role in ("root_planning", "root_summary"):
        if effort not in _EFFORT or output_format not in _FORMAT:
            raise SliceSpecError("Planning and summary require a known effort and output format.")
        if role == "root_planning":
            spec.update(allowed_actions=["spawn", "stop"], allowed_child_kinds=["thought"], completion=[
                "順序、比較軸、使える資料、結果で何を判断するかを reasoning に書く。",
                "主要な問いごとに枝の思考を作り、各子に問い、期待する成果、完了条件、必要な原資料を指定する。同じ回の兄弟に順序依存を作らず、後段は結果を読んだ次の回で作る。",
                "前調査が失敗・停止しても計画できるなら不足を最初の問いに含め、続行できなければ理由を示す。",
            ])
        else:
            spec.update(allowed_actions=["spawn", "answer", "stop"], allowed_child_kinds=["research", "thought"], completion=[
                "主要な問いごとに枝の答えと反対の証拠を突き合わせ、指定形式の回答を作る。失敗した試行や枝は反証・否定の根拠に使わない。",
                "主要な結論・候補の採否・順位が変わり得る不足に、読める資料と具体的な問いがあれば子を作る。解決したときの判定を子の完了条件に書き、結果を再統合する。",
                "測定値自体がなければ影響と必要な追加資料を未確認点に書く。続行できなければ確認範囲と終了理由を残す。",
            ])
        spec["completion"].extend([_EFFORT[effort], _FORMAT[output_format], _EVIDENCE])
        if multi and role == "root_summary":
            spec["completion"].append(_OPEN)
    elif role == "branch":
        if _BRANCH not in base["completion"]:
            spec["completion"] = [*base["completion"], _BRANCH]
    elif role != "research_leaf":
        raise SliceSpecError(f"Unknown single-cycle role: {role!r}")
    return validate_spec(spec)
