# B3　索引と SQL 集計（R13、スキーマ移行 v5）

- 仕様：[05-refactoring.md](../05-refactoring.md) の R13、RF.14
- 前提：B2
- 性質：結果は変えず、速さとメモリだけを改善する

## 読むもの

- `src/gleaner/core/store.py` の `MIGRATIONS` と、最後の移行（`_V4`）の定義
- `src/gleaner/core/taskqueue.py` の `candidates` と、`scope_id` で絞る SELECT（`rg -n "FROM task WHERE scope_id" src/gleaner`）
- `src/gleaner/ops/metrics.py` の `latest_observation`、`latest_valid_observation`、`compute_metrics`
- `src/gleaner/ops/cli/status.py` のうち、タスク一覧を作る部分（`rg -n "FROM task ORDER BY" src/gleaner/ops`）

## 仕様の詳細

### 移行 v5

`store.py` に `_V5` を追加し、`MIGRATIONS` の末尾に `(5, _V5)` を加える。追加するのは索引だけで、データは変えない。

```sql
CREATE INDEX task_scope_state ON task(scope_id, state);
CREATE INDEX observation_scope_received ON observation(scope_id, received_at);
CREATE INDEX decision_scope_at ON decision(scope_id, at);
CREATE INDEX attempt_task ON attempt(task_id);
```

### 問い合わせの変更

- `metrics.latest_observation` と `latest_valid_observation`：`WHERE scope_id=?` を加えて範囲で絞る。範囲 ID は呼び出し側がすでに持っているので、引数で渡す。DB に範囲が 1 つしかない現状では、結果は同じ。
- `compute_metrics(since=...)`：試行と判断記録を全件読んでから Python で絞るのをやめ、SQL で絞る。
  - 試行：`WHERE claimed_at >= ?`
  - 判断記録：`WHERE scope_id=? AND at >= ? ORDER BY id`
  - `since` がない場合の結果も、従来と同じにする。
- `status` のタスク一覧：`--all` がない場合は、SQL で終了状態を除く。終了状態の一覧は `taskqueue` の既存の定数を使う。表示の順序（`created_at, task_id`）と件数は従来と同じにする。

ほかの問い合わせは変えない。`EXPLAIN QUERY PLAN` で確かめる対象は、上の 3 種類と `candidates` だけ。

## テスト

`tests/core/test_store_migration_v5.py` を新しく作る。

1. v4 の DB（既存のテストの組み立てで作る）を開くと、v5 に上がり、4 つの索引ができる。データの行数と内容は変わらない
2. `candidates` の SELECT の `EXPLAIN QUERY PLAN` が、`task_scope_state` を使う（`SCAN task` が出ない）
3. `latest_observation` の問い合わせが `observation_scope_received` を使う

`tests/ops/test_metrics_sql.py` を新しく作る。

4. 同じ DB に対して、変更前の集計方法（テストの中に、全件を読んでから Python で絞る参照実装を置く）と `compute_metrics` の結果が、`since` があってもなくても完全に一致する。判断記録 200 行、試行 20 件、`since` は途中の時刻で確かめる
5. `status` の一覧が、`--all` の有無で従来と同じ件数・順序になる

RF.14 の性能テストを書く。`@pytest.mark.slow` を付け、既定では実行しない。`pyproject.toml` の `addopts` に `-m "not slow"` を加え、マーカーを登録する。

6. タスク 10,000 件・判断記録 100,000 行の DB を作り、`candidates` と `compute_metrics` の時間を、索引を削除した同じ DB と比べる。索引ありの方が速いこと、結果が同じことを確かめる。実行方法は `pytest -m slow tests/core/test_perf_indexes.py`。時間は引き継ぎに書く

## 完了条件

- 1〜5 と全体のテストが通る。6 を 1 回実行し、結果を引き継ぎに書く
- `ARCHITECTURE.md` の DB の節に、索引の一覧を追加する
