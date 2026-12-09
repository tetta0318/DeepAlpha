# C3　DeepAlpha 固有部分の除去と `repo-dev` ワークロード

- 仕様：[05-refactoring.md](../05-refactoring.md) の R16、RF.17 のうち `deepalpha` の部分
- 前提：C2

## 読むもの

- `src/gleaner/core/policy/config.py` のうち `deepalpha_profile` の定義だけ（`rg -n "def deepalpha_profile" src`）
- `src/gleaner/workloads/deepalpha_dev.py`（全体。改名して手を入れるため）
- `src/gleaner/ops/config.py` のうち `REAL_WORKLOADS` と `paths.repositories` の検証（`rg -n "REAL_WORKLOADS|deepalpha" src/gleaner/ops`）
- `src/gleaner/ops/wiring.py` のうち、ワークロードを登録している部分
- `rg -ni deepalpha src tests docs OPERATIONS.md README.md ARCHITECTURE.md` の結果の行

## 変更

### 1. ワークロードの改名

| 旧 | 新 |
| --- | --- |
| 種類名 `deepalpha-dev` | `repo-dev` |
| `workloads/deepalpha_dev.py` | `workloads/repo_dev.py`（`git mv`） |
| `DeepAlphaDevWorkload` | `RepoDevWorkload` |
| 定数 `DEV_KIND` の値 | `"repo-dev"` |

- 入力の形（`repository`、`verification_commands` など）、検証、作業ツリーの扱い、結果の形は変えない。`repository` は、インスタンス設定の `paths.repositories` に登録された名前を指す（従来どおり）。
- `ops/config.py` の `REAL_WORKLOADS` を `("document-synthesis", "repo-dev")` にし、検証のメッセージを "paths.repositories needs at least one repository when repo-dev is enabled" にする。
- 本番の DB はまだないので、データの移行は不要。旧名 `deepalpha-dev` のタスクを含む DB を開いた場合は、未登録のワークロードとして扱われる（既存の動作のまま）。

### 2. プロファイルの除去

- `deepalpha_profile()` を本体から削除する。本番の `PolicyConfig` は、インスタンス設定の `policy`（必須項目）からだけ作られる（現在もそうなっている）。
- テストが使っている値は、`tests/support/profiles.py` に `time_window_profile()` として移す。中身は `deepalpha_profile()` と同じにする。旧 `legacy_profile.py` の `legacy_deepalpha_profile()` も、同じファイルに `legacy_profile()` として移す。
- テストの書き換えは、import と関数名だけにする。値と期待結果は変えない。`test_deepalpha_profile_has_the_agreed_time_window_values` は `test_time_window_profile_has_the_agreed_values` に改名する。

### 3. 設定の例

- `examples/instance.json` を追加する。DeepAlpha の名前は使わない。
  - `provider: "codex"`、`policy` には時間帯ルールの合意値を入れる（`time_window_profile()` と同じ値を JSON で書く）。
  - `workloads: ["document-synthesis", "repo-dev"]`、`paths.repositories: {"example": "/path/to/repo"}`。
- `examples/README.md` に 3〜5 行の説明を日本語で書く。

### 4. 文書

- `docs/01-quota-policy.md` の「DeepAlpha プロファイル」は「時間帯ルールの運用例（`examples/instance.json`）」と言い換える。値の表はそのまま残す。
- `docs/03-execution.md` の `deepalpha-dev` は `repo-dev` に、`OPERATIONS.md` と `README.md` も同様に直す。
- 経緯の説明として「最初の利用者は DeepAlpha」と書くのはよいが、1 文書に 1 か所までにする。

### 5. 検査

`tests/ops/test_naming.py` に次の検査を追加する。

- `src/` と `tests/` に `deepalpha`（大文字小文字を区別しない）が出てこないこと
- `examples/` は検査の対象外にする

## テスト

- 作業中：`tests/workloads/`、`tests/ops/`、`tests/core/`
- 最後：全体。件数は C2 と同じになる（改名のみで、テストの増減なし）。ただし、検査の追加で 1 件増えてよい

## 完了条件

- `rg -ni deepalpha src tests` の結果が 0 件
- 実際の Codex を使わない模擬の端から端までのテスト（旧 `test_window_e2e.py` など）が、`repo-dev` の名前で通る
- `examples/instance.json` のパスを一時ディレクトリに置き換えたものを `load_config` に渡すと、エラーなく読み込める（テストで確かめる。設定の形が正しいことの確認）
