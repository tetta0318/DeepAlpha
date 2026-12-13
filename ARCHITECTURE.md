# DeepAlpha プロジェクト構成案

DeepAlpha をひとつのアプリケーションとして構成し、Gleaner を外部の実行基盤として使う。以下は初期の配置案。実装する機能に合わせてモジュールを追加する。

## リポジトリ

```text
DeepAlpha/
├── src/deepalpha/      アプリケーション
│   ├── __main__.py     Python パッケージの起動入口
│   ├── cli/            ユーザー操作の入口
│   ├── workflow/       タスク、サイクル、フェーズの進行
│   │   ├── cycle.py     単発の一周の用途予約・役割・フェーズ・根拠の検査
│   │   ├── run.py       単発の一周の登録から確定までの有界ループと待機
│   │   ├── report.py    確定した根の判断と根拠の統合、単発の一周の終了
│   │   ├── advance.py   問いの木の進行と目次の再生成
│   │   ├── submit.py    スライスの資料配置・提出と照合
│   │   ├── collect.py   スライスの状態・成果回収
│   │   └── tree.py      問いの木の記録と状態遷移
│   ├── research/       調査・思考スライスの指示・判断の契約（標準ライブラリのみ）
│   │   ├── spec.py      スライス指示の生成・検証
│   │   ├── cycle.py     単発の一周の役割別指示
│   │   ├── report.py    最終報告の本文の生成
│   │   ├── brief.py     思考の資料 brief.md と goal の生成
│   │   ├── decision.py  decision_json の復号・検証・パス変換
│   │   └── record.py    decision.md と next.json の内容
│   ├── workspace/      タスクの読み書きと再開
│   │   ├── report.py    最終報告の保存・照合
│   │   └── tree.py      問いの木の state.json、result.md、まとめ・目次
│   └── gleaner/        外部 Gleaner との接続
│       ├── client.py    Gleaner CLI の呼び出しと共通応答
│       ├── enqueue.py   資料配置と登録
│       └── collect.py   タスク照会と成果物の検証
├── tests/              実装と対応する単体テスト
├── config/             インスタンスの設定例
└── docs/               要求仕様・設計・固定資料による試行
```

## コンポーネントの境界

