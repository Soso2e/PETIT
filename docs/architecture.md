# PETIT Architecture — 現行の実装概要

> Status: **現行（実装済みの概要）** / Last updated: **2026-11-06**（v0.45.0 開発版）
>
> PETITがいまどう動いているかを1枚で把握するための入口。
> 目指す姿は [Concept.md](../Concept.md)、会話処理・Tool実行の詳細フローの正本は [runtime-flows.md](runtime-flows.md) を見る。
> 本書と runtime-flows.md が食い違う場合は runtime-flows.md を正とし、本書を直す。

---

## 1. 全体像

```mermaid
flowchart TD
    subgraph Channels[入口]
        Desktop[Desktop / Electron<br/>小型会話・作業画面・ウェイクワード・音声]
        Web[Web / PWA<br/>iPhone は Tailscale 経由]
        Discord[Discord Bot<br/>別プロセス・Owner モード MVP]
    end

    Channels --> API[FastAPI Core<br/>/api/chat・/api/threads・/api/turns]
    API --> Ledger[(Thread / Turn / Events<br/>SQLite が正本)]
    API --> Select[Brain 選択<br/>管理UIの優先順位・mixed / cli_only]

    Select --> Native[native Tool Loop<br/>DeepSeek / LM Studio]
    Select --> Codex[Codex app-server]
    Select --> Agy[Antigravity CLI<br/>公式 agy・明示接続時のみ]
    Select --> Claude[Claude Code CLI<br/>公式 claude・明示接続時のみ]

    Native --> Gate[Tool Registry<br/>公開 catalog・schema・risk]
    Codex -->|dynamic PETIT Tool| Gate
    Agy -->|Tool 要求 JSON| Gate
    Claude -->|Tool 要求 JSON| Gate

    Gate -->|確認が必要| Approval[承認<br/>SQLite に保存・一度だけ消費]
    Approval --> Domain
    Gate -->|Read / 低リスク Write| Domain

    subgraph Domain[Domain サービス]
        Life[タスク・予定・リマインダー・リスト]
        Work[作業セッション・作業統計・引き継ぎ]
        Memory[記憶・元発言検索・BRAIN]
        Project[Project Continuity・GitHub evidence]
        Coding[Coding Job<br/>Codex / Antigravity CLI]
        Jobs[Durable Read Task・通知]
    end

    Domain --> Store[(SQLite storage/app.db)]
    Domain --> External[Notion / Google Calendar・Gmail / GitHub / TimeTree / Obsidian]
```

---

## 2. 層ごとの説明

### 2.1 入口（Channels）

| 入口 | 実装 | 詳細 |
| --- | --- | --- |
| Web / PWA | `frontend/`（HTML / CSS / Vanilla JS）を FastAPI から配信。Chat / Univ / Develop / Dashboard の4画面 | [ui/ui-chat-first-dashboard.md](ui/ui-chat-first-dashboard.md)、[channels/iphone_phase0_tailscale.md](channels/iphone_phase0_tailscale.md) |
| Desktop | `desktop/`（Electron）。既存のCoreへ接続するクライアントで、Core は同梱しない。ウェイクワードは openWakeWord（`wake/`） | [desktop/desktop.md](desktop/desktop.md)、[voice/openwakeword.md](voice/openwakeword.md) |
| 音声 | Desktop の音声会話、Web 録音、AivisSpeech 読み上げ | [voice/voice_mode.md](voice/voice_mode.md)、[voice/aivis_speech.md](voice/aivis_speech.md) |
| iOS | `ios/PETITMobile` は試作段階 | [../ios/PETITMobile/PHASE_STATUS.md](../ios/PETITMobile/PHASE_STATUS.md) |
| Discord | **Owner モード MVP（v0.46.0）**。別プロセスの Bot（`backend/channels/discord/`）が DM・指定サーバーのメンションを `/api/channels/discord/events` へ中継し、owner 判定は Core が行う。owner 以外は固定の案内だけで Brain を呼ばない。承認ボタン（owner のみ・Discord 由来の承認のみ）と通知の DM 配送（opt-in）あり。Guild モードは `PETIT_DISCORD_GUILD_MODE=on` のときだけ動き、既定は本人専用（owner 以外には無反応）。`/petit digest` で毎日の進捗投稿（v0.68.0） | [channels/discord-bot.md](channels/discord-bot.md)、[life/activity-digest.md](life/activity-digest.md) |

