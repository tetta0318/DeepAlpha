# C2　名前の統一

- 仕様：[05-refactoring.md](../05-refactoring.md) の R15、RF.17 のうち名前の部分
- 前提：C1（Gleaner のリポジトリで作業する）
- 性質：機械的な置き換え。動作の変更は、下の「変わるもの」に挙げたものだけ

## 読むもの

- `pyproject.toml`
- `src/allowance_scheduler/ops/config.py` のうち、環境変数の対応表（`SCHED_` を含む部分。`rg -n SCHED_ src` で探す）
- `rg -n "allowance_scheduler|allowance-scheduler|SCHED_|scheduler\.db|\"scheduler/" -g '!tests/fixtures/**'` の結果の行だけ

## 変わるもの

| 対象 | 旧 | 新 |
| --- | --- | --- |
| パッケージ | `src/allowance_scheduler/` | `src/gleaner/`（`git mv` で移す） |
| 配布名 | `allowance-scheduler` | `gleaner`（`pyproject.toml` の `name`。`description` は "Uses leftover included AI allowance by running bounded Codex turns near window resets"） |
| コマンド | `scheduler = "allowance_scheduler.ops.cli:main"` | `gleaner = "gleaner.ops.cli:main"` |
| 環境変数 | `SCHED_*` の 7 個 | `GLEANER_*`（例：`SCHED_SHORT_TAIL_MINUTES` → `GLEANER_SHORT_TAIL_MINUTES`）。旧名は受け付けない |
| DB のファイル名 | `<state_dir>/scheduler.db` | `<state_dir>/gleaner.db` |
| 開発ワークロードの作業ブランチ | `scheduler/<task_id>` | `gleaner/<task_id>` |
| 人が読む出力の中のプログラム名 | `scheduler ...` | `gleaner ...`（ヘルプ、エラーメッセージの使い方の例） |

## 変えないもの

- DB のスキーマ、`--json` の出力のキー、理由コード、受入条件の ID、`contract/status.json`、テスト用データ
- 内部タスクのプロジェクト ID `_scheduler`。DB に保存される値なので変えない
- 文書中の一般名詞としての「スケジューラ」

## 手順

1. `git mv src/allowance_scheduler src/gleaner`
2. `rg -l allowance_scheduler | xargs sed -i '' 's/allowance_scheduler/gleaner/g'`。`tests/fixtures/` は除く。macOS の sed を使う。
3. `pyproject.toml`、環境変数の対応表、DB のファイル名、作業ブランチ名、ヘルプの文字列を上の表のとおりに直す。
4. 文書の置き換え：`README.md`、`OPERATIONS.md`、`docs/*.md`、`contract/README.md`、`ARCHITECTURE.md`、`AGENTS.md`。コマンドの例（`scheduler status` など）、環境変数名、パッケージ名、`python -m allowance_scheduler...` を新しい名前にする。経緯を説明する文中の旧名はそのままでよい。
5. `scripts/portability_check.sh` のパッケージ名とコマンド名を直す。
6. 名前の検査テスト `tests/ops/test_naming.py` を追加する。
   - リポジトリ内のテキストファイルを走査する。対象は `src/`、`tests/`、`scripts/`、`pyproject.toml`、`OPERATIONS.md`、`ARCHITECTURE.md` で、`tests/fixtures/` とこのテスト自身は除く。
   - `allowance_scheduler`、`allowance-scheduler`、`SCHED_` が出てこないことを確かめる。
   - 失敗したときは、ファイル名と行番号を一覧で示す。
7. 環境変数のテスト（旧 `test_window_config.py` の移動先）は、変数名の文字列だけを `GLEANER_*` に直す。値と期待結果は変えない。旧名 `SCHED_SHORT_TAIL_MINUTES=30` を設定しても既定値のままであることを確かめるテストを 1 件追加する。

## テスト

- 作業中：`tests/ops/`
- 最後：全体。件数は C1 時点より 2 件多いこと（追加した 2 件）

## 完了条件

- `pip install -e .` の後、`gleaner --help` が動く。`scheduler` コマンドは存在しない
- `tests/ops/test_naming.py` が通る
- `scripts/portability_check.sh` が通る
