# 問いの木の分岐と集約 v0.1

段階3B「分岐と集約」の設計。3Aの[スライスの入出力契約](slice_contract_v01.md)が作る `next.json` を受け取り、workflow が子の投入・失敗の取り込み・親の再開を進め、workspace が木の記録、親ごとのまとめ、目次を保存する。思考の受け渡しは既存の Gleaner `document-synthesis` v1 の範囲で行い、Gleaner のコードと契約は変えない。進め方と現在地は[実装計画](implementation_plan.md#3b-の設計案)にある。

## 範囲

- 3Bで作るもの：問いの木の記録（ノード、親子、依存）、`next.json` の適用、子と再開スライスの指示・登録・回収、拒否と失敗の再試行、子の結果を親の入力にする `result.md`、親ごとのまとめ、`tree.md`、`context.md`。
- 3Aのものをそのまま使う：`spec.json`・`brief.md`・goal の生成と検証、`decision_json` の検証、`decision.json`・`decision.md`・`next.json`・`rejection.json` の作成、思考の根の登録（`submit --kind thought`）と回収。
- 範囲外：フェーズ移行と報告（段階4）、遅着・期限・中断点の網羅（段階5A）、子の多い親の中間まとめ（段階5B）、複数サイクル（段階7）。

## データモデル

### ノードとスライス

- **スライス**は Gleaner の1タスクに対応する実行単位。IDはサイクル内の UUID v4、冪等キーは2Aの `deepalpha:<task-id>:<cycle>:<slice-id>` をそのまま使う。
- **ノード**は木の中の1つの問い。種類は `thought` か `research`。ノードIDはそのノードの最初のスライスのIDとする。根は3Aの思考の根のスライスID、子は `next.json` の `children[].slice_id`（3Aの受理時に発行済み）。新しいIDを発行しないので、3Aの記録とそのまま対応する。
- 思考ノードは**回**（`round`、1から）を持つ。回1は最初の判断、回2以降は子の結果を受けた再開の判断で、回ごとに新しいスライスIDを発行する。2Aの「問い・資料を変えた仕事には新しいスライスIDを使う」と、3Aの「親の再開は同じ問いに新しい思考スライスIDを割り当てる案」に合わせる（[未解決事項 U1](#未解決事項)）。
- 同じ回のやり直しは**試行**（`attempt`、1から）で区別し、試行ごとに新しいスライスIDを使う。Gleaner は同じ冪等キーの終端タスクを再実行しないため。
- 3Aの `spec.parent_slice_id` は「この問いを作った親の判断スライスID」とし、同じノードの回・試行ではすべて同じ値を引き継ぐ。`next.json` の `answer_to` はこの値になり、3Bは親ノードへの対応を確かめる。

### 親子と依存の区別

| 関係 | 記録 | 意味 | 実行への影響 |
| --- | --- | --- | --- |
| 親子 | ノードの `parent_node_id` と作成元の判断スライスID・回 | 問いの所属。親の判断が子を作った。 | 親の次の回は、それまでに作った直接の子がすべて終端になるまで始めない。 |
| 依存 | ノードの `depends_on`（ノードIDの一覧） | 実行に別ノードの結果が必要。 | 依存先がすべて `answered` で終わるまで、このノードのスライスを作らない。 |

- 依存は子の `inputs` から導く。`cycles/<n>/slices/<x>/result.md` を含めば、そのファイルを結果に持つノードを `depends_on` に加える。添付だけを読む子は依存を持たない。
- 3Aの規則で子の `inputs` は親の `child_inputs`（親が読んだ資料）に限られる。親が読んだ結果はすでに終端なので、3Aの出力からは未完了のノードや自分の祖先への依存は生まれない。3Bは防御として、依存先が存在しない、`answered` でない、自分の祖先である、のいずれかなら `next.json` を適用しない（`tree_dependency_invalid`）。これにより待ちグラフ（親→直接の子、ノード→依存先）は作成順に沿った非巡回のまま保たれる。
- 調査ノードは常に葉とする。調査スライスの成果からは判断を読まず、`fields.decision_json` があっても無視する。3Aの調査の `spec` は `allowed_actions: []` なので子を作れない。3Bは `parent_slice_id` が調査スライスを指す子を受け付けない（`tree_parent_not_thought`）。

### 状態の値

| ノードの状態 | 意味 |
| --- | --- |
| `pending` | 依存待ち、またはスライスを未作成。 |
| `running` | 現在の回・試行のスライスを登録済みで、結果待ち。 |
| `waiting_children` | 思考ノードが子を作り、子の終端を待つ。Gleaner のワーカーは占有しない。 |
| `answered` | 調査は成果の検証済み、思考は `answer` を受理済み。結果は不変。 |
| `stopped` | 思考が `stop` を返した。 |
| `failed` | 再試行を使い切った、または取消された。 |
| `abandoned` | 依存先が `answered` にならず、実行の前提を失った。 |
| `stalled` | 3Bで進められない（下記）。人の確認を待つ。 |

終端は `running`・`pending`・`waiting_children` 以外のすべて。スライスの区分は2B（`waiting`、`partial`、`completed`、`failed`）と3A（`rejected`）に従い、3Bは登録前の `prepared` を加える。

## workflow の進行

### 1回の進行

`advance_tree(data_dir, task_id, *, command)` がサイクルのロックを取り、次を順に1回ずつ行う。各段階は繰り返しても同じ状態に収束し、途中で止まっても次の呼び出しで続きから進む。根は3Aの `submit --kind thought` で登録済みであることを前提にし、未登録なら終了1にする（[未解決事項 U8](#未解決事項)）。Gleaner の設定とプロジェクトは根の `submission.json` に保存されたものを使う。

1. **回収。** `submitted` の各スライスを2B・3Aと同じ方法で照会する。思考の成果は3Aの手順で受理（`next.json` まで作成）または拒否する。
2. **判断の適用。** `collection.json` が `completed` で、`next.json` の `artifact_sha256` が一致する思考スライスだけを対象に、[次の行動の適用](#次の行動の適用)を行う。適用はスライスIDごとに1回とし、適用済みの記録と新しいノード・状態の変更を1回の書き込みで保存する。
3. **終端の取り込み。** 調査スライスの完了でノードを `answered` にする。拒否・失敗は[再試行](#拒否と失敗の扱い)か終端に進める。依存先が `answered` 以外の終端になったノードを `abandoned` にする。終端になったノードの `result.md` を書く。
4. **スライスの作成。** 実行可能なノード（下記）ごとにスライスIDを発行し、3Aの部品で `spec.json`・`brief.md` を作り、資料を配置して提出データを確定し、スライスを `prepared` で記録する。
5. **登録。** `prepared` のスライスを2Aと同じ手順で登録し、Gleaner タスクIDを照合して `submitted` にする。
6. **目次の再生成。** 親ごとのまとめ、`tree.md`、`context.md` を作り直す。

### 実行可能になる条件

- **新しいノード**（調査、または思考の回1）：`pending` で、`depends_on` のすべてが `answered`。
- **思考の再開**（回 k+1）：`waiting_children` で、回 k までに作った直接の子がすべて終端。成功しなかった子があっても再開し、その結果（理由）を入力に含める（[U2](#未解決事項)）。子の一部だけがそろった段階での早期再開はしない（[U4](#未解決事項)）。
- 再開の入力が3Aの上限（思考の `inputs` 50件）を超える場合は `stalled`（`input_limit`）にする。中間まとめは段階5Bで扱う。
  - 段階5で置き換え：50件を超える再開は[中断・再開と大規模化の契機と範囲](recovery_scale_v01.md#契機と範囲)の中間まとめで扱い、`input_limit` は作成時の入力が48件以上の場合だけに残る。

### 次の行動の適用

| `next.json` の行動 | 3Bの処理 |
| --- | --- |
| `spawn` | 木の制約を確かめ、`children` の順に子ノードを `pending` で追加する。ノードIDは子の `slice_id`、問い・期待する成果・完了条件・`inputs` は `next.json` の値をそのまま記録する。親は `waiting_children`。 |
| `answer` | 思考ノードを `answered` にし、この回の判断から `result.md` を作る。根なら木を `answered` とし、段階4で報告に進む。 |
| `stop` | 思考ノードを `stopped` にし、`stop_reason` から `result.md` を作る。親にとっては終端の子。根なら木を `stopped` とする。 |

`next.json` を適用するのは思考ノードのスライスだけとする。調査ノードのスライスに `next.json` や判断があっても読まず、そのノードの状態も変えない（調査の回収結果だけで `answered` などに進む）。思考ノードの判断で、`answer_to` がこのノードの `parent_slice_id` と一致しない（`tree_answer_to_invalid`）、または木の制約違反（子の `parent_slice_id` が調査スライスを指す `tree_parent_not_thought`、`tree_dependency_invalid`）のときは適用せず、判断した思考ノードを `stalled` にして理由を残す。3Aで受理済みの判断なので、自動の再試行はしない。再試行のスライスは `slice_id` 以外の入力（brief のパスを含む）を前の試行と同じにし、`input_sha256` を一致させる。

### 拒否と失敗の扱い

3Aは判断の拒否を記録するだけで再試行しない。3Bでは次を推奨案として採り、選択肢を[未解決事項 U3](#未解決事項)に示す。

- スライスが `failed`（Gleaner の `failed`・`expired`）か、思考の判断が `rejected` になったら、同じノード・同じ回で新しいスライスIDを発行し、同じ入力でやり直す。`spec.json` は `slice_id` 以外を同じにし、`brief.md` は同じ入力から同じバイト列になる。
- 試行の上限は1回の判断につき2回（最初の試行と再試行1回）。上限に達したノードは `failed` にする。
- Gleaner の `cancelled` は利用者の意思とみなし、再試行せず `failed` にする。
- 2Bの成果物検証の失敗（成功状態なのに成果物が欠落・不正）は回収エラーとして記録を保ち、次の `advance` で再照会する。試行は消費しない。
- 子が `waiting`・`partial` の間、親は期限なく待つ。空き枠待ちの継続は Gleaner が担い、遅着・期限は段階5Aで決める。
  - 段階5で置き換え：遅着・期限・空き枠待ちは[中断・再開と大規模化の遅着](recovery_scale_v01.md#遅着)と[空き枠待ち](recovery_scale_v01.md#空き枠待ち)で決める。
- 根が `failed` になったら木を `failed` とし、理由を残す。

### 重複投入の防止

- **判断の適用。** 適用済みの判断スライスIDを状態に残す。子のIDは3Aが `next.json` に固定しているので、再適用しても同じノードになり、二重には作らない。
- **スライスの登録。** 2Aと同じく、スライスと提出データを `prepared` で保存してから登録し、再実行では保存済みの提出データを同じ冪等キーで再送する。受理後に応答が失われても Gleaner 側は1件のまま。
- **親の二重起動。** 回 k+1 のスライスは、ノードが `waiting_children` かつ記録上の回が k のときだけ作る。この遷移とスライスの記録はロック下の1回の書き込みにする。再試行も、ノードの現在の試行が終端のときだけ作る。
- **進展のない再開。** 再開の判断の子がすべて、同じノードの既存の子と種類・正規化した問い・`inputs` が同じで、しかもそれらが `answered` なら、子を作らずノードを `stalled`（`no_progress`）にする。失敗した子と同じ問いの再投入は、やり直しとして許す（[U6](#未解決事項)）。

## 親の再開時の入力

### 入力の決め方

思考の回 k+1 の `spec.inputs` を次の順に組み立てる。役割は3Aの4種だけを使う。

| 順 | 役割 | 内容 |
| --- | --- | --- |
| 1 | `brief` | この回の `cycles/<n>/slices/<slice-id>/brief.md`（3Aの形式）。 |
| 2 | `attachment`・`material` | ノード作成時の `inputs`（根は全添付、子は `next.json` の `inputs`）。順序を保つ。添付は `attachment`、それ以外は `material`。 |
| 3 | `material` | 直前の回の判断記録 `cycles/<n>/slices/<前回の slice-id>/decision.md`（[U5](#未解決事項)）。 |
| 4 | `child_result` | 直接の子の `result.md`。作成元の回、`children` の順。 |

- 調査ノードの `inputs` は2（`next.json` の `inputs`）だけ。goal は3Aの規則で `question`・`expected_output`・`completion_criteria` から作る。
- 思考の回1の `inputs` は1と2だけ。
- `child_inputs` は3Aの規則どおり `inputs` から `brief` を除いたもの。再開の判断が作る子には、前の子の結果や前回の判断を渡せる。これで「不足した証拠」を、その結果を参照する具体的な調査の子にできる。
- 渡さないもの：孫以下の結果、兄弟や別の枝の結果（明示した `inputs` を除く）、親ごとのまとめ、`tree.md`、`context.md`。

### ノードの結果 `result.md`

終端になったノードごとに、最後のスライスのディレクトリに `result.md` を1度だけ書く。UTF-8・LF、同じ記録から同じバイト列にする。親の入力と目次はこのパスを参照する。

| ノード | 内容 |
| --- | --- |
| 調査の `answered` | 問い、期待する成果、2Bで検証した `summary`、出典のタスク内パスの一覧。 |
| 思考の `answered` | 問い、受理した判断の `title`、`answer`、未確認点、根拠のタスク内パス。 |
| `stopped` | 問い、`title`、`stop_reason`、未確認点。 |
| `failed`・`abandoned`・`stalled` | 問い、状態、理由コード、最後に記録した理由（Gleaner の原状態と理由、拒否の理由コード、依存先）。成果がないことを明記する。 |

見出しの形は実装時に固定データで決め、モデルの文章は本文にだけ入れる。

### 入力が変わらないことの保証

- 入力の一覧は、このノードの記録、直接の子の記録、ノード作成時の `inputs` だけから決める。木のほかの部分は読まない。
- 一覧に入るファイル（添付、終端ノードの `result.md`、受理済みの `decision.md`）は作成後に書き換えない。3Aの `write_slice_file(..., immutable=True)` と同じく、既存と食い違えば保存しない。
- 並び順は記録の作成順で決まり、ファイルシステムの列挙順に依存しない。
- このため、別の枝にどれだけ長い資料や結果を追加しても、親の `spec.inputs`、配置した資料のバイト列、合計の長さは変わらない（3B-03）。

### 入力の記録

- 順序と役割は `spec.json` の `inputs`、配置先と資料ごとの SHA-256 は2Aの `submission.json` が記録する。3Bは `submission.json` に資料ごとのバイト数と合計 `input_bytes` を加える。
- `state.json` のスライスの要素に `input_sha256`（`inputs` の `path`・`role` と各 SHA-256 を順に並べた正規化 JSON のハッシュ）と `input_bytes` を写す。再試行は同じ入力を使うので、試行間で `input_sha256` が一致する。思考入力の大きさは段階5Bでも使う。

## workspace の保存形式

### パス

| タスク内のパス | 内容 | 書き方 |
| --- | --- | --- |
| `cycles/<n>/state.json` | 既存の `cycle`・`slices` に `tree`（`root_node_id`、木の状態と理由）、`nodes`（ノードIDごとの種類、問い、期待する成果、完了条件、`inputs`、`parent_node_id`、作成元の判断スライスID・回、`depends_on`、状態、回、試行、現在のスライスID、結果のパスと SHA-256、理由）、`applied_decisions` を加える。`slices` の要素に `node_id`、`round`、`attempt`、`status`、`input_sha256`、`input_bytes` を加える。 | 木の唯一の正本。ロック下で一時ファイルに書き、同じディレクトリでアトミックに置き換える（1Aと同じ）。 |
| `cycles/1/submission.json`、`collection.json` | 根の回1（3Aのまま）。 | 3Aのまま。 |
| `cycles/<n>/slices/<slice-id>/` | 3Aの `spec.json`、`brief.md`、`decision.json`、`decision.md`、`next.json`、`rejection.json` に加え、根の回1以外の `submission.json`・`collection.json`（2A・2B・3Aと同じ項目）と `result.md`。 | 一時ファイルから置き換える。`collection.json` 以外は1度だけ書き、食い違えば保存しない。 |
| `cycles/<n>/summaries/<node-id>.md` | 思考ノードごとのまとめ。問い、状態、結論（終端のとき）、各回の判断記録へのリンク、直接の子の一覧（種類、問い、状態、`result.md` へのリンク）、依存先へのリンク、未確認点。 | 状態と不変の成果物から再生成する。 |
| `cycles/<n>/tree.md` | 根からの字下げ付き目次。思考はまとめ、調査は `result.md` にリンクし、状態と依存先を併記する。 | 同上。 |
| `context.md` | 木の状態、最新に受理した判断の `title` と `decision.md` へのリンク、`tree.md` へのリンク、`stalled`・`failed` のノード。 | 同上。 |

- 3Aの `workspace` の `slice_file` が許す名前に `submission.json`、`collection.json`、`result.md` を加える。
- ロックはサイクルごとに1つ（既存の `cycles/<n>/.submit.lock` を共用）とし、`advance_tree` は Gleaner の呼び出しを含めてロック下で行う（[U9](#未解決事項)）。

### アトミック性と再生成

- `state.json` は1回の置き換えで、判断の適用・状態遷移・新しいスライスの記録を同時に反映する。置き換えの前に止まれば前の状態のまま読める。
- スライス単位のファイルは、`state.json` から参照される前に書き終える。参照されていない残りは再実行で同じ内容として扱うか無視する。
- `summaries/`、`tree.md`、`context.md` は `state.json` の更新後に再生成する。失敗しても状態は戻さず、次の `advance` か `tree` で作り直す。同じ状態からは同じバイト列を作る。

## 3Aの確定版に対する前提と調整点

3Aの[3B へ渡す前提](slice_contract_v01.md#3b-へ渡す前提)を次のように受ける。

| 3Aの前提 | 3Bの扱い |
| --- | --- |
| `next.json` の `children` が子の唯一の定義、子のスライスIDは発行済み | そのIDをノードIDと子の回1のスライスIDに使い、冪等キーを作る。 |
| 子の結果を `result.md` にして `child_result` で渡す案 | 採用。[ノードの結果](#ノードの結果-resultmd)で全終端に広げ、失敗も同じパスで渡す。 |
| 親の再開は新しい思考スライスIDの案、問いとスライスの分け方は3Bで決める | ノードID＝最初のスライスIDとし、回・試行ごとに新しいスライスID。`parent_slice_id` は「問いを作った親の判断スライス」で固定。 |
| 拒否・失敗、待つ条件、`context.md`・`tree.md` は3B | 本書で決める。拒否後の再試行は U3。 |

3Aの実装で合わせる点（3A-1・3A-2のマージ後に確認する）：

- `research` の公開入口に、根以外の指示を作る関数があること（子の調査・思考、再開の思考）。無ければ3B-1で `research/spec.py` に `child_spec(next_child, ...)` と `resume_spec(node, inputs, ...)` を追加し、3Aの `validate_spec` を通す。
- `workspace` の `slice_file` 名の追加、根以外の `submission.json`・`collection.json` をスライスのディレクトリに置くこと。
- `workflow/collect.py`（または `workflow/thought.py`）の受理・拒否処理を、スライスIDを引数に取る形で再利用できること。
- `next.json` の `answer_to` が `spec.parent_slice_id` の写しであること。

## モジュール分担

依存の向きは cli → workflow → research・workspace・gleaner（3Aと同じ）。workspace と research は workflow を import しない。

| 場所 | 3Bで追加・変更するもの |
| --- | --- |
| `workflow/tree.py` | 木の記録と遷移。`next.json` の適用、実行可能の判定、依存の検査、再試行と終端の方針、入力の一覧と `input_sha256`。入出力のない純粋な関数で、`deepalpha` の他パッケージを import しない。 |
| `workflow/advance.py` | `advance_tree`。回収・適用・取り込み・作成・登録・再生成を順に行う。 |
| `workflow/collect.py`・`submit.py` | 根以外のスライスにも使えるよう、スライスIDを受ける内部関数に分ける。CLI の `submit`・`collect` の動作は変えない。 |
| `research/spec.py` | 3Aに無ければ子と再開の指示の生成（上記）。 |
| `workspace/tree.py` | `state.json` の木の読み書き、`slice_file` 名の追加、`result.md`・まとめ・`tree.md`・`context.md` の文面とアトミックな書込み。workspace の公開入口から出す。 |
| `cli/__init__.py` | `advance TASK_ID [--gleaner-command PATH]`（木の状態・ノード数・登録したスライスを JSON で返す）と `tree TASK_ID`（目次を再生成して `tree.md` のパスと木の状態を返す）。 |
| `tests/support/` | 偽の Gleaner コマンド（登録・状態・成果物を、問いに対応する固定データで返す）と組み立て関数。 |

各モジュールは300行以下を目安にし、モジュールの追加と同じコミットで `ARCHITECTURE.md` を更新する。

## 実装単位

3A-1・3A-2のマージ後に順に着手する。

| 単位 | 内容 | 受入条件 |
| --- | --- | --- |
| 3B-1 木の記録と遷移 | `workflow/tree.py`（純粋な関数）、必要なら `research/spec.py` の追加 | 3B-02、3B-05、3B-06、3B-09、3B-12 の遷移部分 |
| 3B-2 保存と目次 | `workspace/tree.py`、`state.json` の拡張、`result.md`・まとめ・目次 | 3B-10、3B-11 |
| 3B-3 進行と CLI | `workflow/advance.py`、collect・submit の分割、cli、`tests/support/` | 3B-01、3B-03、3B-04、3B-07、3B-08 と全条件の結合確認 |

## 受入条件

すべて実モデルを使わず、偽の Gleaner コマンドと手書きの成果物（`decision_json` は3Aの固定判断例の形）で確かめる。各 `advance` は別プロセスで実行する。

| ID | 単位 | 受入条件 |
| --- | --- | --- |
| 3B-01 | 3 | 思考の根→子の思考→調査の枝で、調査の完了後に子の思考が回2で答え、根が回2で答える。根の `result.md` が根の問いへの回答と根拠のパスを持ち、`tree.md` の3段のリンクから各ノードのまとめ・結果を開ける。木の状態は `answered`。 |
| 3B-02 | 1 | 調査の成果に `decision_json` があっても判断として扱わない。調査スライスを `parent_slice_id` に持つ子の `next.json` は適用されず、ノード・スライスは増えない。完了した木で調査ノードは子を持たない。 |
| 3B-03 | 3 | 2本の枝を持つ木で、一方の枝に大きな添付を参照する調査と長い結果を加えた場合と加えない場合を比べ、もう一方の枝の親の `spec.inputs`、`input_sha256`、`input_bytes`、配置した資料のバイト列が一致する。孫の結果が長くなっても、子の `result.md` が同じなら根の入力も一致する。 |
| 3B-04 | 3 | 根の回2の判断が、子の `result.md` を `inputs` に含む具体的な調査の子（問い・期待する成果・完了条件付き）を作る。その子が親の回3の入力に `child_result` として入り、親が回3で答える。 |
| 3B-05 | 1 | 親子と依存を区別する。前の子の結果を参照する子は `depends_on` にそのノードを持ち、`parent_node_id` は判断したノード。依存先が存在しない、`answered` でない、祖先のいずれかの `next.json` は適用せず、ノードは `stalled`（`tree_dependency_invalid`）。 |
| 3B-06 | 1 | 依存先が `failed` のノードはスライスを作らず `abandoned` になり、親は理由を記した `result.md` を含む入力で再開する。 |
| 3B-07 | 3 | `next.json` の適用直後、`prepared` の保存直後、受理応答の受信前で停止させ、`advance` を再実行しても、Gleaner の登録は各スライス1件、子ノードは判断ごとに1組、親の各回・各試行のスライスは1件。2プロセスの同時実行でも同じ。 |
| 3B-08 | 3 | 調査の子が `failed` になると、新しいスライスIDと同じ `input_sha256` で1回再試行し、再び失敗するとノードは `failed` になって親が再開する。思考の判断が `rejected` になっても同じ。`cancelled` は再試行しない。`waiting`・`partial` の子がある間は親を再開しない。 |
| 3B-09 | 1 | `stop` を返した子は `stopped` になり、親は `stop_reason` を含む `result.md` を入力に再開する。根の `stop` で木は `stopped`。 |
| 3B-10 | 2 | 終端ノードの `result.md` が状態ごとの規定の項目を持ち、同じ記録から同じバイト列になる。既存と異なる内容の上書きは拒否される。 |
| 3B-11 | 2 | `summaries/`、`tree.md`、`context.md` を削除しても同じ状態から同じバイト列で再生成できる。`state.json` の置き換え直前の失敗では前の状態のまま読め、目次の再生成に失敗しても状態は進んだまま残る。 |
| 3B-12 | 1 | 再開の判断の子がすべて既存の `answered` の子と同じ問い・種類・`inputs` なら子を作らず `stalled`（`no_progress`）。失敗した子と同じ問いは新しいノードとして作る。入力が50件を超える再開は `stalled`（`input_limit`）。 |

テストは3Aと同じく、ディレクトリごとに `PYTHONPATH=src python3 -m unittest discover -s tests/<dir> -t tests/<dir>` を実行し、コミット前に全ディレクトリを確認する。

## 未解決事項

ユーザーの判断が必要な点。設計は推奨案で進める。

| ID | 判断すべき点 | 選択肢 | 推奨 |
| --- | --- | --- | --- |
| U1 | 親の再開を何として表すか | (a) ノード＝問い（ID は最初のスライスID）、再開は回ごとに新しいスライス (b) ノード＝スライスとし、冪等キーに回を足す | (a)。2Aの冪等キーと3Aの発行済みIDをそのまま使える。 |
| U2 | 成功しなかった子がいるとき親を再開するか | (a) 理由を添えて再開 (b) 人の確認まで止める (c) 失敗が過半なら止める | (a)。要求仕様の「資料不足も確認できた範囲と理由を添えて報告する」に合い、親が代わりの問いを作れる。 |
| U3 | 判断の拒否・スライスの失敗後の自動再試行 | (a) 再試行しない（記録して `failed`） (b) 1判断につき試行2回まで（再試行1回） (c) 3回まで (d) エフォートで変える | (b)。モデルの一時的な形式崩れを1回だけ吸収し、利用枠の消費を抑える。`cancelled` は対象外。値は段階5Aと実モデル評価で見直す。 |
| U4 | 子の一部がそろった段階で親を早く再開するか | (a) 全子の終端を待つ (b) 判断が指定した子だけ待つ | (a)。入力が一意に決まり、二重起動の条件が単純になる。 |
| U5 | 再開の入力に過去の判断をどこまで含めるか | 直前の回のみ／全回／含めない | 直前の回のみ。判断記録が未確認点と次の行動を引き継ぐので、入力の長さを回数に比例させない。 |
| U6 | 進展のない再開の扱い | 回数の一律上限／`no_progress` で止める／制限なし | 一律上限を置かず、既存の成功した子と同じ問いだけを作る再開を `stalled` にする。要求仕様の「一律の上限を設けない」に合わせる。 |
| U7 | 再開の入力が50件を超える場合 | (a) `stalled` にする (b) 古い子の結果を省く | (a)。黙って入力を削らない。中間まとめは段階5Bで設計する。 |
| U8 | 根の登録を誰が行うか | (a) 3Aの `submit --kind thought` を前提にし、`advance` は根以降を進める (b) `advance` が根も作る | (a)。登録の経路を1つに保ち、統合済みの2A・3Aの記録をそのまま使う。 |
| U9 | Gleaner の呼び出し中もロックを持つか | 持つ／記録の後に外す | 持つ。2A・3Aと同じで、1タスクの進行は1プロセスに限る。待ちが問題になれば段階7で見直す。 |
