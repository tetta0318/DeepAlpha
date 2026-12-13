# 複数サイクルと運用 v0.1

図書館の夜間開館を調べるとき、「資料の範囲では配置人数を決められない」は一周の報告になる。回数指定ならその問いを持って次の周に進める。継続なら報告を読める状態で待ち、新しい配置表が届いたときに見直す。実行枠が空くのを待っているだけなら、途中の木をそのまま進める。

本書は段階7の設計案。以下の CLI・保存項目・数値は、現行と明記したものを除き実装候補とする。固定資料で独立して検証できる。段階5（[復旧と規模](recovery_scale_v01.md)）と段階6（[資料の取得](source_acquisition_v01.md)）の確定した設計を前提とする。`run --sources` で始めたタスクを「v2 のタスク」、それ以外を「v1 のタスク」と呼ぶ。[要求仕様](requirements.md#タスクの作成)・[全体設計](project_design_v03.md#各フェーズを終える条件)

## 現行の記録と互換性

- `create` の `--repeat once|N|continuous` は `schedule.json` の `{mode, max_cycles}` になる。`N` は ASCII 十進の2以上。既定は `once`、`--effort standard`、`--format report`、`--priority normal`。`task.json` は `status: created` の依頼原本。`load_task` は現在 `cycles/1/state.json` を読み、`cycle: 1` を返す。1A の依頼は従来通り `show` で `cycle: null`。
- `run` は現在、単発で添付1〜38件の思考の根を予約する。初期状態は `{cycle: 1, slices: []}`。`state.json` の `single_cycle` は周の用途・状態・前調査ノード・確定報告の参照を持つ。`tree`、`nodes`、`slices`、`applied_decisions` は木を開いた後にそろう。`tree.status: stopped` は根の判断による限定報告になり得る。[単発の一周](single_cycle_v01.md#保存と終了)
- 根の最初の登録と回収は周直下の `submission.json`・`collection.json`、子・再開・再試行の登録と回収は `slices/<sid>/` にある。根も含め `spec.json`・`brief.md`・`decision.json`・`decision.md`・`next.json` 等は各スライスに置く。終端ノードの `result.md` は最後のスライスにあり、`summaries/<node-id>.md`、`tree.md` とタスク直下の `context.md` は再生成できる。[問いの木](question_tree_v01.md#workspace-の保存形式)
- 周番号は workspace のロック・状態・目次の一部と Gleaner の提出ビルダーでは既に引数になっている。`InitialSubmission`、根の用途予約、`submit` の資料配置、`collect` の出典対応、`advance` の回収・次回指示、`close_cycle` の報告とリンク、`run` の再開には第1周の固定値がある。これらに同じ正の整数 `n` を渡す。従来の公開関数は省略時 `n=1`、第1周の登録キー・パス・報告本文・単発 `run` の出力を保存済みデータでも再現する。

## CLI と状態の正本

以下は `python -m deepalpha --data-dir DIR` に続く操作。単発・回数指定・継続とも `--effort overview|standard|detailed`、`--format report|list|ranking`、`--scope TEXT`、`--priority low|normal|high`、`--attach PATH` を各周に引き継ぐ。

| 操作 | 動作と出力 |
| --- | --- |
| `create REQUEST [--repeat once\|N\|continuous]` | 既存の作成・照会を保つ。別名 `--cycles 1\|2\|3` は順に once・count(2)・count(3)。両指定、別名の範囲外は引数エラー。`--repeat 4` 以上を含む既存データは元の上限を表示し、段階7での `run`・配分時に `cycle_count_unsupported` とする。3に丸めない。 |
| `create ... --repeat continuous [--watch-file FILE] [--review-hours H]` | 監視ファイルは任意のローカル通常ファイル。H は正の整数時間（既定24、最大8760）。この2引数は継続用。監視する場合は絶対パスを設定に保存し、初回開始時に読み取った版を第1周の入力として固定する。 |
| `run ID [--gleaner-config CONFIG] [--project-id PROJECT] [--sources CATALOG] [--gleaner-command PATH] [--max-steps N] [--poll-seconds S]` | 指名したタスクを進める。初回は設定とプロジェクトが必須。第1周の登録記録（準備中は予約記録）に宛先を固定し、次周と再開ではその設定パス・内容ハッシュ・資料ルート・プロジェクトを引き継ぐ。指定値との不一致は `submission_target_conflict`。既定120ステップ・5秒。回数指定では残りのステップで次周へ進める。継続では一周の報告を公開したら `waiting_review` で一度返す。待機タスクへの再実行は見直し判定から始める。 |
| `review ID [--file FILE]` | 継続の即時見直し。`--file` は明示的な新資料の受付。省略時は監視元を今確認する。`unchanged`、`pending` または `already_pending` と対象周・資料の SHA-256 を返す（資料なしなら `null`）。投入は次の `run`／`dispatch` が行う。 |
| `dispatch --gleaner-config CONFIG --project-id PROJECT [--gleaner-command PATH] [--turns K] [--sources CATALOG]` | 同一データ領域の対象をまとめて進める。`--sources` は未開始のタスクだけに使い、`run --sources` と同じ規則で凍結する（開始済みのタスクは保存済みの一覧を使い、照合しない）。`--sources` がなく添付もない未開始のタスクは `source_material_required` として集計し、他を続ける。K は正の整数、既定1。各機会のタスクID・周・登録キー、エラー一覧と `idle`／`progress` を JSON で返す。起動間隔は運用側で決める。 |
| `stop ID`、`drain ID [--gleaner-command PATH]` | `stop` はタスク停止の確定、`drain` は停止時点で投入済みの仕事の照会。停止規則は下記。 |
| `show ID`、`tree ID [--cycle N]`、`events ID` | `show` は既存キーに運用状態 `ops_status`、`reason`、最新報告・差分のパス、見直し時刻、保留資料の有無を追加する。`cycle` は公開中の周。`tree` は既定でその周、番号指定で既存の木を表示する。`events` はタスクの通知を JSON 配列で返す。 |

`run` の N は一呼出し全体での `advance_tree` 回数。周境界でリセットしない。N 回目で閉じたら報告と遷移理由を確定し、次周の投入は残りがある呼出しで行う。各結果の標準出力は JSON（`create` の成功は従来の UUID）。複数周の `run` は `task_id, cycle, status, reason, steps`、確定報告があれば `report, report_sha256, kind`、見直し待ちには `next_review_at` を返す。`steps=0` の再照会も同じ報告を指す。

| 終了値 | 条件 |
| --- | --- |
| 0 | 指定回数の終了 `closed`、継続の `waiting_review`（未到来・変化なしを含む）、`stopped` の観測、正常な管理操作、`dispatch` の `idle` を含む正常終了。 |
| 2 | `run` の実行予算切れ `step_limit` は標準出力。引数文法・不正ID・回数指定の競合は従来通り標準エラー。 |
| 1 | 状態・資料・登録・保存の失敗。新操作の標準エラーに `reason` と対象ID・周を含める。`dispatch` は成功した他タスクの記録を残し、失敗を含む集計を標準出力にも返す。木の `failed`／`stalled` はその状態と既存の理由を返す。 |

補足：`dispatch` の集計に一時的な誤りだけがある場合は終了0とし、恒久の誤りが1件でもあれば終了1とする。`review` は継続のタスクかどうかを停止より先に検査するので、停止済みの回数指定・単発のタスクでも理由は `review_not_continuous`。データ領域がまだない `dispatch` は、パスの誤りに気付けるよう `idle` にせず終了1とする。

### ファイルと公開順

下表のパスはタスクディレクトリ基準。`schedule.json` は作成条件、`ops.json` は可変のタスク状態、`cycles/<n>/state.json` はその周だけの実行記録とする。

| 場所 | 内容・更新の責任 |
| --- | --- |
| `ops.json`（新規、`version: 1`） | `current_cycle, status, reason, last_closed_cycle, next_review_at, consumed_source, pending_source, transition`。資料参照は `{path, sha256, bytes}`、未設定は `null`。初回の宛先は `target` に記録する。`transition` は準備中の次周番号・根のUUID v4・前報告のSHA・使用する資料参照・起点（`count`／`new_information`）。同じ周の予約を再利用する。 |
| `cycles/<n>/state.json` | 現行の木と `single_cycle` を周単位で使う。複数周では `origin`（周番号、根ID、起点、前報告と資料の参照）、閉じる際に `outcome`（理由、判断したスライスID、報告参照、確定時刻、引継ぎ元の参照）を加える。登録・回収・採用の照合単位は `(task_id, n, slice_id, gleaner_task_id)`。 |
| `cycles/<n>/{submission.json,collection.json,report.md,slices/,summaries/,tree.md}` | 第1周と同じ配置。Gleaner 側の資料プレフィックスも `deepalpha/<task-id>/<n>/<source-slice-id>/`、キーは `deepalpha:<task-id>:<n>:<slice-id>`。再試行時の `source_slice_id` は同じ周の元入力を指す。 |
| `cycles/<n>/slices/<初回根ID>/handoff.md`、`review-source.md` | 今周に渡す前周の要約（第2周以降）、見直しの原資料（継続で資料がある場合）。役割 `material`。`workspace.input_file` は今周の許可済みファイル名・正規UUID・実体パスを検査し、`..`・シンボリックリンク・別周への直接入力を拒む。 |
| `review/sources/<sha256>.md`、`cycles/<n>/changes.md` | 受領した見直し資料の不変コピーと、確定した前後二周の結論差分。確認時刻は UTC の RFC 3339（秒精度、`Z`）。 |
| `events/`、`stop.json`、`drain.json` | 通知の不変記録、停止時の登録一覧、停止後の最終照会。`context.md` は `ops.json` の周・状態・待機理由と最新の報告・差分・木を指す。過去の木の表示で現在地を巻き戻さない。 |

既存の `ops.json` がないタスクは `show` 時に移行書込みをせず、既存記録から初期表示する。初めて管理する際に、空の第1周は `ready`、`single_cycle.active` は `active`、単発の `single_cycle.closed` は検証済み `closed` として採用する。2A/3B の一般の根に `run` の用途を後付けしない（`root_purpose_conflict`）。1A 形式に周を捏造しない。単発の既存 `run`・`advance`・`collect` は従来の入口を使える。

`ready → active(n)` で一周を開始し、`active(n) → next_cycle | closed | waiting_review | failed`、`next_cycle → active(n+1)`、`waiting_review → active(n+1)` を許す。`failed` は木の終端失敗、回復可能な I/O エラーは直近の確定状態のまま。利用枠待ちは `active(n)` の内訳。ユーザーの停止は `ready/active/next_cycle/waiting_review/failed → stopped`。完了済みの `closed` と既停止は `stop` の再実行でそのまま返す。

進行を変える入口はタスク直下の `.ops.lock`、対象周の `.submit.lock` の順で取る。既に取ったロックに内部関数から入り直さない。報告本文の不変公開 → 周の `closed` と `outcome` のアトミック保存 → タスク状態更新の順。周を開くときは `transition` を先に永続化し、その番号・IDで資料と空の状態を準備し、`ops.json` の一度の置換で `current_cycle` を進め、使用資料を消費済みにして予約を解く。その後に初回登録を行う。`cycles/1` の既存の空状態は照合して使う。第1周の予約済み単発根には現行通りタスクIDを使う。第2周以降には周ごとに新しい根UUID v4を1回だけ発行する。次周番号は最後に確定した周+1。ディレクトリ列挙の最大値で決めない。全入口で進行前に未完の公開を照合し、記録と異なる内容は `cycle_transition_conflict`。閉じた周の報告・結果は同じバイト列であることを確認する。sleep 中はロックを解放する。

## 7A 指定回数

### 前周から渡すもの

workflow は前周が `closed` であること、`single_cycle.report.{path,sha256,kind}` と実ファイル、根ノード最後の `slice_id`、`applied_decisions` とその `decision.json`・`next.json`・`result_sha256` の対応を確認する。根の回1と最後の回のスライスIDを区別する。`outcome` に前報告・終端の判断・結果のタスク内パスと SHA-256 を記録し、次周の `origin` は前周番号とその組を指す。不一致・欠落は `previous_cycle_invalid`。次周の根を投入する前に失敗を返す。

`handoff.md` は UTF-8/LF の決定的な抜粋。前周番号、報告の区分と参照・SHA、終端判断の参照・SHA、根の `title`、報告の回答欄の原文（`answer` または `stop_reason` の先頭2000字）、`open_questions` 全件（v1 の最大20件×500字）、`evidence` の先頭3件の `note`（各200字まで）と変換済みタスク内パスをこの順に載せる。省略時は原文の長さ・省略件数と完全版の参照を付ける。最大64 KiB、字数は Unicode コードポイント。容量超過は `handoff_too_large`。未確認点を黙って落とさない。報告全体・木全体・過去の全ての周を連結しない。ファイル自体の SHA・バイト数を `origin` と提出記録で照合する。

根の入力順は `brief → 依頼の添付（保存順）→ handoff（あれば）→ review-source（あれば）`。再開ではこの後に直前の判断と、前調査を含む直接の子の結果が作成順で続く。根の回1が前調査に渡す `children[0].inputs` はこの順の `child_inputs` 全件。他の枝には判断が明示したものだけを渡す。今周 `cycles/<n>/slices/` と既存の `material` が使える。spec・decision・`next.json` の版は、v1 のタスクは1、v2 のタスクは2で、全周を通して変えない。新しい版は作らず、Gleaner の workload も変えない。制御項目は workflow のローカル記録だけに置く。[スライス契約](slice_contract_v01.md#スライス指示)

| 入力予算 | 数え方 |
| --- | --- |
| 回数指定 | 全周を通せる開始条件を添付1〜36件とする。2周目以降の根の再開は最大例で `1 brief + 36 添付 + 1 引継ぎ + 1 直前判断 + 11 子結果 = 50`。11件は前調査1件と計画時の枝10件。 |
| 継続 | 新資料1枠も予約し、添付は1〜35件。`1 + 35 + 1 + 1 新資料 + 1 + 11 = 50`。 |
| v2 のタスク | 添付の上限は上の2行と同じで、下限は0件。取得した資料は子の結果として数える。 |
| 任意の枝・追加調査 | 各回で実際の全入力を数える。1判断最大10子でも、複数回の `spawn` で親の `children` は累積する。51件以上になる再開は段階5Bの中間まとめで束ねる（A は引継ぎ・新資料を含む作成時の入力件数。上の上限では A ≤ 37 なので、`input_limit` にはならない）。入口の添付予算超過は `cycle_input_budget` とし、第1周を投入する前に返す。 |

事実の根拠を確認する終点（原資料）は、タスクの添付、今周の `review-source.md`、v2 のタスクでは今周の `answered` の page の取得（[段階6の定義](source_acquisition_v01.md#根拠と主張の検査)）。前周の取得資料は今周の原資料ではない。前周の事実を今周の根拠に使うには、今周で取得し直す。`evidence_attachments` の現行の `set(root.inputs)` は使途が広がるので、原資料の明示的な一覧に置き換える。`handoff.md` は過去の判断の説明には使えるが、単独では事実を裏付けない。子の `result.md` や `decision.md` を挟んでも同じ検査を適用する。`review-source.md` を引用した報告には今周の不変コピーと由来が載る。根拠が一つも到達しない `answer` は `cycle_evidence_unreachable`。本文中のリンクを辿って入力権限を広げない。

### どの時点で十分とするか

`root_summary` の思考が、指定エフォートで結論・順位・採否を左右する問いを判断する。手元の資料で解決できる間は同じ木で `spawn`。報告できる段階で `answer` に指定形式の結論、`reasoning` に十分とした理由・反証・留保、`open_questions` に**次周で取り組むべき重要な問いだけ**を置く。軽微な留保は回答本文に残す。そのため、回数指定・継続の根のまとめの完了条件の末尾に「open_questions には、結論・順位・採否を左右し、次の周で調べるべき問いだけを置く。軽微な留保は answer に書き、重要な問いが残らなければ空にする。」を加える（v1 は7件、v2 は9件になる。単発の指示は変えない）。例えば `detailed` は年度・単位・対象の照合と反証まで求め、`overview` は主要な問い・直接の出典・最大の留保を求める。[エフォート別の基準](single_cycle_v01.md#エフォート)

| 確定した根の判断 | count のタスク遷移と `outcome.reason` |
| --- | --- |
| 根の `answer`、未確認点0件、根拠到達済み | `closed / sufficient`。第1周でも終了する。 |
| 根の `answer`、未確認点あり、`n < max_cycles` | 報告を確定して `next_cycle / questions_remain`。次の根が前回の回答と問いを読む。 |
| 根の `answer`、未確認点あり、`n = max_cycles` | `closed / cycle_limit`。最終報告に残った問いを明示する。 |
| 根の `stop`（計画の `root_planning` でも可） | 調査可能性が尽きた理由を `stop_reason` に残し `closed / limited`。利用枠待ちを `stop` に変換しない。 |

workflow は受理・適用した終端判断を照合して上表を適用する。十分さを本文のキーワードや報告の長さから推定しない。例として上限3の夜間開館調査で、1周目は来館需要を確認し「夜勤の配置人数」、2周目も配置表の対象館が不明、3周目も人数を確定できなければ、3報目に「採用可否は保留」と根拠・不足を書く。第4周の状態・登録は作らない。同じ依頼でも2周目で人数と条件を照合でき、重要な問いが空になれば2報目で終了する。

## 7B 継続

### 見直し・待機・再開

継続では `answer`・`stop` とも一周の報告を確定し `waiting_review / review_scheduled` に移る。回数の上限は設けない。根は前回の結論を左右する条件（例えば「夜勤の必要人数が公表されたら比較し直す」）を `reasoning` と `open_questions` に残す。`context.md` から終端判断を読める。機械が検出する条件は下表の時刻と資料の変更であり、自然文の条件を実行しない。

| 起点 | 判定と更新 |
| --- | --- |
| 報告確定 | `next_review_at = outcome.closed_at + H時間` を保存する。待機中はジョブもワーカーも保持せず、`run` は sleep せず終了0。期限到来だけで木を作らない。 |
| 定期確認 | `run`／`dispatch` が `now >= next_review_at` を検査する。監視元を設定した場合はその時点の内容を読み、最後に取り込んだ版と SHA-256 を比較する。監視元がなければ受領済みの保留資料を調べる。v2 のタスクは加えて[取得元の点検](#取得元の点検v2-のタスク)を行う。変化も保留もなければ `waiting_review / no_change`、期限を `now + H時間` に更新する。mtime だけの更新・複数回分の期限超過でも0周。 |
| 即時確認・新資料 | `review ID` は期限前にも同じ比較をする。監視元なしのタスクは `review ID --file FILE` で版を渡せる。監視元ありでは引数なしでそのファイルを再読する（別ファイルの指定は `review_source_conflict`）。資料は空でない UTF-8 テキスト、最大1 MiB、コピーした**同じバイト列**をハッシュする。`review/sources/` に不変公開し、`pending_source` に参照・出所（監視／手動と元名）・受領時刻を保存する。 |
| 重複と競合 | 保留中の同じ版は `already_pending`、保留なしで消費済みと同じ版は `unchanged`。異なる版がすでに保留なら `review_pending` として先着版を保持し、手動なら消費後に再送、監視なら次の確認で再比較する。監視は確認時点のスナップショットを観測する。読み取り不能・不正資料は `review_source_invalid`、期限・消費位置は進めない。 |
| 新周開始 | `waiting_review` に保留があれば時刻を待たず、前報告と新資料を固定し、新しい根で `active(n+1) / new_information`。状態公開と同時に保留を消費する。`active(n)` 中の `review` は保留までで、登録済みの入力は再生成しない。初回 `ready` で明示資料を受領した場合は第1周に使う。 |
| 利用枠待ち・途中結果 | Gleaner の `queued/active/blocked` は revision に応じた既存の `waiting/partial` を記録し `active(n)` に留まる。次の `run` は保存済みIDから回収を再開する。見直し時刻、新資料の到着、`step_limit`、プロセス再起動のいずれも未確定の周を閉じる理由にはならない。 |

`next_review_at` の期限前で保留なしの通常起動はファイル読み取りも行わず返す。期限を動かすのは報告確定と期限到来後の変化なし確認だけ。`pending` の再送・期限前の `review` は期限を後ろにずらさない。前の版 A を消費後、B を消費し、再び A が到着した場合は B からの変更として扱う。全期間の既知ハッシュ集合で抑止しない。

### 取得元の点検（v2 のタスク）

継続は「初回の目的に沿って自律的に見直す」ので、ウェブの資料で調べたタスクは、資料の受け渡しがなくても変化に気付く必要がある。期限の到来時と `review ID`（`--file` なし）で、モデルを使わずに次を行う。

1. 対象は直前の確定周の `answered` の取得ノード（page と search）を、根の根拠に使った page、search、その他の page の順に並べ、同じ `type`・`url` を除いた先頭20件。
2. 段階6の `Fetcher` で、凍結した一覧・robots.txt・ホストごとの間隔を守って取得し、`text_sha256` を前回の点検（なければ直前の周の `fetch.json`）の値と比べる。本文は保存しない。
3. 結果を `review/probes/<起点の周>-<連番>.json` に不変で保存する（各 URL の前回と今回の SHA-256、理由コード、時刻）。1件でも成功して値が違えば `new_information` とし、`transition` に点検の参照を記録して次周を始める。失敗した URL は変化とみなさず、値は前回のものを保つ。全件失敗なら `waiting_review / probe_failed` とし、期限を `now + H時間` に更新する。
4. 次周は取得をやり直す（再利用は周の中だけなので、取得資料の `fetches` は周ごとに別になる）。点検の本文は根拠にしない。`handoff.md` に、変化した URL の一覧（最大20件）を加え、最初に確かめる候補とする。

検索結果や、表示のたびに変わる部分を含むページでは、意味のある変化がなくても次周が始まることがある。その場合は `--review-hours` を長くする。一覧にない場所で公表された新しい資料は、検索結果の取得が直前の周にあるときだけ気付ける。点検は `.ops.lock` を持って1回の進行の中で行い、途中で止まったら（記録が未保存なら）最初からやり直す。

### 結論の変更報告

第1周の `report.md` を基準とする。継続の第2周以降、前周の `outcome` と今周の適用済み終端判断を照合し、双方の**完全な**判断から、結論（`answer` または `stop_reason`）、報告区分、`open_questions` を取り出し `cycles/<n>/changes.md` に保存する。見出しは「比較した報告」「結論の変更」「解決した問い・残った問い」「根拠」。両報告の相対リンク・SHAと新資料へのリンクを付ける。変更のある結論は旧・新の該当行を順に示し、区分の変化（例 `limited → answered`）を併記する。未確認点は前だけ・両方・今だけに分け、各版の原順を保つ。

比較は改行を LF に統一し各行末の空白を除く。結論は行順を保った行差分、問いは同じ正規化後の文単位の一致を使う。新しい報告で表現だけが変わると文字上の変更として出る。意味の同一性を自動判定しない。結論・区分・問いが同じなら「結論・未確認点に変更なし」とし、根拠やスライスIDの差を結論変更に数えない。新情報を検討して結論を維持した場合もこの差分と新しい報告を残す。`changes.md` を報告と同じ不変公開・照合の対象とし、両方のパス・SHAを `outcome` に保存してから `waiting_review` を公開する。再生成時の相違は `change_report_conflict`。

### 段階5・6との接続

| 境界 | 確定した動作 | 段階7での使い方 |
| --- | --- | --- |
| 登録の応答喪失 | 保存済みの payload と冪等キーで再送し、同じ外部IDに収束する（5A）。 | 周番号がキーに入るので、周2以降もそのまま使う。ユーザー停止後は再送しない（7C）。 |
| 待機と誤り | `AdvanceError` がスライスごとの `errors` と `transient` を持ち、`run` は一時的な誤りでは待って続ける。待機理由は `waiting`・`gleaner`・`attention` に出る（5A）。 | `dispatch` は同じ分類で、一時的な誤りのタスクを次の機会に回し、恒久の誤りを集計に載せる。別の再試行回数や利用枠の台帳を作らない。 |
| 停止点 | `failpoint.py` の `POINTS` と `DEEPALPHA_STOP_AT`。 | 報告と周の確定は既存の `report.written`・`report.closed` を使い、次を加える：`ops.transition_saved`、`ops.cycle_prepared`、`ops.cycle_opened`、`ops.closed`、`dispatch.reserved`、`dispatch.settled`、`stop.recorded`、`event.written`。7A-09・7C-03・7C-07 はこれで止める。 |
| 中間まとめ | 親の `digests` とまとめノードの `digest_of`（5B）。 | 周の中だけで使う。周をまたぐまとめは `handoff.md`。 |
| 資料の取得 | 取得ノードは `advance` の中で1回4件まで実行し、Gleaner に登録しない（6A）。一覧は `sources/catalog.json` にタスクで1つ、`started_at` は周ごとの `single_cycle.acquisition`、ホストの記録はタスクで共有。 | 次周も同じ一覧を照合して使い、`started_at` は周の予約時刻にする。`dispatch` の巡回で取得を進めても、登録の機会を消費しない。 |

## 7C 複数タスクの運用

### 配分する一機会

一機会は **Gleaner に新たに登録できる DeepAlpha スライス最大1件**。根、子、再開時の思考、再試行に同じタスク優先度を適用する。Gleaner の提出値は現行の `priority: 10` を用い、枠判定・既投入ジョブの実行順・精算は引き続き Gleaner が決める。配分の観測量はキューへの異なる登録キーの数と順序である。

1. 運用者が同じ DIR で `dispatch` を繰り返す。対象は `task.json` が公開済みのタスク。新規は引数の宛先を使用し、既存は `target` と登録先を照合する。一般の2A/3Bの木・1A形式・別プロジェクトは対象外として集計する。未知の破損タスクはIDと理由を記録して他タスクを続ける。
2. 各機会の前に一巡し、回収・判断適用・確定・見直し期限確認と必要な準備を行う。この巡回では enqueue しない。既に投入済みで枠待ちのものは照会だけ。根の登録準備も含め、登録可能な `prepared` があるタスクだけを配分に入れる。複数の準備済みスライスは `state.slices` の順。直接の `advance_tree` が持つ全件登録ループを分け、`dispatch` からは一件分を使う。
3. 共有の `DIR/dispatch.json` に `version: 1`、次のリング位置、各優先度の前回選択ID、未確定の選択を保存する。リングは `high, normal, high, low, high, normal, high` の順。空の階級を飛ばし、同階級内は正規 UUID の辞書順で前回の次から巡回する。常時候補のある7機会で high 4・normal 2・low 1。唯一の階級には空き分も回る。候補ゼロでは `idle` を返し、カーソルを動かさない。
4. `DIR/.dispatch.lock → .ops.lock → 周ロック` の順。配分先・周・キー・成功後のカーソル位置を共有ファイルに先に保存し、登録・外部IDの照合後に位置更新と予約解除を1回で置換する。中断後は同じキーの処理を先に照合し、二重に一手を消費しない。停止済みなら旧予約を投入せず解く。Gleaner 一時エラーで未確定の選択を扱う際は、同じキーをタスク側の再照合待ちとして残して共有予約を解き、その呼出しではそのタスクを除外する。次の候補から配分できるよう、失敗した選択まで走査位置を進め、成功件数には加えない。

`--turns K` は一呼出しで成功させる登録の上限。失敗した選択は数えず、そのタスクをその呼出しから除いて次の候補へ進む。準備・回収だけで報告が閉じた場合は `progress`、全件が待機なら `idle`。一巡中にロックしたまま sleep しない。明示的に `run ID` を呼ぶとそのタスクを指名して進めるため、上記の比率を検証・運用する領域では投入の入口を `dispatch` にそろえる。

### ユーザー停止と遅着

`stop ID` の効力は `.ops.lock` 内で停止を永続化した時点から。進行操作は一巡ごとにロックを返す。並行して開始済みの一巡が終わってから停止を確定し、以後の登録直前にも停止を検査する。停止記録 `stop.json` を不変公開し、`ops.status=stopped, reason=user_stopped` を反映する。間で中断した場合は全ての進行入口が停止記録を先に照合する。`stop.json` に時刻、周、直近の報告、準備済み未送信・外部ID確定・送信結果不明の各キーとIDを記録する。再実行は同じ記録を返す。

| 停止時の仕事 | 以後の扱い |
| --- | --- |
| 未投入・待機条件・保留資料 | `run`、`dispatch`、手動の `submit/advance/collect` も新規投入・再送・判断適用を行わない。`run` は `stopped`、書込みを求める手動操作と `review` は `task_stopped`。`tree/show/events` は照会できる。 |
| Gleaner に登録済み | 自動 cancel は送らない。キュー内・実行中の仕事は Gleaner が完了・失敗・精算まで扱う。`drain` が既知IDを照会し、queued/active/blocked と終端 succeeded/failed/cancelled/expired の原状態を `drain.json` に保存する。遅着を木に適用せず、停止を理由に限定報告を生成しない。 |
| 受理直後に応答を失いID不明 | 呼出し前に送信可能性を記録し、未送信と識別する。既存 API はキーによる確実な読取照合を保証しないため `unknown_submission` とキーを `drain` に残す。照合のための enqueue は初登録になり得る。停止後は読取照合で証明できたIDだけを追う。 |

`drain` は毎回1巡で返り、成功なら終了0と `outstanding, terminal, unknown` の一覧を返す。未停止は `task_not_stopped`、照会自体の失敗は終了1で既知の結果を保持する。停止により利用枠の返却を約束しない。再調査は新規タスクとして作成する。

### 通知と保持

報告確定（継続の見直し条件・次回時刻、2周目以降の差分を含む）、終端失敗、ユーザー停止の3種類をローカル通知にする。各ファイル `events/<n>-report.json`、`<n>-failed.json`、`<n>-stopped.json` は `{task_id, cycle, type, reason, at, report, changes}` を持ち、該当しない参照は `null`。同じ事象の再照合は同じファイルに収束する。確定・失敗・停止の正本に初回時刻を固定し、`events` と進行時の再照合で欠けた通知を再生成する。`events ID` は周、同周内は発生順で表示する。期限到来だけの確認・ポーリングでは通知を増やさない。

ローカルの依頼、添付、受領した各版、各周の成果・判断・ハッシュ、停止記録と通知は利用者がデータ領域を保管する全期間保持する。自動削除・世代切り詰め・外部メール／Webhook は範囲外。タスクのバックアップ単位は `tasks/<id>/` 全体、配分位置の復元には `DIR/dispatch.json` も含める。実行中のバックアップは進行を止めて取得する。Gleaner の成果実体・キュー・精算台帳の保持は Gleaner 側の設定による。

## 運用手順と端から端までの受入例

次の手順を 7C-08 の台本とする。`da` は `python -m deepalpha --data-dir "$DIR"`、`dispatch` の共通引数は `--gleaner-config "$CONFIG" --project-id test --gleaner-command "$FAKE"`。`$FAKE` は `tests/support/fake_gleaner.py`。試験では `Scenario` の一時領域・固定資料・成果生成を使い、`Responder` の応答を対象タスク・周・登録キーに対応させる。時刻は注入する。運用時は同じ CLI に運用先の設定・Gleaner コマンドを渡す。

1. 同じ DIR に `da create '夜間開館の要員' --repeat continuous --priority high --watch-file 配置表.md --attach 計画.md`、`da create '運用費の比較' --cycles 3 --priority normal --attach 計画.md`、`da create '開館日一覧' --priority low --attach 計画.md` で H・N・L の3つのIDを控える。配置表の初版は「必要人数は未定」。各報告は各IDのディレクトリで確認する。
2. `da dispatch` に共通引数を渡し `--turns 1` ずつ実行する。各タスクが投入可能なら H、N の順に最初の根が登録される。応答可能なものを偽のワーカーで進め、L にも一手が配られたところでそのジョブを active に固定する。H は初版で第1報「人数は未定」、N は未確認点を持ち越して第2周の根が queued になった時点でプロセスを終了する。`da stop L` のあと L のジョブを succeeded にする。
3. 新プロセスで `da show H` の `waiting_review` と第1報、`da show N` の周番号2・同じ登録キー、`da drain L --gleaner-command "$FAKE"` の終端IDと `da show L` の `stopped` を確認する。期限を一度進めて `dispatch` しても H の `cycles/2` はまだ存在しない。N の既登録ジョブの枠を解放し、偽の応答を進めて第2報で `sufficient` にする。
4. 配置表の内容を「必要人数は2名」に替えて `da review H`、`da dispatch` と偽の応答を繰り返す。`da show H` は再び `waiting_review`、`cycles/2/changes.md` に旧「人数は未定」・新「2名」があり、リンク先の新原資料のバイト列と照合できる。`da events H` は2報分、N は2報分、L は停止1件。H の第1報の SHA、N の第2周の根キー、L の停止時の登録件数を再起動前の控えと比較する。

## モジュールと実装単位

パスは `src/deepalpha/` 基準。単位ごとに1人で実装・検証する。新設モジュールは担当する入出力ごとに分け、約300行、上限500行。公開入口は該当パッケージの `__init__.py` から提供し、追加・変更と同時に `ARCHITECTURE.md` に反映する。`cli → workflow → workspace / research / gleaner` の向きに従い、workspace はモデルの判断規則に依存しない。固定サンプルで単体からマージできるよう、状態の読書き、判断規則、CLI を分ける。

| 単位 | 主な変更ファイルと成果 | 依存 | 主な試験ファイル（`tests/` 基準）・受入 |
| --- | --- | --- | --- |
| 7A-1 周別の保存 | `workspace/__init__.py` から周別入出力を `workspace/submission.py` に分離。`workspace/tree.py, workspace/report.py` の周・ロック・過去の目次を指定可能にする。 | 6A-7 | `workspace/test_workspace.py, test_tree.py, test_report.py`。7A-01 |
| 7A-2 周別の一周 | `workflow/submit.py, collect.py, advance.py, run.py, cycle.py, report.py` と `research/report.py` に周を通す。第1周を既定にして資料配置・キー・回収・リンクを一貫させる。 | 7A-1 | `workflow/test_run.py, test_advance.py` と `support/` の周指定。7A-02 |
| 7A-3 引継ぎと根拠 | `research/handoff.py, research/spec.py, research/cycle.py` と `workflow/cycle.py, report.py`。確定判断の抜粋、根・前調査の入力、実資料への到達検査。`workspace/submission.py` に許可名を追加。 | 7A-2 | `research/test_handoff.py, workflow/test_cycle.py`。7A-03〜05 |
| 7A-4 回数と周切替 | `workspace/ops.py` に状態・予約・ロック、`workflow/multi_cycle.py` に結果判定と周切替。`workflow/run.py, cli/__init__.py` の `run/create/show/tree` と接続。 | 7A-3 | `workflow/test_multi_cycle.py, cli/test_run.py`。7A-06〜09 |
| 7B-1 結論差分 | `research/changes.py, workspace/report.py, workflow/report.py`。二つの確定判断から差分を作り報告と共に検証する。 | 7A-4 | `research/test_changes.py, workspace/test_report.py`。7B-01・02 |
| 7B-2 見直し資料 | `workspace/review.py, workflow/review.py`。一版の不変取り込み・時計と重複判定・保留の管理。初回と次周の原資料を `origin` に結び付ける。 | 7A-3・4 | `workspace/test_review.py, workflow/test_review.py`。7B-03・04 |
| 7B-3 継続の進行 | `workflow/multi_cycle.py, run.py, cli/review.py, cli/__init__.py`。`create/review/run/show` の継続経路、期限確認・待機・再開と差分確定。 | 7B-1・2 | `cli/test_review.py, workflow/test_multi_cycle.py`。7B-05〜07 |
| 7B-4 取得元の点検 | `workflow/probe.py`（新設）、`workflow/multi_cycle.py`、`research/handoff.py`、`workspace/review.py`。期限と `review` での点検、記録、次周の起点。 | 7B-3、6B-1 | `workflow/test_probe.py, cli/test_review.py`。7B-08 |
| 7C-1 優先度配分 | `workflow/allocation.py, workspace/dispatch.py`。候補集合から重み付きで選び、共有位置・予約を復元する。 | 7A-4 | `workflow/test_allocation.py, workspace/test_dispatch.py`。7C-01・02 |
| 7C-2 一機会の実行 | `workflow/dispatch.py, advance.py, submit.py, cli/dispatch.py, cli/__init__.py`。根の準備と登録を分離し、回収と最大1件の登録を公開 CLI で接続。 | 7C-1、7B-3 | `workflow/test_dispatch.py, cli/test_dispatch.py`。7C-03・04 |
| 7C-3 停止と照会 | `workflow/stop.py, workspace/stop.py, cli/stop.py`、`workflow` の進行入口と `cli/__init__.py`。停止確定、登録直前の検査、既知IDの遅着の照会。 | 7C-2 | `workflow/test_stop.py, cli/test_stop.py`。7C-05・06 |
| 7C-4 通知と運用 | `workspace/events.py, workspace/tree.py, workflow/multi_cycle.py, workflow/stop.py, cli/__init__.py`。通知の保存・再生成、`events/show/context.md` と上記運用手順を接続する。 | 7C-3、7B-1 | `workspace/test_events.py, cli/test_ops.py`。7C-07・08 |

## 受入条件

すべてネットワークなしで実行する。純粋関数・workspace の試験は一時ディレクトリに最小の正本を作る。投入以降は `Scenario`（`tests/support/__init__.py`）、`auto.Responder`、`fake_gleaner.py`、`run_cli.py` の停止点を使う。現行の偽は `cycles/1` のロックと一つのタスクを前提にするため、7A-2で `(task_id, cycle)` ごとのロック・状態・異なる根UUIDに対応させる。後続単位で未確認点・任意の子入力リスト・時刻・失われた応答を台本から指定する。照合対象はキューのキーと payload、実ファイルのハッシュ、別プロセスからの照会と終了値である。

| ID | 入力・操作 → 期待する観測 |
| --- | --- |
| 7A-01 | 同一タスクに周1・2を用意し、周2の根・子記録と報告を書いて読む。周1の全ハッシュは同一。周2から周1・`..`・リンク経由の入力は拒否。過去の `tree` 生成で最新 `context.md` の参照は変わらない。 |
| 7A-02 | 偽で周2の一周を回答まで通す。spec・提出キー・配置先・回収・根拠リンクの番号がすべて2。周1の回収記録の混入は適用されない。従来の単発、手動3Bの根、1A の `show` の回帰試験も通る。 |
| 7A-03 | 長い前報告と20件の未確認点から次周の根・前調査を準備する。引継ぎは1ファイル・64 KiB以下、結論抜粋2000字、問い20件、報告・終端判断のSHAが原本と一致。再開・再試行でも入力順とハッシュは同じ。別周報告への直入力は0件。 |
| 7A-04 | 回数指定で添付36件＋引継ぎ＋直前判断＋子11件＋brief が50件で登録できる。37添付は初回登録0件で `cycle_input_budget`。さらに子を1件加えた再開は中間まとめを経て50件以下になり、元の結果を追跡できる。 |
| 7A-05 | 前周報告の1バイト改変で `previous_cycle_invalid`、次周登録0。引継ぎだけを直接または子経由で引用した根は `cycle_evidence_unreachable`。同じ回答に確認済み添付の根拠を与えると報告からその添付に到達できる。 |
| 7A-06 | `--cycles 3 --effort detailed --format ranking`。1周目に重要な問い1件、2周目に原資料の照合結果と空の問いを返す。2報とも指定条件を保持し、`closed/sufficient`、根IDと判断理由を照合でき、3周目の登録0件。1周目で十分な場合も試す。 |
| 7A-07 | 夜勤人数が未確定の台本を3周続ける。1・2周目は `questions_remain`、3周目は `closed/cycle_limit`（終了0）、未確認点と3つの報告が残り `cycles/4` はない。根の `stop` は `limited` の1報で終了、木の失敗は終了1で新報告なし。 |
| 7A-08 | `--cycles 1` と `--repeat once` の単発結果が従来形。`--cycles 4`・両指定は終了2。既存 `--repeat 4` は4のまま照会でき、実行は終了1 `cycle_count_unsupported`、キューは空。 |
| 7A-09 | 第1報公開後・周確定後・次周予約後・次周状態公開前後・第2根受理直後の各停止点から同じ `run` を2プロセスで再開する。周2の根キー・前報告のSHAが各一つ。最後の予算1手で `next_cycle` なら終了2、再開で周1をやり直さない。 |
| 7B-01 | 連続二周の「未定」→「2名」、解決した問い・新たな問い各1件を与える。差分の旧・新の本文と分類、両報告のSHA、根拠リンクが一致する。初回は差分なし。`limited → answered` も区別する。 |
| 7B-02 | 新資料・スライスIDのみ変更し、結論・問いは改行表現と行末空白のみ変更する。「変更なし」と新資料が載る。確定後の再実行で差分のSHA不変、差分改変は終了1 `change_report_conflict`。 |
| 7B-03 | 同じバイト列を2回渡すと保留1件・同じSHA。保留中の異なる版は `review_pending`。消費後に B、次に元の A を渡せる。別の監視元・不正UTF-8・1 MiB超は所定の理由で消費位置不変。 |
| 7B-04 | 継続の添付35件・前報告・新資料・子11件の再開で50入力、36添付は登録前に拒否。今周の `review-source.md` だけを根拠とした回答から取り込み時の原文・SHAを確認できる。監視元の書換えは既登録の入力を変えない。 |
| 7B-05 | 偽時計で第1報の確定時刻を固定する。期限1秒前とちょうど期限で `run`、監視元はmtimeだけ変更。いずれも終了0 `waiting_review`、追加登録0、後者だけ期限がH時間進む。別プロセスでも同じ結果。 |
| 7B-06 | 期限前の `review` と期限到来後の自動確認を別ケースで実行。内容変更から `active(2)` の根は1件、両経路とも2報目の差分を公開し待機。同じ版を再確認しても第3周なし。手動ファイル受付だけの継続も同じ遷移。 |
| 7B-08 | v2 の継続で、固定ウェブ資料の page 2件（1件は根拠）と search 1件を使った第1報の後、(a) 変化なし、(b) 根拠の page の本文だけ変更、(c) 変更した URL が 503、(d) 全件失敗、(e) 点検の記録の保存前に停止。(a)(c) は次周なしで期限が進み、(b) は周2の根が1件で、`handoff.md` に変わった URL があり、周2は取得をやり直す。(d) は `probe_failed`。(e) の再実行で点検の記録も周も重複しない。点検で Gleaner への登録は0件。 |
| 7B-07 | 周1の根を queued→blocked→active（checkpointあり）にし、途中で新版を渡し `step_limit` の後に再起動する。同じ外部ID・同じ周を回収し、第1報確定後にのみ保留した版で周2を開始。周1の遅着で親の再実行・周2の根の追加はない。 |
| 7C-01 | 各階級に常時候補を置き14機会を選ぶ。high 8・normal 4・low 2。同階級で2件を入れると辞書順で交互。候補が low だけなら7機会すべて low。 |
| 7C-02 | リング途中でプロセスを破棄し、保存位置からの次の選択は中断なしと一致。候補ゼロなら位置不変。共有予約ありの場合も同じキーを再選択する。 |
| 7C-03 | 1タスクが一度に子10件を準備しても1機会の enqueue は最大1件。待機中の high の回収だけでは機会を消費せず normal/low を投入できる。提出の `priority` は全件10。 |
| 7C-04 | 2個の `dispatch --turns 1` を競合させ、一方を Gleaner 受理直後に止める。再開後の異なるキーと消費した成功機会が一対一。他タスクの破損／登録先の一時エラーでも健全な候補が進む。 |
| 7C-05 | 未登録・prepared・queued・active・見直し待ちで `stop` を二度呼び再起動。各タスクの停止記録は1個、全進行入口で停止後の新キー0。既知IDの遅着は `drain` に終端状態だけ残り、子・報告・次周0件。 |
| 7C-06 | 受理後の応答喪失と `stop` を組み合わせる。`unknown_submission` に元キーがあり、`drain` は再送せず重複・新規登録0。停止直前に報告が閉じた単発は元の `closed` と報告を保つ。 |
| 7C-07 | 報告確定・木の終端失敗・ユーザー停止を各1回発生させ、正本保存と通知の間で中断。再起動後の `events` は各事象1件。期限のみの確認で増えず、古い報告・木・入力版が残る。 |
| 7C-08 | [運用手順](#運用手順と端から端までの受入例)を別 CLI プロセスで実行。3タスクの配分・停止・再起動・2報の差分を確認し、他タスクの進捗や根拠が混ざらない。 |

## 未解決事項

受入条件は下表の推奨案で記した。別案を採る場合は、対応する受入条件と実装単位を合わせて見直す。

| ID | 判断する点・選択肢 | 推奨と理由 |
| --- | --- | --- |
| U1 | 回数4以上を作成時に拒否する／既存どおり保存し段階7の実行時に上限を検査する／任意回数まで実行する | 保存時の互換性を保ち、実行は最大3周。既存依頼の意味を変更せずに照会できる。 |
| U2 | 十分さを根の既存フィールドで表す／別の査読スライスを追加する／判断スキーマを拡張する | 根の `answer`・重要な `open_questions` と根拠到達検査を使う。指定エフォートで判断した理由を一つの記録で読める。 |
| U3 | 毎期限に再調査する／ローカル監視元の変化または明示資料で開始する／外部フィードを購読する | 24時間ごとの内容比較と即時 `review`。変化のない間は実行枠を使わず固定資料で検証できる。 |
| U4 | 優先度を厳密な先着優先で扱う／4対2対1で機会を配る／Gleaner の優先度も変更する | DeepAlpha の投入を4対2対1で配る。低優先度も進み、Gleaner の枠判定を保てる。 |
| U5 | 停止時に外部ジョブを強制取消／DeepAlpha の投入を止め既知IDを照会 | 投入停止と読取照会。応答喪失・完了競合を扱え、現行の Gleaner 公開操作で検証できる。 |
| U6 | ローカル通知・全周保持／外部配信・期限付き削除 | まずローカル通知と全周保持。差分・旧資料・根拠を同じタスクから再確認できる。 |
| U7 | v2 の継続の起点：期限ごとに必ず次周を行う／直前の周で使った URL の本文の変化を点検する／手動だけ | 変化の点検。変化がなければモデルの利用枠を使わず、自律的な見直しになる。動的なページで余分な周が始まる点は間隔で調整する。 |
