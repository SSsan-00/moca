# Runの有限状態モデル検査

[Run の状態とロック契約](run-state-contracts.md) から、独立した小さな仕様モデルを作り、初期状態から可能な操作順序を幅優先で探索する。実装の関数をモデルの遷移規則には使わない。モデル検査で設計上の安全条件を、実装の回帰テストで実際の保存・処理順を確認する。製品実装全体や、変換後の業務コードの意味的な正しさの証明ではない。

## モデルの範囲

| モデル | 有限化と確認内容 | 到達状態 / 遷移 |
| --- | --- | ---: |
| 実行枠と停止 | Run 2件・枠1。開始印の保存、停止、終了未確認、再起動、明示復旧、別Runの進行を確認。再起動で開始印または保留理由が残る場合を扱う。 | 110 / 384 |
| 編集と検証 | Run ID 2種（各Runを独立に探索し、別Runの応答を与える）。対象は3版、ビルド操作は最大3件、保留編集・受付済みチェッカーは各1件。正しい版／操作の成功や、理由付き承認の場合だけ、必要な検証を満たしたものとして完了できる。全カプセルは完了済みと仮定する。 | 必須: 1,358 / 5,560、任意: 1,604 / 7,156 |
| 途中反映と一度だけのフック | 独立した2つの小モデル。移行先2ファイル（元、採用候補、外部手修正）、保存中断と再読込。フック1コマンド・試行2回まで（最初と明示再試行）。結果不明は勝手に再実行／成功扱いしない。 | 反映: 32 / 110、フック: 22 / 62 |

同じハッシュ可能状態は1回だけ展開する。有効操作の存在も確認し、すべての操作を止めれば成功する検査にはしない。二重開始、終了未確認時に保留しない処理、終了未確認後の採用、旧版成功の流用、終了結果を残せなかったフックの再実行をモデルに意図的に加えると、条件ID、初期状態からの最短操作列、違反状態を表示する。状態数5,000または2秒の上限に達すると未完了として失敗させる。例外も失敗となる。

実際の並列上限5、OSのロック・Job Object、通信・タイミングは実装側のテストで確認する。双方の永続記録を失う障害、手修正と置換のOSレベルでの競合、任意の永続媒体の破損、外部サービス、副作用の絶対的な一度限り実行、活性・公平性はモデルの保証対象外。

## 拡張モデル（#303）

基本モデルに直積を足さず、相互に作用する項目ごとに小さなモデルへ分けた。値域を大きくする代わりに、安全性を変えない識別子を代表値で表し、同一の到達状態を共有する。5モデル合計で1,116状態・4,013遷移。基本モデルとの合計は4,242状態・17,285遷移。上限（モデルごとに最大5,000状態・2秒）は変更していない。新規6テストのローカルの探索と陰性対照はPython 3.13で約0.02秒だった。

| 条件ID | 前提と確認対象 | 到達状態 / 遷移 |
| --- | --- | ---: |
| `DISPATCH-*` | 3 Run、2枠、最初の待機列1つ。待機中の取消、稼働中の停止、終了未確認、自分・別Runの完了、2件まとまって完了する境界、再起動を区別する。待機順は保存され、開始済みは再投入しない。実装の同時上限5とプロセス終了はWindows回帰で別に確認する。 | 148 / 531 |
| `BUILD-*` | 対象2版、ビルド操作2件まで。受付→開始→結果受信→保存を分離し、途中編集、保存一時失敗、別Run・別操作・別版と重複応答を区別する。設定済みチェッカーがある場合の完了判定は次のモデルで扱う。 | 80 / 336 |
| `CHECK-*` | 同一ビルドで異なるチェック操作2件、ビルド証跡の差替え1回、対象2版。結果が遅れて到着しても、現在のRun・操作・ビルド・対象版に結び付く成功または理由付き承認だけを完了に使う。実行中の同じRunでビルドとチェッカーを同時に開始する前提ではない。 | 222 / 846 |
| `REFERENCE-*` | ルール・参考資料・対象・保留編集の各版を2種類に固定し、提案を1件まで持つ。新しい版が生じたら旧提案では上書きせず、競合を残して再提案できる。過去版へ戻る操作や障害によるデータ消失は対象外。 | 651 / 2,274 |
| `LOCK-*` | 2作業者、編集→対象→Runの3種類。待ち先を明示して循環待ちと逆順取得を拒否する。OSの実ロック、他のロック、実時間の公平性や進行保証とは区別する。 | 15 / 26 |

意図的な誤遷移では、例えば次の最短反例を検出する。

