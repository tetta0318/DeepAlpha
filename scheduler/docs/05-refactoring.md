# 第5段階　構成の整理（リファクタリング）

状態：提案。Phase 4 のマージ後に着手する。

Phase 0〜4 で機能はそろったが、実装を段階ごとに足したため、責務の境界がファイル構成に表れていない。この段階では**動作を一切変えずに**構成を整理し、次の変更を安全かつ小さく行えるようにする。

## 目的と対象外

目的は次の 4 点。

- 責務ごとにパッケージを分け、依存の向きを一方向に固定する
- 同じ組み立て処理（配線）を 1 か所にまとめる
- Codex とのやりとりと枠期間（epoch）の識別を型で表し、文字列や dict の取り違えを防ぐ
- テストを部品ごとに並べ、何を検証しているかを名前で分かるようにする

対象外は次のとおり。変更が必要になった場合は、この段階では行わず、別の設計判断として扱う。

- 開始判定、精算、復旧などの判断結果
- SQLite のスキーマと保存形式。既存のデータベースはそのまま開けること
- CLI のコマンド、引数、`--json` の出力形式、理由コード
- `contract/status.json` の形式と、契約ゲートの条件
- 外部依存の追加（実行時の依存はゼロのまま。型検査ツールは開発時のみ）

## 現状の課題

| # | 課題 | 具体例 |
| --- | --- | --- |
| 1 | パッケージが平らで、層が見えない | 判定・キュー・精算・Codex 連携・ワークロード・運用ツールが `allowance_scheduler/` 直下に約 20 ファイル並ぶ |
| 2 | テスト用の偽物が本体に混在 | `testing.py` の `FakeQuotaReader` などが、本番コードと同じ階層にある。一方で CLI の模擬実行（`--fake-provider`）でも使うため、単純に削除できない |
| 3 | 配線の重複 | 監視付き実行の `live.py` と Phase 4 の CLI が、それぞれ Worker・Executor・Reader・ワークロード登録を組み立てる |
| 4 | `policy.py` が 4 役を兼ねる | 設定の検証、開始判定（`decide`）、送信直前の再確認（`revalidate_claim`）、実行中の監視（`monitor`）が約 780 行に同居する |
| 5 | 枠期間の識別が文字列 | `"codex|10080|1797092109"` を `same_epoch()` で分解して比べる。形式を間違えても実行時まで気づけない |
| 6 | Codex 応答を dict のまま扱う | `codex_quota.py` と `codex_executor.py` が応答の dict を直接たどる。キー名の誤りをテストでしか検出できない |
| 7 | テスト名が段階番号 | `test_phase2_worker.py`、`phase2_env.py` などで、検証対象が名前から分からない |
| 8 | 非公開名の相互参照 | 過去に `worker.py` が `policy._monitor_obs_valid` を直接読んでいた（現在は別名で回避） |

## 目標構成

```text
scheduler/
├── src/allowance_scheduler/
│   ├── interfaces.py          # 部品間の契約（型と Protocol）。どこからでも参照可
│   ├── core/                  # 判断と永続化。Codex もワークロードも知らない
│   │   ├── policy/
│   │   │   ├── config.py      # PolicyConfig、プロファイル、検証
│   │   │   ├── calendar.py    # 地域の日付、許可曜日、次の日付境界
│   │   │   ├── admission.py   # decide、revalidate_claim、ランキング、余地計算
│   │   │   ├── monitor.py     # 実行中の監視
│   │   │   └── __init__.py    # 公開 API の再輸出
│   │   ├── epoch.py           # EpochId（後述）
│   │   ├── store.py
│   │   ├── lock.py
│   │   ├── taskqueue.py
│   │   ├── lifecycle.py
│   │   ├── settlement.py
│   │   └── worker.py
│   ├── codex/                 # Codex App Server との境界
│   │   ├── protocol.py        # 応答・通知の dataclass と、dict からの変換（R6）
│   │   ├── appserver.py
│   │   ├── quota.py           # 旧 codex_quota.py
│   │   ├── executor.py        # 旧 codex_executor.py
│   │   ├── contract.py
│   │   └── sanitize.py
│   ├── workloads/
│   │   ├── registry.py        # 旧 workloads.py（プロファイル、検証、提出の解析、成果物）
│   │   ├── document_synthesis.py
│   │   └── deepalpha_dev.py   # 旧 workload_impls.py を 2 つに分割
│   ├── sim/                   # 模擬の利用枠と実行器。CLI の --fake-provider とテストが使う
│   │   └── fakes.py           # 旧 testing.py
│   └── ops/                   # 運用の入口
│       ├── wiring.py          # 設定から Worker 一式を組み立てる唯一の場所（R3）
│       ├── config.py          # インスタンス設定（Phase 4）
│       ├── cli.py             # `scheduler` コマンド（Phase 4）
│       ├── live.py            # 監視付き実行。wiring を使う薄い入口
│       ├── probe.py
│       └── metrics.py         # 利用状況の計測（Phase 4）
└── tests/
    ├── support/               # 共通の試験台（旧 phase2_env.py、transcript.py、fake_appserver.py）
    ├── core/
    ├── codex/
    ├── workloads/
    ├── ops/
    └── fixtures/codex/        # 変更なし
```

