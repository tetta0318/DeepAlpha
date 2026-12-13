# 段階4 実モデルでの節目 — 実行記録

- 実施: 2026-12-13 07:46〜08:04 JST（2026-12-12T22:46〜23:04Z）、Sol
- 定義: `docs/single_cycle_v01.md#実モデルでの節目`、固定資料と実行条件は `docs/gleaner_pilot_v01.md#再現手順`
- 隔離領域: `/tmp/claude-1000/sol-4real/`（DeepAlpha・Gleaner のリポジトリは変更していない。`git status` は空）
- 全コマンドの argv・開始/終了時刻・stdout・stderr・終了値は `logs/NNN-<label>.{cmd,start,end,out,err,rc}` に保存。

## 版

| 項目 | 値 |
| --- | --- |
| DeepAlpha | main `7f9e56e8647e1ad59cd62fc370e922e9e7533cb5`（`PYTHONPATH=/home/nemu/dev/DeepAlpha/src`、Python 3.12.3） |
| Gleaner 実行体 | 固定インストール `~/.local/share/gleaner/venv/bin/gleaner`、0.2.0（タグ `v0.2.0`、`b545b291586dad7b1faeb25b9380ac04bbeff177`）。`status` の `install.from_source: false` |
| Gleaner 契約 | `/home/nemu/dev/Gleaner-integration/contract/status.json`（Gleaner main `a3c3b64`、SHA-256 `878b2ff0d57ad6b4e7062c366026bde9ef6bcd73a492650e2ed87d632604a6e8`）。`binary_version: codex-cli 0.177.3`、`mapping_revision: codex-0.163.0-r1`、`supervised_turn_verified: true` |
| モデル実行環境 | `codex-cli 0.177.3`（`/home/nemu/.nvm/versions/node/v26.15.0/bin/codex`）、プロファイル `gpt-6.1-terra` / effort `low` / `default`、ChatGPT plus |
| 本人確認 | `live identity` 成功、指紋は設定値と一致 |

2B と同じ組合せ（固定版の実行体＋ Gleaner-integration の契約）を使った。2B の `sol-2b/instance.json` を `instance.json` に複製し、`paths`（state_dir・artifact_root・workspace_roots）だけを本領域に変えた（差分は3行）。本人確認・契約・プロファイル・ポリシーは2Bのまま、時間帯の項目と kickstart はない。`instance.json` SHA-256 `5053b9f59f04a415db8ab42409e15a9878f3bc16c06d758bcc029afcd904ee9c`。

## 依頼条件と原資料

- task_id `59452398-d725-405e-a218-9b7b1bbea135`、project_id `deepalpha-general-research-pilot`
- 依頼文: 「固定資料だけを使い、夜間開館案の利点、負担、未確認事項を整理する。資料にない数値や事実を補わず、与件と推測を区別する。」（パイロットの依頼文）
- effort `standard`、format `report`、scope `null`、priority `normal`、繰り返し `once`
- 添付1件: `general-research-source.md`。原本 `docs/fixtures/general-research-source.md` と保存版 `attachments/1/general-research-source.md` は同じ SHA-256 `7fa1b35eff242e175226a557bf7b04cec9f145a5eeae1ce4399d38f8ca3e9258`（857 B）

## 実行したコマンドと終了値

T=`59452398-…`、DA=`python3 -m deepalpha --data-dir /tmp/claude-1000/sol-4real/data`、G=`~/.local/share/gleaner/venv/bin/gleaner --config /tmp/claude-1000/sol-4real/instance.json --json`。

