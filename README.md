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

## 現在地

接続パイロットでは手動投入と模擬応答による再開・回収を確認しました。実装は CLI でのタスク受付と保存から始めます。[実装計画](docs/implementation_plan.md)を参照してください。
