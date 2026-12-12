# Gleaner 接続パイロット v0.1

## 目的と境界

DeepAlpha の一般調査スライスを、固定したローカル資料1件で Gleaner の `document-synthesis` に渡す。DeepAlpha が依頼・問い・根拠参照を保持し、Gleaner が受理、利用枠判定、実行、チェックポイント、成果物の保存を担う。外部検索、株価データ取得、売買判断、後続スライスの自動生成はこの試行に含めない。

## 入力と提出

再利用する提出は [`fixtures/general-research-submission.json`](fixtures/general-research-submission.json)、唯一の入力資料は [`fixtures/general-research-source.md`](fixtures/general-research-source.md)。提出には `project_id`、冪等キー、ワークロード版、優先順スライス、目的、相対資料名、必須結果項目を含める。`one-source` を先に指定し、資料ごとの証拠保存と最終統合を同一タスク内のチェックポイントで確かめる。プロファイルのネットワーク無効・読み取り専用制約を維持する。

資料は Gleaner の `document-synthesis` ワークスペースルートの直下に配置する。提出の `sources` はそのルートからの相対パスであり、ルート外への参照は許さない。入力資料は合成データで、実企業・実市場の調査根拠には使えない。

## DeepAlpha から固定資料を登録する

リポジトリ直下から、データ領域に資料付きの依頼を登録し、返されたタスクIDで照会する。

```bash
python -m deepalpha --data-dir /tmp/deepalpha-pilot create \
  '固定資料だけを使い、夜間開館案の利点、負担、未確認事項を整理する。資料にない数値や事実を補わず、与件と推測を区別する。' \
  --attach docs/fixtures/general-research-source.md
python -m deepalpha --data-dir /tmp/deepalpha-pilot show TASK_ID
```

照会の `request` が提出の問い、`cycle` の `1` が初回サイクルを示す。`attachments[0].path` の `attachments/1/general-research-source.md` をタスクディレクトリからたどると、保存された資料を読める。期待する成果は[提出例の必須項目](fixtures/general-research-submission.json)にある要約（`summary`）と資料参照（`source_references`）。

## データの受け渡し

1. DeepAlpha は提出を作成し、投入前に同じ冪等キーの既存タスクを照合する。
2. Gleaner はプロファイルと提出を検証し、タスクID、選択スライス、見積りを永続化する。
3. `one-source` のターンは各資料の証拠をチェックポイントとして保存し、再開時は完了資料を再読せず残りを処理する。後続ターンが最終統合を作る。
4. Gleaner の `result.json` とチェックポイントを DeepAlpha が読み取り、タスクID・スライスIDに結び付ける。DeepAlpha は結果の状態、必須項目、資料参照が提出範囲内であることを確認してからサイクル状態を更新する。

初回運用では Gleaner の成果物を DeepAlpha のタスク領域にコピーせず、保存先への参照とハッシュを記録する。後続設計で複製・保管期間を決める。

## 再現手順