| # | 時刻 JST | コマンド | 終了 | 結果 |
| --- | --- | --- | --- | --- |
| 001 | 07:46:42 | `gleaner --json live identity --codex-command codex` | 0 | 指紋一致 |
| 002 | 07:46:44 | `G run --dry-run --live-quota-read` | 0 | `empty_queue`、gate `live_run_would_be_allowed: true`、拒否理由なし |
| 003 | 07:46:49 | `G status --all` | 0 | 空、from_source false |
| 004 | 07:46:53 | `DA create '<依頼文>' --effort standard --format report --attach docs/fixtures/general-research-source.md` | 0 | T |
| 005 | 07:46:56 | `DA show T` | 0 | 条件を確認 |
| 006 | 07:47:01 | `DA run T --gleaner-config instance.json --project-id deepalpha-general-research-pilot --gleaner-command <固定版 gleaner> --max-steps 3 --poll-seconds 2` | 2 | preliminary（根を登録） |
| 007 | 07:47:08 | `G run --dry-run --live-quota-read` | 0 | dispatchable、gate 許可 |
| 008 | 07:47:14 | `G run --once` | 0 | fcc97b9d succeeded、100 bp |
| 009 | 07:48:17 | `DA run T …（同じ引数、--max-steps 4）` | 2 | preliminary |
| 010 | 07:48:28 | `G run --once` | 0 | 2e1c6403 succeeded、100 bp |
| 011 | 07:49:25 | `DA run …` | 2 | preliminary |
| 012 | 07:49:36 | `G run --once` | 0 | ef3a6e86 checkpoint continuation（one-source）、100 bp |
| 013 | 07:50:22 | `DA run …` | 2 | preliminary |
| 014 | 07:50:31 | `G run --once` | 0 | ef3a6e86 succeeded、100 bp |
| 015 | 07:51:24 | `DA run …` | 2 | preliminary |
| 016 | 07:51:30 | `G run --once` | 0 | 24a1ea30 succeeded、100 bp |
| 017 | 07:52:31 | `DA run …` | 2 | planning |
| 018 | 07:52:36 | `G run --once` | 0 | c4aeb1c5 succeeded、100 bp |
| 019 | 07:53:53 | `DA run …` | 2 | research |
| 020 | 07:53:59 | `G run --once` | 0 | f15f8ab4 succeeded、100 bp |
| 021 | 07:55:01 | `DA run …` | 2 | research |
| 022 | 07:57:54 | `G run --once` | 0 | d2190886 **outstanding**（`unresolved_attempt` / `ambiguous_zero_delta`）。ターンは `completed`、結果は記録済み、週間枠が 21%→21% で差分0 |
| 023 | 07:59:39 | `DA run …` | 2 | research（DeepAlpha 側は待機のまま） |
| 024 | 08:00:27 | `G reconcile af8edc272c8b476780d8082a948770f4 --evidence evidence/af8edc27….json --reason "…" --actor sol --conservative-charge-bp 200` | 0 | d2190886 succeeded、200 bp |
| 025 | 08:00:32 | `G run --once` | 0 | 87069c98 succeeded、100 bp |
| 026 | 08:01:45 | `DA run …` | 2 | research→synthesis |
| 027 | 08:01:50 | `G run --once` | 0 | c708b151 succeeded、100 bp |
| 028 | 08:03:08 | `DA run …` | **0** | `closed`、kind `answered`、report `cycles/1/report.md`、sha256 `d973d671…eab59`、steps 1 |
| 029 | 08:03:53 | `DA run …`（closed の再実行） | 0 | 同じ report・同じ sha256、steps 0 |

ほかに、各反復で非終端タスクを知るため `G status`（読み取りのみ）を実行し、Gleaner 状態DBを読み取り専用（`mode=ro`）で照会した。これらはログに含めていない。

**照合（024）について。** 022 の試行は `completed` だが、週間枠の整数精度（100 bp）未満の消費で精算が `ambiguous_zero_delta` になり、ワーカーは `attempt_outstanding` で後続を出さない。これは契約 README（`contract/README.md` の監視付きターン3）と同じ既知の挙動で、OPERATIONS.md の運用者照合（フェーズ2の `reconcile`）が正規の経路。ゲートや契約・本人確認は変えていない。証跡 `evidence/af8edc272c8b476780d8082a948770f4.json` は状態DBの試行行（`terminal_status: completed`、精算診断）をそのまま写したもの。消費額は予約全額 200 bp を保守的に計上した（README の前例は 100 bp）。

## task・cycle・スライスと Gleaner タスクIDの対応

cycle 1。パスはタスクディレクトリ `data/tasks/59452398-…/` 基準。成果物の参照は `artifacts/<Gleaner task>/result.json`（実ファイルのハッシュと `collection.json` の記録が全件一致）。