### 2.2 会話の台帳（Thread / Turn）

- 会話はThreadごとに独立し、Turn（1回のやり取り）は受け付けた時点でSQLiteに保存する。同じ request ID で再送されたら、保存済みの結果を返す。
- 他のThreadの履歴は通常の文脈に入れない。横断検索は専用のToolで明示的に取得する。
- 詳細: [core/renaissance-core.md](core/renaissance-core.md)、[core/conversation-state.md](core/conversation-state.md)

### 2.3 Brain（会話の担当AI）

- **1回のTurnを、優先順位で選んだ1つのBrainが最後まで担当する。** 順位は管理UIで設定する（[ops/setup-integrations.md](ops/setup-integrations.md)）。
- 対応するBrain:
  - **DeepSeek / LM Studio**: PETIT内部の native Tool Loop で動く（8 rounds / 12 calls で停止）。
  - **Codex CLI**: app-server の Agent Loop。PETIT の Tool は dynamic Tool として渡す。Codex の shell / apps / plugins / subagent は無効にしている。
    - **エージェントモード（v0.47.0、設定で ON のときだけ）**: 作業場所を PETIT Home にし、ファイル操作・開発は Core の Home ファイル Tool と worktree Tool で行う。Codex 自身の sandbox は read-only・shell なしのまま。詳細は [brain/agent-home.md](brain/agent-home.md) §4.5。
  - **Antigravity CLI**: 公式 `agy` を本人のCLI認証で起動する。設定画面で明示的に接続したときだけ使える。規約上の許諾は未確定（[brain/antigravity-cli.md](brain/antigravity-cli.md)）。
  - **Claude Code CLI**: 公式 `claude` をヘッドレスで起動し、組込みTool・MCP・設定読込を無効にしてJSONで判断だけを受け取る。明示接続時のみ（[brain/claude-code-cli.md](brain/claude-code-cli.md)）。
    - **エージェントモード（v0.46.0、設定で ON のときだけ）**: PETIT Home を作業場所に、組込みファイル Tool と PETIT Tool（MCP）を使い、PreToolUse Hook で L0〜L3 の線を引く。人格ファイルは差分承認。詳細は [brain/agent-home.md](brain/agent-home.md) §4.3。
- **Ambient Context（v0.58.0）**: owner のTurnでは、計測中の作業・今日と明日の予定・優先度Highの未完了タスクを、Coreが最初の呼び出しの前に参考データとして渡す。ローカルSQLiteの読み取りだけで、全Brain共通。詳細は [core/ambient-context.md](core/ambient-context.md)。
- 既定の優先順位は Concept §4 と同じ Antigravity CLI → Codex → Claude Code → DeepSeek。未接続の候補は飛ばす。保存済みの順位は書き換えず、新しく接続したCLIは方針順の位置へ挿入する（Antigravity CLIの「先頭へ」ボタンは従来どおり）。
- **Front Brain（設定のトグルで ON のときだけ）**: Turn の順位だけ DeepSeek を先頭にする。開発は `propose_development_job` で開始確認を待ち、その他の複数ステップ作業は `delegate_to_agent` で作業用 Thread に任せる（委譲先: Antigravity CLI / Codex / Claude Code）。詳細は [brain/front-brain-delegation.md](brain/front-brain-delegation.md)。
- `brain_transport=cli_only` にすると、CLI（Codex / Antigravity CLI / Claude Code CLI）だけを使い、APIへは切り替えない。
- 障害時は、Toolを実行する前に限って次の候補へ切り替える。Tool実行後に障害が起きたら、そのTurnは失敗として扱う。
- Antigravity SDK は撤去済み（[brain/sdk-retirement.md](brain/sdk-retirement.md)）。
- キーワードで先に処理する旧ルーター（agent / capability_router / brain_runtime / context_broker / dialogue_resolution / project_router など）は v0.45.0 で撤去した。画像付き会話は `vision_reply.py` のRead専用1 Callへ移した（[archive/runtime-flows-legacy-routing.md](archive/runtime-flows-legacy-routing.md)）。
- 詳細: [runtime-flows.md](runtime-flows.md) の「v0.34.0: 初期設定・優先順位と単一Brain」、[brain/persistent-agent-workspace.md](brain/persistent-agent-workspace.md)

