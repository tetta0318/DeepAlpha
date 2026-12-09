# 利用枠スケジューラの運用手順

フェーズ4の運用者向けガイドである（仕様は `docs/04-operations.md`）。インストール、設定、全コマンド、オフラインのシミュレーション用プロバイダー、監視付きの実環境受け入れ手順（P4.4）、および無人運用の前提条件を扱う。

## 無人運用の前提

記録された契約（`contract/status.json`、詳細は `contract/README.md`）は、固定したバイナリ `codex-cli 0.163.0`、スキーマのダイジェスト、マッピング版 `codex-0.163.0-r1`、プロファイル `gpt-6.1-terra` / `low` / `default` についてのみ通過する。含まれる利用枠のみでの適格性（`included_only_verified`）と監視付きターン（`supervised_turn_verified`）は検証済みである。ただし、これは無人運用を自動的に許可するものではない。

- 各実行は、これらの記録に加えて、実環境の `ordinaryUsageAllowed` が true であること、アカウントの識別子（identity）が固定値と一致すること、新しい観測が得られることを毎回確認する。どれかを満たさなければ `scheduler run` は何も送信しない。
- プラン、課金、クレジットのいずれかが変わった場合は、再確認が済むまで `included_only_verified` を false に戻す。
- 異なるモデル、effort、バイナリ、スキーマ、マッピング版は、検証が済むまで拒否される。
- `contract/status.json` のフラグを手作業で変えてゲートを通してはならない。変更してよいのは、無害化した証跡を持つ運用者だけである。

## インストール

Python 3.11 以上。標準ライブラリのみ（テストには pytest が必要）。

```
cd scheduler
python3 -m venv .venv
.venv/bin/pip install .          # setuptools のビルドバックエンドが必要（ネットワークまたはローカルの wheelhouse）
.venv/bin/scheduler --help
```

インストールしない場合は、`scheduler/src` を `PYTHONPATH` に置き、`python -m allowance_scheduler.cli` を実行する。`scripts/portability_check.sh` は清潔なコピーからこの方法で実行し、どちらの方式を使ったかを記録する。

対象は、ローカルファイルシステムを持つ単一の POSIX ホストである（SQLite の WAL と `flock` が動作すること）。受け入れの後は、運用者が選んだプロセス監視の下でワーカーをフォアグラウンドで動かす。監視側による再起動は可能だが、再起動は フェーズ2の復旧を通り、一時停止の状態を迂回しない。

## 設定

1つの JSON ファイルを、全コマンドに `--config PATH` で渡す。相対パスは、**設定ファイルがあるディレクトリ**を基準に解決し、作業ディレクトリは使わない。`~` と環境変数は展開しない。未知のキー、型の誤り、キーの欠落はエラーである。`state_dir`、`artifact_root`、各ワークスペースのルートは互いに異なり、入れ子にしてはならない。これにより、データベースがタスクの書き込み可能なルートの中に入ることはない。

```json
{
  "config_version": 1,
  "provider": "codex",
  "paths": {
    "state_dir": "state",
    "artifact_root": "artifacts",
    "workspace_roots": {"document-synthesis": "/srv/handbook", "deepalpha-dev": "/srv/worktrees"},
    "repositories": {"deepalpha": "/srv/repos/deepalpha"}
  },
  "policy": {
    "revision": "all-days-1",
    "timezone": "Asia/Tokyo",
    "allowed_days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    "reserves_bp": {"short": 1000, "weekly": 1000},
    "daily_cap_bp": null,
    "weekly_window_key": "weekly",
    "scope_id": "default",
    "mapping_revision": "codex-0.163.0-r1"
  },
  "settlement": {"deadline_s": 60, "poll_interval_s": 5, "zero_delta_precision_bound_bp": 100},
  "codex": {
    "command": "codex",
    "contract_status": "contract/status.json",
    "identity_fingerprint": "<`python -m allowance_scheduler.live identity` の出力>"
  },
  "workloads": ["document-synthesis", "deepalpha-dev"],
  "execution_profile": {"model": "gpt-6.1-terra", "effort": "low", "service_tier": "default"},
  "estimate_catalog": "estimates.json"
}
```