| # | 役割 | ノード | 回 | スライス | Gleaner task | 試行・slice | 計上 bp | 入力 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 根・前調査（回1） | 59452398 | 1 | 59452398-d725-405e-a218-9b7b1bbea135 | fcc97b9d8eae4c1bb5a69aac85bffff0 | 1・whole-section | 100 | brief、添付 |
| 2 | 前調査の思考（回1） | db2bac77 | 1 | db2bac77-2814-49b7-b2c8-b665427b9347 | 2e1c6403984f468a86ffabd693a4ced6 | 1・whole-section | 100 | brief、添付 |
| 3 | 前調査の調査の葉 | f5c922f0 | 1 | f5c922f0-56a5-433b-86d2-2cfa03081448 | ef3a6e860835486682371dceb757dc4d | 2・one-source×2（checkpoint→完了） | 200 | 添付 |
| 4 | 前調査の思考（回2） | db2bac77 | 2 | 84bcaf13-87ae-41e5-b491-2b8a834c93a0 | 24a1ea30475d4e7da4106431688768a0 | 1・whole-section | 100 | brief、添付、db2bac77/decision.md、f5c922f0/result.md |
| 5 | 根・フェーズ分け（回2） | 59452398 | 2 | 6d955cc2-4820-4394-85a0-ac3bcdbbfb80 | c4aeb1c5f4ca4c618b0ac15ee49369c6 | 1・whole-section | 100 | brief、添付、根回1 decision.md、84bcaf13/result.md |
| 6 | 枝の思考「利点」 | 23ffdba9 | 1 | 23ffdba9-3088-4274-95fc-66f2bf4edd20 | f15f8ab4e2204db7b01b5fba2287426f | 1・whole-section | 100 | brief、添付、84bcaf13/result.md |
| 7 | 枝の思考「負担」 | c07af2e6 | 1 | c07af2e6-fcbc-4614-8124-5e4947c43439 | d21908863e164589a0427688d2f5ced7 | 1・whole-section | 200（照合） | 同上 |
| 8 | 枝の思考「採否の確認事項と比較軸」 | f45aab74 | 1 | f45aab74-1b83-42f4-ae7d-134f326c2d1a | 87069c98daac4ac4897053c21349a966 | 1・whole-section | 100 | 同上 |
| 9 | 根・まとめ（回3） | 59452398 | 3 | cc4dc772-0175-41b4-8e34-c5461c0e13d2 | c708b151a0314fc5aa1a5580d06ef82d | 1・whole-section | 100 | brief、添付、根回2 decision.md、直接の子4件の result.md（84bcaf13・23ffdba9・c07af2e6・f45aab74） |

`single_cycle`: `{version 1, status closed, preliminary_node_id db2bac77-2814-49b7-b2c8-b665427b9347, report {path cycles/1/report.md, sha256 d973d671…, kind answered}}`。木 `answered`、`applied_decisions` 8件（上表の 1,2,4,5,6,7,8,9 のスライス）。全スライスの DeepAlpha 試行は 1。

フェーズの遷移（run の出力）: preliminary（006〜015）→ planning（017）→ research（019〜026）→ closed（028）。

## 判断・成果物・result.md の参照とハッシュ

各スライス `cycles/1/slices/<スライスID>/`。Gleaner 成果物は `/tmp/claude-1000/sol-4real/artifacts/<Gleaner task>/result.json`。

| スライス | decision.json | decision.md | result.md | Gleaner result.json |
| --- | --- | --- | --- | --- |
| 59452398 | b97ccbdb1aec2661101d11d672e045d85d445c57d570a3fcf212f6b1fd29314f | 761c41826593ccf2e19a6d44c74142fea348aa858030fef1c5284a07bd402efe | — | 60626c8d1a5a1874d8fcf956a44dd227e0fc50bfc68bd5762fe00ba0275cbe51（`cycles/1/collection.json` に記録） |
| db2bac77 | 30153d8638dd22ca67e3c337e5b369468cee8b9586c907e93dc2d981d1ed0909 | 246f05fa181460d6d2d2de484a74c90c027f7efa291bf4cc6126211d32c1d0fa | — | 05518259d3fb274d69e4c57f595051aa7299eecb3d9a3d7a78e790d4554831bb |
| f5c922f0 | — | — | 53b43eff88c1f607558f3413a76173131f9e9fb03cdc0dbaac944226e0cd8172 | 216839bcd49f13293d2f3148448efb651eb5153bc1a600b290a7ab24eadca741 |
| 84bcaf13 | 765d3eefaa8dc053deff79794e177cae8b4e82a58a6fdee0edb720c7205db34a | 9a57ff404e92964a926a235a1fac9d4ca0a02505a08ea7c3bf56fd685defc44f | a7032e26b1b3c14c446a9060009dd942b4ccf9a664157bc400a1ca94f414d1d1 | f7c0a02de181938eeb76e74778c6fff972f55e560be5af6090cf6ae60ac688c2 |
| 6d955cc2 | 7761de514b91e4f1fd3598e189936c7fea0b359fc5ee4454af0c94d5dff68719 | ff5d3c2c9fcc1ee20c097aed5333857b8034a98bcef43805a5b6cdcfd13957f0 | — | 6d3f3e3923440717b00a9acbdb35a491520a9c39e838b9d1c68f945226d37304 |
| 23ffdba9 | ae3ecbf39cc86f1135e48b8f58f9702a33472830008a907dbc34b26276dc153b | 412aadeec3a2d0049782981730cb874352e26e3940ac38ef21864176aaa12c00 | 94c3bd5428a25d359e6afedec63228e89b213288bad7d9afbeae22872da1cfaf | 10659c0381e1b78a8c5171aea685e83cb95f3d23421c013196b694af69134917 |
| c07af2e6 | 6bfbea01b83f4af643a0a0c9c4e6b581483f1cbec1ac734163b9b63aa5947db4 | 264caf3e9883ed406fee27dc94f31bbed57e5384d18b7e4f88f2fa1b73dcd558 | a3fc0fee409bdc6cc3052c81a196705257bd5fb057208b6599ba3336956cc4f8 | 99e8ba70823cc8de0a865257a0f6f1feb2dc9c7428149728fd6b7e93b36f2ec8 |
| f45aab74 | dafe09e3a3195153c58acba177b18b85be025f52dd94400357f09fdb964350e2 | 25e711bf631f2a01013dba6862b2e33d7b13c3d40240ebf16e472f7934176b70 | 06b23365b388e68a2dac2978221b70e3745ab4fee1fa7fa786784b3188737e3a | bf75c5b970087f11f6d9ddf36ce3661fbde811101276f05db7cecf2894f4cd50 |
| cc4dc772 | 941d81616cba24a91333757788395da738026ff7f3ba6d4d7c9d3eecefcb0ad2 | 13f1e7ae1bfeebf14d4e5a81aa193ed53b5d4939b95e79e254eb66a1b57837bd | c592e6756d5967431a6cc17d7d00ca643de083a5d56ccd6c92aae6cbe2340554 | 772e0a980e98e1b55d4e68118943cda6016d5a19ceb4198fbb762df77090f894 |

