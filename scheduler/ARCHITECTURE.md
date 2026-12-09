# スケジューラの構成（コードの地図）

この文書は `scheduler/src/allowance_scheduler/` の地図である。どこに何があり、何がどこを参照してよいか、変更するときにどこを触るかを示す。設計の根拠は `docs/`、運用は `OPERATIONS.md` にある。

## パッケージの構成

```text
allowance_scheduler/
├── interfaces.py   型とインターフェース（Clock、QuotaReader、Executor、Workload、QuotaObservation など）
├── epoch.py        EpochId（利用枠の期間の識別子）と保存形式
├── core/           スケジューラ本体：ポリシー、ストア、キュー、ライフサイクル、精算、ワーカー
├── codex/          Codex App Server との接続：通信、メッセージの解析、利用枠の読み取り、実行器
├── workloads/      ワークロードの実装とレジストリ
├── sim/            模擬の利用枠と実行器。fake はここだけにある
└── ops/            運用の入口：配線、設定、指標、見積もり、`scheduler` コマンド
```

## 依存の向き（テストで強制）

```text
ops  →  workloads, codex, sim, core  →  interfaces, epoch
workloads → core（型のみ）, interfaces
codex → interfaces, epoch
sim → interfaces, epoch（例外は下記）
core → interfaces, epoch
```

- `tests/test_architecture.py` が import 文を解析し、向きの違反、他モジュールの `_` 始まりの名前の import、使っていない import、docstring のないモジュールを検出する。違反はゼロでなければならない
- 例外は 1 か所だけ：`sim/workload.py` は `ProfiledWorkload`（`workloads.registry`）と `RetryPolicy`（`core.taskqueue`）を使う。模擬の利用枠・実行器ではなくワークロードの一種のため
- `epoch.py` は `core` ではなく最上位に置く。`codex` と `sim` も同じ型を使うため、`interfaces` と同じ葉にした
- 実プロバイダの経路は `sim` を import しない。Store、PolicyConfig、Worker、AppServerClient、GuardedClient、CodexQuotaReader、CodexExecutor、ゲート、ワークロードのレジストリを組み立てるのは `ops/wiring.py` だけである

## モジュールの表

### core/

| モジュール | 責務 | 主な入口 | 依存 |
| --- | --- | --- | --- |
| `policy/config.py` | ポリシー設定と検証、組み込みのプロファイル | `PolicyConfig`、`deepalpha_profile` | interfaces |
| `policy/types.py` | 判断の入出力の型と理由コード | `Decision`、`Reason`、`Action` | interfaces |
| `policy/calendar.py` | ローカル日、許可曜日、再試行の待ち | `local_day`、`day_allowed` | policy |
| `policy/observation.py` | 観測の妥当性の判定（admission と monitor で共有） | `inspect_observation` | policy |
| `policy/admission.py` | 開始判定、送信前の再確認 | `decide`、`revalidate_claim` | policy |
| `policy/monitor.py` | 実行中ターンの継続・中断の判定 | `monitor`、`monitor_observation_valid` | policy |
| `store.py` | SQLite、スキーマ、マイグレーション、CAS | `Store` | interfaces、epoch |
| `taskqueue.py` | 永続キュー、依存、期限、制御 | `TaskQueue`、`TaskRequest` | store |
| `lifecycle.py` | 試行の遷移（claim から resolve まで） | `claim`、`resolve_attempt` | store、recovery |
| `settlement.py` | 精算の判定（純粋関数） | `evaluate` | interfaces、recovery |
| `recovery.py` | 未解決・未精算の理由（型付き） | `RecoveryReason` | なし |
| `worker.py` | 1 スコープの実行エンジン | `Worker` | 上記すべて |
| `lock.py` | ワーカーの排他ロック | `ExclusiveLock` | なし |

### codex/

| モジュール | 責務 | 主な入口 | 依存 |
| --- | --- | --- | --- |
| `appserver.py` | JSON-RPC クライアントと通信路 | `AppServerClient` | なし |
| `protocol.py` | App Server のメッセージを型に解析する（生の dict をたどる唯一の場所） | `parse_*`、`ProtocolFailure` | なし |
| `quota.py` | 利用枠を `QuotaObservation` に変換、識別の確認 | `CodexQuotaReader` | protocol、interfaces、epoch |
| `executor.py` | ターンの送信、監視、禁止メソッドの遮断 | `CodexExecutor`、`GuardedClient` | protocol、appserver、interfaces |
| `contract.py` | 契約ゲート（`contract/status.json`） | `DispatchGate` | なし |
| `runtime.py` | Codex の起動、バージョン、スキーマのダイジェスト（唯一の場所） | `spawn_app_server`、`schema_digest` | なし |
| `sanitize.py` | 共有する証跡の無害化 | `redact_text` | なし |

### workloads/

| モジュール | 責務 | 主な入口 | 依存 |
| --- | --- | --- | --- |
| `registry.py` | プロファイル、提出の解析、結果の契約、成果物 | `WorkloadRegistry`、`ProfiledWorkload` | core 型、interfaces |
| `schema.py` | JSON スキーマの小さな検証器 | `validate_json` | なし |
| `document_synthesis.py` | `document-synthesis` | `DocumentSynthesisWorkload` | registry |
| `deepalpha_dev.py` | `deepalpha-dev`（git worktree、マージ・push なし） | `DeepAlphaDevWorkload` | registry |
| `kickstart.py` | `window-kickstart`（アイドルの短期枠を起こす） | `KickstartWorkload` | registry |

