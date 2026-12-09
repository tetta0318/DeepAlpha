# C1　Gleaner リポジトリへの切り出し（設計リード）

- 仕様：[05-refactoring.md](../05-refactoring.md) の R14、RF.16
- 前提：A 部が main にマージ済みで、作業ツリーがきれいなこと

## 手順

1. DeepAlpha の main で全テストが通ることを確かめる（終了コード 0）。
2. 履歴を切り出す：`git subtree split --prefix=scheduler -b gleaner-split`
3. 新しいリポジトリを作る：`git init /Users/tetta/IdeaProjects/gleaner`。その中で `git pull /Users/tetta/IdeaProjects/DeepAlpha gleaner-split` を実行し、ブランチ名を `main` にする。
4. Gleaner のルートに次を置いてコミットする。
   - `AGENTS.md`：DeepAlpha の `AGENTS.md` と同じ内容。ただし「スケジューラが完成するまでは」を「Gleaner の開発では」に、`scheduler/ARCHITECTURE.md` を `ARCHITECTURE.md` に読み替える。
   - `.gitignore`：DeepAlpha のものから Python、仮想環境、IDE、`.mcp.json`、`.claude/worktrees/` の行を持ってくる。
5. `.venv` を作り直して全テストを実行し、件数が切り出す前と同じであることを確かめる（RF.16）。
6. GitHub に非公開リポジトリを作って push する：`gh repo create tetta0318/gleaner --private --source /Users/tetta/IdeaProjects/gleaner --push`。ユーザーの承認は取得済み（2026-12-10）。
7. DeepAlpha 側の作業をして、コミットする。
   - `git rm -r scheduler`
   - README の「スケジューラ」の案内を、Gleaner のリポジトリ（tetta0318/gleaner）と、DeepAlpha での使い方の説明に置き換える。使い方は C3 で作る `config/gleaner.json` と、C4 で決まるインストール手順へのリンクにする。
   - `docs/project_design_v02.md` のスケジューラ設計へのリンクを Gleaner に向ける。
   - `AGENTS.md` の `scheduler/ARCHITECTURE.md` への言及を、Gleaner のリポジトリへの言及に直す。
8. DeepAlpha を push する。未 push の全コミットが対象。
9. 一時ブランチ `gleaner-split` を削除する。

## 完了条件

- Gleaner で `git log --follow src/` を実行すると、`scheduler/` 時代のコミットまでたどれる
- Gleaner の全テストの件数が、切り出す前の DeepAlpha の `scheduler/` と同じ
- DeepAlpha に `scheduler/` が残らず、README・設計書から壊れたリンクがない（`rg -n "scheduler/" README.md docs AGENTS.md` で確かめる）