spec・brief・next・submission・collection のハッシュは `notes/mapping.txt`（`notes/collect.py` で再生成可能）。

## 報告

- パス: `/tmp/claude-1000/sol-4real/data/tasks/59452398-d725-405e-a218-9b7b1bbea135/cycles/1/report.md`
- SHA-256: `d973d67186f1b23c77b432f494df5e5002f7c9d44995b1a8b72f142ec45eab59`（38行、区分 answered）
- `context.md` に `- 調査報告: [report.md](cycles/1/report.md)`。報告内の相対リンク6件はすべて実在。回答本文は根の `decision.json` の `answer` と完全一致、未確認点も `open_questions` と一致。
- closed の再実行（029）で同じパス・ハッシュ、steps 0。

## 拒否・再試行・ターン・利用枠

| 項目 | 件数 |
| --- | --- |
| Gleaner 実行ゲートの拒否 | 0（`refused_since_start: false` が全回） |
| 3A の判断の拒否・DeepAlpha の再試行 | 0（全スライス attempt 1） |
| 段階4の用途別検査の違反（`cycle_phase_invalid`・`cycle_evidence_unreachable`） | 0 |
| Gleaner の失敗・再試行待ち遷移 | 0 |
| 精算の判定不能 → 運用者照合 | 1（d2190886、`ambiguous_zero_delta`） |
| 実モデルのターン（Gleaner 試行、`started_turns` 合計） | **10**（Gleaner タスク9件、うち調査の葉が one-source の checkpoint と再開で2ターン） |
| DeepAlpha のスライス | 9（思考8、調査1） |
| Gleaner の計上 | 合計 1100 bp（100×9 ＋ 照合 200）、予約合計 1800 bp |

U4（前調査の費用）: 前調査に関わるターンは根の回1・前調査の思考の回1・葉2・前調査の回2の **5ターン**で、全体10ターンの半分。

観測した利用枠（Gleaner の live 読み取り、使用率）:

| 時点 | 短期枠（5時間） | 週間枠 |
| --- | --- | --- |
| 最初の試行前 22:47:17Z | 10% | 17% |
| 最後の読み取り 23:03:06Z | 55% | 24% |

差分は短期 +45 pt、週間 +7 pt。ただし試行のない 07:54:35〜07:57:57 JST の間に短期枠が 28%→35% に動いており、同じアカウントで並行する別の Codex 利用があった。今回の10ターンに帰属できる量は分けられない（2B と同じ状況）。

## 所要時間

最初の `run` 07:47:01 から確定 08:03:08 まで約16分（うち 07:55〜07:58 は操作の待ち、07:59〜08:00 は照合の判断）。
