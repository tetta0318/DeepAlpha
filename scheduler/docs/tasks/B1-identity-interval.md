# B1　本人確認の間隔（R10）

- 仕様：[05-refactoring.md](../05-refactoring.md) の R10、RF.11
- 前提：S1（安全要件の設計書で、本人確認の要件が確定していること）

## 読むもの

- `src/gleaner/codex/quota.py` の `CodexQuotaReader`（`__init__` と `read`）と `check_identity`
- `src/gleaner/interfaces.py` の `QuotaReader` の Protocol
- `src/gleaner/sim/` の模擬の利用枠リーダー（`rg -n "def read\(" src/gleaner/sim`）
- `src/gleaner/core/worker.py` で利用枠を読んでいる箇所（`rg -n "_read_quota|\.read\(" src/gleaner/core/worker.py`）
- `src/gleaner/ops/config.py` の `provider` の項目の検証
- `src/gleaner/ops/wiring.py` の `CodexQuotaReader` の組み立て

## 仕様の詳細

### 読み取りの入口

`QuotaReader.read` にキーワード引数を 1 つ追加する。

```python
def read(self, scope_id: str, mapping_revision: str, *, require_identity: bool = False) -> QuotaReadResult
```

`CodexQuotaReader` は、最後に本人確認が成功した時刻 `_identity_checked_at`（時計は注入済みの `clock` を使う）を持つ。`account/read` を呼ぶのは、次のどれかに当たるときだけにする。

1. `require_identity=True` のとき
2. `_identity_checked_at` が None のとき（起動直後、または `reset_identity()` の後）
3. `now - _identity_checked_at >= identity_check_interval_s` のとき

それ以外は `account/read` を省き、`account/rateLimits/read` だけを呼ぶ。

- 本人確認が失敗したら（`IDENTITY_CHANGED` などの `QuotaReadFailure`）、`_identity_checked_at` を None に戻し、失敗をそのまま返す（従来と同じ結果）。
- `reset_identity()` を公開する。`ops/wiring.py` は、App Server を起動するたび（起動し直しも含む）にこれを呼ぶ。起動の箇所は `rg -n "spawn_app_server|restart" src/gleaner/ops src/gleaner/codex` で探す。
- `identity_check_interval_s` は `CodexQuotaReader.__init__` のキーワード引数にする。既定は 900。0 なら毎回確認する（従来の動作）。

### ワーカー

- 送信の直前の再確認（`revalidate` の段階）で読む利用枠では、`require_identity=True` を渡す。送信の直前の読み取りが複数ある場合は、送信にいちばん近いもの 1 回だけでよい。
- 実行中の監視と精算の読み取りは、既定（`False`）のままにする。
- ワーカーの読み取りは `_read_quota()` に集まっているので、引数を通す。

### 模擬

`sim` の模擬リーダーも同じ引数を受け付け、`require_identity` が真だった回数を数える属性 `identity_required_count` を持つ。

### 設定

インスタンス設定の `provider` に `identity_check_interval_s` を追加する。0 以上の数で、既定は 900。不正な値は `invalid_config`。`status` の `policy.window_settings` には載せない（時間帯の設定ではないため）。代わりに `provider.identity_check_interval_s` として表示する。

## テスト

`tests/codex/test_identity_interval.py` を新しく作る。偽の App Server（`tests/support/` の既存のもの）を使い、`account/read` の回数を数えて次を確かめる。

1. 起動直後の最初の `read` で 1 回呼ばれる
2. 15 秒ごとに 240 回読む（1 時間ぶん。模擬の時計で進める）と、`account/read` は起動直後の 1 回と、900、1800、2700 秒の 3 回で、合計 4 回
3. `require_identity=True` なら、直前に確認していても必ず呼ばれる
4. 間隔の途中で本人が変わった場合、次の確認時（900 秒の時点）に `IDENTITY_CHANGED` を返す。それより前の読み取りは成功する
5. `reset_identity()` の後の最初の `read` で呼ばれる
6. `identity_check_interval_s=0` なら毎回呼ばれる
7. 本人確認に失敗した次の `read` では、間隔に関係なく再び確認する

`tests/core/` のワーカーのテストに 2 件を追加する。

8. 送信の直前の読み取りで `require_identity=True` が渡される（模擬リーダーの `identity_required_count` が送信 1 回につき 1 増える）
9. RF.11：模擬の 1 時間のターンで、`account/read` の合計が 5 回以下になる（起動、送信の直前、監視の 3 回）

**既存テストの扱い：** 読み取りのたびに `account/read` が呼ばれることを前提にしたテストは、そのテストの組み立てで `identity_check_interval_s=0` を指定する。期待値は変えない。

## 完了条件

- 上の 9 件と全体のテストが通る
- `OPERATIONS.md` の設定の表に `provider.identity_check_interval_s` を追加し、「実行中のアカウントの切り替えに気づくのが最大 15 分遅れる。送信の直前には必ず確認する」と書く