Phase 4 で追加されるファイル名が上と異なる場合は、役割に合わせて `ops/` に置く。

### 依存の向き

```text
ops  →  workloads, codex, sim, core  →  interfaces
workloads → core（TaskRequest などの型のみ）, interfaces
codex → interfaces
sim → interfaces
core → interfaces
```

- `core` は `codex`、`workloads`、`sim`、`ops` を参照しない
- `codex` と `workloads` は互いに参照しない
- 他モジュールの `_` で始まる名前は参照しない

この規則は、import 文を解析するテストで機械的に確認する（受入条件 RF.3）。

## 変更内容

### R1　パッケージの分割

目標構成のとおりに移動する。旧モジュール名の互換層は作らない（外部の利用者がまだいないため）。移動は `git mv` で行い、履歴を追えるようにする。

### R2　模擬部品を `sim/` に分ける

`testing.py` を `sim/fakes.py` に移す。CLI の模擬実行とテストの両方が使う部品として明示する。`sim` を使う出力には、これまでどおり模擬であることを表示する。本番の配線（`ops/wiring.py` の実運用経路）は `sim` を import しない。

### R3　配線を 1 か所にまとめる

`ops/wiring.py` に、設定から次を組み立てる関数を置く。`live.py` と `cli.py` は、この関数だけを使う。

- `Store`、`PolicyConfig`、`SettlementConfig`、`WorkerConfig`
- 実運用：`AppServerClient`（`GuardedClient` 経由）、`CodexQuotaReader`、`CodexExecutor`、契約ゲート
- 模擬：`sim` の Reader と Executor
- ワークロード登録

契約ゲートの判定は `codex/contract.py` と `codex/executor.check_live_gate` に残し、配線側では呼ぶだけにする。

### R4　`policy.py` の分割

`config.py`、`calendar.py`、`admission.py`、`monitor.py` に分ける。`core/policy/__init__.py` は、現在の公開名（`PolicyConfig`、`decide`、`revalidate_claim`、`monitor`、`Decision`、`Reason` など）をそのまま再輸出する。`monitor_observation_valid` は `monitor.py` の公開関数にし、旧名 `_monitor_obs_valid` は削除する。

### R5　枠期間の識別を型にする

`core/epoch.py` に次を定義する。

```python
@dataclass(frozen=True)
class EpochId:
    limit_id: str
    duration_mins: int
    resets_at: int          # epoch 秒

    def same_as(self, other: "EpochId | None", tolerance_s: int = 120) -> bool: ...
    def encode(self) -> str: ...            # "codex|10080|1797092109"
    @classmethod
    def decode(cls, text: str) -> "EpochId": ...
```

- `WindowReading.epoch_id` の型を `EpochId | None` にする
- 保存形式は現在の文字列のまま。読み書きの境界でのみ `encode` と `decode` を使う。既存のデータベースはそのまま読める
- 模擬部品も `EpochId` を作る。現在の `"weekly|w1|..."` のような独自形式はやめる
- 許容幅 120 秒は、実機で確認したリセット時刻の 1 秒のずれに基づく現行値を維持する

### R6　Codex 応答の型付け

`codex/protocol.py` に、使っている応答と通知だけの dataclass を置く。