### 2.4 Tool・承認・実行記録

- Tool は `backend/tools/registry.py` に登録すると、Brain から呼べるようになる。どのBrainから呼ばれても、同じ schema・risk・承認を通る。
- 書き込みは確認カードで承認を取り、承認は一度だけ消費する。SQLiteへの書き込みは Domain の保存と実行記録（effect receipt）を同じ transaction で確定する。
- 外部への書き込みは exactly-once を主張しない。途中で止まったものは unknown とし、自動では再実行しない。
- 詳細: [runtime-flows.md](runtime-flows.md) の §3〜§5、§10

### 2.5 Domain（機能）

| 領域 | 主な中身 | 詳細 |
| --- | --- | --- |
| 生活・タスク | ローカルタスク（SQLite）、Notion 双方向同期、リスト、リマインダー、予定（ローカル / Google Calendar 読み取り / TimeTree 取り込み） | [life/](life/) |
| 作業記録 | 作業セッション、作業統計、Dashboard の90日集計、引き継ぎメモ | [life/work-statistics.md](life/work-statistics.md) |
| 記憶・ナレッジ | 記憶の保存と訂正、元発言の検索、Obsidian BRAIN 検索、Discord 過去ログ検索（Knowledge Gateway / FTS5）、Chroma（置き換え可能な検索インデックス） | [core/renaissance-memory.md](core/renaissance-memory.md)、[core/assistant-architecture.md](core/assistant-architecture.md) |
| プロジェクト | Project Continuity（開始・再開・完了の確認）、GitHub evidence、ローカル開発環境の観測 | [core/assistant-architecture.md](core/assistant-architecture.md)、[dev/](dev/) |
| 開発ジョブ | Chat の開始確認と Develop の直接送信を同じ台帳へ保存。同じ開発スレッドのGitジョブは作業場所とCLIのセッションを引き継ぐ。Gitリポジトリでは直接作業方式（#456）で選択したCLIがネイティブToolで編集・検査・commitし、PC モードで検索・コピー・承認付きの直接操作を扱う。モデル・Effort と利用枠は開発ジョブごとに選ぶ | [dev/coding-tasks.md](dev/coding-tasks.md) |
| バックグラウンド | Durable Read Task（ニュース・天気）、通知イベント、Web Push、Discord ログ同期・索引化、活動ログの取り込みと毎日の進捗投稿（DeepSeek 3段要約） | [core/durable-read-tasks.md](core/durable-read-tasks.md)、[channels/web_push_notifications.md](channels/web_push_notifications.md) |

### 2.6 データの正本

| データ | 正本 |
| --- | --- |
| 会話・Turn・承認・実行記録・タスクのミラー・作業記録 | SQLite（`storage/app.db`、Git 管理外） |
| Discord 過去ログ・添付ファイル索引 | SQLite（`storage/archive/<zone>.sqlite`、Git 管理外） |
| 編集できるタスク・プロジェクト | Notion（SQLite はミラーと送信キュー） |
| 個人の知識・決定 | Obsidian BRAIN（Markdown） |
| 予定 | Google Calendar（読み取りのみ）。PETIT からの書き込みはローカル予定だけ |
| 開発の証拠 | GitHub（読み取りのみ） |
| 意味検索 | Chroma（正本ではなく、作り直せるインデックス） |

### 2.7 設定と認証

