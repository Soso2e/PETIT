# CLIによるローカル開発ジョブ（#418）

管理者は Develop タブの「フォルダを管理」からサーバーPCの絶対パスを登録する。設定の `coding_roots` と既存の `PETIT_WORKSPACE_CONTEXT_DIRS` を合わせて表示する。環境変数の有効化フラグは Develop の利用条件に含まれない。観測を会話コンテキストへ注入する設定と、Develop の観測は別扱いとする。また、登録済みリポジトリごとに「追加の作業対象フォルダ」（`coding_root_extras`）を紐付けられ、該当リポジトリでの開発ジョブ実行時に追加の作業対象として CLI（`--add-dir` 等）およびプロンプトへ渡される。

## 依頼と実行

- Chat は、対象の登録名が[現在状況](../core/ambient-context.md)に出ていればそれを使い、出ていない・曖昧な場合は `list_coding_repositories` で確認してから、`propose_development_job` に利用者の依頼（原文。会話の文脈がないと分からない対象や前提だけを補う）、対象、モデルと Effort を渡す。Webでは `proposed` カードが返信内と Develop に表示され開始操作で `queued` に進む。Discord では専用の開発スレッド（`dev_thread_id`）を発行（または既存 `dev_thread_id` を指定して継続）して即座に `queued` へ入れ、会話をブロックせず `dev_thread_id` を添えて返信する。ジョブ終了時は依頼元の Discord チャンネルへ結果と `dev_thread_id` を通知する。`list_development_threads` と `get_coding_task_status`（`job_id` または `dev_thread_id` 指定）で後からスレッドと進捗を追える。
- DeepSeekのFront Brainは[委譲スキル](../../backend/skills/compact-cli-handoff/SKILL.md)を読む。開発ジョブでは、利用者が言っていない制約・手順・完了条件を足さない（#489）。一般作業の委譲（`delegate_to_agent`）は、目的、必須の制約、完了条件に絞って依頼する。
- Git開発ジョブは依頼を1回のCLIセッションで実行する。CLIへ渡すのは依頼文と短い補足1文だけで（変更を伴う作業が終わればpushとPR作成を行う／mergeは依頼に含まれる場合だけ行う／結果を日本語で報告する）、進め方・検査・commitの判断はCLIとリポジトリの指示ファイルに任せる。実行全体の上限は60分（`PETIT_CODING_JOB_TIMEOUT_MINUTES`）。上限に達したジョブは失敗になり、「続きから再開」で同じ会話の続きを依頼できる。CLIがすでに変更を加えている可能性があるため、失敗したセッションは自動再実行しない。PCモードのAntigravityはCore Tool向けの構造化応答と応答単位の再試行を使う。
- 同じ開発スレッドの次のGit開発ジョブは、リポジトリの作業場所・ブランチ・会話の文脈を引き継ぐ（[スレッドの継続](#スレッドの継続)）。
- Chatの開発カードとDevelopは、管理者向けSSEでCLIの受信・検証・再試行などの進捗文に加え、思考テキスト・実行中ツール名・応答・実行ステップの要約を表示する。Git開発のCLIが使ったツールは、実行したコマンドや対象パスを1行ずつ流し、同じ内容を `cli_tool` イベントとして保存して完了後も読めるようにする（#479）。レビュー待ち（`ready_for_review` / `merged_for_review`）のジョブは、会話上にレビュー完了ボタンと変更ファイル一覧（状態・追加/削除行数）を直接表示し、ファイルを選ぶとその差分が開く。Git開発ジョブでオープンなPRが作成された場合は `merge_ready` フラグを立て、Develop 上に「CI確認後マージ」ボタンを表示する。押下後は `merging` 状態で PR の CI チェック完了を待ってマージし、マージ成功時はレビュー待ち（`ready_for_review`）にせず `completed` にする（CI失敗やマージ失敗時はエラーを表示して `ready_for_review` に戻す）。一方、外部でPRがマージされたことを検知した場合（定期同期・手動同期・完了時検出）は自動で閉じず `merged_for_review`（マージ済み・レビュー待ち）へ遷移させ、未レビューの `ready_for_review` と区別する。`ready_for_review` / `merged_for_review` / `checks_failed` / `interrupted` は `POST /api/coding/jobs/{job_id}/complete`（またはエージェントツール `complete_coding_task`）で理由メモ（`review_note`）と実施者（`reviewed_by`）を記録して `completed` に閉じられる。リポジトリ／会話の表示中は、戻るボタンが画面上部に追従する。保存済みの結果・差分・承認はジョブ詳細から取得する。CLIの生JSONや読み取ったファイル本文は進捗配信・イベントに保存しない。
- Developのレビュー欄は「要判断」「報告のみ」「マージ済み」を表示し、状態の最終更新から3日以上経過したレビュー待ちを表示する。PRがなく、事前レビューで「閉じてOK」と推奨された通常のレビュー待ちは「報告のみ」とする。管理者または `coding:write` の外部エージェントは `POST /api/coding/jobs/{job_id}/pre-review` に `summary`（テスト結果を含められる要約）と `action`（`close_ok` または `needs_decision`）を渡せる。添付後もジョブの状態は維持される。
- Developで会話を表示中は、30秒ごとと画面復帰時にリビジョンを確認し、更新があれば履歴を取得する。レビューでは変更ファイル一覧を先に取得し、選んだファイルの差分をその場で取得する。ブラウザがバックグラウンドに入ると定期通信を止め、取得中の読み取りとライブ接続を中断する。Core側のジョブは継続する。
- ジョブがレビュー待ち・チェック失敗・失敗・PC操作の承認待ち・再起動での中断になると、通知カテゴリ `development`（初期OFF）の通知イベントを1件作る（#483）。文面は状態だけで、依頼内容・パス・CLIの出力は含めない。リンク（`?view=development&dev_thread=<スレッドID>`）からDevelopの該当スレッドが開く。利用者自身の取消とレビュー完了は通知しない。通知を作れなくてもジョブの状態は変えない。上部のIslandは、承認待ちと直近24時間の失敗・チェック失敗・中断も表示する（[Islandの表示](../ui/morph-island.md)）。
- Develop のフォームは管理者の送信で `queued` を作る。以降はどちらも同じ Coding Job Worker が処理し、同じリポジトリで `running` のジョブがある場合だけ順番待ち（`queued`）にして、異なるリポジトリやリポジトリ指定なしのPCタスクは並行して実行する。順番待ち（`queued`・未取消）のジョブは実行開始前であれば `PATCH /api/coding/jobs/{job_id}` および Develop 画面から依頼テキスト（`goal`）を編集でき、編集時にすでに実行が始まっていた場合は `409 Conflict` を返す。
- request ID と入力のハッシュで再送を判定し、状態の更新条件で承認と Worker の取得を一度に限る。実行中に Core が停止・再起動した場合は `interrupted`、明示的な取消要求で停止した場合は `cancelled` とする。いずれも作業コピーを保持する。
- 旧ジョブの記録と API は残す。旧開発ページの URL は Develop タブへ移動する。通常の会話カタログでは、旧 `delegate_coding_task` と worktree 変更 Tool に代わって開発提案を公開する。

## スレッドの継続

同じ開発スレッドでGit開発ジョブを続けると、直前のジョブと同じ作業場所とブランチをそのまま使う。前回までの編集とcommitが残り、差分レビューは開始コミットからの累積になる。

- 引き継ぐ条件は、同じスレッド・同じリポジトリ・同じCLIで、前回ジョブのセッションIDがあること。CLIのセッションは、HEADが動いても1つの開発スレッドにつき1つを保つ（#612）。今回の開始コミットが前回ジョブの開始コミットから終了時のHEADまでの範囲にあれば、そのまま依頼文だけを渡す（#481）。利用者や他のスレッドのジョブがそれ以外へHEADやブランチを動かした場合も、セッションは再開し、前回と今回のブランチ・コミットを示す「作業場所の変更通知」と、作業前にGitの状態を確認する指示を依頼文の前に添える。このときの進捗は `workspace_ready` と `session_resumed` になる。
- 終了時のHEADは、ジョブの終了時（成功・失敗・取消）に `coding_job_heads` へ保存する。Core の再起動で `interrupted` にしたジョブは、再起動時点の作業場所のHEADを保存する。記録がないジョブは、開始コミットが同じ場合だけ引き継ぐ。
- CLIの永続セッションを利用する場合は、CLIが報告したセッションIDを `coding_job_sessions` にジョブ単位で保存する（Claude Code の `session_id`、Antigravity CLI の `conversation_id`、専用ホームを使うCodexの Thread ID）。会話の本文はCLI側にある。
- Codexで標準の `~/.codex` を共有する Git / PC モードの開発ジョブは、一時スレッドで実行する。Codexの対話一覧への追加を防ぎ、PETITが保存した直近の依頼・結果の要約で文脈をつなぐ。PC操作の承認後は、元の依頼と承認・実行結果も渡す。開発スレッドに保存済みのCodexセッションIDは参照せず、`PETIT_CODEX_HOME` が標準とは別のディレクトリを指す環境では永続セッションを利用する（#671）。
- 次のジョブが同じCLIなら、そのセッションを再開し（`claude --resume`、`agy --conversation`、Codex `thread/resume`）、今回の依頼文だけを渡す。別のCLIへ切り替えた場合はセッションを渡さず、スレッドの直近履歴の要約と「作業場所を引き継いでいる」旨を渡す。
- CLIが作業を始める前にセッションの再開を拒否した場合に限り、同じジョブ内で1回だけ新しいセッションを開始し、履歴の要約を渡す。作業開始後の失敗は従来どおり自動再実行しない。
- 中断・失敗・取消・チェック失敗で終わった最新のジョブには「続きから再開」ボタンを表示する。押すと、同じスレッド・同じモデル設定で続きの依頼を新しいジョブとして送る。自動では再実行しない。
- Developの詳細にはCoreの静的チェックとCLIのコマンド検証を表示する。Git差分の静的チェックには、リポジトリで有効な `core.autocrlf` を使う。保存済みの結果は実行時点の記録として残す。
- 進捗には `workspace_continued` / `session_resumed` / `session_restarted` を記録する。PCモードで永続セッションを利用するジョブも、承認後の再開時や同じ開発スレッド・同じ対象・同じCLIでの継続時は保存したセッションを再開する（`resume_unavailable` 時は1回だけ新規セッションで再開する）。作業場所はジョブごとの scratch を使う。
- 最終活動（最新ジョブの更新日時、ジョブがなければスレッドの作成日時）から30日経過した開発スレッドは、未完了ジョブがない場合に限り自動でアーカイブ（`archived_at`）し、Develop の一覧・件数から非表示にする。ジョブ記録や会話履歴自体は DB に保持し、同じスレッドで新たに開発ジョブが登録された場合は一覧へ再表示する。

## モデルと利用枠

管理者としてPETITを開くと、接続・許可済みのCLIの利用枠をバックグラウンドで確認する。未開始と確認でき、週次残量がある5時間枠へ `Say HI` を1回送る。対象は Antigravity の Gemini 共通枠と Claude/GPT 共通枠、Codex の Work 共通枠、Claude Code の Claude 共通枠。各枠で代表モデルを1つ使う。送信試行はSQLiteに記録し、タブの重複やCoreの再起動後も同じ枠への試行を5時間抑える。通常の会話や開発ジョブに履歴は作らない。

判定にはCLIまたは契約の利用量から取得した現在値とリセット時刻を使う。読み取れない場合や、課金なしで送れると確認できない場合は見送る。Claude Code では有効なCLIのサブスクリプション認証が必要。Antigravity の確認用リクエストではクレジット超過利用を無効にする。

| 選択 | 実行 CLI | モデルと Effort |
| --- | --- | --- |
| Claude Opus 5.5 | Claude Code | `opus` と `--effort` |
| Claude Sonnet 5.5 | Claude Code | `sonnet` と `--effort` |
| Codex Sol 6.2 / 6.1 | Codex app-server | CLIのモデル一覧を確認し、`gpt-6.2-sol` を優先。6.1のみ対応なら `gpt-6.1-sol` を使う。Effortは `turn/start.effort` |
| Antigravity Helium | Antigravity CLI | `gemini-helium-<effort>` |
| Antigravity Neon | Antigravity CLI | `gemini-4-neon-<effort>` |

Effort は low / medium / high、既定は medium。自動選択（`auto`）は、既存の開発スレッドを続ける場合で直近ジョブのモデルが利用可能であればそれを優先して引き継ぐ（#575）。新規スレッドや引き継ぎ先が利用不可の場合は、利用可能な候補を週次、次いで5時間枠の残量順に比較する。Antigravityの週次残量には選択時に20ポイントを加え、同条件ではHeliumを優先する。直近のモデルがHydrogenの場合はHeliumへ読み替え、Effortを引き継ぐ。旧キー `antigravity_hydrogen` を使う新規依頼もHeliumに解決する。0% の枠を持つ候補は除外し、不明な枠は既知の残量より後に置く。Develop 画面で既存スレッドを開いたときは、モデル選択の既定が `auto`（直近ジョブのモデル継続表示）・Effort が直近ジョブの値へ同期され、手動で別モデル・Effort へ切り替えることもできる。

利用枠と認証の確認結果（`GET /api/coding/usage` とジョブ作成時のモデル選択で共通）は公式 CLI から取得してキャッシュする。取得から60秒以内はそのまま使う。60秒を超え1時間以内なら、その値をすぐ返しつつ裏で1回だけ取り直す（ジョブ作成がCLIへの問い合わせを待たない。#485）。1時間を超えた場合と未取得の場合は、問い合わせの完了を待つ。古い値では選べるモデルがない・選択したモデルが使えないと判定された場合は、断る前にその場で取り直して判定し直す。Develop を開いた時にも裏で取り直す。設定の変更と利用制限エラーはキャッシュを即時に破棄する。Antigravity の `/usage` は Gemini 共通の5時間枠と週次枠を使う。Codex は `account/rateLimits/read` を使う。Claude は認証確認に加え、PETIT のジョブ履歴から5時間40リクエスト・7日200リクエストを目安に推定する。Anthropic の実契約枠や他のアプリからの消費は含まない。利用制限エラーから5時間は5時間枠を0%と扱う。

Codex は OS 標準の CLI 認証を参照する。明示的に分離する場合は `PETIT_CODEX_HOME` を使う。Claude Code の設定ではサーバーPCの公式ブラウザ認証を開始でき、状態確認とログアウトを行える。Claude Code のエージェントモードで `--restricted` が見つからない場合は `claude update` を案内する。

## 実行範囲と承認

- Git ルートでは、登録リポジトリそのものを作業場所とし（ダイレクト作業方式・#456）、現在のブランチで作業を行う。CLIは自分のファイル・端末Toolで調査、編集、テスト、ビルド、ローカルcommitを行う。差分レビューには開始コミット以降のcommit済み・未commitの変更を含める。登録・選択するリポジトリは信頼できるものに限る。
- Git 以外の登録フォルダではそのフォルダを、指定なしでは Windows の論理ドライブ全体を対象にする。Everything の Windows IPC または `es.exe` で問い合わせ、利用できない場合は件数・時間を制限してファイル名を走査する。機密性の高い名前や認証領域、PETIT ストレージ、リンク経由のパスは Core で除外する。
- PC のフォルダ一覧取得（`list_pc_dir`）・検索・テキスト読み取り（`start_line`/`end_line` による行範囲指定可）と、ジョブ専用の `storage/coding-scratch/` へのコピー・作業は開始確認の範囲に含む。読み取った本文は選択した CLI に渡り得る。ファイルの作成・置換提案（`write_pc_file`）は `content` の直接指定（1ステップ提案）と scratch ファイル（`source`）経由の両方に対応する。実行方式は Claude Code / Antigravity CLI ではジョブ専用 MCP ブリッジ（`/api/coding-bridge/` + `backend.petit_mcp`）、Codex では `dynamicTools` を使って1回のCLIセッション内で連続してツールを実行する（Core HTTPサーバーが利用できない環境では構造化ステップループへフォールバック）。なお、プロンプト肥大化を防ぐため、Coreは古いターンのツール結果や重複した再読込結果をサマリへ縮約し、承認済みPC操作結果およびスレッド履歴も直近のみ詳細を残して古い履歴を圧縮して渡す。
- 元ファイルへの書き込み・移動・削除、元フォルダでのコマンド実行は L2 の操作カードを作る。承認対象は登録済みのパス、引数と書き込み元のハッシュに固定する。元ファイルが変わった場合は適用しない。操作の承認は30分有効で、取消や不明結果からの自動再実行は行わない。コマンドは承認した argv をホストで実行する。
- Git開発はCodexのフルアクセス、Claude Codeの承認スキップ、AntigravityのAutoモード＋承認スキップ（`--dangerously-skip-permissions`）を使う。各CLIのプロセスはホスト上の実行ユーザーの権限で動く。CLIへの指示では指定のリポジトリ内での実行を指示し、Push・PR作成・mergeはユーザー依頼に含まれる場合に実行する。CLIで実行した検査は最終報告で読み、Coreは静的検査結果とGit差分を記録する。PC操作はCore Toolと承認を使う。
- `run_pc_command` は既定の読み取り専用コマンドおよびユーザーが「今後も許可」で追加したホワイトリスト（`pc_command_whitelist`）に一致する場合は即座に実行して出力をCLIへ返す。未登録コマンドは承認待ち（`waiting_approval`）となり、承認後はコマンド出力を保持してジョブを再開（`queued`）し、CLIへ結果を渡して調査を継続する。

公式 CLI の認証を使用し、PETIT の API キーや認証トークンを抽出しない。個人契約を外部アプリから使う条件については各提供元の利用条件を参照する。[Claude Code の利用条件](https://code.claude.com/docs/en/legal-and-compliance)・[Antigravity CLI の接続条件](../brain/antigravity-cli.md)

## Develop の受入

- [#428](https://github.com/Soso2e/PETIT/issues/428) の受入では、稼働中のPETITから登録リポジトリを選び、実CLIで直接編集、応答のストリーミング、差分レビュー、同じ開発スレッドでの再開まで確認する。個別の自動テストは [旧ログ](../archive/development-log-legacy.md) を参照する。
- 実CLIでのスレッド継続は `python scripts/smoke_development_thread.py --live` で確認できる。合成リポジトリと隔離したDBだけを使い、CLIごとに「編集してcommit → 同じスレッドで続きを依頼」を実行して、セッションの再開と、CLIが最初の依頼を覚えていることを検査する。本人のCLI契約枠を少量消費する。稼働中のPETITの画面操作は対象外。
- [#452](https://github.com/Soso2e/PETIT/issues/452) の入力欄修正は、Windows Chromeと模擬APIで、12秒周期の定期更新後もフォーカス・下書き・選択範囲が残ることを確認済み。実サーバー接続時と日本語IMEの変換中は受入時に確認する。
