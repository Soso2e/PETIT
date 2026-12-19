# PETIT — 作業の引き継ぎ

## 次に着手すること

- **Developのレビュー待ち**。[#670](https://github.com/Soso2e/PETIT/issues/670) の分類と事前レビューを追加。次は稼働中の画面と外部エージェントで確認し、本人操作による一括既読に着手する。

- **外部エージェントトークンの実機受入と Muse 連携**。読み取り専用トークン認証（エージェント別発行・スコープ・失効/再発行・監査）は [#584](https://github.com/Soso2e/PETIT/issues/584) で実装し、Muse 用トークンでの読み取り接続は実機検証済み。第2段階のタスク作成は [#590](https://github.com/Soso2e/PETIT/issues/590)、第3段階の全機能スコープ開放（汎用Tool呼び出し・coding:read修正・対象外の明示）は [#597](https://github.com/Soso2e/PETIT/issues/597) で実装し、全部入りトークンの発行とコネクタの書き込みコマンドまで実機検証済み。第4段階のCLI委任開通（委任系2経路・リポジトリ許可リスト・スキーマ参照・調査モード）は [#602](https://github.com/Soso2e/PETIT/issues/602) で実装。マージ・デプロイ後に、管理画面（管理API）で Muse トークンへ委任対象リポジトリを許可リスト登録し、delegate→結果取得を実機で通し確認する。第5段階のCore再起動開放（ピンポイントスコープ `core:restart`・実行中ジョブガード・スコープの値据え置き差し替え）は [#604](https://github.com/Soso2e/PETIT/issues/604) で実装。マージ・デプロイ後に、管理APIで Muse トークンへ `core:restart` を追加し、再起動を実機で確認する。第6段階のディスプレイ復帰開放（ピンポイントスコープ `display:wake`・SendInput微移動による復帰・ジョブ実行中のみのスリープ抑止）は [#606](https://github.com/Soso2e/PETIT/issues/606) で実装（#605 のスタックPR）。マージ・デプロイ後に、管理APIで Muse トークンへ `display:wake` を追加し、画面を落とした状態からの復帰とジョブ実行中のスリープ抑止を実機で確認する。第7段階の委任自動承認（トークン単位フラグ `auto_approve_delegation`・開発モードの `delegate_coding_task` のみ・再検証と監査は維持）は [#608](https://github.com/Soso2e/PETIT/issues/608) で実装。マージ・デプロイ後に、管理APIで Muse トークンへフラグを設定し、保留中の Python_Tools CI修正委任を投げ直して実機で確認する。あわせて、外部トークンからの委任は依頼ごとに新しい開発スレッドを作り、応答に `job_id` を返す形にし、`propose_development_job` も自動承認フラグに従うようにした（[#610](https://github.com/Soso2e/PETIT/issues/610)、合成テストで確認）。実機では Muse から委任 → `GET /api/coding/jobs/{job_id}` のポーリングで summary を回収できるかを確認する。詳細は[外部エージェントトークン](docs/ops/external-agent-tokens.md)。
- **Develop の受入**。稼働中のPETITの画面から、登録済みリポジトリで「依頼 → 進捗のストリーミング → 差分レビュー → 同じスレッドで続き → 停止したジョブの再開」を通しで確認する。合成リポジトリでは、Claude Code・Codex・Antigravity CLI の3つとも「編集してcommit → 同じスレッドでCLIのセッションを再開」を実CLIで確認済み（`python scripts/smoke_development_thread.py --live`）。共有ホームのCodexは、合成リポジトリで実CLIによる2ジョブの継続とCodex側の新規スレッド・プロジェクトが0件であることを確認済み（[#671](https://github.com/Soso2e/PETIT/issues/671)）。稼働中の画面での操作、iPhoneからの操作、実CLIの実行中にCoreを再起動した場合の中断表示と再開は未確認（[#661](https://github.com/Soso2e/PETIT/pull/661)）。関連 [#428](https://github.com/Soso2e/PETIT/issues/428)・[#481](https://github.com/Soso2e/PETIT/issues/481)・[開発ジョブの現行仕様](docs/dev/coding-tasks.md)。
- **開発ジョブの通知の実機受入**。通知カテゴリ `development` は初期OFF。設定でONにして、iPhone PWAのPush受信とタップ後に該当スレッドが開くこと、Desktop通知、Discord DMを確認する。[#483](https://github.com/Soso2e/PETIT/issues/483)・[通知の仕様](docs/channels/web_push_notifications.md)。
- **Discord 進捗投稿の受入**。活動ログの取り込み（Notion の `Act Schedule` 日報・GitHub・PETIT・Discord。Google Drive の `BRAIN/inbox` は既定無効）→ DeepSeek 3段要約 → `/petit digest` の定時投稿と、本人専用モード（既定で owner 以外に無反応）を実装。合成テストと、隔離環境での実 DeepSeek による3段要約は確認済み。実 Notion 日報からの生成と実 Discord（フォーラム投稿含む）への定時投稿は受入待ち。[#504](https://github.com/Soso2e/PETIT/issues/504)・[手順](docs/life/activity-digest.md) §6。
- **自律性（未着手）**。永続タスクとイベント駆動の自発的な支援（[#372](https://github.com/Soso2e/PETIT/issues/372)）は、記憶の取り込みが動き出した後に着手する。通知カテゴリは初期OFFの原則を保つ。

## 次の判断に関わる未確認事項

- **Web操作の速度**。Chatの入力復帰からUniv更新を外し、一覧の重複取得と毎秒の通知・開発状況取得を解消。遅延を入れた隔離Edgeで再現と改善を確認。稼働中のCoreへ反映した後に、利用中のブラウザでもChatの連続送信とUniv切替を確認する。[#677](https://github.com/Soso2e/PETIT/issues/677)。
- **Developのモバイル通信**。履歴本文の定期再取得をリビジョン確認に変更し、差分本文はファイル選択時に取得。バックグラウンド移行時のGET中断とSSE切断、復帰をスマホ幅の隔離Edgeで確認した。稼働中のCoreとiPhone PWAで通信量と復帰を確認する。[#679](https://github.com/Soso2e/PETIT/issues/679)。

- **開発モードの自動リロード**。バックエンド変更時は実行中の開発・CI確認後マージを待ち、Core交代後にキューの処理を再開する。隔離テストでリロード要求後もジョブが完了することを確認した。稼働中のPETITでは、新版起動後に同じ条件の実開発ジョブで確認する。[#672](https://github.com/Soso2e/PETIT/issues/672)

- **Claude Codeの利用枠の復旧表示**（[#666](https://github.com/Soso2e/PETIT/issues/666)）。認証情報なしの待機中に、このPCの有効なCLIログインで即時に再取得できることを隔離キャッシュで確認した。反映後、稼働中のDevelop画面で実測表示への復帰を確認する。

- **起動時の5時間枠開始**（[#662](https://github.com/Soso2e/PETIT/issues/662)）。AntigravityのClaude/GPT共有枠は、実CLIで未開始から5時間後のリセット時刻が出ることを確認した。Codexは未開始の状態で送信前後を確認する。Claude Codeは利用量を読める有効なCLI認証で同様に確認する。

- **Coreの再起動**。Windowsの隔離Coreで、「More」と管理者設定の両方から、通常モード（0）へのプロセス交代と同じブラウザ画面での復旧表示を確認した。このPCの稼働環境でもローカル・Tailscale経由で「More」のボタン表示を確認済み。Tailscale経由でボタンを押した際の復旧表示、Coreに管理されたDiscord Botのプロセス交代とメッセージ応答、次回Windowsログオン時の起動を確認する。Discord Botの交代と開発時の自動リロードで継続することは合成テストで確認する。[#526](https://github.com/Soso2e/PETIT/issues/526)。
- **会話の速度**。稼働中の記録では、DeepSeek担当のTurnはモデル呼び出しの合計が中央値2.7秒・90%が6.2秒以内。開発の依頼は、登録名を現在状況で渡して一覧取得の1往復を省くようにした（[#491](https://github.com/Soso2e/PETIT/issues/491)。実モデルでの確認は隔離環境で1回のみ）。CLI担当のTurn（中央値17秒）は件数が少なく、[#381](https://github.com/Soso2e/PETIT/issues/381) の評価には追加の計測が要る。
- **記憶の取り込みと整理**。会話の自動要約は1件の雑談で1か月以上止まっていた（[#487](https://github.com/Soso2e/PETIT/issues/487) で修正）。反映後は溜まった会話の要約が再開し、長く使える知識と判定されたものが記憶（`source=auto_knowledge`）へ入る。`/health` の `auto_summary` で未整理の件数を確認し、昇格された記憶の内容が妥当かを本人が確認する。既存の自動抽出（`auto_episode`）を整理する候補の本人確認も残る。自動想起はその後。[#446](https://github.com/Soso2e/PETIT/issues/446)・[記憶の仕様と確認手順](docs/core/renaissance-memory.md)。
- **配布版・iPhoneの受入**。Windows・macOSの配布版で、作業画面の上部バーが消え、OSメニューの「小型会話」と「Desktop設定」が開くことを確認する。[#546](https://github.com/Soso2e/PETIT/pull/546)。実サービスを使ったDesktop配布版・iPhone PWAの確認項目は [#343](https://github.com/Soso2e/PETIT/issues/343) と [Desktopの受入台帳](docs/desktop/desktop-readiness.md) を参照。

[現行の構成](docs/architecture.md) · [未完了のIssue](https://github.com/Soso2e/PETIT/issues) · [旧ログの参照先](docs/archive/development-log-legacy.md)