### sim/

| モジュール | 責務 | 主な入口 | 依存 |
| --- | --- | --- | --- |
| `fakes.py` | テスト用の fake（読み取り、実行器、ワークロード、クラッシュ注入） | `FakeQuotaReader`、`FakeExecutor` | interfaces |
| `provider.py` | `--fake-provider` の時間軸（状態は `sim_state.json`） | `SimProvider` | scenario |
| `scenario.py` | シナリオファイルの解析 | `load_scenario` | なし |
| `workload.py` | `sim-notes`、`sim-report` | `SimWorkload` | registry、taskqueue（例外） |

### ops/

| モジュール | 責務 | 主な入口 | 依存 |
| --- | --- | --- | --- |
| `wiring.py` | 実・模擬のプロバイダとワーカー一式の組み立て（唯一の場所） | `make_worker`、`make_codex_provider`、`make_sim_provider` | すべて |
| `config.py` | インスタンス設定（JSON）の読み込みと検証 | `load_config` | core |
| `metrics.py`、`estimates.py`、`revisions.py` | 指標、見積もりの報告、ポリシー版の移行 | `compute_metrics`、`estimates_report`、`migrate_policy` | core |
| `reasons.py`、`wake.py` | 理由コードの分類、休止中ワーカーの起床 | `category`、`wake` | core.recovery |
| `cli/` | `scheduler` コマンド。コマンドごとに 1 モジュール、`output.py` が出力と終了コード | `main` | wiring |

## 変更するときの入口

| 変えたいこと | 触る場所 |
| --- | --- |
| 開始判定の規則 | `core/policy/admission.py`（観測の確認は `observation.py`）。理由コードを足すなら `types.py` と `ops/reasons.py` |
| 精算 | `core/settlement.py`（判定）、`core/worker.py`（待ちと再読み取り）、`core/lifecycle.py`（記録） |
| 回復（未解決の試行） | `core/recovery.py` の `RecoveryReason`、`core/lifecycle.py` の `set_recovery_reason`、`reconcile_attempt` |
| 新しいワークロード | `workloads/` に追加し、`ops/wiring.py` の `build_registry` に登録する |
| CLI のコマンド | `ops/cli/` に 1 モジュール（`add_parser` と `COMMANDS`）を追加し、`ops/cli/__init__.py` の `_MODULES` に入れる。各モジュールは 300 行以下 |
| 新しい App Server メッセージ | `codex/protocol.py` に型と解析を足し、`quota.py` か `executor.py` はその型だけを使う |
| ストアのスキーマ・マイグレーション | `core/store.py`。保存形式を変えるなら `RF.2` と同様に、変更前のデータベースが開けることを確認する |
| 環境変数・設定項目 | `ops/config.py`（`apply_window_env` ほか）、`OPERATIONS.md` |

## テストの配置

`tests/` はソースの構成に合わせる。`tests/core/`、`tests/codex/`、`tests/workloads/`、`tests/ops/` と、共通の試験台 `tests/support/`（`core_env.py`、`cli_env.py`、`transcript.py`、`fake_appserver.py`、`in_memory_transport.py`、`legacy_profile.py`、`workload_fixtures.py`）がある。記録した証跡は `tests/fixtures/codex/`。`tests/test_architecture.py` は依存の向きなどの構造の検査である。`tests/conftest.py` が `tests/` を `sys.path` に置くため、各ディレクトリから `from support... import` できる。`*_verification.py` は設計だけから導いた独立検証で、docstring にその旨を残している。

実行は `scheduler/` から `python -m pytest -q`。型検査は `mypy src/allowance_scheduler/core src/allowance_scheduler/codex src/allowance_scheduler/interfaces.py`（開発用依存）。

## 300 行を超えるモジュールと理由

目安は 1 モジュール 500 行以下。超えるものは次のとおり。

| モジュール | 行数 | 理由 |
| --- | --- | --- |
| `codex/executor.py` | 約 700 | 設定の検証、禁止メソッドの遮断（`GuardedClient`）、イベントの追跡、`CodexExecutor` が 1 つの安全境界を作る。分割すると遮断の網羅を確認しにくい |
| `core/store.py` | 約 660 | スキーマ、マイグレーション、CAS、台帳の集計。トランザクションの規則を 1 か所に保つため |
| `core/worker.py` | 約 550 | 1 ステップの状態機械（claim、送信、監視、精算、回復）。段階ごとの分割は状態の受け渡しが増える |
| `core/policy/admission.py` | 約 470 | `decide` の判断の列を 1 か所で読めるように保つ |
| `codex/appserver.py` | 約 470 | 通信路とクライアントが同じ終了処理を共有する |
| `core/lifecycle.py`、`workloads/registry.py` | 約 450 | 試行の遷移、プロファイルと結果の契約。それぞれ 1 つの契約を表す |
| `ops/config.py`、`codex/quota.py`、`core/taskqueue.py`、`ops/estimates.py`、`interfaces.py`、`codex/protocol.py` | 300〜400 | 目安の範囲内 |

500 行を超えるのは `codex/executor.py`、`core/store.py`、`core/worker.py` の 3 つで、いずれも上の理由で分割しない。Part B（動作を変える整理）で改めて検討する。
