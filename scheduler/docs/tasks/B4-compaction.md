# B4　判断記録の圧縮と保存期間（R12、スキーマ移行 v6）

- 仕様：[05-refactoring.md](../05-refactoring.md) の R12、RF.13
- 前提：B3（移行 v5 がマージ済み）

## 読むもの

- `src/gleaner/core/store.py` の `record_decision`、`MIGRATIONS`、`decision` と `observation` の CREATE 文
- `src/gleaner/ops/metrics.py` の `decision_spans` と `_load`
- `src/gleaner/ops/cli/` のコマンドの登録部分（新しいコマンドを足すため。`rg -n "add_parser" src/gleaner/ops/cli`）
- 観測を参照している箇所：`rg -n "observation_id" src/gleaner`

## 仕様の詳細

### 移行 v6

`_V6` を追加する。

```sql
ALTER TABLE decision ADD COLUMN repeat_count INTEGER NOT NULL DEFAULT 1;
ALTER TABLE decision ADD COLUMN last_at TEXT;  -- NULL は at と同じ（圧縮されていない行）
```

既存の行は、`repeat_count = 1`、`last_at = NULL` のままでよい。

### 圧縮（`record_decision`）

同じトランザクションの中で、その範囲の最後の行を読む：`SELECT * FROM decision WHERE scope_id=? ORDER BY id DESC LIMIT 1`。次の条件をすべて満たすときは、新しい行を作らずに、その行を更新する。

1. 次の項目がすべて等しい：`policy_revision`、`action`、`reasons_json`、`task_id`、`slice_name`、`detail_json`。`detail_json` は、キーを並べ替えて直列化したもの同士で比べる。
2. 最後の行の `next_check_at` が NULL である、または `now <= next_check_at` である。予定どおりか、それより早い評価であること。停止をはさんで予定より遅れた評価は、新しい行にする。

更新する内容は次のとおり。

- `repeat_count = repeat_count + 1`
- `last_at = now`
- `next_check_at` を新しい判断の値にする
- `observation_id` を新しい判断の値にする

条件 2 があるので、計測（`decision_spans`）の結果は、圧縮しない場合と完全に一致する。圧縮した行の区間 `[at, last_at]` は、評価が途切れずに続いた区間で、従来の計算でもすべて同じ分類に数えられていた。

- `Store` に `compact_decisions: bool = True` を持たせる。`False` は従来どおり毎回行を作る。テストの比較のためだけに使う。
- `status` の最後の判断の表示（`ORDER BY id DESC LIMIT 1`）には、`repeat_count` と `last_at` を加える。`--json` では、`decision` のオブジェクトにこの 2 つのキーを足す。既存のキーは変えない。

### 計測

`decision_spans` は従来のまま変えない。上の条件 2 により結果が一致するため。結果が一致することは、テスト 3 で確かめる。

### 保存期間の削除（`gleaner maintenance prune`）

新しいコマンドとして `ops/cli/maintenance.py` を作る。

```text
gleaner maintenance prune [--older-than-days N] [--dry-run]
```

`N` の既定は 90 で、1 以上の整数。期限は `now − N 日` とする。1 つのトランザクションの中で、次を行う。

**判断記録：** `COALESCE(last_at, at) < 期限` の行を削除する。ただし、範囲ごとに最新の 1 行は残す（`status` の表示のため）。

**観測：** `received_at < 期限` の行を削除する。ただし、次のどれかから参照されている観測は残す。

- `attempt.admission_observation_id`
- `attempt.baseline_observation_id`
- `ledger.evidence_json` の `$.baseline_observation_id` と `$.post_observation_id`（`json_extract` を使う）
- 残る `decision.observation_id`
- 範囲ごとに最新の観測 1 件（`status` と `latest_observation` のため）
- 上の `rg -n observation_id src/gleaner` で見つかった、そのほかの参照。見つけた参照は、すべて除外の条件に加え、引き継ぎに一覧を書く

**記録：** `operator_event` に次を記録する。

- 操作名：`maintenance_prune`
- 操作者：`operator`
- 根拠：期限と、削除した件数（`decisions`、`observations`）

**`--dry-run`：** 削除せずに件数だけを返す。

**出力：** `--json` の出力は `{"cutoff": ..., "dry_run": bool, "deleted": {"decisions": n, "observations": m}}` とする。

**ワーカーとの関係：** ワーカーの実行中でも動かしてよい。WAL とトランザクションで守られており、削除するのは参照されていない古い行だけなので、ロックは取らない。`VACUUM` はしない。ファイルの大きさを縮める必要が出たら、別の票にする。

`OPERATIONS.md` に、月 1 回の実行を勧める 1 節を加える。

## テスト

`tests/core/test_decision_compaction.py` を新しく作る。

1. 同じ判断を 100 回、予定の時刻どおりに記録すると、行は 1 行。`repeat_count` は 100、`last_at` は最後の時刻
2. 理由コードが変わったら新しい行、同じ理由でも `task_id` が変わったら新しい行、`detail` の中身が変わったら新しい行
3. 計測の一致：同じ判断の列（待機の連続、送信、待機、予定より遅れた評価を含む 300 件）を、`compact_decisions=True` の DB と `False` の DB に記録し、`compute_metrics` の結果が完全に一致する。`since` を途中に置いた場合も一致する
4. 予定より遅れた評価（`now > next_check_at`）は、同じ内容でも新しい行になる
5. 移行：v5 の DB が v6 に上がり、既存の判断の行は `repeat_count = 1` になる

`tests/ops/test_maintenance_prune.py` を新しく作る。

6. 100 日前と 10 日前の判断と観測を用意し、`prune` を実行する。100 日前のものだけが消え、件数が出力と `operator_event` に一致する
7. 100 日前の観測でも、試行の基準値、台帳の根拠（`post_observation_id`）、残る判断から参照されているものは残る
8. 範囲ごとの最新の判断と観測は、古くても残る
9. `--dry-run` は何も消さず、件数は 6 と同じ
10. `--older-than-days 0` は使い方の誤りとして終了コード 2 になり、何も消さない

## 完了条件

- 上の 10 件と全体のテストが通る
- RF.13：待機が続く模擬のシナリオ（`run` を 1 時間ぶん、模擬の時計で進める）で、判断記録の行数が増えない。理由が変わるたびに 1 行だけ増える
- `ARCHITECTURE.md` の DB の節と CLI のコマンド一覧を更新する