- 容量超過: `start 0 → start 1 → start 2`（`DISPATCH-CAPACITY`）。FIFO崩れ、二重開始、別Runを巻き込む停止や完了、開始済みの再投入、同時完了時の未解放にも陰性対照がある。
- 旧版ビルドの採用: `accept build → edit → begin → receive success → save build`（`BUILD-STALE-RESULT`）。開始前の結果、開始時の操作IDの付け替え、保存前の完了も拒否。
- 同一ビルドでの旧チェッカー応答: `accept check → begin → receive success → save check → accept check → begin → old operation reply`（`CHECK-REJECTED-STATE-CHANGED`）。失敗を成功として保存、または未承認のまま完了する誤遷移も検出。
- 参照の更新取りこぼし: `update rule → prepare proposal → review proposal → update reference → adopt proposal`（`REFERENCE-STALE-ADOPTION`）。
- ロック逆順: `request 0:EDITOR → request 1:WORKTREE → request 1:EDITOR`（`LOCK-INVERTED-ORDER`）。逆順取得を許した場合に生じる相互待ちは `LOCK-WAIT-CYCLE` で検出。

## 実装との照合

| 条件ID | 実際の保存・回帰テスト |
| --- | --- |
| `RUN-*` | `runs/run_manager.py` の `start_pending()` と `_prepare_saved_jobs()`。[test_parallel_dashboard.py](../tests/runs/test_parallel_dashboard.py) の `test_five_workers_queue_stop_isolation_and_resume`、`test_queue_survives_shutdown_but_started_runs_do_not_restart`、`test_failed_start_save_leaves_job_waiting_across_shutdown`。[test_junie_conversation.py](../tests/junie/test_junie_conversation.py) の `test_stop_fence_survives_restart_from_saved_block`、`test_stop_fence_survives_restart_from_running_job_when_queue_write_also_fails`。 |
| `VERIFY-*` | [台帳 `migration_ledger()`](../src/migration_harness/runs/migration_ledger.py) と会話の `submit()` / `advance()`。[test_migration_ledger.py](../tests/runs/test_migration_ledger.py) の `test_expected_file_change_deletion_and_legacy_receipt_require_reverification`、`test_completion_requires_verification_record_but_no_worktree_fingerprint`、[test_junie_conversation.py](../tests/junie/test_junie_conversation.py) の `test_queued_predecessor_identity_survives_restart_or_fails_on_cancellation`。 |
| `APPLY-*` | `runs/worktree_targets.py` の `apply_agent_targets()` と `finish_pending_targets()`。[実ファイルと実Run JSONの対応トレース](../tests/runs/test_run_state_model_traces.py) で2番目の置換時に中断し、再読込後に未反映分だけを採用する場合と、手修正を残して停止する場合を確かめる。 |
| `HOOK-*` | [stage_scripts.py](../src/migration_harness/runs/stage_scripts.py) の `run_script_phase()` と `script_recovery()`。[test_script_recovery.py](../tests/runs/test_script_recovery.py) の `test_crash_after_success_stops_all_resume_paths_and_requires_current_explicit_retry` と `test_launch_is_not_attempted_if_start_record_cannot_be_written` は、実ファイル・保存済みの試行・プロセス起動回数を照合する。 |

#304の [実装トレース](../tests/runs/test_run_state_live_traces.py) は、同じ操作列から得た基本モデルの状態と、実際の保存状態を各境界で比較する。

| トレース | 実際に照合する証跡 |
| --- | --- |
| `RUN-*` | RunManagerで待機・開始・停止して終了未確認を保存。ダッシュボード再起動後も失敗したRunは再開を拒否され、待機していた別Runだけが成果物を採用・ビルドする。永続キュー、Run JSON、各worktreeと呼び出し順を確認する。 |
| `VERIFY-*` | 実際の検証パイプラインで対象版、ビルド操作ID、台帳を照合する。ビルド中の対象編集で旧版成功は拒否され、チェッカー失敗は成功にならず、理由付き承認は現行版に結び付く。保存したビルドの版を意図的に差し替えると比較が失敗する。 |
| `HOOK-*` | 工程スクリプトの副作用は実ファイルに書き、成功保存前だけ中断する。通常再開では副作用を繰り返さず、対象変更で古い再試行確認を拒否する。現行版を明示承認すると別の試行IDで1回実行・保存し、再々実行しない。 |

外部Junie・Roslyn・ビルド・チェッカー・フックコマンドの応答は制御可能な代替で、本番のコード・DBには触れない。Git worktree、ファイル・保存記録の読取／更新、Run/検証/復旧の処理は実際の実装を通る。OSプロセス停止を合成代理で証明したとはみなさない。実プロセス強制終了と個別変異の検査は [保存障害と再起動の検査](recovery-testing.md) を参照。

モデルが失敗した場合は操作列と条件IDを上表に照らし、同じ操作を通る製品テストで保存内容を確認する。モデルの前提誤りと、製品の動作不良は分けて扱う。