- 秘密値は環境変数、または Git 管理外の暗号化設定に置く。Web API や HTML には返さない。
- 管理者ログインは1つ（scrypt + HttpOnly cookie + Origin 検査）。非管理者は Tool を使わない通常会話モードになる。
- 外部エージェント向けトークン認証（#584・#590・#597・#602・#604・#606・#608・#610）: エージェントごとに発行する Bearer トークン（SQLite にハッシュのみ保存、失効・再発行・監査あり）。読み取りはスコープで許可された GET のみ、書き込みはホワイトリスト化した書き込みTool全部をスコープ付きで既存Tool実行系（承認・effect receipt）経由で開放し、Toolの無い書き込み（会話・ジョブ取消）だけをスコープ付きRESTで補う。`*:write` は発行できず、全部入りトークンは全スコープの明示列挙で発行する。CLI委任（開発・調査ジョブの投入）はエージェントごとのリポジトリ許可リストで追加に絞り、スキーマ参照（`GET /api/agent/tools`）で引数仕様を正規に取得できる。管理者がフラグ（`auto_approve_delegation`）を付けたトークンの開発モード委任だけは承認待ちを挟まずキュー入りする（承認消費時と同じ再検証をキュー入り前に実施し、監査に自動承認と残す）。setup 操作は原則開けず、例外はピンポイントスコープで開けた単一操作だけ（Core 再起動 `core:restart`＝実行中ジョブがある間は拒否、ディスプレイ復帰 `display:wake`＝点灯のみでロック解除なし）。コーディングジョブの実行中はディスプレイ/スリープを抑止する。スコープは管理APIでトークン値据え置きのまま差し替えできる。管理者認証は置き換えない。詳細は [ops/external-agent-tokens.md](ops/external-agent-tokens.md)。
- **アカウントという概念はまだない。** 設定はホストごと。

---

## 3. ディレクトリ構成

```text
PETIT/
  backend/        FastAPI Core（main.py / app.py）、Brain、Tool Registry（tools/）、Domain サービス
  frontend/       Web / PWA の画面（Vanilla JS）
  desktop/        Electron の Desktop クライアント
  wake/           ウェイクワードのモデルと学習資材
  ios/            iOS ネイティブ版の試作
  tools/          バックエンド外の単体ツール（TimeTree バックアップなど）
  scripts/        セットアップ・スモークテスト・運用スクリプト
  tests/          Python / Node のテスト
  reports/        実機・合成データでの検証結果
  storage/        実行時データ（Git 管理外）
  docs/           設計・仕様（配置は docs/README.md）
  Concept.md      目標（北極星）
  AGENTS.md       開発ルールの正本
  PROGRESS.md     再開時の優先事項と重要な未確認事項
```

---

## 4. 目標（Concept.md）との差

| 目標 | 現状 | 次の一手 |
| --- | --- | --- |
| Router（DeepSeek）と Executor（CLI）の分離 | 既定は1つのBrainがTurnを最後まで担当。トグル ON で DeepSeek が最初の担当になり、CLI へ委譲できる（v0.50.0） | 実 CLI での通し確認と振り分け精度の評価（[設計](brain/front-brain-delegation.md) §7） |
| Executor の優先順位 Antigravity ＞ Codex ＞ Claude Code ＞ DeepSeek | 既定値を方針順に設定済み（v0.44.0）。保存済みの順位は変えない | 実端末で各CLIの接続テスト |
| Claude Code CLI 対応 | 会話Brain・Coding Jobに実装（v0.44.0）。契約上の扱いは未確認 | 実ログイン環境での受入、得意分野による振り分け（§10） |
| アカウント型の設定共通化 | ホスト別の設定と管理者1名 | アカウントのモデルと保存先を設計する |
| Discord 常駐Bot | Owner モード（会話・承認ボタン・通知、v0.46.0） | Guild モード（D3〜）、実 Discord での受入 |
| ファイルの検索と添付 | 未実装 | Everything / ローカル / Drive の読み取り境界と送信の確認を設計する |
| 開発の司令塔 | Coding Job は静的checkまで | 実テスト実行・Push・PR を、承認つきで段階的に開放する |
| Desktop を主入口に | Electron クライアント。Core の自動起動・同梱はない | [desktop/desktop-foundation-design.md](desktop/desktop-foundation-design.md) の段階導入 |
