# Codex 利用契約：証跡の記録

状態：フェーズ0のコードとフィクスチャ（fixture）は用意済みである。実環境での読み取り専用の probe（P0.1）が 2026-12-09 に通過し、バイナリ、スキーマのダイジェスト、利用枠のマッピングを固定した。監視付き（supervised）の document-synthesis ターンが、プロファイル（profile）`gpt-6.1-terra` / `low` / `default` で 2026-12-10（JST）に通過した。契約に含まれる利用枠のみでの適格性（ステップ5）は 2026-12-10 に確認されたため、記録された契約のゲートは、固定したバイナリ、スキーマ、マッピング、プロファイルについて通過する。それでも各実行は、実環境の `ordinaryUsageAllowed` が true でない場合、識別子のずれ（identity drift）がある場合、古い、または欠落した観測がある場合には、実行を拒否する。`status.json` のフラグを変更してよいのは、下に記録した、実際に無害化された証跡を持つ運用者（operator）だけである。

## バージョンマトリクス

| 項目 | 値 | 状態 |
| --- | --- | --- |
| Codex バイナリ | `codex-cli 0.163.0` | `status.json` で固定 |
| App Server スキーマのダイジェスト（sha256） | `89fe2000fd0efb67f607e6c5f619eea15e510fcace39ae247947b8343d3fff09`（318 ファイル、ダイジェストの方式は `codex/runtime.py` の `schema_digest`） | `codex app-server generate-json-schema` から算出、固定 |
| プラットフォーム | macOS arm64 | |
| マッピング版（mapping revision） | `codex-0.163.0-r1`：`rateLimitsByLimitId` の limit id `codex`。`short` = 300 分、`weekly` = 10080 分 | 実環境で検証済み（読み取りのみ） |
| 使用量の精度 | 整数パーセント（`usedPercent` は int32）、すなわち 100 bp | スキーマから導出 |
| トランスポート | stdio、`jsonrpc` メンバーなしの改行区切り JSON。`initialize` の後に `initialized` | 実環境で確認済み |

使用するメソッド：`initialize`、`initialized`、`account/read`、`account/rateLimits/read`。このフェーズでは、ターンのメソッドは使わない。

## シナリオ表（probe のステップ 1〜5）

| # | シナリオ | ステップ | 状態 | 証跡 |
| --- | --- | --- | --- | --- |
| 1a | バージョン、プラットフォーム、スキーマのダイジェストを記録する | 1 | 実環境での確認待ち（コードは完了。`probe schema`） | `schema.json` |
| 1b | stdio のハンドシェイクと、`account/read` による ChatGPT 認証 | 1 | 実環境で通過：アカウント種別 `chatgpt`、プラン `plus` | `read-evidence.json`（コミットしない） |
| 1c | アカウント、ワークスペースの識別、認証モード、モデル、effort、サービス階層を固定する | 1 | 実環境での確認待ち（フィンガープリントのロジックはフィクスチャでテスト済み。ワークスペース ID が利用可能かは不明） | |
| 1d | アカウントまたは設定の変更時に再検証する | 1 | フィクスチャのみ（`IDENTITY_CHANGED`） | `account_changed_*` |
| 2a | タスクなしでの繰り返しの読み取り：受信時刻、バケット ID、期間、リセット、精度、クレジット、エラー | 2 | 実環境で通過（5 秒間隔で3回の読み取り） | 「実環境での読み取り 2026-12-09」を参照 |
| 2b | 公式の利用状況ビューと比較する | 2 | 実環境での確認待ち（手動） | |
| 2c | 実行プロファイルごとのマッピング、支配する枠 | 2 | 実環境での確認待ち | |
| 2d | フィールドの欠落は未使用を意味しない | 2 | フィクスチャのみ（`MISSING_WINDOW`） | `rate_limits_missing_weekly` |
| 2e | スロットの入れ替わり、互換ビューのみ、バケットのないマップ、重複、無効な値 | 2 | フィクスチャのみ | `rate_limits_*` |
| 3a | 契約に含まれる利用枠のみの構成を確認する | 3 | 実環境での確認待ち | |
| 3b | 監視付きの読み取り専用ターンを1回：実行前のスナップショット、イベントの順序、終了状態、ターン後の読み取り | 3 | 実環境で通過（「監視付きターン」を参照） | |
| 3c | タイムアウトと中断の挙動 | 3 | 監視付きで確認するまでフィクスチャのみ | |
| 4a | 自然リセットとアイドル枠の表現 | 4 | 実環境での確認待ち（`idle_rule_verified` は false のまま） | `rate_limits_expired_reset` |
| 4b | 429 とレート制限エラー | 4 | フィクスチャのみ | reader のテスト |
| 4c | データの欠落 | 4 | フィクスチャのみ | |
| 4d | 識別子のずれ | 4 | フィクスチャのみ | |
| 4e | 重複イベント | 4 | フィクスチャのみ（フェーズ3） | |
| 4f | 計上の遅延 | 4 | フィクスチャのみ（フェーズ3） | |
| 4g | 送信結果が曖昧な場合 | 4 | フィクスチャのみ（フェーズ3） | |
| 5a | 環境がクレジットの消費や超過料金を防げるか。手動での利用による余地の変化 | 5 | 実環境での確認待ち | |
| 5b | 契約に含まれる利用枠のみのゲート（自動チャージ、クレジット残高、超過料金、繰り越されたリセットを含む） | 5 | 検証済み（所有者の確認と実環境での読み取り。「契約に含まれる利用枠のみでの適格性」を参照） | |
| 5c | `ordinaryUsageAllowed` が null／false の場合の扱い | 5 | フィクスチャのみ（null は記録するが、許可とは決して扱わない） | `rate_limits_ordinary_*` |

