# 第5段階　構成の整理（リファクタリング）

状態：提案。Phase 4 と「時間帯の制約」（01-quota-policy.md）のマージ後に着手する。

この段階は 3 部に分ける。A 部（R1〜R9）は動作を変えない構成の整理、C 部（R14〜R17）は独立したリポジトリ Gleaner への分離と改名、B 部（R10〜R13）は実行時の無駄を減らす変更で、動作が変わる。順序は A 部、C 部、B 部とし、B 部は Gleaner のリポジトリで行う。

Phase 0〜4 で機能はそろったが、実装を段階ごとに足したため、責務の境界がファイル構成に表れていない。この段階では**動作を一切変えずに**構成を整理し、次の変更を安全かつ小さく行えるようにする。

## 目的と対象外

目的は次の 4 点。

- 責務ごとにパッケージを分け、依存の向きを一方向に固定する
- 同じ組み立て処理（配線）を 1 か所にまとめる
- Codex とのやりとりと枠期間（epoch）の識別を型で表し、文字列や dict の取り違えを防ぐ
- テストを部品ごとに並べ、何を検証しているかを名前で分かるようにする

A 部の対象外は次のとおり。変更が必要になった場合は、A 部では行わず、別の設計判断として扱う。B 部で意図して変える点は、B 部の各項目に明記する。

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
│   ├── codex/                 # Codex App Server との境界（runtime.py に起動・版・スキーマ確認、R9）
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
│       ├── cli/               # `scheduler` コマンド。コマンドごとのモジュール（R9）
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

## A 部　構成の整理（動作は変えない）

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

### R9　重複の削減（動作は変えない）

| 重複 | 対応 |
| --- | --- |
| Codex の起動、`codex --version`、スキーマ生成とダイジェスト計算が `probe.py`、`live.py`、`instance.py`、`cli.py` に分散 | `codex/runtime.py` に `spawn_app_server()`、`binary_version()`、`schema_digest()` を置き、全員がそれを使う |
| 模擬の利用枠・実行器が `testing.py` と `simulation.py` に二重にある | `sim/` に一本化する。CLI の模擬実行は `sim` の部品に永続化（`sim_state.json`）を足す形にする |
| `cli.py` が 900 行を超える | `ops/cli/` にコマンドごとのモジュール（`enqueue.py`、`status.py`、`run.py`、`control.py`、`reconcile.py`、`estimates.py`）と共通の出力処理（`output.py`）を置く |
| 観測の妥当性チェックが開始判定用（`_check_observation`）と監視用（`monitor_observation_valid`）に二重にある | 共通の検証関数を 1 つ作り、用途ごとの違い（監視では週間枠の枠期間が必須など）は引数で表す |
| 入口が 3 つある：`scheduler`（CLI）、`python -m allowance_scheduler.live`、`python -m allowance_scheduler.probe`。`live.py` は設定ファイルと同じ内容を 20 個以上の引数で持つ | `scheduler live …`（監視付き実行）と `scheduler probe …` を CLI のサブコマンドにし、設定はインスタンス設定から読む。`live.py` と `probe.py` は `ops/cli/` に吸収する。監視付き実行だけの指定（`--supervised-run`、`--confirm-live`、`--max-turns`）は残す |
| 試験台が `phase2_env.py` と `phase4_env.py` に分かれ、設定の組み立てが重複 | `tests/support/` に共通の試験台を 1 つ置く |
| 復旧理由が自由形式の文字列で、`reasons.py` が前方一致（`turn_`、`ambiguous_` など）で分類している | 復旧理由を列挙型にし、詳細は別の欄に分ける。保存形式は文字列のまま（既存の値を読める） |
| 使っていない import が 6 か所（`cli.py`、`codex_quota.py`、`live.py`、`worker.py`、`workloads.py`） | 削除し、再発しないよう RF.3 の import 解析テストで未使用 import も検出する |
| `test_oversized_outgoing_request_rejected` が待ち時間だけで 3 秒かかる | 待ち時間の値を縮める。テストの意図は変えない |

意図した多重チェックは残す。タスクの入力が作業場所・モデル・サンドボックスを上書きできないことの確認（提出時、登録時、実行直前の 3 回）は、安全のための防御なので削らない。

## B 部　実行時の無駄の削減（動作が変わる）

### R10　本人確認の間隔

現在は、利用枠を読むたびに `account/read` も呼ぶ。実行中は 15 秒ごとに 2 回の通信になる。

- `account/read` による本人確認は、App Server の起動直後、各送信の直前、実行中の監視では `identity_check_interval_s`（既定 900 秒）ごとに行う
- 利用枠の読み取り（`account/rateLimits/read`）は従来どおり毎回行う
- 本人確認に失敗した場合の扱い（`IDENTITY_CHANGED` で送信しない、実行中は中断を要求する）は変えない
- 変わる点：アカウントの切り替えに気づくのが、実行中は最大 `identity_check_interval_s` 遅れる。送信の直前には必ず確認するため、別アカウントで新しいターンを始めることはない