以下の `<runtime>` は DeepAlpha と Gleaner のリポジトリ外の専用ディレクトリとする。`<fixture-root>` にはこの文書の `fixtures/` ディレクトリを指定する。専用設定の `state_dir` と `artifact_root` も runtime 内に置き、`workspace_roots.document-synthesis` を fixture-root にする。ライブ試行には固定インストールから提供された `gleaner` コマンドを使い、ソースツリーの editable install からは起動しない。Gleaner の設定例は [DeepAlpha 用設定](../config/gleaner.json)、CLI とゲートは [Gleaner 運用手順](https://github.com/tetta0318/Gleaner/blob/main/OPERATIONS.md)を参照する。

```sh
gleaner --config <runtime>/live-instance.json live plan \
  --submission DeepAlpha/docs/fixtures/general-research-submission.json \
  --max-turns 3 > <runtime>/plan.json
gleaner --config <runtime>/live-instance.json live run \
  --submission DeepAlpha/docs/fixtures/general-research-submission.json \
  --confirm-live --supervised-run --max-turns 3
gleaner --config <runtime>/live-instance.json status --all
```

`live plan` と `live run` の `--max-turns` は同じ値にする。`live run` 自身が提出をキューに登録するため、そのライブ試行の前に通常の `enqueue` を実行しない。`live run` は開始ターン数を指定値にし、失敗・一時エラーの自動再試行を0にした登録を使う。通常の `enqueue` は別の再試行設定を持つため、キュー登録だけを試す場合は `<runtime>/enqueue-instance.json` と別の空の状態DBを使い、そのタスクを `live run` に引き継がない。実際のライブ実行には固定インストール、現行契約と一致する Codex 版、本人確認、利用枠ゲートが必要である。拒否時に契約ファイルや本人確認を偽装・編集しない。

このパイロットは提出、投入、結果確認を手動 CLI で行う。DeepAlpha が調査結果を取り込み、契約を検査し、次スライスと状態を自動更新する制御プログラムは設計対象であり、ここでは実装・検証していない。

## 受入条件

- `PILOT.1`: 提出が `live plan` で検証され、ワークロード、スライス、実行プロファイル、上限ターン数が表示される。
- `PILOT.2`: 実投入時に task ID と冪等性が確認でき、隔離した Gleaner 状態 DB にだけ記録される。
- `PILOT.3`: ライブ結果または拒否理由をシミュレーション結果と区別して記録する。ライブゲート拒否を成功扱いしない。
- `PILOT.4`: シミュレーションでは2段階の `sim-report` を checkpoint/resume し、最終成果物と実行レポートを確認する。

## 試行記録

2026-12-10 の隔離実行結果：

- CLI 計画: Gleaner `0.2.0`、Codex `codex-cli 0.175.0`。契約ファイルは `codex-cli 0.163.0` を記録している。
- `live plan --max-turns 3`: 終了コード0。`one-source` が先、短期300bp/週間100bp、モデル `gpt-6.1-terra` / `low`、read-only、network=false を表示。標準出力を `/tmp/deepalpha-gleaner-pilot-20261210/real/plan-3-turns.json` に保存。
- 通常の実 `enqueue`（ライブ実行とは別の登録試行）: 終了コード0、task ID `aee6ef184ed44ddd9e9464c209c0411d`、`duplicate: False`、state `queued`。状態DBは `/tmp/deepalpha-gleaner-pilot-20261210/real/state/gleaner.db`。実行は開始しておらず、枠は消費していない。このIDは通常 `enqueue` のもので、未実行の `live run` が生成するタスクIDと同じとは限らない。
- `live identity --codex-command codex`: 終了コード1、`TransportClosed`。本人指紋は取得できず、`live run` のゲートに進めなかった。Codex版も記録済み契約と不一致で、Gleaner 自体も editable/source install と表示された。これらを迂回せずライブ実行は保留した。
- 参考: Sol が別の隔離環境でこの固定資料を使い、手書き応答を返す mock App Server で document-synthesis を完了。1 checkpoint + resume + completed。成果物 `/tmp/deepalpha-sol-document-7aud83co/artifacts/10a759a19a044eb08136e22903d6a12f/result.json`、SHA-256 `d7c089e6b1f10b80c2ee39f7bc2ecb1ae41b6b4dc798ad0f099047169a33870c`。これはライブ Codex 実行ではない。
- Gleaner の `sim-report` は別状態DBと fake provider で実行。2段階で checkpoint/resume 後に `succeeded`、checkpoint_revision=2、精算2件・合計200bp。`simulation: true` の成果物 `/tmp/deepalpha-gleaner-pilot-20261210/sim/artifacts/sim-report/59376457d4c64cf38b8ec59727dde71b/result.json`、status report `/tmp/deepalpha-gleaner-pilot-20261210/sim/status-report.json`。シミュレーション用ポリシーは短期末尾240分、週次リセット前200時間とし、実ポリシー設定には反映していない。

シミュレーションは Gleaner のキュー・チェックポイント・精算・成果物経路を確認するもので、固定資料の内容理解やライブ実行の成功を示さない。