## 実環境での読み取り 2026-12-09

タスクを実行していない状態で、macOS arm64 上の `codex-cli 0.163.0` により、`account/rateLimits/read` を3回呼んだ。

- `rateLimitsByLimitId` は存在し、バケットは `codex` の1つだった。互換の `rateLimits` ビューは、同じバケットを反映していた。
- `primary` = 300 分の枠、`secondary` = 10080 分の枠。値は読み取りの間で変わらなかった。使用量は整数パーセントである。
- `ordinaryUsageAllowed` = true、`rateLimitReachedType` = null、`spendControlReached` = false。
- クレジット：`hasCredits` は false、`unlimited` は false、残高フィールドは存在した。アカウントは、利用可能なレート制限のリセットクレジットが2つあると報告した。アダプタはそれらを決して使わない。
- レスポンスの遅延：起動後の最初の読み取りで 3.6 秒、その後は 1.2 秒と 0.7 秒だった。15 秒の鮮度の予算は守られるが、App Server を起動した直後の最初の読み取りは、その4分の1を使う。

これらの読み取りが確定するのは、マッピングだけである。課金の挙動、契約に含まれる利用枠のみでの適格性（ステップ5）、アイドル枠の表現（ステップ4）は確定しない。

## 監視付きターン 2026-12-10（JST）

`scheduler live run --supervised-run --confirm-live`（当時は `python -m allowance_scheduler.live run`。現在は `scheduler live` に統合）で実行した。`document-synthesis` タスク1件、`whole-section` スライス、読み取り専用のサンドボックス、ネットワークなし。

1. モデル `gpt-6.2-sol`（ローカルの `config.toml` の既定値）は、バックエンドに拒否された。HTTP 400 `model_not_found`、「not supported when using Codex with a ChatGPT account」。ターンは推論の前に失敗した。短期枠 57 % と週間枠 20 % は、7回の読み取りを通して変わらなかったため、ゼロの証明付きで試行を照合した。同じアカウントの `model/list` は、既定として `gpt-6.1-terra` を挙げている。プロファイルは、挙げられているモデルを指定しなければならない。
2. 週間枠の `resetsAt` は、1つの枠期間内の読み取りの間で、1797092109 と 1797092110 の間を行き来した。枠期間 ID が完全一致だったため、精算は `epoch_changed` を報告した。枠期間の識別は、現在では最大 120 秒のリセットのずれを許容する（`interfaces.same_epoch`）。
3. モデル `gpt-6.1-terra`、effort `low`、サービス階層 `default`：ターンは約 10 秒で完了した。`turn/start` は受理され、相関した。結果は検証され、検証済みの成果物として書き込まれた。短期枠は、ターンの後の最初の読み取り（約 10 秒後）で 57 → 58 % に動いた。週間枠は、60 秒の精算期間を通して 20 % のままだった。精算は、正しく `ambiguous_zero_delta` で止まった。試行は、整数の精度では見えない週間枠の差分の上限である 100 bp の消費額で照合され、タスクは成功した。

知見：計測は数秒以内に反映される。小さなターンは週間枠の整数の精度を下回るため、厳格なゼロ差分のルールでは、ほぼすべての小さなターンの後に、運用者による照合が必要となる。これは未決のポリシー上の判断である。

## 契約に含まれる利用枠のみでの適格性 2026-12-10（JST）

- アカウントの所有者が、ChatGPT の設定で、クレジットの自動チャージがオフで、クレジット残高が 0 であることを確認した。
- 実環境の読み取りも一致している：`ordinaryUsageAllowed` が true、`credits.hasCredits` が false、`unlimited` が false。
- アカウントはレート制限のリセットクレジットを持っている。それらは、明示的な `account/rateLimitResetCredit/consume` の呼び出しでのみ適用される。アダプタのメソッド許可リスト（`codex/executor.py` の `ALLOWED_METHODS`）はそれを送れず、`FORBIDDEN_PREFIXES` がそれをブロックする。
- プラン、課金、クレジットのいずれかが変わった後は、再検証する。再確認するまで、`included_only_verified` を false に戻す。

## probe の実行

`scheduler/` から、パッケージを import できる状態（`PYTHONPATH=src` または editable インストール）で実行する。probe は読み取り専用で、`turn` サブコマンドはない。ターンの probe はフェーズ3で追加される。

```sh
scheduler probe schema --codex-command codex --out <evidence-dir>
scheduler probe read   --codex-command codex --out <evidence-dir> --count 5 --interval 60
```

`--codex-command` と `--out` は必須で、環境から推測するものはない。`read` は `codex app-server --listen stdio://` を起動し、`account/read` を1回、`account/rateLimits/read` を N 回呼び、開始前にこの計画を表示する。証跡には、許可リストにあるフィールドだけを残す（受信のタイミング、バケット ID、期間、リセット、精度、クレジットの真偽値、通常利用のフラグ、到達した種別、分類されたエラー、識別フィンガープリントの先頭12文字）。メールアドレス、アカウント ID とワークスペース ID、パス、残高、トークンは書き込まない。共有する前に、ファイルを確認すること。

## フィクスチャ

`tests/fixtures/codex/*.json` は合成であり、`"_synthetic": true` と記されている。0.163.0 のスキーマの形に従い、実アカウントのデータは含まない。実環境での確認の後、無害化した実環境の記録で置き換えるか補い、そのうえでマッピング版を上げる。