### R11　精算の早期確定

現在は、ターンの終了後に毎回 60 秒の精算期限まで読み取りを続ける。実機では、使用量の反映は約 10 秒だった。

- 既存の `early_settle_stable_reads` の既定値を 2 にする。ターン終了から `early_settle_min_wait_s`（既定 15 秒）以上たった後、同じ枠期間で同じ増加量が 2 回続いたら確定する
- 精度上限の規則（週間枠の増加が 0 で短期枠が増えた場合は 100 bp）も、2 回続いた時点で確定してよい
- どの枠も動かない場合は、従来どおり期限まで待ってから判定不能とする
- 変わる点：遅れて反映される使用量を取りこぼす可能性がある。台帳には早期確定かどうかを記録し、`estimates report` で後から反映された差分（次の試行の基準値との差）を超過として集計できるようにする

### R12　判断記録と観測の圧縮

現在は、評価のたびに判断を 1 行記録し、削除しない。待機中は 5 秒ごとに 1 行増える。

- 直前の判断と同じ内容（行動、理由コード、妨げている枠、対象タスク）なら新しい行を作らず、その行の `repeat_count` と `last_at` を更新する（追加のスキーマ移行）
- 利用状況の計測（metrics）は `first_at`〜`last_at` の区間で時間を数えるように直し、計測結果が変わらないことをテストで確認する
- 保存期間（既定 90 日）を過ぎた判断記録は、`scheduler maintenance prune` で削除できる。試行や台帳から参照されている観測と判断は削除しない
- 変わる点：同じ判断の繰り返しは個別の時刻で残らない
- 観測も同じ保存期間の対象にする。1 件約 930 バイトで、実行中は 15 秒ごとの監視と 5 秒ごとの精算の読み取りがすべて残るため、今の運用で年 180MB 程度になる。試行の基準値・精算の根拠として参照されている観測は削除しない

### R13　索引と集計の見直し

- `task` に `(scope_id, state)`、`observation` に `(scope_id, received_at)` の索引を追加する（追加のスキーマ移行。データ形式は変えない）。現在は評価のたびに全件を走査している
- `status --metrics` は判断記録を全件読み込んで集計している。期間を指定した SQL の集計に直す
- `status` のタスク一覧は、完了済みを SQL の条件で除く（`--all` のときだけ全件）
- 変わる点：なし（結果は同じで、速さとメモリ使用量だけが変わる）。ただしスキーマ移行を伴うため B 部で検証する


## C 部　独立したリポジトリ Gleaner への分離

2026-12-10 に決定。スケジューラは DeepAlpha から切り離し、別のリポジトリ・別のプロジェクト **Gleaner**（落ち穂拾い：余った利用枠を拾って使う）とする。A 部のマージ後、B 部より先に行う。

理由：

- 自分自身を書き換えられる構成をなくす。現在はスケジューラが DeepAlpha のソースから直接動き、`deepalpha-dev` のタスクが同じリポジトリを変更できる。分離後は、確認済みの版を固定してインストールしたものだけを動かし、監視対象のタスクが安全のための仕組みを変えられないようにする
- 移植できる部品として独立させる。DeepAlpha 固有のもの（`deepalpha_profile()`、`DeepAlphaDevWorkload`、設定の検証にある `"deepalpha-dev"`）を本体から外し、汎用のリポジトリ開発ワークロードと設定ファイルで表す

### R14　履歴ごとの切り出し

- `git subtree split --prefix=scheduler` で `scheduler/` の履歴を切り出し、`/Users/tetta/IdeaProjects/gleaner` に新しいリポジトリを作る。GitHub には tetta0318 の非公開リポジトリとして push する
- DeepAlpha からは `scheduler/` を削除し、README に Gleaner の場所と、DeepAlpha での使い方（インストールする版、設定ファイル）を書く
- Gleaner のリポジトリには、DeepAlpha と同じ開発の進め方とトークン消費のルールを持つ `AGENTS.md` と、`ARCHITECTURE.md` を置く

### R15　名前の統一

- パッケージ名 `allowance_scheduler` → `gleaner`、配布名 `allowance-scheduler` → `gleaner`、コマンド `scheduler` → `gleaner`
- 環境変数 `SCHED_*` → `GLEANER_*`。互換のための旧名の受け付けはしない（まだ本番運用前のため）
- 保存形式（DB のスキーマ、`contract/status.json`）、理由コード、受入条件の ID は変えない

### R16　DeepAlpha 固有部分の除去

