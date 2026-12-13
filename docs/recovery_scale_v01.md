# 中断・再開と大規模化 v0.1

段階5の設計。5A は段階2〜4で実装した登録・回収・進行・報告の経路に、停止と一時的な失敗からの復旧規則を加える。5B は直接の子が多すぎて親の再開が入力50件を超える場合に中間まとめを挟み、まとめから元の成果へ戻れる記録を残す。進め方と現在地は[実装計画](implementation_plan.md#5-の設計案)にある。

## 範囲と依存

- 前提：段階4までのマージ済みのコード（`main` `7f9e56e`）。[3A の契約](slice_contract_v01.md)、[3B の木](question_tree_v01.md)、[段階4の単発の一周](single_cycle_v01.md)の決定はそのまま使い、本書は変更点だけを決める。
- 5A で作るもの：失敗の理由コードと一時的・恒久的の区別、1回の進行の中の部分失敗の扱い、再送・遅着・空き枠待ちの規則、名前付きの停止点とそれを使う復旧の検証。
- 5B で作るもの：中間まとめのノード、作る契機とまとめ方、まとめから元の結果への参照、思考入力の大きさの表示、深さ・枝数を変えた検証。
- 範囲外：OS・電源の停止に対する永続化（[U6](#未解決事項)）、タスクの停止・条件変更（段階7）、添付なしの調査（段階6）、複数サイクル（段階7）。Gleaner のコードと契約は変えない。

「停止」はプロセスの異常終了（`kill -9`、未処理の例外、`os._exit`）を指す。ロックは `fcntl.flock` なので、プロセスが終われば OS が外す。

## 現在の経路と停止点

コード（`7f9e56e`）の永続的な書込みと外部呼出しを順に並べ、各点で止まったときにディスクに残るものと、現在の再実行の動作を確かめた。名前は[停止点](#停止点)の名前。

| 点 | 位置（`src/deepalpha/`） | 止まったときに保存済みのもの | 現在の再実行 | 判定 |
| --- | --- | --- | --- | --- |
| `submit.reserved` | `workflow/submit.py`：`reserve_purpose` の `state.json` 保存後 | `single_cycle`（`active`）のみ。`submission.json` なし | `run` は保存済みの設定がないので `--gleaner-config`・`--project-id` を再び要求する。根のスライスIDはタスクIDなので同じ根を登録する | 正しい（引数が必要） |
| `submit.prepared`（投入直前） | 同：1回目の `workspace.save` 後 | `spec.json`・`brief.md`・配置済みの資料、`submission.json`（`gleaner_task_id: null`）、`state.json` の要素 | 未登録とみなし、保存済みの提出データを同じキーで登録する | 正しい |
| 受理後・応答前 | Gleaner が登録した後、応答が届かない（偽の `lost_response`） | 上と同じ。Gleaner に1件ある | `submit` は終了1。再実行で同じキー・同じ内容を送り、Gleaner は保存済みのタスクIDを `duplicate: true` で返す | 正しい |
| `submit.enqueued`（投入直後） | 同：`register_submission` の戻り後、2回目の `save` の前 | 上と同じ | 同上 | 正しい |
| `workspace.submission_saved` | `workspace.save` の中（`submission.json` の置換後、`state.json` の置換前） | `submission.json` に ID、`state.json` の要素は `null` | `run` は `submission.json` で登録済みと判定し、`_open_tree` が ID を状態に写す | 正しい |
| `thought.next_saved`・`thought.record_saved`・`thought.rejection_saved`（回収の途中） | `workflow/thought.py` の受理・拒否の書込み列 | `decision.json`・`next.json`（・`decision.md`）、または `rejection.json`。`collection.json` は前のまま | 3A-15 のとおり保存済みの `next.json` の子のIDで確定する。拒否は同じ成果物から同じ拒否を確定する | 正しい |
| `collect.committed`（回収直後） | `workflow/collect.py`・`thought.py`：終端の `collection.json` 保存後 | 終端の `collection.json`。`state.json` のスライスは `submitted` | 終端の記録は再照会せず、取り込みから続ける | 正しい |
| `advance.result_written` | `workflow/advance.py` `_take_results`：`write_result` 後、`save_state` 前 | `result.md`。状態は取り込み前 | 同じ記録から同じ内容を作り、`write_once` が一致を受け入れる | 正しい |
| `advance.ingested` | 同：`save_state` 後 | 判断の適用・終端の取り込み | 準備から続ける | 正しい |
| `advance.files_prepared` | `_prepare`：`submission.json` 書込み後、`save_state` 前 | 新しいスライスの `spec.json`・`brief.md`・`submission.json`、Gleaner 側の配置済み資料。状態には未記録 | 回1の子はノードID＝スライスIDなので同じファイルを使う。再開・再試行は新しい UUID を発行し、前のディレクトリは孤立する（未登録） | 二重投入はないが孤立が残る（G4） |
| `advance.prepared`（親の再開直前） | `_prepare`：`save_state` 後 | `prepared` のスライス | `executable` が偽になるので新しいスライスを作らず、保存済みのスライスを登録する | 正しい |
| `advance.enqueued`（投入直後） | 登録の繰返し：`register_submission` の戻り後 | Gleaner に1件、DeepAlpha は `prepared` | 同じキーで再送し `duplicate: true` | 正しい |
| 受理後・応答前（子） | 同じ繰返しの中で応答が失われる | 同上 | 例外で繰返しを抜けるため、後続の `prepared` の登録、目次の再生成、回収の誤りの報告が行われない | 部分失敗の扱いが不足（G2） |
| `advance.id_recorded` | `submission.json` に ID を書いた後、`save_state` 前 | ID 付きの `submission.json`、状態は `prepared` | 再送して同じ ID を照合する | 正しい |
| `advance.submitted` | `save_state` 後 | `submitted` | 照会から続ける | 正しい |
| 目次の再生成中 | `regenerate_index` | 状態は確定済み | 次の `advance`・`tree` で作り直す | 正しい |
| `report.written` | `workflow/report.py`：`write_report` 後、`save_state` 前 | `report.md`、`single_cycle` は `active` | 同じ記録から作り直し、ハッシュの一致で閉じる（4B-05） | 正しい |
| `report.closed` | 同：`save_state` 後 | `closed` | 照合して同じ報告を返す | 正しい |

### 見つかった不足

| ID | 不足 | 対応 |
| --- | --- | --- |
| G1 | `run` は `advance_tree` からの `GleanerError` をすべて終了1にする。照会のタイムアウト、Gleaner の一時的な異常終了、完了直後に成果物がまだ読めない場合も一周が止まる。 | [誤りの分類](#誤りの分類)、[run の扱い](#run-の扱い) |
| G2 | 登録の1件の失敗で、同じ回の残りの登録と目次の再生成が止まり、先に起きた回収の誤りも報告されない。 | [部分失敗](#部分失敗) |
| G3 | `GleanerError` に理由コードがなく、冪等キーの衝突（恒久）と通信の失敗（一時）を呼出し側が区別できない。Gleaner の誤り応答 `{"ok": false, "error": {"code", "message"}}` の `code` を捨てている。 | [誤りの分類](#誤りの分類) |
| G4 | 再開・再試行のスライスを状態に記録する前に止まると、未登録のファイル一式が残る。 | [孤立したスライス](#孤立したスライス) |
| G5 | 停止の再現は `tests/support/run_cli.py` が `advance.save_state` を差し替える2点（`applied`・`prepared`）と偽の `STOP_AFTER=accepted` だけで、他の点は止められない。 | [停止点](#停止点) |
| G6 | 空き枠待ちや `blocked` の理由、Gleaner 側の試行の精算待ち（段階4の実モデルの一周で起きた `ambiguous_zero_delta`）が `run` の出力に出ず、待機の原因が分からない。 | [待機の理由](#待機の理由) |
| G7 | 照会はスライスごとに `status --all` を1回呼ぶ。登録中のスライス数に比例して外部呼出しが増える。 | [一括照会](#一括照会)（5A-1） |
| G8 | 再開の入力が50件を超えると親を `stalled`（`input_limit`）にする。 | [5B](#5b-集約) |

二重投入と親の二重起動は、3B の「`prepared` を保存してから登録」「適用と遷移を1回の状態置換で保存」で既に防げている。5A はこれを停止点の網羅で確かめ、G1〜G7 を直す。

## 5A 復旧

### 誤りの分類

`gleaner` の `GleanerError`（と `SubmissionError`）に理由コード `code`（文字列）と `transient`（真偽値）を持たせる。コンストラクタは `GleanerError(message, *, code="gleaner_error", transient=False)` で、`transient` は送出箇所が下表どおりに渡す（コードの文字列から導かない。Gleaner が同じ名前のコードを返しても恒久のまま）。各送出箇所のコードを次に固定する。

| 送出箇所 | 条件 | `code` | 一時的 |
| --- | --- | --- | --- |
| `client.run_command` | `subprocess.TimeoutExpired` | `command_timeout` | はい |
| 同 | 標準出力・標準エラー出力の `UnicodeError`、終了0で標準出力が JSON でない | `response_unreadable` | はい |
| 同 | 終了値が0以外で、標準出力が `{"ok": false, "error": {"code": <文字列>}}` の形 | Gleaner の `error.code` をそのまま（例：`idempotency_conflict`、`task_invalid`、`invalid_config`） | いいえ |
| 同 | 終了値が0以外で、上の形の応答がない（Gleaner の未処理の例外、偽の `lost_response` など） | `command_failed` | はい |
| 同 | 終了0の JSON で、`schema`・`command`・`ok` が合わない | `response_invalid` | いいえ |
| `client.checked_config` | 設定ファイルのハッシュが保存値と違う | `config_changed` | いいえ |
| `collect.document_status` | タスクIDが未確定 | `task_id_unconfirmed` | いいえ |
| 同 | タスク一覧・行の形が不正 | `response_invalid` | いいえ |
| 同 | 該当行が1件でない、プロジェクト・ワークロードが違う | `status_task_missing` | いいえ |
| 同 | 未知の状態 | `status_unknown_state` | いいえ |
| `collect.document_result` | 設定の `artifact_root` がない・空・文字列でない、成果物ルートのディレクトリがない（成果物の読込みと別の `try` で判定する） | `config_invalid` | いいえ |
| 同 | `<artifact_root>/<task_id>/result.json` がない・開けない・読めない・UTF-8 の JSON でない | `result_unavailable` | はい |
| 同 | 成果物が成果物ルートの外・通常ファイルでない、`goal`・タスクID・版・必須項目・出典が合わない | `result_invalid` | いいえ |
| `enqueue.submission_target` | 設定の資料ルートが不正 | `config_invalid` | いいえ |
| `enqueue.file_digest` | 資料が通常ファイルでない | `source_unreadable` | いいえ |
| `enqueue.stage_source`、`workflow/submit.register_submission` | 配置済みの資料の内容・リンクが変わった | `staged_source_changed` | いいえ |
| `enqueue.enqueue_document` | 登録の応答の項目が不正 | `response_invalid` | いいえ |
| `workflow/submit.register_submission` | 再送の応答のタスクIDが保存値と違う | `task_id_mismatch` | いいえ |

一時的なのは表の「はい」の4種（DeepAlpha 自身が付ける `command_timeout`・`response_unreadable`・`command_failed`・`result_unavailable`）だけ。Gleaner の誤り応答のコードは、既知・未知を問わず恒久とする（[U2](#未解決事項)）。メッセージの文面は従来どおりで、既存の `except GleanerError` はそのまま動く。

### 部分失敗

`advance_tree` の1回の進行で、スライスごとの失敗を他のスライスに波及させない。

1. **回収。** スライスごとの `GleanerError` を `{"stage": "collect", "slice_id", "code", "transient", "message"}` として集め、次のスライスへ進む（従来どおり）。そのスライスの記録と状態は変えず、試行も消費しない。
2. **準備。** 実行可能なノードごとの `_prepare`（spec・brief の保存、資料の配置、`submission.json`）で `GleanerError`（`source_unreadable`・`staged_source_changed` など）が出たら、`{"stage": "prepare", "slice_id": <そのノードのID>, ...}` を集め、そのノードの状態は変えずに次のノードへ進む。準備に失敗したノードは次の進行で準備し直す（回1の子は同じスライスIDなので同じファイルを照合し、再開・再試行は[孤立したスライス](#孤立したスライス)になる）。
3. **登録。** `prepared` のスライスごとに `register_submission` を呼び、`GleanerError` なら `{"stage": "register", ...}` を集めて次のスライスへ進む。失敗したスライスは `prepared` のまま残り、次の `advance` で同じ保存済みの提出データを再送する。
4. 取り込み・準備・登録の後、誤りの有無にかかわらず `regenerate_index` を行う。
5. 誤りが1件以上あれば、状態の保存と目次の再生成の後に `AdvanceError` を送出する。`AdvanceError` は `GleanerError` の派生（`code` は先頭の誤りのもの）で、`errors`（上の要素の一覧。回収、準備、登録の順、各段はスライス・ノードの記録順）と `transient`（すべての要素が一時的なら真。恒久が1件でもあれば偽）を持つ。`str()` は `"<stage> <slice_id> <code>: <message>"` を `"; "` でつないだもの。公開入口は workflow の `__init__`。
6. `InvalidTaskRecord`、`ResultConflict`、`ValueError`（記録の不整合・契約違反）は従来どおり直ちに送出し、その回の残りは行わない。状態は最後に保存した時点のまま。

CLI の `advance` は従来どおり、`AdvanceError` で標準エラー出力に `Error: <str()>`、終了1。成功時の JSON は変えない。

子の一部が `failed`・`stopped` で終わる部分失敗は 3B のまま（再試行1回の後に理由付きの `result.md` を入力に親を再開）。

### run の扱い

`run_cycle` は `advance_tree` の `AdvanceError` を次のように扱う。

- `transient` が真なら、その呼出しを1回の進行として数え、例外を握りつぶして状態を読み直す。進展の判定（[段階4](single_cycle_v01.md#cli-と待機)）は変えない。進展がなければ `sleep(S)` する。木が終端なら従来どおり確定または終了1。
- `transient` が偽、または `AdvanceError` 以外の例外なら、従来どおり終了1。標準エラー出力に `Error: <str()>`。
- 上限到達の JSON に `waiting`・`gleaner`・`attention`（[待機の理由](#待機の理由)）と `errors`（最後の呼出しで握りつぶした誤りの一覧。なければ `[]`）を加える。確定の JSON は変えない。段階4の 4B-08 の単体テスト（上限到達の辞書の完全一致）は、5A-1 で新しいキーを含む期待値に直す。
- 初回の根の登録（`submit_task`）の失敗は従来どおり終了1とする。冪等キーで再送できるので再実行は安全。

### 再送と冪等キー

- 根以外の登録は、`submission.json` に固定した提出データをそのまま送り直す。根の登録（`submit_task`）は従来どおり、タスクの添付と記録から提出データを作り直し、保存値と一致することを確かめてから送る（3A-12 の改変検出を保つため）。添付は DeepAlpha が作成時に取り込んだ複製なので、読めなければ記録の破損として恒久の誤り（終了1）とし、別の復旧経路は設けない。
- 新しい冪等キーを作るのは、新しいスライスID（回・試行）を発行するときだけ。
- Gleaner は同じプロジェクト・同じキー・同じ内容なら保存済みのタスクIDを返し、内容が違えば `idempotency_conflict`（終了値4）を返す。DeepAlpha は応答の `task_id` が保存値と一致することを確かめる（`task_id_mismatch`）。
- `idempotency_conflict`・`task_id_mismatch`・`staged_source_changed` は恒久の誤りとする。スライスは `prepared` のまま、記録は変えず、別のキーでの再登録もしない。人が記録を確かめるまで `run` は終了1を返す。
- 偽の Gleaner は内容の違う再送に対し、Gleaner と同じ誤り応答（`{"schema": 1, "ok": false, "command": "enqueue", "error": {"code": "idempotency_conflict", "message": ...}}`、終了値4）を返すように直す。

### 遅着

Gleaner の終端状態（`succeeded`・`failed`・`cancelled`・`expired`）は変わらず、終端のタスクを再実行しない。DeepAlpha が試行を失敗と記録するのは Gleaner の終端状態か 3A の拒否（成果物は固定済み）のときだけなので、置き換えた試行が後から成功することはない。また、ノードが終端になる時点でその子孫はすべて終端である（親は子がすべて終端になってから回を進め、`abandoned` は `pending` のノードだけに付く）。このため遅着は次の2つだけを扱う。

| 遅着 | 規則 |
| --- | --- |
| 長い待機（`queued`・`active`・`blocked`） | 期限を設けず待つ（[U3](#未解決事項)）。試行を消費せず、再登録もしない。`blocked` も `waiting`／`partial` に写す（2B のまま）。 |
| 完了の後に成果物が読めるようになる | `result_unavailable`（一時的）として記録を保ち、次の進行で再照会する。試行は消費しない。 |

防御として、照会するのは `state.json` で `submitted` のスライスだけとし、それ以外のスライスの Gleaner 側の変化は読まない（現状のまま。5A-10 で確かめる）。

### 空き枠待ち

- 空き枠の判定・実行時刻・利用枠の精算は Gleaner が担う。DeepAlpha は `submitted` のスライスを再登録せず、優先度を変えず、ワーカーを起動しない（段階4のまま）。
- 待機の原因は[待機の理由](#待機の理由)の形で `run` の上限到達の出力に出す。

### 待機の理由

段階4の実モデルの一周で、Gleaner の試行が精算待ち（復旧理由 `ambiguous_zero_delta`）で止まり、ワーカーが後続を出さなくなった。`run` の出力は `step_limit` と `research` だけで、原因が分からなかった。DeepAlpha が待つ間に Gleaner 側で運用者の対応が要る状態を、追加の外部呼出しなしで表示する。

**照会の結果の保存。** 回収は1回の進行で `status --all` を1回だけ呼ぶ（[一括照会](#一括照会)。5A-1 で実装する）。その応答から次を取り出す。欠けた項目・形の違う項目は `null` とし、この診断の項目では誤りにしない（照会の判定に使う `state`・`checkpoint_revision` などの検査は従来どおり）。

| 取り出す先 | 項目（Gleaner の `status --all` の応答） |
| --- | --- |
| スライスごと（`collection.json` の待機中の記録に加える） | 行の `retry_at`、`cancel_requested`、`attempts` の最後の要素の `ordinal`・`attempt_id`・`phase`・`terminal_status`・`settlement_state`・`recovery_reason` を `attempt` として |
| スケジューラ全体（`cycles/1/gleaner_status.json` に置き換えで保存） | `now`、`reasons`、`categories`、`control` の `paused`・`stopped`、`decision` の `action`・`reasons`・`next_check_at`、`next_check_at`、`outstanding_settlement` の各要素の `attempt_id`・`phase`・`settlement_state`・`recovery_reason` |

`gleaner_status.json` は `collection.json` と同じく待機中に書き換わる記録で、目次・`context.md` には載せない（目次は状態と不変の成果物から同じバイト列で作るため）。照会の呼出し自体が失敗した進行では書き換えない。

**`run` の上限到達の出力。** ロック内で読み、JSON に次を加える。

- `waiting`：`state.json` で `submitted` のスライスを記録順に並べた一覧。各要素は `slice_id`、`node_id`、`kind`、およびそのスライスの `collection.json` の `status`、`gleaner_state`、`checkpoint_revision`、`reason`、`block`、`retry_at`、`attempt`。`collection.json` の場所は、スライスIDが根のノードID（根の回1・試行1）なら `cycles/1/collection.json`、それ以外は `cycles/1/slices/<slice-id>/collection.json`。まだなければ値は `null`。
- `gleaner`：`gleaner_status.json` の内容。なければ `null`。
- `attention`：運用者の対応が要る項目の一覧（なければ `[]`）。次の規則で記録順に作る。
  1. `gleaner.categories` に `unresolved_attempt`・`paused`・`stopped`・`unverified_setup`・`kickstart_exhausted` のいずれかがあれば、各カテゴリを `{"category": <名前>, "reasons": <gleaner.reasons 全体>}` として加える（Gleaner の応答は理由とカテゴリの対応を持たないため、絞り込まない）。
  2. `gleaner.outstanding_settlement` の各要素を `{"category": "unresolved_attempt", "attempt_id", "phase", "settlement_state", "recovery_reason", "slice_id"}` として加える。`slice_id` は `waiting` の `attempt.attempt_id` が一致するスライス、なければ `null`（このタスク以外の試行がワーカーを止めている場合）。
  3. `waiting` のうち `gleaner_state` が `blocked`、または `attempt.recovery_reason` が `null` でないスライスを `{"category": "blocked_slice", "slice_id", "gleaner_state", "reason", "recovery_reason"}` として加える。
- CLI の `run` は終了値2のとき、`attention` の各要素を標準エラー出力に1行ずつ `Attention: <category> <recovery_reason か reasons> (attempt <attempt_id>, slice <slice_id>)` の形で出す（値のないものは省く）。終了値は変えない。

実例の事象では、`attention` に `{"category": "unresolved_attempt", "recovery_reason": "ambiguous_zero_delta", ...}` が載り、どの試行を `gleaner reconcile` で解決すべきかが分かる。DeepAlpha は精算や `reconcile` を代行しない。

### 一括照会

5A-1 で実装する（待機の理由と同じ応答を使うため。G7 もここで直す）。`gleaner` に `document_statuses(command, config, config_digest, project_id, task_ids) -> {"scheduler": dict, "tasks": dict}` を加える。`status --all` を1回だけ呼び、`tasks` は要求した各タスクIDに `document_status` と同じ形の値（[待機の理由](#待機の理由)のスライスごとの項目を加えたもの）、または `GleanerError`（`status_task_missing` など）を対応させる。`scheduler` は待機の理由のスケジューラ全体の項目。呼出し自体が失敗したら、その誤りを送出する。`document_status` も同じ項目を返す。

`advance_tree` の回収は、照会が必要な `submitted` のスライス（終端の `collection.json` がないもの）が1件以上あれば `document_statuses` を1回だけ呼び、`collect_slice(workspace, task, command, status=...)` に渡し、`scheduler` を `gleaner_status.json` に保存する（workspace の `InitialSubmission` に `save_gleaner_status(record)`・`load_gleaner_status() -> dict | None` を加え、一時ファイルからの置換で書く）。呼出し自体の失敗は、照会が必要な全スライスの `collect` の誤りとして集める。全スライスは根と同じ設定・プロジェクトで登録しているので1回にまとめられる。CLI の `collect`（`collect_task`）は従来どおり `document_status` を使う。

### 孤立したスライス

`advance.files_prepared` で止まった（または準備の途中で失敗した）とき、新しいスライスのディレクトリ（`spec.json`・`brief.md`・`submission.json`）と Gleaner 側の配置済み資料が、`state.json` の `slices` に記録されないまま残る。扱いはスライスIDの決まり方で分ける（[U4](#未解決事項)）。

- **ノードの最初のスライス**（`next.json` の子と、まとめノード。スライスID＝`nodes` に記録済みのノードID）：再実行は同じIDで準備し直し、既存のファイルを不変の書込み（同じ内容なら受け入れ、違えば `InvalidTaskRecord`）で照合して再利用する。配置済みの資料も同じパス・同じハッシュなら受け入れる。孤立ではない。
- **再開・再試行のスライス**（advance が新しい UUID を発行する）：再実行は別の新しい UUID で同じノード・回・試行のスライスを作る。前のディレクトリを**孤立したスライス**と呼ぶ。スライスIDが `slices` にも `nodes` にもないディレクトリは、どの処理も読まず、登録せず、目次にも出さない。削除もしない。その冪等キーは Gleaner に送られていない。

### 停止点

製品コードに名前付きの停止点を置き、環境変数で選んだ点でプロセスを止める。テストは内部関数を差し替えず、CLI を別プロセスで動かして止める。

- 新しいモジュール `src/deepalpha/failpoint.py`（パッケージ直下、標準ライブラリのみ、`deepalpha` の他のモジュールを import しない葉）が `POINTS`（下表の名前の frozenset）、`validate() -> None`、`failpoint(name: str) -> None` を持つ。workflow と workspace だけが import する（workspace は root の二段の保存の間に置くため。依存の例外として `ARCHITECTURE.md` に書く）。`name` が `POINTS` にない `failpoint` 呼出しは `ValueError`。
- 環境変数 `DEEPALPHA_STOP_AT` が未設定か空なら何もしない。値は `<名前>` または `<名前>#<k>`（k は1以上の整数、既定1）。そのプロセスで同じ名前の k 回目の呼出しで `os._exit(86)` する（出力の後始末をしない）。回数はプロセスごとに数える。
- `cli.main` は引数の解析の直後、どのコマンドの処理よりも前に `validate()` を呼ぶ。値の形が不正、または名前が `POINTS` にない場合は `ValueError` で、CLI は何も保存せず終了1。指定が黙って無視されることはない。
- 製品の動作では環境変数を設定しない。

| 名前 | 置く場所（その処理の直後） |
| --- | --- |
| `submit.reserved` | `submit_task` の `reserve_purpose`（用途の有無によらず） |
| `workspace.submission_saved` | `InitialSubmission.save` の `submission.json` の置換（`state.json` の置換の前。根の登録の各 `save` で通る） |
| `submit.prepared` | `submit_task` の1回目の `workspace.save` |
| `submit.enqueued` | `submit_task` の `register_submission` |
| `submit.recorded` | `submit_task` の2回目の `workspace.save` |
| `thought.next_saved` | `collect_decision` の `next.json` の書込み（`decision.md` の前） |
| `thought.record_saved` | `collect_decision` の `decision.md` の書込み（`collection.json` の前） |
| `thought.rejection_saved` | `collect_decision` の `rejection.json` の書込み（`collection.json` の前） |
| `collect.committed` | `collect_slice`・`collect_decision` で `completed`・`failed`・`rejected` の `collection.json` を保存したとき（スライスごとに1回） |
| `advance.result_written` | advance の各 `write_result`（`_take_results`、`_prepare` の `input_limit`、集約の判定の `stalled`）。いずれも `result.md` を書いてから状態を保存する |
| `advance.ingested` | `_take_results` の `save_state` |
| `advance.digests_planned` | 中間まとめのノードを加えた `save_state`（5B-2） |
| `advance.files_prepared` | `_prepare` の `submission.json` の書込み（`save_state` の前） |
| `advance.prepared` | `_prepare` の `save_state` |
| `advance.enqueued` | 登録の繰返しの `register_submission`（`submission.json` に ID を書く前） |
| `advance.id_recorded` | 登録の繰返しで ID 付きの `submission.json` を書いた後（`save_state` の前） |
| `advance.submitted` | 登録の繰返しの `save_state` |
| `report.written` | `close_cycle` の `write_report`（`save_state` の前） |
| `report.closed` | `close_cycle` の `save_state` |

外部側の停止と失敗は偽の Gleaner が起こす。`tests/support/fake_gleaner.py` は Scenario のルートの `faults.json`（なければ規則なし）を読み、呼出しごとに先頭から一致する規則を1つ適用する。規則に `times`（1以上の整数）があれば適用のたびに1減らして0で削除し、`times` がなければ削除しない（何度でも適用する）。

| `command` | `mode` | 動作 |
| --- | --- | --- |
| `enqueue` | `lost_response` | キューに記録してから、何も出力せず終了値93（受理後・応答前） |
| `enqueue` | `fail_before_store` | 記録せず、標準エラー出力に1行を出して終了値1（`command_failed`） |
| `enqueue` | `conflict` | 記録せず、`idempotency_conflict` の誤り応答で終了値4 |
| `status` | `fail` | 何も出力せず終了値1 |
| `status` | `omit` | 一致したスライスの行を一覧から除く（`status_task_missing`） |

規則は `{"command", "mode", "slice_id"[, "times"]}` で、`slice_id` は UUID か `"*"`。`enqueue` の照合は冪等キーの末尾のスライスID、`status` の `omit` は行のスライスIDで行い、`status` の `fail` は `"*"` だけを使う。

偽は呼出しごとに `calls.jsonl` へ1行を追記する。`enqueue` は `{"command": "enqueue", "slice_id", "result"}` で、`result` は `stored`（新しいキーを保存した）、`duplicate`（同じキー・同じ内容）、`conflict`（同じキー・違う内容、または `conflict` 規則）、`failed`（`fail_before_store`）のいずれか。追記はキューの保存の後・終了の前に行い、`lost_response` でも `stored`（または `duplicate`）を書いてから終了値93で終わる。`status` は `{"command": "status", "slice_id": null, "result": "ok"|"failed"}`。INV-1 の「新規の登録」はこのログの `result: "stored"` の行で数える。従来の環境変数 `STOP_AFTER=accepted`（偽）と `run_cli.py` の `STOP_AFTER=applied|prepared` は既存テストのために残し、新しいテストは使わない。

### 復旧の不変条件

停止と再実行を何回挟んでも、最後の操作（停止を指定しない `run` または `advance`）の終了後に次が成り立つ。観測は最後の操作の終了値で分ける。

- **正常終了**：単発の一周は `run` の終了0、一般の木は `advance` の後に木が `answered`・`stopped`。INV-1〜7 がすべて成り立つ。
- **異常終了**：木が `failed`・`stalled`（例：5B-08）。`run` は終了1。INV-1〜3・5・7 が成り立ち、`report.md` はなく、`single_cycle.status` は `active` のまま。

| ID | 不変条件 |
| --- | --- |
| INV-1 | 二重投入なし：偽の Gleaner のキューのキーの集合が、`state.json` で `gleaner_task_id` を持つスライスの冪等キーの集合と一致する。`calls.jsonl` の `result: "stored"` の行は各キーで1行だけ。各スライスの `gleaner_task_id` は、偽がそのキーに返すタスクID（キーのスライスIDからハイフンを除いたもの）と一致する。 |
| INV-2 | 親の二重起動なし：各（ノード、回、試行）に対応する `state.json` のスライスはちょうど1件。各ノードの回は1から欠けずに増え、各回の試行は1か2。思考ノードの回 r（r ≥ 2）のスライスがあるのは、回 r−1 の受理済み判断（`applied_decisions` にあるもの）が `spawn` のとき、かつそのときに限る。まとめノードの回は1だけ。 |
| INV-3 | 欠落なし：終端のノードはすべて `result_path` と一致する `result_sha256` を持つ。`completed` のスライスは成果物のハッシュを `collection.json` に持ち、思考なら `applied_decisions` に入っているか、判断したノードが `stalled`。`applied_decisions` の各 `spawn` について、`next.json` の `children[].slice_id` の集合が、`parent_slice_id` がその判断スライスであるノードの集合と、判断したノードの `children` のその回の部分の両方と一致する。 |
| INV-4 | 同じサイクル（正常終了のみ）：`cycles/` の下は `1` だけ。単発の一周なら `single_cycle.status` は `closed` で、`report.md` は1つ、`single_cycle.report.sha256` と一致する。 |
| INV-5 | 孤立したスライスの冪等キーはキューにない。 |
| INV-6 | 基準との一致（正常終了のみ）：ノードの問い・種類・状態・回の数・試行の数と親子の対応（ノードIDを除いた木の形）が、停止なしで同じ台本を通した基準の実行と一致する。単発の一周では、UUID を出現順に置き換えた `report.md` が基準と一致する。 |
| INV-7 | 同じ外部ID：`submission.json` と `state.json` の `gleaner_task_id` が各スライスで一致する。 |

## 5B 集約

### 中間まとめの表現

中間まとめは、DeepAlpha が親の代わりに作る**まとめノード**とする（[U11](#未解決事項)）。

- 種類は `thought`。spec v1 と decision_json v1 の範囲で、`allowed_actions: ["answer"]`、`allowed_child_kinds: []`。Gleaner への提出は思考と同じ（必須項目3つ、`whole-section`）。
- 受理済みの `next.json` から生まれない唯一のノード。ノードIDは advance が発行する UUID v4（最初のスライスID）。
- 親の `children` には入れない。親の新しいキー `digests`（作成順のノードIDの一覧）に入れる。
- まとめノード自身の `parent_node_id` は親、`parent_slice_id` は作成時の親の現在のスライスID（直前の回の判断スライス）、`parent_round` は親の回。`next.json` の `answer_to` はこの値になり、3B の `tree_answer_to_invalid` の検査をそのまま通る。

### 契機と範囲

定数は `INPUT_LIMIT = 50`（3A の思考の入力上限。以下 LIMIT と書く）、`FANIN = 10`（1つのまとめが読む結果の上限、[U8](#未解決事項)）。

親ノード P が**再開可能**とは、P が `waiting_children` で、`children` と `digests` のすべてが終端であること（3B の条件に `digests` を加える）。

**上位項目。** P の `children` を順にたどり、各子をそれを含む最も上の段のまとめに置き換え（まとめ自身も上の段のまとめに含まれれば、さらに置き換える）、初めて現れたものだけを残した列。まとめがなければ `children` そのもの。各項目の段は子が0、まとめはその `level`。

advance は取り込みの後・準備の前に、`state.json` の記録順にノードを調べ、再開可能な各親 P に次の判定を順に適用する。A は P の作成時の `inputs` の件数、n は上位項目の件数、`room = LIMIT − 2 − A`。P ごとに判定の結果を保存する。まとめノードの追加は1回の状態置換で行う。`stalled` にする場合は、先に `result.md` を書き（停止点 `advance.result_written`）、その後に `stalled` と `result_sha256` を1回の状態置換で保存する（`_take_results` と同じ順。`result.md` だけが残って止まっても、再実行で同じ内容を作って照合する）。

続く準備の段は、新しいまとめノードを含めて記録順に調べる。ただし `waiting_children` のノードの再開を準備するのは、**同じ進行の判定で「再開する」（下の2）と判定したノードだけ**とする。判定の走査の途中で別のノードが `stalled` になったため、判定の後に初めて再開可能になったノードは、この進行では準備せず、次の進行で判定する（状態が変わるので `run` は進展とみなし、待たずに次の進行を呼ぶ）。これにより、まとめるべき親が判定を経ずに `prepare_slice` の50件超の検査に達して `input_limit` になることはない。`prepare_slice` の50件超の検査は防御として残す。

1. P の `digests` に `answered` でないものがあれば、P を `stalled`（`digest_failed`）にする（[U10](#未解決事項)）。
2. `2 + A + n ≤ LIMIT` なら、まとめを作らず再開する（従来どおり）。
3. `room < 1`（A ≥ 48）なら、まとめでは減らせないので従来どおり `stalled`（`input_limit`）。
4. それ以外は、次の候補をまとめる（[U9](#未解決事項)）。候補は段が最小の上位項目すべて。それが1件なら上位項目すべて。新しい段は候補の段の最大値 + 1。候補 m 件を `g = ceil(m / FANIN)` 個の連続した組に分け、最初の `m mod g` 組を `ceil(m / g)` 件、残りを `floor(m / g)` 件にする（割り切れればすべて `m / g` 件）。m ≥ 2 なので各組は2件以上。組の順にまとめノードを作る。

まとめノードは同じ進行の準備の段で登録まで進む。それらが終端になると P は再び再開可能になり、1 から判定し直す。1回の判定で上位項目は必ず減るので、判定は有限回で終わる。まとめノードの入力は最大 2 + FANIN 件。

| A | 上位項目 | 再開の入力 | 動作 |
| --- | --- | --- | --- |
| 0 | 子48件 | 50 | まとめない |
| 0 | 子49件 | 51 | 第1段で5組（10・10・10・10・9件）。再開の入力は7件 |
| 38 | 子11件 | 51 | 第1段で2組（6・5件）。再開の入力は42件 |
| 47 | 子10件 | 59 | 第1段で1組（10件）。再開の入力は50件 |
| 47 | 第1段のまとめ1件と、その後の子10件 | 60 | 第1段で子10件を1組。上位項目は2件で room 1 を超えるので、終端後に第2段で2件を1組。再開の入力は50件 |
| 48 | 子1件 | 51 | `stalled`（`input_limit`） |

再開の入力（3B の順4）は、子の `result.md` の代わりに上位項目の `result.md` を並べる。役割は `child_result`、ラベルは子なら従来どおり `result.md`、まとめなら `中間まとめ（第<level>段 <index>/<count>）`。順1〜3（brief、作成時の入力、直前の判断記録）は変えない。どの上位項目も省かない。

`child_result` の意味は「直接の子の結果、または直接の子の結果をまとめた中間まとめの結果」に広げる。spec v1 の役割の値・検証は変わらず、この役割が現れるのは思考の再開の順4だけである。まとめノード自身の入力では、組の結果に `material` を使う（[まとめの指示](#まとめの指示)）。

**既存の `input_limit`。** 段階5より前に `stalled`（`input_limit`）になったノードは終端のまま扱い、集約の判定の対象にしない（判定は `waiting_children` だけを見る）。`result.md` は不変で、状態も書き換えない。続けるには新しいタスクを作る。

### まとめの指示

research の新しいモジュール `research/digest.py` が文面と spec を作る。

- `digest_fields(parent_question, *, level, index, count, size) -> {"question", "completion"}`
  - `question`：`中間まとめ（第<level>段 <index>/<count>）：問い「<parent_question>」に向けて、<size>件の結果をまとめる。`
  - `completion`：次の6件（この順、固定文）。
    1. `問いと親の判断記録を読み、各結果がその問いについて示すことをまとめる。資料にない事実を補わない。`
    2. `多くの結果に共通する結論と、それに当てはまらない例外・反例・外れ値・結果どうしの矛盾を分けて書く。例外は1件だけでも省略せず、該当する結果ごとに具体的に書く。`
    3. `answer は「共通点」「例外・反例」「失敗・停止した結果」「未確認点」の見出しをこの順に持ち、該当がなければ「なし」と書く。`
    4. `例外・反例・矛盾を示す結果は必ず evidence に挙げ、note に要点を書く。evidence の上限を超えるときは例外を優先する。`
    5. `失敗・停止した結果は成果として扱わず、理由だけを挙げる。`
    6. `新しい問いは作らない。足りない点は open_questions に書く。`
- `digest_spec(node, inputs, *, task_id, cycle, slice_id) -> dict`：`resume_spec(node, inputs, ...)` で作った spec の `allowed_actions` を `["answer"]`、`allowed_child_kinds` を `[]` にして `validate_spec` を通す。`completion` はノードに記録した上の6件。
- まとめのスライスの `inputs`：先頭が `brief`（3A の形式）、次に P の現在のスライスの `decision.md`（`material`、ラベル `親の判断記録`）、続いて組の各項目の `result.md`（`material`、ラベルは上と同じ規則）を組の順に。組の項目はまとめノードの子ではないので `child_result` は使わない。`child_inputs` は3A の規則どおり `brief` 以外。
- 組の項目の状態は問わない。`answered` 以外（`failed`・`stopped`・`abandoned`・`stalled`）の子も、理由を書いた `result.md` をそのまま入力にする。

再試行は 3B のまま、`slice_id` 以外が同じ spec で行う。単発の一周でも、まとめノードには `round_spec`（役割の差し替え）を適用しない。

### 記録と目次

`state.json`（キーの追加だけで、既存の状態はそのまま読める）：

| 場所 | キー | 内容 |
| --- | --- | --- |
| 親のノード | `digests` | まとめノードIDの作成順の一覧。キーがなければ空とみなす。 |
| まとめノード | `digest_of` | `level`（1以上）、`index`・`count`（同じ判定で作った組の番号と数）、`members`（上位項目のノードIDの順序付き一覧）。 |
| まとめノード | 3B の各キー | `kind: "thought"`、`question`・`completion` は `digest_fields`、`inputs` は親の `decision.md` と組の `result.md` のタスク内パス、`depends_on: []`、`children: []`。 |

**依存の例外。** 3B の依存の検査（`result.md` を入力に持つ子は対応ノードに依存し、`answered` でない結果への依存を拒否する）は `next.json` の子に適用する規則で、まとめノードには適用しない。まとめノードは `add_digests` だけが作り、作成時に組の項目はすべて終端なので、待つ相手がない。`depends_on: []` とすることで、失敗した子を含む組でも `abandoned` にならない。通常の子の依存の検査と `abandon_blocked` は変えない。

まとめノードの作成は1回の状態置換で、親の `digests` の追加と同時に保存する（停止点 `advance.digests_planned`）。

workspace の文面（同じ状態と不変の成果物から同じバイト列）：

- まとめノードの `result.md`：思考の `answered` の形に、末尾の節 `## まとめた結果` を加え、`inputs` のうち `result.md` のパスを組の順に1行ずつ並べる。モデルの `evidence` に挙がらない結果も含め、まとめから元の結果へ機械的に戻れる。
- 親の `summaries/<node-id>.md`：`## 直接の子` の後に `## 中間まとめ` を加え、まとめごとに `第<level>段 <index>/<count>（<件数>件）` と状態、`result.md` へのリンクを並べる。なければ「なし」。
- まとめノードの `summaries/<node-id>.md`：`## 直接の子` の代わりに `## まとめた結果` を置き、各項目の問い・状態・`result.md` へのリンクを並べる。
- `tree.md`：各ノードの子の行の後に、子の行と同じ字下げ（親より1段深い）で `中間まとめ（第<level>段 <index>/<count>、<件数>件）` をまとめの `summaries/` にリンクして状態を添える。
- 全思考ノードの `summaries/` に `## 入力の大きさ` を加え、そのノードのスライスを記録順に `回<round>・試行<attempt>: <件数>件、<input_bytes> B（<status>）` で並べる（`input_bytes` がなければ「不明」）。件数は `state.json` のスライスの `inputs` の長さ。
- `context.md` は変えない。`stalled`・`failed` のまとめノードは既存の「止まったノード」に出る。

### 根拠の経路

- 親の次の判断は、まとめの `result.md` を `evidence` に挙げられる。子の `inputs` に渡した場合は 3B の依存の規則でまとめノードを `depends_on` に持つ。
- 段階4の「添付に到達する」判定はまとめノードを思考の `answered` として扱い、その `decision.json` の `evidence`（組の結果）を再帰的にたどる。コードの変更は不要で、5B-06 で確かめる。
- 報告の `## 根拠` は段階4の形のまま。行の本文は根が書いた `note`、結果へのリンクの文字列はそのノードの問い（まとめならまとめの問い）、添付へのリンクの文字列は添付の元ファイル名。

### 思考入力の大きさ

3B で `state.json` のスライスごとの `inputs`（件数）と `input_bytes`、`submission.json` の資料ごとの `source_bytes` を記録している。5B は値を変えず、[記録と目次](#記録と目次)の `## 入力の大きさ` で人が読めるようにし、受入で全スライスに記録があることを確かめる。バイト数による集約の契機は設けない（[U7](#未解決事項)）。

## 契約の版

spec v1、decision_json v1、`next.json` v1、`single_cycle` v1、Gleaner の提出（`document-synthesis` v1、必須項目、スライスの種類、冪等キーの形）はすべて変えない。まとめノードは既存の思考の行動を `answer` に絞るだけで、版を上げる理由がない。`state.json` は任意のキー（`digests`、`digest_of`）を足すだけ。spec v1 の役割 `child_result` の意味を「直接の子の結果、またはそれをまとめた中間まとめの結果」に広げるが、値と検証は変わらない。`collection.json` の待機中の記録と新しい `gleaner_status.json` は診断の項目を足すだけ。`run` の上限到達の JSON は項目を足すだけで、終了値は変えない。

## 既存の設計との関係

- [3B の実行可能になる条件](question_tree_v01.md#実行可能になる条件)の「再開の入力が50件を超える場合は `stalled`（`input_limit`）」と U7 は、本書の[契機と範囲](#契機と範囲)に置き換わる。`input_limit` は A ≥ 48 の場合だけ残る。3B-12 の「入力が50件を超える再開は `stalled`」の検証は 5B-01・5B-02 に置き換える。
- [3B の拒否と失敗の扱い](question_tree_v01.md#拒否と失敗の扱い)の「遅着・期限は段階5A」は、本書の[遅着](#遅着)で決める。
- 単発の一周の添付の上限38件は変えない（[U12](#未解決事項)）。
- 段階5より前に `input_limit` で止まった木は終端のまま扱う（[契機と範囲](#契機と範囲)の「既存の `input_limit`」）。
- [段階4の待機](single_cycle_v01.md#cli-と待機)の上限到達の JSON に `waiting`・`gleaner`・`attention`・`errors` が加わる。4B-08 の単体テストの期待値は 5A-1 で直す（5B-12）。

## モジュールと実装単位

依存は cli → workflow → research・workspace・gleaner のまま。workflow 内は `run` → `report`・`advance` → `cycle`・`digest` → `tree` の向きとする。`digest.py` は `tree.py` と標準ライブラリだけを import し、まとめの文面は呼出し側（advance が research から得る）から受け取る。`tree.py` は `digest.py` を import しない。`deepalpha/failpoint.py` は標準ライブラリだけを使う葉で、workflow と workspace（`__init__.py` の `InitialSubmission.save`）だけが import する。各単位で変えた公開入口を各パッケージの `__init__.py` と `ARCHITECTURE.md` に同じコミットで反映する。1モジュール300行以下を目安とする。`workflow/advance.py` が300行を超える見込みなら登録の繰返しを `workflow/register.py`（公開関数 `register_prepared(directory, state, command) -> (state, registered, errors)`）に分ける。`workflow/tree.py`（現在274行）が超える見込みなら、入力の組立てを `workflow/inputs.py` に分け、公開関数 `slice_inputs(state, node, slice_id, current) -> list`、`resume_items(state, node_id) -> list[str]`、`input_sha256(inputs, digests) -> str`、`slice_path(state, slice_id, name) -> str` として出し、`tree.py` はそれを import する（`inputs.py` は `tree.py` を import しない。`_` で始まる名前をモジュールをまたいで使わない）。

| 単位（依存） | 変更するファイル（`src/deepalpha/` 基準） | 成果 | テスト（`tests/` 基準）と受入 |
| --- | --- | --- | --- |
| 5A-1 誤りと部分失敗（main） | `gleaner/client.py`・`collect.py`・`enqueue.py`・`__init__.py`、`workspace/__init__.py`（`gleaner_status.json`）、`workflow/submit.py`・`collect.py`・`advance.py`・`run.py`・`__init__.py`、`cli/__init__.py`（`Attention:` の行）、`tests/support/fake_gleaner.py`（`faults.json`・`calls.jsonl`・衝突の誤り応答、行の `attempts` とスケジューラ項目を `status/<slice-id>` と `scheduler.json` から返す）、`tests/support/auto.py`（台本の行動 `fail` で試行を `failed` にする） | 理由コードと一時的の区別、回収・準備・登録の部分失敗と `AdvanceError`、一括照会、待機の理由（`waiting`・`gleaner`・`attention`）、run の一時的な誤りと `errors`、4B-08 の単体テストの期待値の更新、参照シナリオ R の台本 | `gleaner/test_gleaner.py`、`workflow/test_advance.py`、`workflow/test_run.py`、`cli/test_run.py`。5A-04〜10、5A-13〜15 |
| 5A-2 停止点と復旧の検証（5A-1） | `failpoint.py`（新設）、`workspace/__init__.py`、`workflow/submit.py`・`collect.py`・`thought.py`・`advance.py`・`report.py`、`cli/__init__.py`（`validate()`）、`tests/support/__init__.py`（`cli(..., stop_at=)` が `DEEPALPHA_STOP_AT` を渡す） | 名前付きの停止点（`advance.digests_planned` も名前だけ `POINTS` に含める）、Scenario からの指定、停止点の網羅による不変条件の確認 | `workflow/test_failpoint.py`（テストの実行単位がディレクトリごとのため workflow に置く）、`cli/test_recovery.py`（新設）。5A-01〜03、5A-11、5A-12 |
| 5B-1 集約の計画と指示（main。5A と並行可） | `workflow/digest.py`（新設）、`workflow/tree.py`、`research/digest.py`（新設）、`research/__init__.py` | 判定・組分け・まとめノードの追加（純粋な関数）。tree の再開可能の条件（`digests` を含む）、上位項目、再開とまとめのスライスの入力、`stall`。まとめの文面と spec | `workflow/test_digest.py`、`research/test_digest.py`、`workflow/test_tree.py`。5B-01〜04 |
| 5B-2 集約の進行と記録（5B-1、5A-2） | `workflow/advance.py`、`workspace/tree.py` | 準備の前の判定（判定した親だけ再開を準備）とまとめノードの作成・登録、まとめの spec、`result.md`・まとめ・目次・入力の大きさ | `workflow/test_digest_flow.py`（新設）、`workspace/test_tree.py`。5B-05、5B-06、5B-08、5B-09、5B-11、5B-13 |
| 5B-3 規模の検証（5B-2） | `tests/support/auto.py`・`__init__.py`、`tests/support/scale.py`（新設）。製品コードの変更は見つかった不具合の修正だけ | 深さ・枝数・例外の台本と検証 | `workflow/test_scale.py`（新設）。5B-07、5B-10、5B-12 |

各単位の公開入口：

- 5A-1：`GleanerError.code`・`.transient`、`gleaner.document_statuses`、`collect_slice(..., status=None)`、`workflow.AdvanceError`（`errors`、`transient`）。
- 5A-2：`deepalpha/failpoint.py` の `POINTS`・`validate`・`failpoint`（パッケージの `__init__` からは出さない）。
- 5B-1：`workflow/tree.py` の `INPUT_LIMIT = 50`（`prepare_slice` の上限もこれを使う）、`resume_items(state, node_id) -> list[str]`（上位項目のノードID）、`stall(state, node_id, reason) -> state`（ノードを `stalled` にし `result_path` を付ける。根なら木も）。`executable` は `waiting_children` で `children` と `digests` がすべて終端のとき真。`prepare_slice` は再開の順4に上位項目を、まとめノード（`digest_of` を持つ）には[まとめの指示](#まとめの指示)の入力を使う。`workflow/digest.py` の `FANIN = 10`、`plan_digests(state, node_id) -> {"decision", "stall", "groups"}`：`decision` は `wait`（再開可能でない）、`resume`（判定2）、`stall`（判定1・3。`stall` は `digest_failed` か `input_limit`）、`digest`（判定4。`groups` は `[{"level", "index", "count", "members"}]`）のいずれかで、`decision` が `stall` 以外なら `stall` は `null`、`digest` 以外なら `groups` は `[]`。`add_digests(state, node_id, groups, ids, fields) -> state`（`ids` は組ごとの新しい UUID v4、`fields` は組ごとの `{"question", "completion"}`。入力の状態は変えず、写しを返す）。`research.digest_fields`・`research.digest_spec`。

テスト支援（5B-3）：`auto.Responder` の台本は従来の4要素に加え、5要素目に根拠にする資料の位置（`source`、既定 −1）を返せる。`Scenario.inputs(slice_id)` はスライスの提出の資料ごとに（Gleaner 上のパス、役割、配置済みの本文）を返す。`scale.py` は深さ d・枝数 b・例外の位置を受け取る台本を作る。調査の葉は問いの事例番号に対応する添付の行を `summary` にする。まとめは役割 `material` の組の結果だけから、枝と根は役割 `child_result` の入力だけから `例外:` で始まる行を写し（添付は読まない）、その行を含む入力を `evidence` にする。

## 受入条件

すべて実モデルなしで、偽の Gleaner コマンドと手書きの成果物で確かめる。CLI の停止を伴うものは各操作を別プロセスで行う。テストはディレクトリごとに `PYTHONPATH=src python3 -m unittest discover -s tests/<dir> -t tests/<dir>` で実行し、コミット前に全ディレクトリ（cli、gleaner、research、workflow、workspace）を確認する。

**参照シナリオ R**：単発の一周（添付1件）。根の回2が枝の思考を2件作り、各枝が回1で調査の葉を2件作り、回2で答える。最初に登録された葉の試行1は偽が `failed` を返し、試行2で完了する。CLI の `run --max-steps 1 --poll-seconds 0.01`（初回の引数を毎回渡す）を繰り返し、呼出しの間にテストが `Responder` を1回呼ぶ。停止なしの R を基準の実行とする（INV-6）。

**停止の対象の選び方。** `#k` はプロセスごとに数えるので、テストは各 `run` の呼出しの前に `state.json` を読み、次の対象条件を満たす呼出しにだけ `DEEPALPHA_STOP_AT` を渡す。1回止まったら以後は渡さない。

| 対象条件 | 呼出し前の状態 |
| --- | --- |
| T0 | 条件なし（最初の呼出しから渡す） |
| T-resume | ある思考ノードが `waiting_children` で、`children`（と `digests`）がすべて終端（親の再開の直前） |
| T-retry | あるノードが `pending` で、現在のスライスの区分が `failed`（再試行の準備の直前） |
| T-final | 根が回2以上で再開可能、または木が `answered`（根の最後の回と報告の確定の直前） |

| ID | 入力・操作 | 期待する観測 |
| --- | --- | --- |
| 5A-01 | `DEEPALPHA_STOP_AT` を未設定・空・`advance.prepared`・`advance.prepared#2`・`advance.prepared#0`・`advance.unknown`・`x#y` にして、`prepared` のスライスが2件できる `advance` を行う | 未設定・空は通常どおり。`#1` は1件目の `prepared` 保存の直後に終了値86で、状態は1件目だけ `prepared`。`#2` は2件目の直後。`#0`・未知の名前・不正な形は、`cli.main` の `validate()` で終了1、標準エラー出力に理由があり、タスクディレクトリのどのファイルも変わらない（実行前後でバイト列が一致）。`failpoint("unknown")` の直接呼出しは `ValueError`。 |
| 5A-02 | 未登録の単発タスクで、`submit.reserved`・`workspace.submission_saved`（1回目）・`submit.prepared`・`submit.enqueued`・`submit.recorded` のそれぞれ、および根の登録での偽の `lost_response` で止め、同じ引数で `run` を再実行する | 停止は終了値86（`lost_response` は終了1）。再実行で根のスライスIDはタスクID、キューの根のキーは1件。`calls.jsonl` の根の行は、`reserved`・`submission_saved`・`prepared` では再実行の `stored` 1行だけ、`enqueued`・`lost_response` では停止前の `stored` と再実行の `duplicate`、`recorded` では停止前の `stored` だけ（再実行は登録しない）。最後まで進めると INV-1〜7。 |
| 5A-03 | R で、[停止点](#停止点)のうち `submit.*`（5A-02）と `advance.digests_planned`（5B-09）以外の各名前について、対象条件 T0・T-resume・T-retry・T-final × `#1`・`#2` の組合せで止め、その後は完了まで進める | 各名前は少なくとも1つの組合せで止まる（止まらなかった組合せはテストが一覧に出す。`workspace.submission_saved` は T0 で根の登録時に止まる）。止まった組合せはすべて最後の `run` が終了0で、INV-1〜7。 |
| 5A-04 | (a) 兄弟3件が `prepared` の状態で、2件目の `enqueue` に `fail_before_store`（`times: 1`）を設定して `advance` し、続けて再実行する。(b) 兄弟3件の準備で、2件目の入力の添付を読めなくする（準備の `source_unreadable`）。(c) 同じ進行で、回収中のスライスに `status` の `fail`（`times: 1`）、登録で `conflict` を同時に起こす | (a) 1回目は終了1、標準エラー出力に `register <2件目のID> command_failed`。1件目と3件目は `submitted`、2件目は `prepared`、`tree.md` は再生成済み。再実行で2件目が登録され、各キーの `stored` は1行。(b) 終了1で `prepare <2件目のノードID> source_unreadable`、1件目と3件目は登録され、2件目のノードは状態が変わらない。(c) `errors` は回収、登録の順に並び、`transient` は偽で終了1。`run` も終了1。衝突していない兄弟は登録される。 |
| 5A-05 | (a) `prepared` のスライスに `conflict`（`times` なし）を設定する。(b) `prepared` のスライスを `lost_response` で一度受理させ、その `submission.json` の `submission.payload.goal` を書き換えてから再送させる。それぞれ `advance` と `run` を順に行う | `advance` も `run` も終了1で `idempotency_conflict`（`run` は1回目の呼出しで終わり、待たない）。そのスライスは `prepared` のまま、他の兄弟は登録される。新しい冪等キーは作られず、`stored` の行は増えない。 |
| 5A-06 | 子の登録で `lost_response` を1回設定し、`advance` を2回行う | 1回目は終了1（`command_failed`、一時的）で、同じ回の他の `prepared` も登録される。2回目は同じキー・同じ内容を送り、`calls.jsonl` に `duplicate`、状態の `gleaner_task_id` は INV-1・7 を満たす。 |
| 5A-07 | R を `run_cycle`（注入した sleep）で動かし、(a) `status` の `fail` を `times: 2`、(b) `times` なしで N=3 | (a) 終了0で INV-6。誤りの呼出しは進展なしとして sleep を挟む。(b) 上限到達（終了2）で、JSON の `errors` に `command_failed` の誤りがあり、`steps` は3。 |
| 5A-08 | 調査の葉を `succeeded` にして成果物を置かずに `advance`、次に成果物を置いて `advance`。別に、設定の `artifact_root` を空にして `advance` | 1回目は終了1で `collect <ID> result_unavailable`（一時的）、ノード・試行・`collection.json` の区分は変わらない。2回目で `answered`、試行は1のまま。`run` では1回目は待機として扱われる。`artifact_root` が空なら `config_invalid`（恒久）で `run` は終了1。 |
| 5A-09 | 登録済みのスライスを偽で `queued`（`block` に空き枠の理由、`retry_at` あり）、次に `blocked`（`reason` 付き）にしたまま N=2 で `run`、その後完了させて再実行 | 終了2で、JSON の `waiting` に各 `submitted` スライスの `gleaner_state`・`reason`・`block`・`retry_at` が記録順に入る。`blocked` のスライスは `attention` に `blocked_slice` で出る。キューは増えず、試行は変わらない。再実行で終了0。 |
| 5A-10 | 葉の試行1が `failed` になり試行2を登録した後、偽で試行1を `succeeded` にして成果物も置き、`advance` する | 試行1の `collection.json` と `state.json` の区分は `failed` のまま、ノードの結果は試行2の成果だけから作られる。 |
| 5A-11 | (a) 親の回2の準備で `advance.files_prepared` と `advance.prepared` のそれぞれで止め、`advance` を再実行する。(b) `next.json` の子の最初のスライスの準備で `advance.files_prepared` で止め、再実行する | (a) 前者は親の回2のスライスが状態に1件だけで、孤立したディレクトリが1つ残り、そのキーはキューにない。`tree.md`・まとめに孤立したスライスは出ない。後者は止まった時点の `prepared` のスライスがそのまま登録され、新しいスライスは作られない。(b) 再実行は同じスライスID（＝ノードID）で既存のファイルを照合して登録し、孤立したディレクトリはできない。 |
| 5A-12 | R で T-resume × `advance.prepared#1`、T-resume × `advance.enqueued#1`、T-retry × `advance.files_prepared#1` のそれぞれで止めた後、`run --max-steps 3` を2プロセス同時に行い、その後は通常の手順で完了まで進める | 同時実行の両方が終了0・2のいずれかで、最後の `run` は終了0、INV-1〜7。止めた親の回・試行のスライスは1件。 |
| 5A-13 | `run_command` にタイムアウト、終了1で出力なし、終了4で `idempotency_conflict`、終了1で誤り応答の `code: "command_failed"`、終了0で JSON でない出力、終了0で `schema` 違いを与える。照会・成果物・配置の各異常（表の行ごと）を与える | [誤りの分類](#誤りの分類)の表どおりの `code` と `transient`。誤り応答の `command_failed` は恒久。メッセージは従来の文面。 |
| 5A-14 | 登録済みのスライスの行に `attempts`（最後の要素が `settlement_state` 未精算、`recovery_reason: "ambiguous_zero_delta"`）、スケジューラ項目に `categories: ["unresolved_attempt"]`、`outstanding_settlement` にその試行と別タスクの試行を与え、N=2 で CLI の `run` を行う。別に、これらの項目がない古い形の応答でも行う | 終了2。JSON の `attention` に `unresolved_attempt`（カテゴリ）、その試行（`recovery_reason: "ambiguous_zero_delta"`、`slice_id` が一致）、別タスクの試行（`slice_id: null`）、`blocked_slice` が規則の順で入り、標準エラー出力に同じ数の `Attention:` 行がある。`gleaner` に `categories` と `outstanding_settlement`、`waiting` に `attempt`。`cycles/1/gleaner_status.json` があり、`context.md` は項目の有無で変わらない。古い形では各値が `null`・`[]` で、誤りにならない。 |
| 5A-15 | 登録済みのスライスが30件ある状態で `advance` を1回行う。うち1件を `omit` にする | `calls.jsonl` の `status` は1行だけ。`omit` したスライスだけが `collect <ID> status_task_missing`（恒久）で、他は回収される。 |
| 5B-01 | 再開可能な親で `plan_digests` に (A, 子の数) = (0, 48)、(0, 49)、(0, 50)、(38, 10)、(38, 11)、(47, 2) を与える。再開可能でない親も与える | 組の大きさは (0, 49) で [10,10,10,10,9]、(0, 50) で [10,10,10,10,10]、(38, 11) で [6,5]、(47, 2) で [2]（`decision: "digest"`）。(0, 48)・(38, 10) は `decision: "resume"`、再開可能でない親は `wait`。組は子の順に連続し、`level` は1、`index` は1から、`count` は組の数。同じ状態から同じ結果。 |
| 5B-02 | A=48 で子1件、A=47 で子10件の再開 | 前者は `stalled`（`input_limit`）でまとめなし。後者は1組10件のまとめを作り、終端後の再開の入力は50件。 |
| 5B-03 | A=47 の親で、第1段のまとめ1件と新しい子10件がある状態を与えて判定を繰り返す。別に、上位項目が第1段のまとめ1件と子1件で room 1 の状態を与える | 1回目は子10件を第1段で1組、まとめの終端後の2回目は第1段の2件を第2段で1組、3回目は再開する。再開の入力の順4は第2段のまとめ1件。後者は2件をまとめて第2段の1組。各まとめの `members`・`level`・`index`・`count` が規定どおり。 |
| 5B-04 | `digest_fields`・`digest_spec` で spec を作り、brief・goal・提出データを作る | `validate_spec` を通り、`allowed_actions` は `["answer"]`、子の種類は空、`completion` は規定の6件（各500字以下）、入力は brief、`親の判断記録`（`material`）、組の結果（`material`）の順。goal に `spawn`・`stop` の行がない。提出の必須項目と `whole-section` は思考と同じで、spec・判断の版は1。 |
| 5B-05 | 一般の木（`submit --kind thought`、添付1件）で、子49件の親（A=1）を偽で進め、まとめ5件を答えさせて親を再開する | まとめノードは状態に5件、親の `children` は49件のまま。親の再開の spec の入力はまとめの `result.md` 5件を `child_result` として含み、子の `result.md` を含まない。各まとめの `result.md` の `## まとめた結果` に組の子の `result.md` が順にすべて並ぶ。 |
| 5B-06 | 5B-05 を単発の一周の枝で行い、根の `answer` がまとめを含む枝の結果を根拠にする | 報告の `## 根拠` の行の本文は根の `note`、枝の結果へのリンクの文字列は枝の問い、添付へのリンクの文字列は添付の元ファイル名で、添付へ到達する（根→枝の判断→まとめの判断→子の結果→添付）。親の `summaries/` に `## 中間まとめ` があり、まとめの `summaries/` から各子の `result.md` を開ける。`tree.md` にまとめの行がある。目次を消しても同じバイト列で再生成できる。 |
| 5B-07 | 添付に49事例を1行ずつ書き、37番目だけ `例外:` で始まる行にする。単発の一周で、根の回2が枝の思考1件（入力は添付）を作り、枝が5回に分けて事例ごとの調査の葉49件を作る。偽は `scale.py` の台本（まとめ・枝・根は添付を読まない）で応答する | 次の鎖がすべて成り立つ：37番目の葉の `result.md` が第1段の4組目のまとめの入力にあり、そのまとめの判断の `answer` に例外の文、`evidence.source` に37番目の葉の `result.md`。枝の回6の入力にそのまとめの `result.md` があり、枝の判断の `answer` に例外の文、`evidence.source` にそのまとめの `result.md`。根の回3の判断の `answer` に例外の文、`evidence.source` に枝の `result.md`。報告の `## 回答` に例外の文があり、その根拠から添付へ到達する。37番目を他と同じ行にした添付では、どの段の `answer` にも `例外:` の文がない。 |
| 5B-08 | まとめの1件を偽で2回 `failed` にする。根の直下と枝の下のそれぞれで行う。根の直下では、親を `stalled` にする `advance.result_written` で止めて再実行もする | そのまとめは `failed`、親は `stalled`（`digest_failed`）で再開しない。根なら木が `stalled` で、`run` は終了1で報告を作らず、`single_cycle.status` は `active`（INV の異常終了）。停止後の再実行で親の `result.md` は同じバイト列で、`result_sha256` が一致する。 |
| 5B-09 | 5B-05 の途中で `advance.digests_planned` と、まとめのスライスの `advance.files_prepared`・`advance.prepared`・`advance.enqueued` で止め、再実行する | まとめノードは5件のまま、各まとめの回1・試行1のスライスは1件（スライスID＝ノードID）、各キーの `stored` は1行、孤立したディレクトリはない。 |
| 5B-10 | 一般の木（`submit --kind thought`、添付1件）で、深さ d ∈ {1, 3, 5}（根を含め、根から最も深い思考までの思考の数。d=1 は根自身）と枝数 b ∈ {1, 10, 49}（最も深い思考が10件ずつの回で作る調査の葉。各葉の入力は添付）の9通りを `advance_tree` と `Responder` の交互の呼出しで終端まで進める。根以外の思考は親から添付1件を入力に受け取る（全思考で A=1） | すべて木は `answered`。全スライスの入力は50件以下で、`state.json` に `inputs` と `input_bytes` があり、`input_bytes` は `submission.json` の `source_bytes` の合計。まとめは b=49 のときだけ最も深い思考の下に5件（2+1+49=52 のため）、b=1・10 では0件。d ≥ 3 では根の最後の回の入力件数は b によらず同じ。INV-1〜3・5・7。各思考の `summaries/` に `## 入力の大きさ` がある。 |
| 5B-11 | 単発の一周（添付38件）で、根の回2が枝の思考10件を作り、前調査と枝がすべて答える | 根の回3の再開の判定で、上位項目11件（前調査1件と枝10件、2+38+11=51）を第1段で2組（6・5件）にまとめる。まとめの終端後、根の回3の入力は brief、添付38件、回2の判断、まとめ2件（計42件）で、役割は根・まとめ（`root_summary`）の指示のまま。根の `answer` がまとめの結果を根拠にし、報告が指定形式の見出しで確定し、根拠から添付へ到達する。 |
| 5B-12 | 回帰 | 段階2〜4の既存テストと Sol の受入スイートが通る。変えてよい既存の期待値は次の2つだけ：(1) 3B-12 の「入力が50件を超える再開は `stalled`」は A ≥ 48 の場合だけを確かめるよう、Sol の 3B スイートの該当ケースを見直す（[既存の設計との関係](#既存の設計との関係)）。(2) 4B-08 の上限到達の辞書の完全一致（`tests/workflow/test_run.py` の `test_step_limit_and_resume`）に `waiting`・`gleaner`・`attention`・`errors` を加える。 |
| 5B-13 | (a) `answered` の子と `failed`・`stopped` の子が混ざった組をまとめる。(b) 段階4の記録で `stalled`（`input_limit`）になっている親（A ≤ 47）を含む状態で `advance` する | (a) まとめノードは `depends_on: []` で `abandoned` にならず、入力に全項目の `result.md` が並び、`## まとめた結果` に全項目が載る。通常の子の依存の検査（`tree_dependency_invalid`）と `abandon_blocked` の結果は変わらない。(b) その親は `stalled` のまま、`result.md` と状態は変わらず、まとめは作られない。 |

## 実モデルでの確認

自動受入は、例外の行が各段の入力に欠けずに届くこと（DeepAlpha の責任）を確かめる。モデルがまとめで例外を落とさないかは、実モデルでの評価で確かめる（[U13](#未解決事項)）。評価では 5B-07 と同じ形の固定資料を使い、Sol が報告の例外の記述と、まとめの `result.md` の「例外・反例」節を原資料と照合する。

## 未解決事項

次のユーザー判断には推奨案を適用して実装を進める（3A・3B・段階4と同じ運用で、ユーザーは推奨案で進めることを了承している。リーダーが節目の報告で示し、ユーザーが別案を選んだ場合は影響する単位を止めて本書を直す）。

| ID | 判断すべき点 | 選択肢 | 推奨と理由 |
| --- | --- | --- | --- |
| U1 | run で一時的な誤りが起きたとき | (a) 進展なしとして待ち、上限なら終了2 (b) 従来どおり終了1 (c) 連続 K 回で終了1 | (a)。通信の瞬断や成果物の書込み待ちで一周を止めない。待ちは N で有界で、上限の JSON に誤りが残る。 |
| U2 | Gleaner が返す未知の誤りコード | 恒久／一時的 | 恒久。未知の拒否を黙って繰り返さず、人が確かめる。Gleaner の誤り応答のコードはすべて恒久とし、一時的にしたいものが出たら本書の表に行を足す。 |
| U3 | 待機の期限 | (a) DeepAlpha 側の期限なし (b) スライスごとに Gleaner の期限を付ける (c) run 全体の時間上限 | (a)。要求仕様の「空き枠待ちの仕事はキューに保持」「一律の上限を設けない」に合う。期限切れの判断は Gleaner に置く。 |
| U4 | 孤立したスライスのファイル | (a) 残して無視 (b) 再実行で削除 (c) 先にIDを状態に予約して孤立を防ぐ | (a)。未登録なので害がなく、削除の失敗や誤削除の経路を増やさない。量が問題になれば段階7の保持期間で扱う。 |
| U5 | 停止の再現方法 | (a) 製品コードの名前付き停止点と環境変数 (b) テストで内部関数を差し替える（現状） (c) 停止点を引数で注入する | (a)。別プロセスで本物の異常終了を起こせ、点の一覧が設計と一対一になる。環境変数がなければ何もしない。 |
| U6 | OS・電源の停止 | (a) 範囲外（プロセス停止だけ） (b) すべての置換に fsync とディレクトリの fsync を加える | (a)。自動受入で再現できず、運用環境を決める段階7で扱う。現在も `state.json` は fsync 済み。 |
| U7 | 中間まとめの契機 | (a) 入力が50件を超えるときだけ (b) 子の結果が FANIN を超えたら常に (c) バイト数の閾値も使う | (a)。必要なときだけ思考1回分の利用枠を使う。大きさは記録して、実モデルの測定で (c) を検討する。 |
| U8 | 1つのまとめが読む結果の上限 FANIN | 10／48（入力上限まで） | 10。子の上限（1判断10件）とそろい、1ターンで例外を拾える量に抑える。 |
| U9 | まとめる範囲 | (a) 最下段の上位項目をすべて (b) 上限に収まる最小の件数だけ | (a)。結果ごとの扱いがそろい、同じ段の例外が同じ粒度で親に届く。(b) は利用枠が少ないが、親が生の結果とまとめを混ぜて読むことになる。 |
| U10 | まとめが失敗・停止したとき | (a) 親を `stalled`（`digest_failed`） (b) 組を分け直して再試行 (c) その組を省いて再開 | (a)。黙って入力を削らない（3B U7 と同じ）。再試行1回は 3B のまま行われる。 |
| U11 | 中間まとめの表現 | (a) DeepAlpha が作る思考ノード（`answer` のみ、v1 のまま） (b) 新しい種類 `digest`（spec v2） (c) 親の思考を入力を分けて複数回動かす | (a)。契約の版を上げず、判断記録・再試行・根拠の到達判定を既存の仕組みで使える。 |
| U12 | 単発の一周の添付上限38件 | 据え置き／47件に上げる | 据え置き。段階4の受入を変えず、上げるかは段階6の実資料の量で決める。 |
| U13 | 例外を残せるかの実モデル評価 | (a) 段階6の実例評価に含める (b) 段階5で専用の固定資料を作って実行する | (a)。利用枠の消費を段階6の評価にまとめ、自動受入で DeepAlpha 側の受け渡しを先に保証する。 |
| U14 | 運用者の対応が要る Gleaner の状態の知らせ方 | (a) `run` の上限到達の JSON と標準エラー出力の `Attention:` 行 (b) (a) に加えて `context.md` に載せる (c) 通知を送る | (a)。追加の外部呼出しなしで段階4の事象の原因が分かる。`context.md` は同じ状態から同じバイト列という規則を保つため載せない。通知は段階7で決める。 |