ポリシーの任意キーは `idle_rule_verified`、`snapshot_max_age_s`、`idle_poll_s`、`active_monitor_interval_s`、`max_capacity_recheck_s`、`backoff_base_s`、`backoff_cap_s` である。精算（settlement）の任意キーは `deadline_s`、`poll_interval_s`、`zero_delta_is_settlement`、`early_settle_stable_reads`、`zero_delta_precision_bound_bp` である。`zero_delta_precision_bound_bp` は正の整数または `null` で、既定は 100 である。プロバイダーの使用量は整数パーセントなので、ゼロ差分でも枠が動いていれば最大でこの値を請求する。`null` は厳格な動作（ゼロ差分は曖昧として未解決にする）を意味する。`provider` は `"codex"` または `"fake"` である。`fake_scenario`（fake のみ）にシナリオファイルを指定する。データベースは `state_dir/scheduler.db`、ワーカーのロックは `scheduler.db.lock`、起こすためのファイルは `state_dir/wake` である。

### ポリシー版

ポリシーは、適用される前に検証され、版（`policy_revision` テーブル）として永続化される。永続化は `scheduler run` の開始時（および新しいインスタンスの初回利用時）に行う。

- 版の名前は不変である。同じ名前で内容を変えると拒否される（`policy_revision_content_changed`）。ポリシーを変えるときは `revision` の文字列を変える。
- **スコープの識別子、枠のマッピング**（マッピング版、週間枠のキー、支配する枠のキー）、**タイムゾーン**の変更は、状態によらず `run` が拒否する（`policy_migration_required`）。アイドル時の移行を使う：`scheduler --config C migrate-policy --reason "理由"`。これは未解決の試行がないことを要求し、台帳の切り替えを含む運用者イベント `policy_migration` を記録してから、新しい版を有効にする。
- 台帳の切り替え：台帳の行は書き換えない。イベントには、旧ポリシーでの当日の合計（日付、件数、請求済み、予約済み）を記録する。スコープの識別子を変えた場合は、待機中のタスクを新しいスコープへ付け替え、旧スコープの台帳は残す。このため新スコープの日次の合計は空から始まる。タイムゾーンを変えた場合、旧い行は旧い日付ラベルのまま残る。
- 開始判定（claim）は古い版を拒否する。claim は、スコープの有効なポリシー版を確認する。
- `run` は、ゲートの確認より前に、ポリシー版と見積もりカタログ版を適用する（永続化する）。このため、ゲートに拒否されて何も送信しなかった場合でも、初回のポリシー版や新しいカタログ版は永続化されている。

## コマンド

グローバルフラグ（コマンドの前後どちらでも可）：`--config PATH`（必須）、`--json`、`--fake-provider SCENARIO`。

| コマンド | 動作 |
| --- | --- |
| `enqueue <task.json>` | レジストリで検証し、冪等に挿入する（同じプロジェクトとキーなら保存済みのタスクを返す）。ワーカーを起こす。スライスの見積もりは有効なカタログから取る。 |
| `status [--metrics] [--since ISO] [--all]` | 読み取り専用。タスクと試行の状態と理由、現在の評価と次回確認、最後の観測とそのソースの経過時間、日付付きの請求、上限と確保分、未解決の精算、ポリシー版とカタログ版を示す。`--metrics` は利用率のメトリクスを加える。 |
| `run --dry-run [--live-quota-read]` | 読み取り専用のデータベース接続で評価だけを行う。ターン、予約、請求、タスク状態の変更、起こす動作はない。利用枠のソースを明示的に選ぶ必要がある（フィクスチャの `--fake-provider`、または読み取り専用の実環境の読み取りである `--live-quota-read`）。実環境のゲートは参考情報として示す。 |
| `run --once` | 実行可能な試行を高々1つ送信し、精算するか未解決の状態を記録して終了する。 |
| `run [--exit-when-empty]` | ループ：送信し、再評価し、判定の `next_check_at` まで待つ。enqueue、pause、resume、cancel、reconcile で早く起きる。 |
| `pause` / `resume` | 開始判定の制御を永続化し、起こす。pause は実行中の試行の精算を妨げない。resume は、アカウントと利用枠の確認を省略しない。resume は `paused` と `stopped` の両方を解除し、解除したものを `cleared` に記録する。 |
| `cancel <task-id>` | 待機中の作業は終了状態にし、実行中のターンには中断要求を永続化する。最終状態は、検証された結果と精算に従う。 |
| `reconcile <attempt-id> --evidence FILE --reason TEXT (--charge-bp N \| --proof-of-zero \| --conservative-charge-bp N)` | フェーズ2の照合（reconcile）。証跡の JSON は `terminal_status` を含む必要がある。ワーカーが停止していること（ワーカーがロックを持つため）が必要。新しい有効な開始判定用の観測が必要である、という要件は解消しない。 |
| `migrate-policy --reason TEXT` | アイドル時のポリシー移行（上記）。 |
| `estimates report` | カタログのキーごとの超過と、引き上げまたは引き下げの提案（参考情報のみ）。 |
| `estimates replay <catalog.json> [--samples FILE]` | 候補カタログを、記録済みまたは合成のサンプルで評価する。有効にはしない。 |
| `estimates mark-concurrent --since ISO --until ISO --reason TEXT` | 手動の利用と重なった記録済みサンプルを、信頼できないものとして印を付ける。 |