- `deepalpha_profile()` を本体から除き、同じ値を DeepAlpha 側の設定ファイル（例：`DeepAlpha/config/gleaner.json`）に移す。本体には、設定ファイルがないときの保守的な既定値だけを残す
- `DeepAlphaDevWorkload` を、どのリポジトリにも使える `repo-dev` ワークロードに一般化する。対象のリポジトリ、作業ブランチの命名、検証コマンドは設定で与える
- 本体のコード・テスト・文書に `deepalpha` という語が残らないことをテストで確かめる（DeepAlpha 側の設定例を除く）

### R17　固定した版での運用

- 運用では、Gleaner のタグ付きの版を専用の仮想環境に通常インストール（編集可能インストールではない）して動かす。ソースの作業ツリーから直接動かさない
- `repo-dev` のタスクは、Gleaner 自身のリポジトリと、Gleaner の設定・状態ファイルの置き場所を対象にできない。登録時と実行直前に確かめ、該当すれば `repo_not_allowed` で拒否する

## 進め方

C 部と B 部は、[タスク票](tasks/README.md) に分けてある。実装担当は票と共通事項だけを読んで着手する。

1. Luna（実装担当）が A 部（R1〜R9）を作業ブランチで実施する。途中でテストが落ちた状態のままコミットしない。B 部（R10〜R13）は A 部のマージ後に別のブランチで行う
2. Sol（検証担当）が、変更前の main と変更後の候補で、全テストに加えて次を比較する
   - 同じ模擬シナリオでの `scheduler status --json` の出力
   - 既存の SQLite ファイルを変更後のコードで開けること
   - 移植性チェック（`scheduler/` だけを別の場所にコピーして動かす）
3. 設計担当がレビューし、承認後に main へマージする。A 部と B 部はそれぞれ 1 コミットとする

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
- **RF.10** Codex の起動、バージョン確認、スキーマのダイジェスト計算は `codex/runtime.py` の 1 か所だけにある。模擬部品は `sim/` だけにある。`ops/cli/` の各モジュールは 300 行以下
- **RF.11**（B 部）監視中の `account/read` の回数が、1 時間のターンで 5 回以下になる。送信の直前には必ず本人確認が行われ、識別が変わっていれば送信しない
- **RF.12**（B 部）反映済みの模擬シナリオで、精算がターン終了後 15〜25 秒で確定する。どの枠も動かない場合は従来どおり期限まで待つ。遅れて反映された使用量が `estimates report` の超過に現れる
- **RF.13**（B 部）同じ判断が続いても判断記録の行数が増えない。圧縮前後で metrics の結果が一致する。`maintenance prune` は参照されている記録を削除しない
- **RF.14**（B 部）タスク 10,000 件・判断記録 100,000 行の模擬データで、1 回の評価（`step`）と `status --metrics` の時間が、索引の追加前より短い。結果は追加前と一致する
- **RF.15** 入口は `scheduler` コマンドだけになる。`scheduler live` と `scheduler probe` は、移行前の `live.py`・`probe.py` と同じ確認（契約ゲート、`--confirm-live` がなければ何も始めない、読み取り専用の probe）を行う
- **RF.16**（C 部）Gleaner のリポジトリで、切り出す前と同じテストがすべて通る。`git log` で `scheduler/` 時代の履歴をたどれる。DeepAlpha には `scheduler/` が残らない
- **RF.17**（C 部）コードとテストに `allowance_scheduler`、`SCHED_`、`deepalpha` が残らない（設定例の `examples/` を除く。名前の検査テストで確かめる）。文書は経緯の説明を除いて新しい名前を使う。コマンドは `gleaner` だけになる
- **RF.18**（C 部）`repo-dev` のタスクが Gleaner 自身のリポジトリや状態ファイルの置き場所を対象にすると、登録時と実行直前の両方で `repo_not_allowed` で拒否される
- **RF.19**（C 部）運用手順（OPERATIONS.md）が、タグ付きの版を通常インストールして動かす手順になっている。作業ツリーのソースを書き換えても、動いている Gleaner の動作は変わらない

## リスクと対策

| リスク | 対策 |
| --- | --- |
| 移動に紛れて動作が変わる | テストの期待値を変えない規則（RF.1）と、変更前後の出力比較（RF.2）で検出する |
| `EpochId` 化で既存データが読めなくなる | 保存形式を文字列のまま維持し、変更前のデータベースで確認する（RF.2） |
| Phase 4 や時間帯の制約との衝突 | 両方のマージ後に着手する |
| B 部の変更で精算や本人確認が甘くなる | 動作変更を項目ごとに明記し、RF.11〜RF.14 で個別に検証する。既定値は設定で元に戻せるようにする |
| 差分が大きくレビューしにくい | `git mv` で移動を記録し、移動と中身の変更を区別して見られるようにする。レビューでは R1〜R8 の項目ごとに確認する |
