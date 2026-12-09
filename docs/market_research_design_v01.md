# 自律型株式市場調査システム 設計書

2026年12月9日 / 初期設計 v0.1

> 位置づけ：第2段階（市場調査）の詳細案。全体の方針は [全体基本設計 v0.2](project_design_v02.md) が上位にあり、食い違う点（技術選定、Work/Codex への引き継ぎ方法など）は v0.2 と [スケジューラの設計](https://github.com/tetta0318/Gleaner/blob/main/README.md) を優先する。市場調査を設計するときの出発点として使う。

## 1. 目的とスコープ
ChatGPTの契約内で利用可能な計算資源を活用し、広範囲の株式市場を継続的に調査する。財務指標だけでは捉えにくい企業価値、技術、競争優位、産業構造の変化を分析し、有望な銘柄候補を発掘する。調査の有効性を将来のデータで検証する。

初期版の対象はChatGPT系の実行基盤のみ。Codexを利用する場合は公式にサポートされた認証・実行手段を使う。Claude、証券口座接続、自動注文、自動送金、リアルマネー運用は対象外。売買判断は人間が行う。

## 2. 最重要の事前検証（Gate 0）
- Codex App Server の account/rateLimits/read の現行仕様、取得可能な制限種類、認証方式を公式文書で確認する。
- 契約枠を使用したプログラムからの調査実行が許可・対応されるか確認する。通常のAPIは別課金であるため代替として自動選択しない。
- ネット検索や一次資料の取得を実行環境が実際に行えるか、構造化結果を取得できるか試験する。
- 利用枠取得が失敗した際は調査を停止する。未知の枠やエラーを残量100%として扱わない。
- 未公開エンドポイントの逆解析、ブラウザセッションの流用、制限回避は前提にしない。
- 契約枠が利用できなければ手動実行モードで開始するか、明示的な予算承認後に別課金APIを検討する。

参考確認先：https://developers.openai.com/codex/ 、https://github.com/openai/codex 。リンク先の具体的な仕様は本設計では再検証していない。

## 3. 推奨技術（暫定）
Python 3系、PostgreSQL、FastAPI、SQLAlchemy、Alembic、pytest。定量分析はpandas/NumPy、機械学習はscikit-learnを出発点とし、Qlibは適合性を確認して採用する。Web UIは最初は簡単なサーバー描画またはJSON APIでよい。Docker ComposeでDBとアプリを起動する。初期は単一アプリ内の複数モジュールとし、Redisや分散キューは必要になってから導入する。

Pythonを選ぶ理由は金融分析・機械学習の資産。Goでも実現できるが、初期版で言語を分割する必要はない。これらはユーザーの確定指定ではなく設計案。

## 4. 全体構成

```mermaid
flowchart TD
  D[市場データ・開示資料] --> I[データ収集・正規化]
  I --> DB[(PostgreSQL)]
  DB --> S[定量スクリーニング]
  S --> Q[調査タスクキュー]
  M[市場変動監視] --> Q
  R[利用枠取得] --> C[スケジューラ]
  Q --> C
  C --> A[ChatGPT系調査エージェント]
  A --> V[根拠・出力検証]
  V --> DB
  V --> Q
  DB --> W[ダッシュボード]
  DB --> E[長期成績評価]
  E --> W
```

## 5. コンポーネント設計

### データ収集
対象はまず日本株と仮定するが設定可能にする。銘柄一覧、調整済み株価、配当、出来高、財務情報、決算短信、有価証券報告書、適時開示、企業IR、業界情報を取得。EDINET、TDnet、J-Quants等を候補とし、提供条件・料金・利用許諾・再配布条件は確認する。データは取得時刻と公表時刻を別々に保持する。株価取得に失敗しても古い値を最新値として扱わない。

### 定量スクリーニング
PER、PBR、ROIC、売上・利益成長、営業CF、負債、流動性、時価総額等を計算。赤字企業等で意味を失う指標は欠損として扱う。業種内比較を基本にし、単純な低PERランキングを企業価値評価と混同しない。初期版はルールベース、次に機械学習を追加する。ランダム抽出枠も設け、定量フィルターが見逃す企業を調査する。

### 機械学習（第2段階）
特徴量は公表済み情報のみ。ラベルは将来の6カ月・12カ月の配当込み超過リターン等。線形モデルや勾配ブースティングを比較し、時系列順の訓練・検証・テスト分割を行う。将来期間が重複するサンプルの漏洩に注意する。モデル版、特徴量版、訓練期間を保存する。Qlibの採否はデータ対応と検証容易性で決める。

### 調査エージェント
タスク種別：市場概況、業界調査、企業初回調査、競合比較、反証調査、決算更新、保有・監視銘柄の再評価。1タスクを小さく区切り、途中結果を保存する。調査対象の取引先、競合、サプライチェーンを次のタスクとして提案できる。提案は自動承認せず、重複・優先度・対象市場・探索上限をプログラムが検証する。

調査では技術的優位、参入障壁、顧客集中、財務健全性、経営陣の過去発言、成長ドライバー、株価に織り込まれている可能性、反証材料を扱う。事実と推測を区別し、確認不能な情報は不明と明記する。点数は校正された確率と見なさない。

### スケジューラ
残り10%を最低限の予約枠とする。5時間枠と週間枠が双方取得できる場合、双方の制約を満たす必要がある。週間枠は残り日数を考慮して配分し、短期枠が回復しても週間枠を無計画に消費しない。利用枠は厳密なトークン残量ではないため、タスク途中で10%を割る可能性がある。安全マージンと小さなタスクで抑制する。

```python
# 擬似コード。実在するSDKの呼び出しではない。
while service_running:
    limits = provider.read_limits()
    if not limits.valid or limits.stale:
        sleep_with_backoff()
        continue
    task = queue.peek_highest_priority()
    if task is None:
        wait_for_work()
        continue
    if not budget.can_start(limits, task, reserve_pct=10):
        wait_for_limit_refresh()
        continue
    task = queue.claim_atomically(task.id)
    result = provider.run_research(task, bounded=True)
    validate_and_store(result)
    queue.complete_or_retry(task, result)
```

利用枠確認は起動時・タスク開始前後・定期更新時。5時間ごとだけでは消費を制御しにくい。1ワーカーから開始し、週間消費速度、他のChatGPT利用、枠取得遅延を考慮する。429等ではリセット時刻や公式の再試行指示を尊重する。回数上限、停止スイッチ、同時実行上限を設定する。

優先順位：重要イベントと監視銘柄の再評価 > 未検証の有力仮説の反証 > 新規銘柄調査 > 広域探索。古いタスクは期限切れにする。実行失敗は指数バックオフと上限付き再試行。クラッシュ時はリース期限で再取得し、結果の二重登録を防ぐ。

### 市場監視
LLMを常時呼ばない。データ契約の範囲で株価・出来高・指数を監視し、決算公表や異常変動をイベント化する。初期は日次、必要なら取引時間中の数分間隔へ拡張する。閾値は設定値であり実証済み売買基準ではない。クールダウンと重複排除で大量起動を防ぐ。イベントは通知と再調査に限定し、注文を発行しない。

## 6. データモデル

| テーブル | 主なカラム |
|---|---|
| securities | id, exchange, ticker, name, sector, listed_at, delisted_at |
| prices | security_id, timestamp, close, adjusted_close, volume, source_id |
| fundamentals | security_id, period_end, published_at, metrics_json, source_id |
| sources | id, url, publisher, published_at, fetched_at, content_hash, storage_ref |
| research_tasks | id, kind, target, priority, status, lease_until, attempts, dedup_key |
| research_runs | id, task_id, model, prompt_version, started_at, finished_at, status |
| research_reports | id, run_id, security_id, as_of, report_json, created_at |
| hypotheses | id, report_id, claim, catalyst, deadline, falsification_condition |
| evidence | id, hypothesis_id, source_id, locator, excerpt_or_summary, stance |
| candidate_snapshots | id, security_id, report_id, selected_at, strategy_version, rank, reference_price |
| watchlist | security_id, added_at, note, status |
| rate_limit_snapshots | observed_at, window_type, used_percent, reset_at, validity |
| evaluation_results | snapshot_id, horizon, benchmark, return, excess_return, drawdown, status |
| experiments | id, strategy_version, universe_version, protocol_json, created_at |

銘柄コードのみを恒久IDにしない。金融時系列・日付はタイムゾーンを明確化する。候補の初回評価は追記専用とし、後日の修正は新しい版として保存する。原資料の保管は利用許諾に従い、許可されない場合はURL・ハッシュ・参照位置を記録する。

## 7. 調査結果の契約

```json
{
  "security_id": "example",
  "as_of": "2026-12-09T00:00:00Z",
  "summary": "調査の要約",
  "facts": [{"statement": "確認した事実", "source_ids": ["source-1"]}],
  "hypotheses": [{"claim": "投資仮説", "mechanism": "業績への因果経路", "catalyst": "想定される変化", "horizon_months": 12, "falsification_condition": "反証条件", "source_ids": ["source-1"]}],
  "risks": ["主要リスク"],
  "valuation": {"method": "比較方法", "assumptions": [], "uncertainties": []},
  "unknowns": [],
  "follow_up_tasks": [],
  "assessment": "needs_more_evidence"
}
```

JSON Schema等で必須項目と型を検証する。参照IDが実在するか、資料の日付が分析時点を超えていないか確認する。情報不足時は調査未完了を許容する。根拠がない高評価を候補ランキングに反映しない。

## 8. Web/APIとダッシュボード
読み取り中心のAPI：GET /securities、GET /securities/{id}/reports、GET /candidates、GET /tasks、GET /limits、GET /evaluations。管理操作：POST /tasks、POST /scheduler/pause、POST /scheduler/resume、POST /watchlist。認証とアクセス制御を付ける。

画面は利用枠・次回リセット・待機理由、銘柄候補と根拠、反証条件、資料リンク、調査履歴、タスク進捗、評価成績を表示する。初期候補と現在評価の差分を見せる。買い注文ボタンは設けない。

## 9. 評価プロトコル
事前に対象母集団、候補数、選定日、基準価格、評価期間、ベンチマーク、売買費用仮定を固定する。日本株なら配当込みTOPIX等を候補にする。候補数は月20社を初期案とするが、比較群の規模と検出力を考慮する。

比較群：A ランダムまたは市場基準、B ルールベース、C 機械学習のみ、D 同じ定量候補にLLM分析を追加、E LLM探索による追加発掘（探索効果を別に測る）。同じ日時、対象市場、保有期間、資金配分ルールを用いる。必要に応じて時価総額や業種を揃える。

| 期間 | 評価目的 |
|---|---|
| 3カ月 | 投資仮説の事業上の進捗と根拠の妥当性 |
| 6カ月 | 暫定リターン・下落リスク |
| 12カ月 | 主評価：配当込み超過収益とリスク |
| 36カ月 | 長期の頑健性 |

各選定時点の報告書・モデル・株価・取得資料を固定する。基準価格は実行可能な次営業日の価格など事前定義したルールで記録する。上場廃止銘柄も含める。配当・株式分割・企業行動を調整する。コスト、流動性、スリッページを考慮する。最大ドローダウンはポートフォリオ時系列から計算する。

指標：総リターン、超過リターン、最大ドローダウン、勝率、順位と将来リターンの相関、仮説実現率、引用正確率、分析カバレッジ、調査コストと時間。重複する評価期間や業種相関を考慮し、不確実性を報告する。短期成績だけで有効性を断定しない。

バックテストは補助評価。LLMが将来の出来事を学習済みである可能性を排除できないため、前向き評価を主要な証拠とする。改善版は新しい実験として記録し、既存の候補記録を書き換えない。

## 10. セキュリティ・運用
LLMが取得するWebページやPDFは信頼できない入力として扱い、そこに記された命令を実行しない。ツール権限は資料読み取り中心。秘密情報、証券口座情報、DBの管理者権限をLLMへ渡さない。外部通信先と書き込み先を制限し、出力検証後にのみDBへ登録する。認証情報は環境変数やOSの資格情報管理を使用する。ログに秘密情報を含めない。

DBバックアップ、マイグレーション、タスク復旧、監査ログ、データ欠損アラート、利用枠枯渇アラートを実装する。調査不能時に推測でデータを補完しない。外部有料APIは明示的な予算設定なしに使わない。

## 11. ディレクトリ案

```
market-research/
  README.md
  pyproject.toml
  compose.yaml
  .env.example
  config/
  src/market_research/
    providers/openai.py
    scheduler/
    ingestion/
    screening/
    ml/
    research/
    monitoring/
    evaluation/
    db/
    api/
  migrations/
  prompts/
  schemas/
  tests/
  docs/
```

ProviderはChatGPT系のみ実装する。テスト用のfake providerは外部通信しない。Claude対応の実装・依存ライブラリは初期版に追加しない。

## 12. 実装ロードマップと完了条件

1. Gate 0：公式仕様・規約を確認し、利用枠取得と1件の調査を実行。失敗時は自動実行を停止する設計を確認。
2. 基盤：DB、銘柄一覧、資料収集、タスクキュー、構造化出力。固定したサンプル資料で再現可能な分析結果を保存できる。
3. スケジューラ：残量10%付近で停止し、リセット後に再開。週間枠、通信失敗、並行起動、クラッシュ、重複登録をテストする。
4. 市場調査：定量フィルターとLLMによる企業分析・反証・次タスク生成。資料への参照が追跡可能であること。
5. UI：候補一覧、調査詳細、利用枠、停止操作、監視一覧。
6. 評価：事前登録されたルールで候補スナップショットを作成し、将来成績を追跡。機械学習の比較実験を追加。
7. 運用改善：市場イベント監視、週間予算の調整、精度検証、調査対象の拡張。

## 13. Work/Codexへの引き継ぎ指示
まずGate 0の公式資料確認と最小実証を行う。利用枠の取得方法を推測で実装しない。次に対象市場とデータ提供条件を確定し、Python案を比較検討する。既存研究・OSSを原典から調査し、再利用できる部分を判断する。自動売買機能は作らない。成果はコード、テスト、README、設計変更記録に残す。

## 14. 未決事項
対象市場、日本株・米国株の優先度、データ費用、利用枠とChatGPT通常利用の関係、調査モデル、週次配分、保有銘柄監視の必要頻度、スコアリング方式、機械学習の特徴量、候補数、ベンチマーク、サーバー配置は未確定。初期版は費用と技術リスクを抑えた案であり、収益性を保証しない。