## 実行

標準ライブラリのみでモデル検査9件（2026-11-26のローカルPython 3.13で約0.06秒）:

```text
python -m unittest discover -s tests -t . -p test_run_state_models.py -v
```

追加モデル6件:

```text
python -m unittest discover -s tests -t . -p test_run_state_extended_models.py -v
```

Windowsで製品側のトレースも含めて実行する場合、通常のテスト準備後に実行:

```text
python -m unittest discover -s tests -t . -p "test_run_state_*.py" -v
```

Windows CIのPython 3.11 / 3.13それぞれの `remaining` でモデル、実装トレース、下記の限定変異を必須とする。対象テストの欠落・スキップ・失敗、探索打ち切りは成功ではない。

## 現行形式の保存と承認（#344・#350以降）

従来の4,242状態・17,285遷移は従来モデルの値で、以下を含まない。独立した抽象モデルごとに到達可能な状態を幅優先で列挙した。時間はWindows / Python 3.13の一例で、CIの性能保証ではない。探索上限は各5,000状態・2秒のまま。

| 探索 | 状態 | 遷移 | 秒 | 区別するもの |
| --- | ---: | ---: | ---: | --- |
| MULTI-APPROVAL | 714 | 6,322 | 0.101 | A/Bの現在版とチェッカー実行時の版、Aの2指摘とBの1指摘、変更・重複・未解釈出力、理由 |
| COMPLETE（チェッカーのみ）| 513 | 4,619 | 0.018 | 9条件の組み合わせ。ビルド証跡が必須 |
| COMPLETE（ビルドから）| 514 | 4,630 | 0.015 | 同じ条件だが直前のビルドからやり直すため前回のビルド証跡は不要 |
| QUEUE-IDENTITY | 53 | 145 | 0.001 | 独立した2件、1枠、保存済み開始印／実起動、失敗・取消・停止・復元 |
| PERSISTED-STATE | 27 | 39 | <0.001 | 未作成／正常な空／明示null／欠損／不正を読み取った結果 |
| SAVE-REPLAY | 9 | 38 | <0.001 | 同じ保存ID・要求・対象版、失われた応答、外部変更、実適用回数 |
| 追加分 | **1,830** | **15,793** | | 合計であり、全項目の直積ではない |

例：Aの指摘を理由付きで承認して完了したあと、Bだけを書き換える。**Aの承認は残るが、Runは未完了に戻る。** A/B両方を再検証し、同じAの指摘だけなら再承認なしで完了する。逆にAに別の指摘が追加されれば、その指摘は未承認になる。PHPの対応行メモなどは完了条件に加えない。

逆に、チェッカーが指摘したA自身を書き換えたら、その古い指摘は承認できない。#356のモデルは対象ごとに2版（0→1）を区別し、検証時の版を次のチェックまで保持する。古い指摘を現在版のものとして承認する誤遷移を入れると、`APPROVAL-STALE-FINDING` が最短の `edit 0 → approve 0` で失敗する（初期状態はAのチェック済み）。実装トレースでは、拒否の前後でRun JSONと編集済みのファイルがバイト単位で変わらず、再ビルド・再検証後は同じ指摘IDを新しい版で承認できることを確認する。

3種類の検査には別の目的がある。

- **モデル**：意図的に先頭対象だけで完了、別対象の編集で承認を破棄、指摘を共有、空白理由を承認、操作ID再発行、欠損証跡を推定、保存二重適用、未完了カプセル／途中反映を無視する誤遷移を与える。期待する条件IDと具体的な最短反例が一致すること、正常操作に到達することを確認する。
- **実装トレース**：一時Runで実際のworkflow、RunManagerとエディタ保存APIを通し、対象ファイル・JSON・操作ID・理由・台帳とモデルの観測を照合する。誤った完了状態や逆の待機順を観測したことにすると、比較が実際に失敗する。Windowsでの開始印前後の強制終了は既存の復旧テストが補う。
- **製品変異**：作業コピー内の製品コードだけを変更し、先頭対象しか見ない・同じ版の別指摘を承認する・復元時に操作IDを再発行する3種を検出する。正常版の通過、対象行の実行、指定したアサーションの失敗が全部そろった場合だけ検出成功とする。

各版・IDは実ハッシュやUUIDの代表値。モデルはJSONパーサーや暗号関数の検証ではなく、復元時に入力を推測しない契約を扱う。現物のバイト保全・型・不正な記録の拒否は実装側で照合する。OS全障害、外部サービス、無制限のスレッド数や公平性、任意のI/O順序、業務コードの同値性は保証しない。実Junie・業務DB・PHP実行は不要。3つの検査コマンド：