終了コード：0 成功、1 運用上の失敗、2 入力または設定の誤り、3 拒否（実環境のゲート、ポリシーまたはカタログのガード）、4 競合（ワーカーのロック保持、状態の競合、冪等性の競合）。

### 出力と理由コード

`--json` では、各コマンドが1つの JSON オブジェクトを出力する（`run` は1行に1オブジェクト：`start`、`step`、`refused`、`stopping`、最後に `summary`）。すべてのオブジェクトが `schema`、`command`、`ok`、`simulation` を持つ。エラーは `{"ok": false, "error": {"code", "message", ...}}` である。

理由コードは安定した文字列であり、`categories` がそれらをまとめる。

| カテゴリ | コード（例） |
| --- | --- |
| `empty_queue` | `empty_queue` |
| `dependencies_or_retry` | `dependencies_or_retry`、`task_expired` |
| `paused`、`stopped` | `paused`、`stopped` |
| `disallowed_day` | `disallowed_day` |
| `insufficient_quota_window` | `insufficient_window`（`blocking_windows` を伴う） |
| `daily_cap` | `daily_cap` |
| `invalid_readings` | `stale_observation`、`quota_read_failed`、`invalid_observation`、`missing_window`、`no_observation`、`reset_due` |
| `unverified_setup` | `included_only_unverified`、`profile_unverified`、`supervised_turn_unverified`、`binary_version_mismatch`、`schema_digest_drift`、`identity_not_ok`、`contract_status_invalid` |
| `unresolved_attempt` | `attempt_outstanding`、および `turn_not_found_requires_reconcile`、`ambiguous_zero_delta` のような復旧理由 |

### シャットダウンと停止フラグ

SIGINT または SIGTERM は、新しい開始判定を止め、実行中のターンを中断できるよう停止要求を永続化し、最終状態の証跡と精算を待ち、停止要求を解除して 0 で終了する。2回目の SIGINT は即座に中断する。SIGKILL の後は、次の起動が未解決の試行を見つけ、フェーズ2の復旧で処理する（送信された可能性のあるターンは再送しない）。

SIGKILL によって停止要求が残った場合：`run`（dry-run 以外）は、ワーカーのロックを取得した後に残っている `stopped` フラグを解除し、運用者イベント `stale_stop_cleared` を記録する（ロックを持っていることは、他のワーカーが所有していないことの証明である）。`resume` でも、`paused` と `stopped` の両方を解除できる。

## 利用率のメトリクスと見積もり

`status --metrics` は、完了したタスク、検証済みのチェックポイント、失敗または中断したターン、実行中のターン、精算、送信ギャップの時間、利用枠でブロックされた時間と（別に）古いまたは無効な観測でブロックされた時間、ブロック理由ごとにスキップされた候補、確保分を割り込んだ回数、未解決の精算、各枠のリセットまでに観測された残りの利用枠を報告する。さらに、実行可能なタスクがあるのにすべてのスライスが観測された余裕に対して大きすぎる場合は、それを明示的に報告する。時間は判定の履歴から割り当てる。ワーカーが動いていなかった時間は割り当てない。

見積もりカタログは、（ワークロード、ワークロード版、スライスのクラス、利用枠のマッピング、実行プロファイル）をキーとし、カタログ版の下に置く。`estimate_catalog` ファイルがなければ、組み込みのスライスの見積もり（版 `builtin-<hash>`）を使う。版の名前は不変である。見積もりを下げる新しい版は、運用者による明示的な操作であり、引き下げとして記録される。見積もりは enqueue 時にタスクへコピーされる。試行が解決するとき、匿名化した結果のサンプル（タスク、プロジェクト、試行の識別子なし）を記録する。`estimates report` は、信頼できる超過が繰り返された後に引き上げを提案し、引き下げは、正確なキーについて信頼できるサンプルが10件以上ある場合（精算済みで、照合されておらず、並行利用の印がないもの）にのみ提案する。アカウント全体の差分には印のない手動の利用が含まれうるため、引き下げは、新しいカタログ版に入れる前に `estimates replay` で再生する。自動で適用されるものはない。