| 場所 | 役割と入口 | 依存先 | ここで変えるもの |
| --- | --- | --- | --- |
| `__main__.py` | `python -m deepalpha` から CLI を起動する | cli | パッケージの起動 |
| cli | `main` が作成・照会の引数（`run --sources CATALOG`、`check-sources --sources CATALOG [--url URL ...]` を含む）を受け、結果を表示する。`create --cycles 1|2|3`（`--repeat` と排他）、`run`（回数指定は `run_task` で周をまたいで進め、`step_limit` は終了2、状態・資料の失敗は終了1で `reason`・ID・周を標準エラーに出す）、`tree --cycle N`（公開中でない周は `context.md` を更新しない） | workflow | タスク作成・状況確認の操作 |
| workflow | `create_task` と `show_task` で依頼を登録・照会し、`submit_task`（`kind` は research か thought）と `collect_task`（保存済みの種類で回収）で初回の根の提出・回収を行う。思考の判断の検証と保存は `thought.py` | workspace、gleaner、research | フェーズ移行、親子の集約、次のサイクルの開始 |
| workflow/advance.py | `advance_tree(..., fetcher=None)` はサイクルロック内で回収・判断適用・結果保存（取得ノードの未書込みの結果を先に `settle`）・スライス準備・取得の実行（`acquire.step`、取得ノードは `executable` が偽でスライスにならない）・登録を1巡し、回収は `status --all` を1回だけ呼ぶ。スライス・ノードごとの Gleaner の誤りは他に波及させず、保存後に `AdvanceError`（`errors`・`transient`）で返す。取り込みの後・準備の前に親を状態の順に判定し（`plan_digests`）、`stall` は `result.md`→状態、まとめの追加は1回の状態置換（停止点 `advance.digests_planned`）で行い、「再開する」と判定した親だけ再開を準備する。まとめノードの spec は `digest_spec`（単発の一周でも `round_spec` を適用しない）。`show_tree` は目次を再生成してパスと状態を返す。CLI は `advance TASK_ID` と `tree TASK_ID` `advance_tree(..., cycle=1, register=True)`（`register=False` は登録直前まで。停止済みは `task_stopped`。全件登録は register.py）・`show_tree(..., cycle=1, update_context=True)` が周を通し、別周の回収記録は適用しない。 | workflow の遷移・提出・回収、workspace、research、gleaner | 進行順、3A の根からの開始、登録中断からの復旧 |
| workflow/acquire.py | `step(directory, state, catalog, fetcher=None)` が `advance_tree` の「スライスの作成」と「登録」の間で、待機中の取得ノードごとに `fetches` へ `prepared` を足して状態を保存し（停止点 `acquire.prepared`）、`acquire.json` を書き、記録順に最大4件を実行する。実行は `fetch.json` があれば通信せず、なければ残った `body.bin`・`text.md` を消して再利用（同じ `type`・`url` の確定済みの成功、または一時的でない失敗）を調べ、なければ `Fetcher.fetch` を呼ぶ。書込みは本文→`fetch.json`（確定点、停止点 `acquire.body_written`・`acquire.fetched`）→状態の確定（`acquire.finalized`）→`result.md`（`acquire.result_written`）→状態の `result_sha256`。一時的な失敗の1回目は取得を `failed`、ノードを `pending` に戻し、次の準備が新しい UUID の試行2を作る。`settle` は止まった後に `result.md` が残っていない終端ノードを書く。`cycle_fetcher` は版2の一周の `Fetcher` を作る（`DEEPALPHA_WEB_FIXTURE` があれば固定ウェブ）。`verify_fetch` を再公開する | workflow/acquire_verify.py・catalog.py・inputs.py、acquire、research、workspace、failpoint | 取得の準備・実行・再利用・確定の順序、4件の上限 |
| workflow/acquire_verify.py | `verify_fetch(directory, state, fetch_id, *, result=True)` が記録の照合の5項目（`acquire.json`、`fetch.json` の識別子、`fetch_sha256`、本文のハッシュ、`result.md` の描画とハッシュ）を確かめ、外れは `InvalidTaskRecord("fetch_record_changed: ...")`。`expected_record` が状態から `acquire.json` を決定的に作る。6A-7 の報告確定前の照合に使う | research、workspace（他の workflow を import しない） | 照合の項目・理由コード |
| workflow/cycle.py | `submit_task(..., kind="thought", purpose="single_cycle")` が根の提出ロック内で用途を予約する。`submit_task(..., purpose="single_cycle", catalog=bytes)` は `--sources` の一覧を検証して1度だけ凍結し、版2の `single_cycle` を予約する。版2の一周の思考は全て spec v2。受理した `acquire` の子はそのままノードにし、実行は `workflow/acquire.py` に任せる。`advance_tree` は役割別の指示と根の判断検査を適用する。`cycle_phase(state)` は現在のフェーズを導き、`evidence_reachable(directory, state, sources)` は渡されたタスク内参照のいずれかが原資料（v2 は添付と page 取得）に到達するかを返す（規則は workflow/evidence.py） | workflow/tree.py、workspace、research、gleaner | 単発のフェーズ遷移・用途別の検査 |
| workflow/catalog.py | `load_catalog(directory, state)` が凍結した一覧の SHA-256 と構文を照合して返し（v1 は None、外れは `InvalidTaskRecord("catalog_changed")`）、`spec_version(state)`・`check_sources`・`reserve_acquisition` が版の選択、再開の照合、予約を行う。思考の提出（`prepare_submission(..., catalog=)`）と回収（`parse_decision(..., catalog=)`、外側の `decision_version` は spec の版）は advance・submit・collect・thought が使う | workspace、research、gleaner | 一覧の凍結・照合、v2 の一周の開始規則 |
| workflow/run.py | `run_cycle(data_dir, task_id, *, config, project_id, command, max_steps=120, poll_seconds=5.0, sleep=time.sleep, catalog=None, fetcher=None)`（`catalog` は `--sources` のバイト列。再開では保存値と照合） が根を登録・照合し、`advance_tree` を最大 N 回呼ぶ。進展（ノードの状態・回・試行・スライスID、適用済み判断、スライスの状態、取得の状態）がなければ注入した `sleep` で待ち、待機中はロックを持たない。終端なら `close_cycle` で確定し `closed`、上限なら `step_limit`（`waiting`・`gleaner`・`attention`・`errors` を含む）を返す。一時的な `AdvanceError` は1回の進行として数えて待ち、恒久ならそのまま送出する。木の failed・stalled は `RunError`。CLI は `run TASK_ID` で、終了値は 0 確定・2 上限（`Attention:` 行を標準エラー出力へ）・1 エラー 内部入口 `run_cycle_at(data_dir, task_id, cycle, root_slice_id, ...)` が第 `n` 周（n≥2 は呼び出し側が渡す根の UUID v4）を開いて `run_cycle` と同じ手順で走らせる。`run_cycle` は第1周のまま。 | workflow/advance.py・report.py・submit.py・cycle.py、workspace | 待機と上限の規則、再開時の設定の照合 |
| failpoint.py | 環境変数 `DEEPALPHA_STOP_AT`（`<名前>` または `<名前>#<k>`）で選んだ名前付き停止点の k 回目の `failpoint(name)` が `os._exit(86)` する。停止点に `ops.transition_saved`・`ops.cycle_prepared`・`ops.cycle_opened`・`ops.closed`、`event.written`（通知の保存の直前）、`acquire.prepared`・`acquire.body_written`・`acquire.fetched`・`acquire.finalized`・`acquire.result_written` を含む。公開は `POINTS`・`validate()`・`failpoint(name)`（パッケージの `__init__` からは出さない）。`cli.main` が引数の解析の直後に `validate()` を呼び、不正な指定は何も保存せず終了1。 | 標準ライブラリのみ（葉）。CLI は設定の検証、workflow と workspace（`InitialSubmission.save` の二段の保存の間）は停止点の呼出しに使う | 停止点を足す・動かすならここと各呼出し位置。`docs/recovery_scale_v01.md` の停止点の表と同じ順 |
| workflow/report.py | `close_cycle(data_dir, task_id)` がサイクルロック内で確定した根の判断を照合し、根拠ごとに到達した原資料を集める。v1・v2 を閉じ、v2 では報告の前にカタログと全取得を照合して外れれば `fetch_record_changed`（報告を作らず、閉じない）。報告の保存後に状態を閉じ、目次を再生成し、`{path, sha256, kind}` を返す `close_cycle(data_dir, task_id, cycle=1)` が `cycles/<n>/report.md` を書き、リンクは周内の相対パスにする。 | workflow/evidence.py、workflow/report_acquired.py、research、workspace | 終端の検査、確定と再開 |
| workflow/evidence.py | `Evidence(directory, state)` が原資料（添付と `answered` の page 取得ノードの `result.md`）を定義し、`reachable(sources)` が根の `answer` の到達（search と失敗した取得からは到達しない）、`support(sources)` が事実の主張の別の裏付け規則（子の `fact` の主張だけをたどる4つの場合。巡回・重複に安全）を返す。`fetch_counts(state)` が終了 JSON の `retrieved`・`unobtainable` を数える | workspace のみ | 原資料の定義、到達と裏付けの規則 |
| workflow/handoff.py | `previous_refs(directory, n)` が閉じた周の報告・最終判断・結果を SHA-256 で照合し（不一致は `previous_cycle_invalid`）、点検で始まる周（`origin["probe"]`）の `handoff.md` に変化した URL（最大20件）を加える。`prepare_cycle_inputs(data_dir, task_id, cycle, root_slice_id, source=None, trigger="count")` が `handoff.md`・（継続は）`review-source.md` と周の `origin`（`material` に path・SHA・bytes）を冪等に保存し、`verify_origin` が Gleaner 呼出し前に再照合する。`handoff_too_large`・`cycle_transition_conflict` を返す | workspace、research、gleaner | 前周から渡す内容・照合 |
| workflow/changes.py | `publish_changes(directory, task, state, decision, report, *, closed)` が継続（continuous）の第2周以降だけ、報告の後・周の確定前に `changes.md` を公開・再検証し `{path, sha256}` を返す（他は None）。相違・欠落は `change_report_conflict`。停止点は既存の `report.written`・`report.closed` を使う。 | research/changes.py, workflow/handoff.py | 差分を作る周の条件を変えるならここ |
| workflow/multi_cycle.py | `run_counted(data_dir, task_id, *, config, project_id, command, max_steps, poll_seconds, sleep, catalog, fetcher)` が回数指定（上限3、4以上は `cycle_count_unsupported`）を一周ずつ進める。`.ops.lock` 内で遷移（予約→`prepare_cycle_inputs`→`ops.json` の置換）を冪等に行い、根UUID・前報告SHAを予約してから使う。1回の呼出しの `max_steps` は全周で共有し、周を閉じて残りが0で次周が残る場合は `step_limit` 継続は `run_continuous(..., clock)`：一呼出しで一周だけ閉じ、`outcome`（報告と差分の参照）の保存後に `ops.json` を `waiting_review`・`next_review_at = closed_at + H` にする。待機中の呼出しは先に `periodic_review` で判定し、期限前・変化なしは何も読まず始めず終了0。保留があれば時刻を待たず `open_review_cycle` で次周を開く | workflow/run、workflow/handoff、workflow/review、workspace/ops | 周の切替、遷移の予約と再開 |
| workflow/review.py | 遷移と `origin["material"]` に資料の由来（`kind`・`name`・`received_at`、絶対パスは含めない）を保ち、報告の「今周の不変コピーと由来」と `changes.md` のリンク名に使う。`request_review(data_dir, task_id, file=None, *, clock)` が `unchanged`／`pending`／`already_pending`（`review_pending`・`review_source_conflict`・`review_source_invalid` は `ReviewError`）を返し、`periodic_review` が期限判定（期限前は読まない、変化なしは `no_change` で期限更新）、`open_review_cycle` が第1周または保留資料の次周を遷移の予約から開く。時計は注入（UTC・RFC 3339・秒・Z）。`ops.json` の変更は `.ops.lock` 内で一度の置換 | workflow/handoff、workflow/probe、workspace/ops、workspace/review | 継続の見直し受付・重複判定・資料の消費 |
| workflow/probe.py | `probe_step(directory, ops, now, fetcher=None)` が v2 の継続の待機中に、直前の確定周の取得ノード（根拠の page、search、他の page の順、同じ type・url を除き先頭20件）を同じ `Fetcher`（凍結した一覧・robots・間隔）で取り直し、`text_sha256` を前回の点検（なければ `fetch.json`）と比べて `review/probes/<周>-<連番>.json` を一度だけ保存する（本文は保存せず Gleaner は呼ばない）。変化があれば `transition` に点検の参照を保存（`ops.transition_saved`）し、保存済みで未使用の変化記録は取り直さず再採用する。結果は `changed`／`unchanged`／`probe_failed` | acquire、workflow/acquire、workflow/evidence、workspace/review | 取得元の点検、次周の起点 |
| workflow/outcome.py | `classify(decision, n, max_cycles)`（根の `stop` は `closed/limited`、未確認点なしは `sufficient`、あれば `n<max` で `next_cycle/questions_remain`、`n=max` で `closed/cycle_limit`）と `outcome_record(...)`（判断スライス・報告・判断・結果の参照と確定時刻）。`close_cycle` が回数指定・継続のときだけ閉じる保存と同時に `outcome` を書く（継続は常に `waiting_review/review_scheduled`、確定時刻は注入時計、差分の参照 `changes` を含む） | 標準ライブラリのみ | 終了理由の判定 |
| cli/review.py | `review ID [--file FILE]`（`request_review` の JSON、失敗は標準エラーに `reason`・タスクID・周）、CLI 唯一の時計 `now()`（テスト入口だけが差し替える。本番に切替なし）、理由コードの一覧 `REASONS` | workflow | 継続の CLI と標準エラーの理由 |
| workflow/report_acquired.py | `verify_records(directory, state)` がカタログと全取得を照合し、`acquired_view(...)` が v2 の報告の追加節（取得条件、主張、取得した資料、取得できなかった資料）の材料を集める | workflow/evidence.py、workflow/acquire_verify.py、workflow/catalog.py、research | 追加節の内容、確定前の照合の範囲 |
| research/sources.py | `parse_catalog`・`normalize_url`・`match_source`・`is_search_endpoint`・`resolve_request`。違反は `CatalogError`・`SourceRequestError` | 標準ライブラリのみ | 情報源一覧、URL の許可、取得要求の解決 |
| acquire/transport.py | `Transport`・`TransportResponse`・`TransportError`・`HttpsTransport(resolver, connector, tls)`。検査した最初のアドレスだけへ接続し、解決・読み取りを `deadline` で打ち切る | 標準ライブラリ、`deepalpha.research` | 通信の安全（SSRF・DNS 再束縛・遅い応答・本文の上限）を変えるならここ |
| acquire/robots.py | `parse_rules`・`allows`。RFC 9309 の最長一致と Crawl-delay | 標準ライブラリのみ | robots.txt の解釈を変えるならここ |
| acquire/fetch.py | `Fetcher.fetch`・`check_url`・`Clock`・`HostStore`・`TRANSIENT_CODES`。各ホップの検査、間隔、理由コード | acquire 内、`deepalpha.research` | 取得手順・理由コードを変えるならここ |
| acquire/extract.py | gzip の上限付き展開、HTML・テキスト・JSON・PDF（外部コマンド、環境は PATH と LANG のみ）の抽出 | 標準ライブラリのみ | 抽出の形式を変えるならここ |
| acquire/fixture.py | `FixtureTransport`・`VirtualClock`。応答表から返す偽と、プロセスをまたぐ仮想時計 | 標準ライブラリ | CLI 試験用の固定ウェブ資料を変えるならここ |
| tests/support/fake_web.py | `forbid_network()`（実通信を失敗させる）、`FakeTransport`・`FakeClock`・`MemoryHosts`・`manifest` | acquire | 取得の試験の偽物を変えるならここ |
| workflow/sources_check.py | `check_catalog(data, urls=())` が一覧を検証し、各情報源の起点と指定 URL の `check_url` の結果を返す。ホストの記録はメモリ内（タスクには書かない）、通信と時計は `web_environment()`（`DEEPALPHA_WEB_FIXTURE` の規則） | acquire、research | `check-sources` の動作を変えるならここ |
| docs/fixtures/web/ | 架空の自治体と図書館のサイト（起点、検索結果、報告ページ、PDF、404、robots 禁止）、応答表 `responses.json`、情報源の一覧 `catalog.json` | — | 6B-1 の固定ウェブ資料を変えるならここ（PDF の抽出コマンドは試験が差し替える） |
| tests/support/web_model.py | `web_model(case)`・`WebScenario`・`Plan`：受け取った資料（検索結果のリンク、百分率の行、増・減の語）だけから v2 の判断を選ぶ偽の応答 | support | 通し試験の偽のモデルを変えるならここ |
| tests/support/fake_pdftotext.py、tests/support/nonet/ | 偽の PDF 抽出コマンド、CLI の別プロセスで実通信を失敗させる `sitecustomize` | — | 通し試験の補助 |
| tests/cli/test_acquire_e2e.py | 6B-01〜03：固定ウェブ資料での `run` の通し、数値だけ変えた別タスク、`check-sources` | support | 通し試験を変えるならここ |
| research/report.py | `render_report(task, decision, evidence, decision_path, acquired=None)` が根の回答・解決済みの参照から決定的な Markdown を作る。`acquired` があれば v2 の追加節を加える（なければ段階4と同じバイト列）。`page_label(title, final_url)` がウェブ由来の文字列を1行に平らにし ASCII 記号を `\` でエスケープして、題名や URL が行・見出し・リンクを加えられないようにする | 標準ライブラリのみ | 報告の見出し・相対リンク・限定報告・ウェブ由来文字列の無害化 |
| workspace/report.py | `write_report(directory, text, *, verify_only=False, cycle=1)` が `cycles/<n>/report.md` の報告を一度だけ公開して SHA-256 を返す。内容の相違は `ResultConflict`。木の結果と原子的な公開処理を共有する | 標準ライブラリのみ | 報告の保存と照合 |
| (同) `write_changes(directory, text, *, verify_only=False, cycle)` | `cycles/<n>/changes.md`（n≥2）を一度だけ公開。相違は `ResultConflict`。 | workspace/report.py | 差分の公開を変えるならここ |
| workspace/ops.py | `ops.json`（`version: 1`）の `new_ops`・`load_ops`・`save_ops` とタスク直下の `.ops.lock`（`lock_ops`。周のロックより先に取る）。単発のタスクには作らない。任意キー `failed`（周・理由・時刻、初回の終端失敗を固定）だけを加えて許す | atomic、errors | 運用状態・ロック |
| workflow/allocation.py | `choose(position, candidates)` が `high, normal, high, low, high, normal, high` のリングから重み付きで一件を選び（空の階級は飛ばし、同階級は前回の次の正規UUID辞書順）、`(task_id, 次の位置)` を返す。候補ゼロは `None`（位置不変）。`new_position()`。ファイルに触れない（7C-01） | なし | 配分の比率・順序 |
| workspace/dispatch.py | `DIR/dispatch.json`（`version: 1`、位置、階級ごとの前回ID、予約）と `.dispatch.lock`（`lock_dispatch`。`.ops.lock`・周ロックより先）。`reserve(data_dir, pick, describe)` が選択と予約を1回の置換で保存し、既存予約は同じ内容で返す。`settle` が位置更新と予約解除を1回で置換、`release` は位置を動かさず解く。`load_dispatch` は厳密に検査し破損は `InvalidTaskRecord`（7C-02） | atomic、errors（workflow には依存しない） | 共有位置・予約の保存と復旧 |
| workflow/dispatch.py | `dispatch(data_dir, *, config, project_id, command, turns=1, catalog=None, fetcher=None, clock)`。一機会ごとに `.dispatch.lock` 内で全タスクを一巡（`run_*(register=False)`：回収・判断適用・確定・見直し期限・準備・取得まで、enqueue なし）→ `allocation.choose` → `reserve`（`dispatch.reserved`）→ `.ops.lock` 内で `mark_attempt` と登録 → `settle`（`dispatch.settled`）。既存予約は一巡より先に同じキーで再開し、停止済みなら `release`。一時エラー・恒久エラーの選択は `settle` で位置だけ進めてそのタスクを呼出しから外す。結果は `status`（progress/idle）、`opportunities`、`errors`（reason, transient）、`excluded`（stopped, other_project, unsupported_task_format, root_purpose_conflict）（7C-03・04） | allocation、multi_cycle、run、register、kinds、workspace | 配分の接続・予約の再開・集計 |
| workflow/register.py | `register_prepared(directory, state, command, *, key=None, limit=None)`（`advance_tree` の全件登録を移し、各登録の直前に停止記録を検査）、`find_slice`・`next_prepared`（登録待ちの先頭と冪等キー）、`AdvanceError`・`slice_error`。周ロックは呼出し側 | submit、workspace | 登録の一件化・停止の検査 |
| workflow/kinds.py | `unsupported_reason(directory, task)`：1A 形式は `unsupported_task_format`、一般の根（研究の根・用途のない思考の根）は `root_purpose_conflict`、根のないタスクは対象。読むだけ | workspace | dispatch・stop の対象判定 |
| cli/dispatch.py | `dispatch --gleaner-config --project-id [--gleaner-command] [--turns K] [--sources]`。JSON の集計を標準出力、恒久エラーがあれば終了1、一時エラー・idle は0。K は正の整数（引数エラー2） | workflow | dispatch の入口 |
| workspace/stop.py | `stop.json`（`publish_stop` は不変公開で先勝ち、`is_stopped`・`load_stop`）、`drain.json`、dispatch 経由の送信可能性 `attempts.json`（`mark_attempt` は呼出し前に記録、`attempted_keys`）。標準ライブラリのみ（7C-05・06） | atomic、errors、report | 停止・照会記録の保存 |
| workflow/stop.py | `stop_task` は `.ops.lock` → 現周ロックの順で走行中の一巡を待ち、`stop.json`（時刻・周・直近の報告・prepared/registered/unknown）を公開（`stop.recorded`）後に `ops` を `stopped/user_stopped` へ。完了済み `closed` はそのまま返す。`ops.json` のない単発も初回の管理として採用する。`drain_task` は既知IDだけ照会し終端の原状態を保存、再送・適用・確定をしない。`stopped_result`・`STOPPED` | kinds、review、workspace、gleaner | 停止の確定と遅着の照会 |
| workspace/events.py | `events/<n>-report.json`・`<n>-failed.json`・`<n>-stopped.json`（`{task_id, cycle, type, reason, at, report, changes}`）。`write_event` は不変公開（同じ記録の再書込みは同じバイト列、異なる記録は `InvalidTaskRecord`）、`load_events` は周、同周内は時刻・種類順。標準ライブラリと workspace 内のみ（葉） | report、errors | 通知の保存形式を変えるならここ |
| workflow/events.py | `sync_events(directory, task_id)` が正本（周の `outcome`、`ops.json` の `failed`、`stop.json`）から欠けた通知を再生成する唯一の関数（`event.written` の後に保存、ロックなし）。`list_events` は同期後に全件を順に返し、`ops.json` のない単発の閉じた報告・失敗は書込みなしで `at: null` として導く。`run_counted`・`run_continuous`・`_settle`・`_fail`・`dispatch` の巡回・`stop_task` から呼ぶ | workspace、failpoint | 通知の種類・導出を変えるならここ |
| cli（`events ID`） | `events ID` は `task_events` の結果を JSON 配列で出す（停止後も可）。`show ID` の運用キーは `show_task` | workflow | 通知の照会 |
| cli/stop.py | `stop ID`、`drain ID [--gleaner-command]`。stop は記録（または closed の報告）を、drain は `outstanding, terminal, unknown, errors` を出し、`errors` があれば終了1 | workflow | 停止系の入口 |
| workspace/review.py | `read_source(path)` が通常ファイル・リンクなし・UTF-8・空でない・1 MiB 以下を一度の読み取りで検査し、`store_source(dir, data)` が `review/sources/<sha256>.md` を不変に公開し、`read_stored` が照合する。`save_probe`／`read_probe`／`probe_records` が点検の記録（`review/probes/`）を不変に保存・照合・列挙する。`ReviewError(code)` は `review_source_invalid` ほか | atomic | 見直し資料の読み取り・不変コピー |
| workspace/submission.py | `InitialSubmission(directory, slice_id=None, cycle=1)`（`__init__` から import）が周 `n` の登録・回収・スライス・取得ファイル・カタログ・ゲーミナー状態と `input_file` を扱う。`input_file` は今周の `slices`/`fetches/<id>/result.md` と添付だけを許し、別周・`..`・リンクを `InvalidTaskRecord` で拒む。`lock_submission(directory, cycle=1)`（パッケージの `lock_initial_submission(data_dir, task_id, cycle=1)` が包む）。`lock_tree`・`regenerate_index(..., update_context=True)`・`load_state`・`save_state` も周を指定でき、過去周の目次は `update_context=False` で `context.md` を動かさない | atomic・errors・fetch・tree | 周別の保存の配置・入力参照の規則を変えるならここ |
| workflow/submit.py・collect.py | `prepare_submission` が指示・資料・入力サイズとハッシュを確定し、`register_submission` が保存した提出を照合する。`collect_slice(..., status=None)` がスライスごとの回収を行い（一括照会の結果を受け取れる）、思考の受理・拒否は thought.py が記録する `submit_task(..., cycle=1, root_slice_id=None)`・`collect_task(..., cycle=1)` が周を通す。キーは `deepalpha:<task>:<n>:<slice>`、資料は `deepalpha/<task>/<n>/<slice>/`。第1周の根 ID はタスク ID、第2周以降は渡された UUID v4。別周の提出記録は回収しない。 | workspace、research、gleaner | 根と子の提出、試行間での入力の再利用、Gleaner 成果の取り込み |
| tests/support | `Scenario` が固定成果物と CLI プロセスを用意する。`auto.Responder` は注入する sleep として、登録済みスライスを待機→部分→完了と進める状態付きの偽。fake_gleaner.py は登録キーと状態を保持し、`faults.json` の誤り注入・`calls.jsonl`・`scheduler.json` に対応し、`auto` の台本は行動 `fail` と参照シナリオ R（`reference_script`）を持ち、recovery.py は呼出し前の状態で停止対象を選び、invariants.py は保存記録と偽のキュー・ログから INV-1〜7 を検証し、scale.py は規模の検証の台本（49事例の例外、深さ d・枝数 b の木）と添付の作成を持つ。`auto` の台本は5要素目に根拠の位置を返せ、`Scenario.inputs(slice_id)` は資料ごとの（Gleaner 上のパス、役割、本文）を返す | 標準ライブラリ、テスト対象の CLI | 進行の結合テスト、停止点と再開 |
| workflow/tree.py | `workflow.tree` の `new_tree` で根を初期化し、`apply_next`・`collect_node`・`abandon_blocked` で判断・回収結果を反映する。`executable`・`prepare_slice`・`mark_submitted` で回と試行を進め、`stall` で停止、`new_node` でノードを作る。`INPUT_LIMIT`・`resume_items`・`input_sha256` は inputs から再公開する | 標準ライブラリ、workflow/inputs | 親子と依存、再開の可否（`digests` を含む）、再試行と終端の条件 |
| workflow/inputs.py | `slice_inputs(state, node, slice_id, current)` が再開（上位項目）とまとめノードの入力を並べ、`resume_items`・`input_sha256`・`slice_path` を出す。tree を import しない | 標準ライブラリのみ | 入力の順序と役割・ラベル、上位項目の置換 |
| workflow/digest.py | `FANIN = 10`、`plan_digests(state, node_id)` が wait・resume・stall・digest の判定と組分けを返し、`add_digests` がまとめノードを加えた写しを返す。純粋な関数 | tree と標準ライブラリのみ | 集約の契機、組の大きさ、まとめノードの記録（`digest_of`・`members`、`inputs` は親の `decision.md` と組の `result.md`） |
| research | `render_brief(..., catalog=None)`・`thought_goal` で思考の資料と goal を作る（spec v2 は `## 情報源` と goal v2、v2 の brief は catalog 必須、まとめノードを除く）。公開入口は research/__init__.py にまとめる | 標準ライブラリのみ | 思考の資料と goal |
| research/spec.py | `root_research_spec`・`root_thought_spec`・`child_spec`・`resume_spec` は `spec_version`（既定は1）で生成し、`validate_spec` は版ごとに検証する | 標準ライブラリのみ | 子の種類と取得結果の入力パス |
| research/decision.py | `parse_decision` が指示と同じ版の判断を検証し、参照をタスク内パスに変換する。v2 はキーワード引数 `catalog` が必須 | research/sources.py | 取得要求の正規化と主張の検証 |
| research/record.py | `plan_next`・`render_decision_record` が受理済みの判断から next.json と decision.md の内容を作る | research/spec.py | 子の取得要求と回答の主張の記録（[判断の契約 v2](docs/source_acquisition_v01.md#判断の契約-v2)） |
| research/cycle.py | `cycle_spec(base, *, role, effort, output_format)` で生成済みの指示に役割を適用する（`spec_version` 2 は取得を含む v2 の役割。`EVIDENCE_V2`・`CLAIMS_V2` はまとめと共有）。根は順に `root_preliminary`・`root_planning`・`root_summary`、前調査の思考は `preliminary_start`・`preliminary_resume`、枝は `branch`、調査は `research_leaf`。役割は workflow が選ぶ | research/spec.py | 回ごとの行動、子の種類、完了条件（[単発の一周](docs/single_cycle_v01.md#回ごとの指示)） |
| research/digest.py | `digest_fields(..., spec_version=1)` がまとめの問いと固定の完了条件6件（v2 は根拠と主張の文を加えた8件）を、`digest_spec(..., spec_version=1)` が `answer` だけのまとめの spec を作る | 標準ライブラリ、research/spec、research/cycle | まとめの文面・spec |
| research/handoff.py | `render_handoff(cycle, report, decision_ref, decision)` が UTF-8/LF の決定的な引継ぎ（回答先頭2000字、未確認点全件、根拠先頭3件の note 200字、64 KiB 上限）を作る | 標準ライブラリのみ | 引継ぎの文面と省略規則 |
| research/changes.py | `render_changes(previous, current, material=None)` が二つの確定判断（結論・区分・未確認点の文単位）から決定的な `changes.md` を作る。根拠・スライスIDの差は数えず、参照だけ載せる。ファイルに触れない。 | research/report.py の表示と同じ規則 | 差分の見出し・比較規則を変えるならここ |
| research/material.py | `reason_text(code)` が理由コードの説明を返す（報告も共有する）。`render_material(node, fetch, text=None)` が取得ノードの result.md を決定的に作る（answered は text 必須、failed は理由コードの説明つき） | 標準ライブラリのみ | 取得資料の見出しと失敗の文面 |
| workspace | `InitialSubmission.read_catalog`・`freeze_catalog` が `sources/catalog.json` を1度だけ書く（research を import しない）。`save_task` と `load_task` で依頼・状態を保存・再読込し、添付の取り込みとタスクの公開を管理する。`lock_initial_submission` で初回提出と回収結果の記録を排他更新する。スライスごとの `spec.json`・`brief.md`・`decision.*`・`next.json`・`rejection.json`・`submission.json`・`collection.json`・`result.md` は `slice_file`・`write_slice_file`・`read_slice_file` で保存し、`input_file` で添付・スライスのファイル・`cycles/1/fetches/<id>/result.md` だけを解決する。取得のファイルは `workspace/fetch.py` の `FetchFiles`（`fetch_file`・`write_fetch_file`・`read_fetch_file`・`remove_fetch_file`、名前は5つに限る）、ホストの記録は `HostRecords`（`sources/hosts/<host>.json`、名前を検証し置換で書く）。`atomic.py` が置換書込み、`errors.py` が `InvalidTaskRecord` を持つ | タスクのデータ領域 | ファイル配置、証拠への参照、引き継ぎの更新 |
| workspace/tree.py | `refresh_context` が `ops.json` のあるタスクの `context.md`（周・状態・待機理由・最新の報告と差分）を書き直す（`ops.json` のない単発は変えない）。 `lock_tree` でサイクルのロックを取り、`load_state`・`save_state`（アトミック置換）で木の状態を読み書きする。`write_result` で終端ノードの `result.md` を1度だけ書き（異なる内容は `ResultConflict`）、`write_result` は取得ノードでは渡された本文をそのまま1度だけ書く。`regenerate_index` でまとめ・`tree.md`・`context.md` を状態から再生成する（取得ノードは「取得：<問い>（<状態>）」で `result.md` にリンクし、URL か「検索「語」」を併記、まとめノードの `## まとめた結果`、親の `## 中間まとめ`、全思考ノードの `## 入力の大きさ`、目次のまとめの行を含む）。状態は dict で受け取る。公開入口は workspace の `__init__`（`task_directory` を含む） | 標準ライブラリのみ（research・workflow・cli を import しない） | 木の保存形式、result.md・まとめ・目次の文面 |
| gleaner | `build_document_submission` で資料参照を検証し、1スライスを document-synthesis v1 の提出データに変換する（必須項目 `required_fields` と `slices` を指定でき、既定は調査用）。`enqueue_document` で Gleaner CLI に登録する。`document_status`・`document_statuses`（`status --all` を1回で照会）と `document_result` で状態と成果を確認する。`GleanerError` は `code` と `transient`（一時的か）を持つ | Gleaner の提出契約と公開CLI | 提出形式、冪等キー、資料配置、応答・成果物の確認 |

4フェーズは workflow が管理する進行状態。フェーズ分けは前調査のまとめを受け取る思考1件を基本とする。本調査では思考が枝を作り、調査は葉として実行する。たとえば、まとめ中に資料の食い違いが判明したら、思考スライスが確認すべき問いを返す。workflow がそれを調査スライスとして投入し、完了後に報告の作成を再開する。利用枠の判定・実行時刻・試行の精算は Gleaner が担う。

## 実行データ

リポジトリ外のデータ領域に `tasks/<task-id>/` を作る。直下に依頼、任意の添付、スケジュール、現在の引き継ぎを置く。`cycles/<n>/` に各周の進行状態、スライス別の結果、親ごとのまとめ、最終報告を保存する。Gleaner の実行記録とはタスクID・成果物参照で対応付ける。作成時は添付、スケジュール、初回サイクルの状態を書き込んだ後、`task.json` を公開する。1Aで作成したタスクの照会では依頼条件の既定値を返す。具体的なファイル名は[タスクごとの作業ディレクトリ](docs/project_design_v03.md)を参照。

## 最初に通す経路

固定資料付きの依頼を CLI で受け付け、workflow が1件の調査スライスを投入する。Gleaner が返した結果を回収し、workspace に保存して CLI から確認できれば、各コンポーネントの境界を一度通せる。その後、思考スライスが追加調査を作り、親の問いに答えて報告するところまで広げる。既存の試行結果は[Gleaner 接続パイロット](docs/gleaner_pilot_v01.md)に記録している。