```text
python -m unittest discover -s tests -t . -p "test_run_state_*.py" -v
python -m unittest discover -s tests -t . -p "test_windows_recovery_faults.py" -v
python -m tests.quality.test_workflow_mutations --full
```

## 待機Runのモデル・推論力の保持（#361）

`QUEUE-SETTINGS` は `QUEUE-IDENTITY` と別に、新規Run 1件・実行枠1つを探索する。現在設定はモデルA/B、推論力high/low、両方の明示 `null`、モデル指定・推論力 `null` の計7組。待機記録に限り、両キー欠損、片側欠損、モデルなし・推論力ありの不正な組を区別する。`registered` は登録時設定を照合するためのモデル上の記憶で、製品の新しい保存項目ではない。保存記録、復元済みのメモリ、開始印保存時の設定、起動時の設定を分ける。

正常モデルは **1,085状態・10,633遷移**（Windows / Python 3.13で約0.3秒）。探索上限は5,000状態・2秒、既存モデルの集計には加えない。7×7の登録時設定と現在設定について、設定変更なしも含め、再起動なし・設定変更前後の再起動・再復元、開始印保存失敗後の正常起動を確かめる。拒否後に一切進めないモデルを合格としないため、正常起動と待機取消も検査する。

`SETTINGS-ACCEPT-SNAPSHOT` は登録時の選択を固定し、`SETTINGS-CHANGE-ISOLATION` は設定変更が待機や実行中の選択を変えないことを検査する。開始印が保存できなければ待機のまま（`SETTINGS-MARK-FAILURE`）、待機取消で未起動の記録を取り除く（`SETTINGS-CANCEL`）。

次の陰性対照は**モデルの誤った遷移**を検出するもので、製品不具合の再現ではない。初期値は `A/high`。`accept` は永続化まで成功、`mark` は開始印の保存成功、`shutdown` は停止中の保存データの異常を表現するための遷移。

| 検出する誤り | 条件ID | 最短経路 |
| --- | --- | --- |
| 現在値で復元 | `SETTINGS-RESTORE-SNAPSHOT` | `accept → set B/low → restart` |
| 開始印保存時に現在値を採用（両方・モデルのみ・推論力のみ） | `SETTINGS-DISPATCH-SNAPSHOT` | `accept → set B/low → mark` |
| 開始印保存時に明示nullを補完（両方・推論力のみ） | `SETTINGS-DISPATCH-SNAPSHOT` | `set null/null` または `set A/null` の後に `accept → set A/high → mark` |
| 復元で明示nullを補完 | `SETTINGS-RESTORE-SNAPSHOT` | `set null/null → accept → set A/high → restart` |
| 不正な保存記録を現在値で補完（4ケース） | `SETTINGS-REFUSE-SAVED` | `accept → shutdown → damage disk … → restart`。`…` は `missing both`、`missing model`、`missing effort`、`invalid pair` |
| 復元拒否時に保存記録を書換え | `SETTINGS-PRESERVE-DISK` | `accept → shutdown → damage disk missing model → restart` |
| 起動直前に不正なメモリ記録を補完（4ケース） | `SETTINGS-REFUSE-DISPATCH` | `accept → damage memory … → mark`。`…` は保存記録と同じ4種 |
| 開始印保存に失敗しても起動可能にする | `SETTINGS-MARK-FAILURE` | `accept → mark failure` |
| 起動時に現在値を再取得 | `SETTINGS-LAUNCH-SNAPSHOT` | `accept → set B/low → mark → launch` |
| 開始印済みRunを再投入 | `SETTINGS-STARTED-FENCE` | `accept → mark → restart` |

[実装トレース](../tests/runs/test_run_state_contract_traces.py) は隔離したGitプロジェクトで、本物の設定ファイル保存、`RunManager.submit()`、復元、開始印保存、ダッシュボードのRun実行を通す。待機JSON、メモリ、起動時設定、`run.json`、Junieへの `--model` / `--effort`（未指定なら引数なし）をモデルと比較し、意図的に現在値に置き換えた引数で比較が失敗することも確かめる。ダッシュボードは待機中の設定保存を許可しないため、同一プロセス内の設定差し替えはテストで制御し、再起動では実際に保存したTOMLを読み直す。不正記録の拒否、バイト単位の保存維持、起動なし、開始印の保存失敗と取消を確認する。既存のFIFO・後続の起動拒否・操作ID・準備済みRunのテストは引き続き別に検証する。

Windows Python 3.11 / 3.13の `remaining` で、モデル3テストと実装トレース2テストの成功を必須とする。モデルからは複数Runの全組合せ、任意の有効設定への改変、OSレベルの停止、活性や公平性を保証しない。実装トレースでは外部Junie・ビルドを置き換え、実モデルの別名解決や応答は検証しない。今回、製品コード・保存形式・製品変異テストは変更しない。