## シミュレーション（オフライン）

`--fake-provider scenario.json`、または `"provider": "fake"` と `fake_scenario` は、同じワーカー、キュー、ストア、CLI の背後にテスト用の fake を接続する。出力にはすべて印が付く。人が読む出力は `*** SIMULATION ... ***` で始まり、JSON は `"simulation": true` を持つ。シミュレーションは Codex を起動せず、アカウントにも接続しない。シミュレーション専用のワークロードは `sim-notes` と `sim-report`（ペイロード `{"topic": str, "steps": int?}`、スライス `small` と `large`、タスクごとに `artifacts/<workload>/<task-id>/` へ成果物を1つ）である。シミュレーション上の時計と利用枠は `state/sim_state.json` に永続化されるため、別々の起動が1つのタイムラインを続ける。シナリオのキー（すべて任意）：`start`、`speed`、`turn_duration_s`、`usage_percent`、`usage_percent_by_workload`、`reflection_delay_s`、`windows`、`external_usage`、`resets`、`read_failures`、`turn_statuses`（`src/allowance_scheduler/simulation.py` を参照）。

```
scheduler --config c.json enqueue task.json
scheduler --config c.json run --dry-run --fake-provider scenario.json
scheduler --config c.json run --exit-when-empty --fake-provider scenario.json
scheduler --config c.json status --metrics --json
```

`scripts/portability_check.sh` は `scheduler/` だけを清潔なディレクトリへコピーし、別の作業ディレクトリから fake ワーカーのテストと2つのワークロードの CLI スモークテストを実行し、1つの共有予算と独立した成果物を確認する（P4.3）。同じ確認は既定のテストスイートでも実行される（`-m portability` で選択できる）。

## 監視付きの実環境受け入れ（P4.4）

P4.4 は、実際のアカウントを持つ運用者が行う。自動テストには含まれない。

1. 前提：フェーズ0の実環境の証跡が記録されていること。使用する Codex のバイナリとアカウントが対象のものであること。課金されるプールと `ordinaryUsageAllowed` の挙動を理解していること。課金の前提（含まれる利用枠のみ、クレジットなし）をアカウントの所有者が確認していること。
2. 識別子を固定する：`python -m allowance_scheduler.live identity --codex-command codex` を実行し、フィンガープリントを `codex.identity_fingerprint` に入れる。
3. ドライラン：`scheduler --config c.json run --dry-run --live-quota-read --json`。`gate` ブロックを読み、拒否理由をすべて理解する。
4. 小さなタスクを1つ、オフラインで計画する：`python -m allowance_scheduler.live plan ...` が、実行で何を消費するかを示す（`live.py` の docstring を参照）。
5. 監視付きターンを `python -m allowance_scheduler.live run ... --confirm-live --supervised-run` で実行する。`live.py` は監視付きの実行器であり、監視付きのターンでしか確立できない記録済み証跡の3つの理由だけを免除する。他のゲート理由は免除せず、`contract/status.json` も編集しない。実行を見守る。Ctrl-C を1回押すと、中断して精算する。
6. 検証する：タスクの結果と成果物のダイジェスト、台帳の項目と精算の証跡（`scheduler status --all --json`）、再起動時の挙動（ワーカーを止めて起動し、再送がなく、未解決の試行について正しい判定が出ることを確認する）、その後の判定の理由（`status` が `current_evaluation` と最後の判定を示す）。
7. 結果を受け入れの証跡として記録する。契約のステータスのフラグを設定できるのは、`contract/status.json` を所有するプロセスだけである。
8. 無人運用：手順1〜7が通過した後にのみ、運用者の監視の下で `scheduler run` を動かす。最初は狭いカレンダー（`allowed_days`、`daily_cap_bp`）から始める。実行カレンダーを広げたり確保分を下げたりする前に、`status --metrics` と `estimates report` で、初期の実行における見積もりの超過、使われなかった余裕、精算の失敗を確認する。

起動時にゲートが拒否した場合、`scheduler run` は理由コードを示して 3 で終了し、何も送信しない。長時間のループの途中で拒否した場合、ワーカーは開始判定を止め、理由コードを報告し続け、`idle_poll_s` ごとに再確認する。ゲートが通らない間は送信しない。
