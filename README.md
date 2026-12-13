# DeepAlpha

DeepAlpha は、調査の目的に沿って候補を広く探し、比較して絞り、根拠と反証を調べて報告するエージェントです。普段の利用では、個別の資料選びや候補の承認をユーザーに求めず、結果をまとめて届けることを目指します。

最初の用途は株式市場の調査です。まず固定した資料で Gleaner に調査を1件投入し、途中成果と最終結果を回収するところまでを確かめます。

## 設計資料

- [実装計画と次回の開始地点](docs/implementation_plan.md)
- [全体要求仕様書](docs/requirements.md) — 合意済みの要求と、各機能の開発時に具体化する事項。
- [プロジェクト構成案](ARCHITECTURE.md) — コンポーネントの責務、ディレクトリ配置、最初の実行経路。

- [全体基本設計 v0.3 と次回への引き継ぎ](docs/project_design_v03.md) — 調査の流れ、DeepAlpha と Gleaner の責務、開発段階、タスク・サイクル・スライスの定義と未決事項。
- [株式市場調査の設計案](docs/market_research_design_v01.md) — 市場データ、企業比較、投資仮説の記録と評価。
- [Gleaner 接続パイロット v0.1](docs/gleaner_pilot_v01.md) — 固定資料の一般調査提出、チェックポイント・成果物の受け渡し、再現手順。
- [旧全体基本設計 v0.2](docs/archive/project_design_v02.md) — 株式調査と余剰枠による開発を中心にしていた時点の設計。

## スケジューラの設定

スケジューラは [Gleaner](https://github.com/tetta0318/Gleaner) を使います。DeepAlpha 用の設定例は [config/gleaner.json](config/gleaner.json) です。`~/.config/gleaner/deepalpha/instance.json` にコピーし、実際のパスと契約情報（契約状態ファイル、識別指紋）を設定してください。状態・成果物・作業ツリーは DeepAlpha の外に置きます。コマンドは [Gleaner OPERATIONS](https://github.com/tetta0318/Gleaner/blob/main/OPERATIONS.md) を参照してください。

## 運用（複数周・複数タスク）

詳細は [複数周運用の設計](docs/multi_cycle_ops_v01.md)（CLI、通知、手順の台本）を参照してください。

- 進め方: cron などから `python -m deepalpha --data-dir DIR dispatch --gleaner-config CONFIG --project-id PROJECT` を繰り返し呼びます（間隔は運用側で決めます。`--turns K` で一回の機会数を増やせます）。結果が `idle` なら配るものはありません。途中で終了しても次の呼出しが同じ位置から続きます。
- 照会: `show ID` は運用状態（`ops_status`）、最新の報告と差分、次の見直し時刻を返します。`events ID` はそのタスクの通知（報告確定、終端失敗、ユーザー停止）を周ごと、同じ周では発生順に JSON で返します。通知は `tasks/<ID>/events/` の不変ファイルで、期限の確認や待機では増えません。欠けた通知は `events` か次の `dispatch` で再生成されます。
- 停止: `stop ID` で停止を確定し、`drain ID --gleaner-command PATH` で停止時点で登録済みの仕事の状態を照会します。停止後に新しい登録・再送はしません。
- バックアップ: 単位は `tasks/<ID>/` 全体です。配分位置も戻すなら `DIR/dispatch.json` を加えます。実行中は進行（`dispatch`・`run`）を止めて取得してください。

## 使い方（1つの依頼を調べる）

Python 3.10 以上で動きます。追加のパッケージは要りません。

```sh
export PYTHONPATH=src
# 依頼を登録する（ID が返る）。手元の資料は --attach FILE で渡す
python -m deepalpha --data-dir DIR create '調べたいこと' --effort standard --format report
# 報告が確定するまで進める。--sources を渡すと、一覧にある公開資料を自分で集める
python -m deepalpha --data-dir DIR run ID --gleaner-config CONFIG --project-id PROJECT --sources config/sources/general-v1.json
```

- ジョブを実行するのは Gleaner のワーカー（`gleaner --config CONFIG run --once`）です。`run` と並行して繰り返し動かしてください。
- `run` の終了コードは、0 が確定、2 が途中（同じコマンドで続きから進む）、1 が失敗です。報告は `DIR/tasks/ID/cycles/1/report.md` にできます。
- 一覧には、利用規約と robots.txt を確かめた取得元だけを書きます。`check-sources` で許可の判定を確認できます。PDF を読むには `pdftotext`（poppler-utils）を入れ、一覧の `pdf_command` に設定します。
- 同じ依頼を繰り返すには `create` に `--cycles 2`（最大3）か `--repeat continuous` を付けます。

## 現在地

段階1〜7の実装を終えています。実際のウェブと実モデルでの一般調査は[合格](docs/records/stage6_general_run_20261214/record.md)し、株式調査の実例（6B-3）が残っています。詳細は[実装計画](docs/implementation_plan.md)を参照してください。
