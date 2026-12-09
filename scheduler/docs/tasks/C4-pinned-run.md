# C4　固定した版での運用と、自分自身を対象にしたタスクの拒否

- 仕様：[05-refactoring.md](../05-refactoring.md) の R17、RF.18、RF.19
- 前提：C3

## 読むもの

- `src/gleaner/workloads/repo_dev.py` の `check_input` と、作業ツリーを用意する部分（`rg -n "def check_input|def prepare_context|realpath" src/gleaner/workloads/repo_dev.py`）
- `src/gleaner/workloads/registry.py` の `invalid_input`
- `src/gleaner/ops/cli/run.py`、`src/gleaner/ops/cli/status.py`、`src/gleaner/ops/cli/live.py` のうち、設定を読んだ直後の部分
- `OPERATIONS.md` の「インストール」と「起動」の節

## 1. 自分自身を対象にしたタスクの拒否（RF.18）

`RepoDevWorkload` に、保護されたパスの一覧 `protected_paths: Sequence[str]` を渡す。組み立ては `ops/wiring.py` で行い、次の 4 つを `os.path.realpath` で正規化して入れる。

- 動いている gleaner のパッケージの場所：`os.path.dirname(gleaner.__file__)`
- そのパッケージが git の作業ツリーの中にある場合は、その作業ツリーの最上位。`git rev-parse --show-toplevel` を使い、失敗したら無視する
- インスタンス設定の `state_dir` と `artifact_root`
- インスタンス設定ファイルがあるディレクトリ

`check_input` の中で、`paths.repositories` から解決したリポジトリの実パス `repo` について、次を確かめる。

- 保護されたパスのどれか `p` について、`repo == p`、`repo` が `p` の下にある、または `p` が `repo` の下にある場合は拒否する
- `repo/pyproject.toml` があり、その `[project] name` が `gleaner` の場合も拒否する。読むのは `tomllib` で、読めない場合は拒否しない
- 拒否するときは `invalid_input("repo_not_allowed: <repository の登録名> overlaps <該当パス>")` を返す。再試行はしない（`invalid_input` の既定）

`check_input` は提出時と実行直前の両方で呼ばれる（既存の 3 回の確認）。新しい呼び出し箇所は作らない。

`reasons.py` に `repo_not_allowed` を追加する。分類は、既存の入力の拒否と同じにする。`status` の説明文は「登録されたリポジトリが Gleaner 自身、または Gleaner の設定・状態の置き場所と重なっている」とする。

## 2. ソースから動かしていないかの確認（RF.19）

`ops/wiring.py` に `install_info() -> dict` を追加する。返す内容は次の 3 つ。

- `version`：`importlib.metadata.version("gleaner")`
- `location`：パッケージのディレクトリ
- `from_source`：パッケージの場所が git の作業ツリーの中にあるか、または編集可能インストールか。編集可能インストールの判定は、`importlib.metadata.distribution("gleaner")` の `direct_url.json` の `dir_info.editable` で行う

- `gleaner status` の出力に `install`（上の dict）を追加する。`--json` では、トップレベルのキーとして `install` を加える。既存のキーは変えない。キー一覧を固定しているテストがあれば、`install` を加える。
- 実際のプロバイダ（`provider: "codex"`）で `run` と `live` を始めるとき、`from_source` が真なら、終了コード 2 と理由コード `running_from_source` で拒否する。拒否は、状態を作る前に行う。
  - `--allow-source` を付けた場合は許可し、`status` と開始時のログに警告を出す。
- 模擬のプロバイダ（`--fake-provider`、`provider: "sim"`）では確認しない。テストはソースから動くので、この確認には当たらない。
- `reasons.py` に `running_from_source` を追加する。分類は設定エラーと同じにする。

## 3. 運用手順（`OPERATIONS.md`）

「インストールと更新」の節を書き直す。

- 専用の仮想環境：`python3.11 -m venv ~/.local/share/gleaner/venv`
- タグ付きの版を通常インストールする：`~/.local/share/gleaner/venv/bin/pip install "git+ssh://git@github.com/tetta0318/gleaner.git@v<版>"`。`-e` は使わない
- 起動は `~/.local/share/gleaner/venv/bin/gleaner` を絶対パスで指定する。作業ツリーの `.venv` からは起動しない
- 更新の手順：新しいタグを作る → 同じ仮想環境に上書きでインストールする → `gleaner status` で `install.version` を確かめる → 起動し直す
- 版を戻す手順：前のタグを指定して再インストールする（DB のスキーマを上げる版を戻すことはできない、と注意書きを付ける）
- `pyproject.toml` の `version` を `0.2.0` にし、C4 のマージ後に設計リードが `v0.2.0` のタグを作る

## テスト

`tests/workloads/test_repo_dev_protection.py` を新しく作る。一時ディレクトリで、次の 6 件を確かめる。

1. 登録したリポジトリが `state_dir` と同じなら、提出時に `repo_not_allowed`
2. リポジトリが `state_dir` を含む（`state_dir` がリポジトリの下にある）なら拒否
3. リポジトリが gleaner のパッケージの場所を含むなら拒否
4. `pyproject.toml` の名前が `gleaner` のリポジトリは、場所に関係なく拒否
5. 提出時には問題なく、実行直前に設定が変わって重なった場合は、実行直前の確認で拒否され、送信されない（模擬の実行器が呼ばれないことを確かめる）
6. 重ならない通常のリポジトリは受け付ける

`tests/ops/test_install_guard.py` を新しく作る。次の 4 件を確かめる。

1. `install_info()` に、ソース上で動いている状態を差し込める引数を用意し、`from_source=True` を返させる。その状態で `provider: "codex"` の `run` は、終了コード 2、理由コード `running_from_source` になり、DB が作られない
2. 同じ状態でも `--allow-source` なら拒否されない。実際の Codex は起動しないよう、起動の直前で止まる模擬に差し替える
3. `--fake-provider` では拒否されない
4. `status --json` に `install.version`、`install.location`、`install.from_source` が出る

## 完了条件

- 上の 10 件と全体のテストが通る
- `OPERATIONS.md` の手順どおりに一時ディレクトリの仮想環境へインストールする。その後、作業ツリーのソースを書き換えても、インストールした `gleaner --version`（または `status`）の結果が変わらないことを、設計リードが手で確かめる（RF.19）
