"""Scripted fake model for version 2 decisions that chooses everything from the material it received.

Derived from the inputs of the slice (``case.inputs``), never from knowledge of a fixture:
- search query: the task request in the brief ("## タスクの目的"); the source: the first catalog source with a
  search in the brief's "## 情報源" list; page requests: the links of a search result.md whose host lies in a
  listed domain; each answered page is read by one research leaf (its text lines carrying a percent figure).
- facts: lines with a "%" in a leaf result, copied into the preliminary answer ("事実: ...") as fact claims
  that cite the leaf result; failed fetches (reason code and URL in their result.md) become "未確認: ...".
- branches: one per "事実: " line of the preliminary result, each re-stating its line as a fact claim.
- conclusion: an inference claim whose direction follows the words 増 or 減 of the first fact line with a
  figure; a second one follows a figure of 50% or more. Only numbers and words of the material decide.
"""

from dataclasses import dataclass, field
import re

from . import Scenario

LINK = re.compile(r"\[([^\]]+)\]\((https://[^)\s]+)\)")
SOURCE = re.compile(r"- `(\S+?)`：.*?領域：(.*?)。検索：(あり|なし)")
REQUEST = re.compile(r"- 要求：(?:page (\S+)|search「(.*)」（(\S+)）)")
REASON = re.compile(r"- 理由：(\S+?)（")
PERCENT = re.compile(r"(\d+)%")


@dataclass
class Plan:
    """Evidence positions (into the slice sources) and claims (statement, basis, positions) of an answer."""
    evidence: list = field(default_factory=list)
    claims: list = field(default_factory=list)


class WebScenario(Scenario):
    v2 = True

    def complete(self, sid, action=None, children=(), summary="Verified.", source=-1, answer="Final answer"):
        if not isinstance(source, Plan):
            return super().complete(sid, action, children, summary, source, answer)
        super().complete(sid, action, children, summary, source.evidence[0], answer)

        def edit(decision, refs):
            decision["evidence"] = [{"source": refs[i], "note": "Evidence"} for i in source.evidence]
            decision["claims"] = [{"statement": s, "basis": b, "sources": [refs[i] for i in p]}
                                  for s, b, p in source.claims]
        self.edit_decision(sid, edit)


def _body(text):
    return text.split("\n---\n", 1)[-1]


def _figure_lines(text):
    """Lines of a text that carry a percent figure (headers and bullet metadata are skipped)."""
    return [line.strip().removeprefix("事実: ") for line in text.splitlines()
            if PERCENT.search(line) and not line.lstrip().startswith(("-", "#", "未確認", "確認："))]


def _catalog(brief):
    return [(m[1], m[2].split("、"), m[3] == "あり") for m in map(SOURCE.match, brief.splitlines()) if m]


def _sense(line):
    return "増加" if "増" in line else "減少" if "減" in line else "変化なし"


def web_model(case):
    def respond(state, node, material):
        inputs = case.inputs(node["slice_id"])
        texts = [text for _, _, text in inputs]
        brief = next((t for t in texts if t.startswith("# 思考スライスの資料")), "")
        acquired = [i for i, t in enumerate(texts) if t.startswith("# 取得資料")]
        slices = [i for i, (path, _, _) in enumerate(inputs) if "/slices/" in path and path.endswith("result.md")]
        root = node["node_id"] == state["tree"]["root_node_id"]
        if node["kind"] == "research":
            page = acquired[0]
            return None, (), "\n".join(_figure_lines(_body(texts[page]))), None, page
        if root and node["round"] == 1:
            return "spawn", [("thought", "背景の確認", tuple(range(1, 1 + len(node["inputs"]))) or None)], "", None
        if root and node["round"] == 2:
            facts = [l for i in slices for l in _figure_lines(texts[i])]
            return "spawn", [("thought", f"確認：{line}", slices[0]) for line in facts], "", None
        if root:
            latest = {l: i for i in slices for l in _figure_lines(texts[i])}  # the latest result states a line
            facts = [(i, l) for l, i in latest.items()]
            claims = [(line, "fact", [i]) for i, line in facts]
            lead = next((line for _, line in facts if _sense(line) != "変化なし"), "")
            claims.append((f"試行期間の利用は{_sense(lead)}した。", "inference", []))
            if any(int(m[1]) >= 50 for _, line in facts for m in PERCENT.finditer(line) if "増" not in line):
                claims.append(("アンケートでは夜間開館の継続を望む声が過半数である。", "inference", []))
            return "answer", (), "", "結論: " + " ".join(s for s, b, _ in claims if b == "inference"), \
                Plan(sorted({i for _, _, p in claims for i in p}), claims)
        if node["node_id"] == state["single_cycle"]["preliminary_node_id"]:
            return _preliminary(node, inputs, texts, brief, acquired, slices)
        line = node["question"].removeprefix("確認：")
        return "answer", (), "", f"事実: {line}", Plan([slices[0]], [(line, "fact", [slices[0]])])
    return respond


def _preliminary(node, inputs, texts, brief, acquired, slices):
    catalog = _catalog(brief)
    requests = [REQUEST.search(texts[i]) for i in acquired]
    if not acquired:
        query = brief.split("## タスクの目的", 1)[1].split("\n\n", 2)[1].strip().rstrip("？?")
        source = next(sid for sid, _, search in catalog if search)
        return "spawn", [("acquire", "資料を探す", None,
                          {"type": "search", "source": source, "query": query})], "", None
    asked = {m[1] for m in requests if m[1]}
    if not slices and not asked:  # follow the links of the search results
        children = []
        for i in acquired:
            for label, url in dict.fromkeys(LINK.findall(texts[i])):
                host = url.split("/")[2]
                owner = next((sid for sid, domains, _ in catalog if host in domains), None)
                if owner:
                    children.append(("acquire", f"「{label}」を読む", None, {"type": "page", "source": owner, "url": url}))
        return "spawn", children, "", None
    pages = [i for i in acquired if REQUEST.search(texts[i])[1] and "状態：failed" not in texts[i]]
    if not slices:  # one leaf per retrieved page
        return "spawn", [("research", f"{REQUEST.search(texts[i])[1]} の数値を確かめる", i) for i in pages], "", None
    facts = [(i, l) for i in slices for l in _figure_lines(texts[i])]
    missed = [f"未確認: {REQUEST.search(texts[i])[1]}（{REASON.search(texts[i])[1]}）"
              for i in acquired if "状態：failed" in texts[i] and REQUEST.search(texts[i])[1]]
    answer = "\n".join([f"事実: {line}" for _, line in facts] + missed)
    return "answer", (), "", answer, Plan(sorted({i for i, _ in facts}), [(l, "fact", [i]) for i, l in facts])
