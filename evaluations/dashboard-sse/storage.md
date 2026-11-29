# 大量の保存 Run と一覧 I/O（#320）

基準は `7b5f22d9f89948d39696d199f22991dfc8769aff`。[#351の同条件反復](latency.md)では保存1000件の温間一覧の内部走査334.83msの内側で、worktree再検証に261.41msを観測しました。ここでは共通ルートと個別パスを分け、パス解決自体を変える前に、どちらに時間がかかるかを確認します。基準以外で得た過去の変更前後値は今回の比較には使いません。

```powershell
python -B evaluations/dashboard-sse/manager_probe.py --parallel 5 --saved 1000 --events 64 --stop-during --storage-probe --storage existing --trials 20
python -B evaluations/dashboard-sse/manager_probe.py --parallel 5 --saved 1000 --events 64 --stop-during --storage-probe --storage rich --record-writes 8 --trials 20
```

- 既存の実RunManagerと同じループバックHTTP・SSE・停止・確認・保存を使います。製品の性能カウンター、実行時依存、保存形式は追加しません。Junieのみ決定的な代替。PHP・業務コード・業務DBは実行しません。端末の実測を阻んだ外部診断通信は再試行せず、測定は通信境界を確認した使い捨てWindows runnerで実施します。
- `minimal` は以前のrun.jsonのみ、`existing` は合成の実作業ディレクトリ付き、`rich` は深い共通root、用意した32使用量行、48履歴、スクリプトログと作業ノートも置きます。`rich` は複数要因のストレス条件であり、深さだけの比較ではありません。外付けログやノートを一覧の読込みに含めません。`--record-writes 8` で各producerが実 `edit_run_record` へ合成使用量を書き、実際の原子的置換を通します。
- `workspaceCold`、`workspaceWarmIdle`、`workspaceWarm` を分離。HTTP全体と、共通worktree root／個別worktree／run root／Runディレクトリの `Path.resolve`、属性 `lstat`、JSONの読込と検証、一覧走査、ビュー更新、行組立の回数と時間を集計します。保存側はrun.json読込み、仮ファイル書込み、置換、およびロックファイルopen＋取得／保持。JSONバイトは論理UTF-8量であり、実ディスク転送量や圧縮サイズではありません。入れ子の区間は足し引きしません。
- CPUは同じPythonプロセスの総量（HTTP・ワーカーを含む）。Windowsのworking set/private bytesはリクエスト前後のスナップショットで、サービス全体のピークやメモリリークとは区別します。一覧実処理だけでなくPythonの計時・検証も含み、`--compare-overhead` では両モードのウォームアップ後にABBA順で比較します。
- キャッシュが温まった後にrun.jsonを変えずworktreeを同一Run名の外部ジャンクションへ差し替えても、一覧・操作時とも拒否されることを検証します。拒否時の原本と外部ファイルを変更しないこと、実体を戻すと再表示できることも確認。既存の並行保存、設定変更、再起動・保存失敗・SSE履歴と同じ必須CIを使用します。
- 同じ走査中でも、2件の検証の間に設定文字列が同一のまま共通rootのジャンクションを別ディレクトリへ向けられます。外向き通信なしの実NTFS回帰では、切替前だけ1件を受理し、切替後に検証した2件目を除外。次の照会では両方が除外され、いずれのrun.jsonも変更しませんでした。共通rootを1度だけ解決した値の無条件再利用は、この検証契約を保てません。
- 並行保存・古い一覧結果優先の防止は [workspace list tests](../../tests/runs/test_workspace_list_cache.py)、保存中断と再起動は [Windows fault tests](../../tests/runs/test_windows_recovery_faults.py)・[editor recovery tests](../../tests/editor/test_editor_save_recovery.py) の既存回帰で検証します。未対応旧形式の補完や、重要状態の保存省略は対象外です。

大規模反復はワークフロー `Dashboard SSE probe` の手動実行で `stored_run_io` を選びます。`expanded` は #351 のブラウザ側計測用で、通常PRの試験は保存5件のスモークだけです。保存件数、1000件のfixtureと並列保存、計測ABBAは3つのrunnerに分け、比較は同一runnerの条件間だけで行います。各条件の完走データを個別に保存します。[先行の一括計測](https://github.com/SSsan-00/moca/actions/runs/46223938834)は25分の上限で打ち切られ、成果物を得られなかったため数値は採用していません。

## 5件スモーク

[隔離Windowsスモーク](https://github.com/SSsan-00/moca/actions/runs/46223787661)、PR head `c63b0b8`（マージ用コミット `492644a`）、Python 3.13.17。大履歴・保存5件・1並列・16発行の途中停止で、一覧初回にrun.jsonを5件／60,476論理UTF-8 B読み、ウォーム・発行なしではJSON再読0件でした。warmでも共通rootと個別worktreeを各5回解決。合成使用量の保存と通常の停止を含む原子的置換4回、エラー0を観測しました。この1回の応答時間は性能比較には使いません。既存のChromium・SSE履歴・エディタスモークも同じジョブで成功しました。

[一覧／保存の同時性を確かめるスモーク](https://github.com/SSsan-00/moca/actions/runs/46224897829)（PR head `358f317`）では、共有Conditionの外で実一覧走査を一時停止し、保存を許可します。同じPython単調時計上、走査を止めた752.659–1027.675msの内側で2件の実 `edit_run_record` が開始・完了（752.745–754.548ms、767.243–769.387ms）。SSEは17件、欠け0、停止記録の保存を確認しました。人工待ち275.016msは**一覧性能値ではありません**。自然な負荷での `savesDuringWorkspaceHttp` はHTTP区間との交差数であり、下位の個別path resolveの全区間と重なったことまでは示しません。