- 対象：`account/read`、`account/rateLimits/read`、`thread/start`、`thread/resume`、`thread/read`、`thread/turns/list`、`turn/start`、`turn/started`、`turn/completed`、エラー応答
- 変換関数は、未知のキーを無視し、必須キーの欠落や型違いを型付きの失敗として返す
- 判定の規則（バケットの選び方、時間幅による枠の対応付けなど）は変えない。dict をたどる処理を `protocol.py` に集め、`quota.py` と `executor.py` は dataclass だけを扱う

### R7　テストの再配置

段階番号ではなく、検証対象の部品で名前を付ける。

| 現在 | 移動先 |
| --- | --- |
| `test_policy.py`、`test_policy_verification.py` | `tests/core/test_admission.py`、`test_monitor.py`、`test_calendar.py` などに分割 |
| `test_phase2_queue.py` | `tests/core/test_taskqueue.py`、`test_store.py` |
| `test_phase2_worker.py`、`test_phase2_settlement_polling.py`、`test_phase2_verification.py` | `tests/core/test_worker_*.py`、`test_settlement.py` |
| `test_epoch_identity.py` | `tests/core/test_epoch.py`、`test_settlement.py` |
| `test_appserver.py`、`test_codex_quota*.py`、`test_contract.py`、`test_phase3_codex.py`、`test_phase3_live.py` | `tests/codex/` 以下 |
| `test_phase3_workloads.py` | `tests/workloads/` 以下 |
| `test_phase3_e2e.py` と Phase 4 の端から端までの試験 | `tests/ops/` 以下 |
| `phase2_env.py`、`transcript.py`、`fake_appserver.py` | `tests/support/` |

テストの中身（入力と期待値）は変えない。変えてよいのは import 文、パス、補助関数の名前だけとする。独立検証として追加したテスト（`*_verification.py` 由来のもの）は、どのファイルに移しても、検証用であることを docstring に残す。

### R8　型検査の導入（開発時のみ）

`pyproject.toml` の開発用依存に `mypy` を加える。`core/`、`codex/`、`interfaces.py` に対して通常モードの検査を通す。実行時の依存は増やさない。

## 進め方

1. Luna（実装担当）が R1〜R8 を作業ブランチで実施する。途中でテストが落ちた状態のままコミットしない
2. Sol（検証担当）が、変更前の main と変更後の候補で、全テストに加えて次を比較する
   - 同じ模擬シナリオでの `scheduler status --json` の出力
   - 既存の SQLite ファイルを変更後のコードで開けること
   - 移植性チェック（`scheduler/` だけを別の場所にコピーして動かす）
3. 設計担当がレビューし、承認後に main へ 1 コミットでマージする

## 受入条件

- **RF.1** 移動・改名した後も全テストが通る。テストの入力と期待値に差分がない（import、パス、補助関数名の差分のみ）
- **RF.2** 変更前に作成したデータベースを変更後のコードで開け、`status` と `run --dry-run` の結果が変更前と一致する。CLI の `--help` と `--json` の出力形式も一致する
- **RF.3** import 解析のテストで依存の向きを確認する。違反はゼロ。モジュールをまたいだ `_` 始まりの名前の参照もゼロ
- **RF.4** 実運用の配線は `ops/wiring.py` の 1 か所だけにある。`live.py` と `cli.py` は Worker・Executor・Reader を直接生成しない
- **RF.5** `EpochId` に関する単体テストがある。120 秒以内のずれを同一とみなし、時間幅や枠 ID が違えば別とみなすこと、保存形式で往復できることを確認する
- **RF.6** `codex/` の `quota.py` と `executor.py` が、App Server の応答 dict を直接たどらない（`protocol.py` 経由のみ）
- **RF.7** `mypy` で `core/`、`codex/`、`interfaces.py` のエラーがゼロ
- **RF.8** 1 モジュールの目安を 500 行以下とする。超える場合は理由をレビューに記録する
- **RF.9** 移植性チェック（P4.3）が変更後も通る

## リスクと対策

| リスク | 対策 |
| --- | --- |
| 移動に紛れて動作が変わる | テストの期待値を変えない規則（RF.1）と、変更前後の出力比較（RF.2）で検出する |
| `EpochId` 化で既存データが読めなくなる | 保存形式を文字列のまま維持し、変更前のデータベースで確認する（RF.2） |
| Phase 4 との衝突 | Phase 4 のマージ後に着手する |
| 差分が大きくレビューしにくい | `git mv` で移動を記録し、移動と中身の変更を区別して見られるようにする。レビューでは R1〜R8 の項目ごとに確認する |
