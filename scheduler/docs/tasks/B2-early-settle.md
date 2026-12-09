# B2　精算の早期確定（R11）

- 仕様：[05-refactoring.md](../05-refactoring.md) の R11、RF.12
- 前提：B1

## 読むもの

- `src/gleaner/core/settlement.py` の `SettlementConfig`（`__post_init__` まで）
- `src/gleaner/core/worker.py` の精算のループ（`rg -n "early_settle_stable_reads" src/gleaner/core/worker.py` の前後 50 行）
- `src/gleaner/ops/config.py` の `settlement_from_json`
- `src/gleaner/ops/estimates.py` の `estimates_report`
- `tests/core/` の精算のテストのうち、`early_settle_stable_reads` を使っているもの（`rg -ln early_settle tests`）

## 仕様の詳細

### 設定

`SettlementConfig` を次のように変える。

- `early_settle_stable_reads` の既定を `None` から `2` に変える
- `early_settle_min_wait_s: float = 15.0` を追加する。0 以上で、`deadline_s` 以下であること。違反したら `ValueError`

インスタンス設定の `settlement` に、`early_settle_stable_reads`（正の整数、または `null` で無効）と `early_settle_min_wait_s` を追加する。

### 精算のループ（ワーカー）

既存のループで、連続回数 `stable` を数える条件に、次の 1 つだけを加える。

- 読み取りの `requested_at` が `terminal_at + early_settle_min_wait_s` より前なら、`stable` を数えない。`stable = 0`、`last_delta = None` のままにする。ただし `best`（最大の増加量）の更新は従来どおり行う

そのほかの規則は変えない。

- 確定するのは、正の増加量（精度上限の 100 bp を含む）が同じ値で連続したときだけ
- どの枠も動かない場合は、期限まで待つ
- 計上額は、それまでの最大値 `best`

早期に確定したときは、台帳の根拠（`evidence`）に次を加える。

- `"early_settled": true`
- `"stable_reads": <連続回数>`
- `"settled_after_s": <確定に使った読み取りの requested_at − terminal_at（秒、小数 1 桁）>`

期限まで待って確定したときは `"early_settled": false` を加える。

### 遅れて反映された使用量の集計

`estimates_report` の戻り値に `late_reflection` を追加する。集計の範囲は、`window_key` の枠についての、早期に確定した試行。

- `early_settled_count`：早期に確定した試行の数
- `checked_count`：次の試行と比べられた数
- `late_reflection_bp_total`：遅れて反映された量の合計
- `late_reflection_max_bp`：遅れて反映された量の最大
- `note`：「次の試行の基準値との差。手動での同時利用も含むため上限の目安」

1 件の計算：

1. 早期に確定した試行 A について、台帳の根拠の `post_observation_id` の観測 P を読む。
2. 同じ範囲で、A の次に要求された試行 B の `baseline_observation_id` の観測 Q を読む。B がない場合は数えない。
3. P と Q の該当する枠が同じ枠期間（`EpochId.same_as`）なら、`max(0, Q.used_bp − P.used_bp)` を A の遅れて反映された量とする。
4. 枠期間が違う、または観測がない場合は数えない。

`estimates_report` の引数に、台帳と観測を読むための `store` を加える。呼び出し側は `rg -n "estimates_report\(" src` で探して直す。`estimates report` の人向けの表示に、1 行で「早期確定 N 件、遅れて反映 合計 X bp（最大 Y bp）」を出す。

## テスト

`tests/core/test_early_settle.py` を新しく作る。模擬の利用枠で、ターン終了を 0 秒、読み取り間隔を 5 秒、期限を 60 秒とする。

1. 10 秒で週間枠が +200 になり、その後も同じ値が続く場合、15 秒と 20 秒の読み取りで連続 2 回となり、20 秒で 200 bp に確定する。根拠は `early_settled: true`、`stable_reads: 2`、`settled_after_s: 20.0`
2. 5 秒と 10 秒で +200 でも、15 秒未満は数えないので、確定は 20 秒になる（1 と同じ結果）
3. 15 秒で +100、20 秒で +200、25 秒で +200 の場合、25 秒で 200 に確定する
4. 15 秒と 20 秒で +100 になり 20 秒で 100 に確定した後に、30 秒で +300 に増える場合、計上は 100 のまま。後で反映された 200 は、次の試行の基準値との比較で `late_reflection` に出る（7 で確かめる）
5. 精度上限：週間枠は 0 のまま、短期枠が 15 秒と 20 秒で増えている場合、20 秒で 100 bp に確定し、理由は `zero_delta_precision_bound`
6. どの枠も動かない場合、60 秒の期限まで読み続け、従来どおり判定不能（`ambiguous_zero_delta`）。`early_settled` は付かない
7. `estimates_report` の `late_reflection`：早期に確定した試行 A（P の週間枠が 3000 bp）の次の試行 B の基準値 Q が 3200 bp なら 200。B の Q が別の枠期間なら数えない。B がなければ数えない
8. 設定：`early_settle_min_wait_s` に負の値、または `deadline_s` を超える値を与えると `ValueError`。インスタンス設定では `invalid_config`。`early_settle_stable_reads: null` なら従来どおり期限まで待つ

**既存テストの扱い：** 期限まで読み続けることを前提にした精算のテスト（読み取り回数や、期限の時点の値を確かめるもの）は、そのテストの `SettlementConfig` に `early_settle_stable_reads=None` を指定する。期待値は変えない。何件に指定したかを引き継ぎに書く。

## 完了条件

- 上の 8 件と全体のテストが通る
- RF.12：模擬の端から端までのテストで、反映済みのシナリオの精算が、ターン終了後 15〜25 秒で確定する
- `OPERATIONS.md` の設定の表に 2 項目を追加し、「早期確定のため、遅れて反映された使用量を取りこぼすことがある。`estimates report` の `late_reflection` で確かめる」と書く
