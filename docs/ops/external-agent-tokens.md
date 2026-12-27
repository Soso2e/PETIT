# 外部エージェント向けトークン認証

> Status: **現行（第1段階＝読み取り、第2段階＝タスク作成、第3段階＝全機能のスコープ開放、第4段階＝CLI委任の開通、第5段階＝Core再起動の開放、第6段階＝ディスプレイ復帰の開放、第7段階＝委任の自動承認・依頼ごとの開発スレッドを実装）** / 関連: [#584](https://github.com/Soso2e/PETIT/issues/584)・[#590](https://github.com/Soso2e/PETIT/issues/590)・[#597](https://github.com/Soso2e/PETIT/issues/597)・[#602](https://github.com/Soso2e/PETIT/issues/602)・[#604](https://github.com/Soso2e/PETIT/issues/604)・[#606](https://github.com/Soso2e/PETIT/issues/606)・[#610](https://github.com/Soso2e/PETIT/issues/610)・[#608](https://github.com/Soso2e/PETIT/issues/608)
>
> 実装: `backend/agent_tokens.py`（保存・スコープ・監査・管理API・Tool呼び出しアダプタ）と `backend/setup_api.py` のミドルウェア（認証分岐）と依存ヘルパー。

Muse や Dots など外部AIエージェントが、PETIT Core を共通実行基盤として使うための恒常的なトークン認証。単なる読み取りAPIキーではなく、エージェントごとの発行・権限・失効・履歴を持つ仕組みとして設計した。第3段階で書き込み面を完成させ、以後は「必要なスコープを全部列挙したトークンを1回発行する」運用にする（再発行の繰り返しを避けるため）。

## 既存認証との関係（置き換えない）

| 認証 | 用途 | 今回の扱い |
| --- | --- | --- |
| 管理者セッションCookie（scrypt + HttpOnly） | 本人の管理操作全般 | **維持**。トークンの発行・失効・再発行・監査閲覧は管理者だけ |
| agent-bridge トークン | CLIエージェント向け、Turn単位・TTL 30分・最大40コール | **変更しない**。外部トークンからのTool呼び出しは、この橋と同じ実行境界（catalog・検証・承認・receipt）へ合流する |
| Discord等のサービストークン | チャネルBot → Core の共有シークレット | **変更しない** |

## トークン

- 形式: `petit_agent_` 接頭辞 + ランダム値。agent-bridge や Discord のトークンと判別できる。
- 保存: SQLite（`storage/app.db`）の `agent_tokens` テーブルに **sha256ハッシュのみ**。平文は発行・再発行時のレスポンスで1回だけ返す。表示用に接頭辞の一部（`token_prefix`）だけを残す。
- エージェントごとに独立して発行でき、失効（revoke）と再発行（reissue＝旧トークンを失効して新規発行）ができる。再発行した時点で旧トークンは即座に401になる。
- 発行時に有効期限は設けない（失効で止める運用）。期限付き発行は将来の拡張候補。

## スコープカタログ

形式は `resource:action`。パス→必要スコープの対応は `backend/agent_tokens.py` の `required_scope_for` / `_SCOPE_BY_PREFIX` / `TOOL_SCOPES` の1か所に集約する。対応がないメソッド・パスはトークンでは通らない（管理者のみ）。新しいエンドポイントやToolは既定で fail-closed。

### 読み取り（第1段階）

| スコープ | パス |
| --- | --- |
| `tasks:read` | `/api/notifications/tasks*` |
| `schedule:read` | `/api/notifications/reminders*` |
| `briefing:read` | `/api/briefing` |
| `work:read` | `/api/work-sessions*` |
| `coding:read` | `/api/coding*` |
| `conversations:read` | `/api/threads*`, `/api/turns*`, `/api/conversations` |
| `memory:read` | `/api/summaries` |
| `jobs:read` | `/api/activity/jobs`, `/api/jobs`, `/api/agent-tasks*` |
| `delegations:read` | `/api/delegations*` |
| `workspace:read` | `/api/workspace-context` |
| `system:read` | `/api/health`, `/api/connections`, `/api/model-routing`, `/api/notifications/status` |

### 書き込み（第2・3段階）

書き込みは原則として **Tool 呼び出し経由**（後述）。スコープと対応Tool:

| スコープ | 開放する操作 |
| --- | --- |
| `tasks:write` | Tool: `create_task` / `update_task` / `complete_task` / `set_task_parent` / `retry_task_sync`。タスク削除はPETIT側に機能が無いため対象外（代替は `update_task` でのキャンセル） |
| `schedule:write` | Tool: `add_schedule`（**ローカル予定のみ**。`destination` が `local` 以外は拒否） |
| `notifications:write` | Tool: `create_reminder` / `manage_reminder` |
| `work:write` | Tool: `start_work_session` / `update_work_session` / `record_past_work` / `delete_work_session` |
| `coding:write` | Tool: `propose_development_job` / `delegate_coding_task` / `add_coding_repository` / `complete_coding_task` / `cancel_coding_task`、REST: `POST /api/coding/jobs/{id}/complete` / `POST /api/coding/jobs/{id}/pre-review` / `POST /api/coding/jobs/{id}/sync-pr` / `POST /api/coding/jobs/sync-prs`。うち委任系2つは後述の**リポジトリ許可リスト**も必須 |
| `jobs:write` | Tool: `delegate_background_research`、REST: `POST /api/agent-tasks/{id}/cancel`（対応Toolが無いためこの1経路だけREST開放。開始はTool経由） |
| `memory:write` | Tool: `save_memory` |
| `delegations:write` | Tool: `delegate_to_agent` / `cancel_delegation`（catalogの可用性は既存ルールで文脈依存。可否は実行時に決まる） |
| `conversations:write` | REST: `POST /api/threads`、`POST /api/threads/{id}/turns`、`PATCH /api/threads/{id}`、`POST /api/turns/{id}/cancel`（対応Toolが無いためREST開放。後述の非管理者制約つき） |

### ピンポイントスコープ（第5・6段階）

リソースの読み書きではなく「単一の名前付き操作」だけを許可するスコープ。汎用名（`system:write` 等）は設けず、スコープ名自体が操作を表す。

| スコープ | 開放する操作 |
| --- | --- |
| `core:restart` | REST: `POST /api/agent/core/restart`（Core再起動。実行中ジョブのガードつき、後述）。setup の他の操作は引き続き一切開けない |
| `display:wake` | REST: `POST /api/agent/display/wake`（ホストのディスプレイ復帰、後述）。他のホスト/OS操作は一切開けない |

### ワイルドカード方針

- 発行できるのは `*:read`（全リソースの読み取り）のみ。照合でも `*:read` は読み取りにしか効かず、書き込みをカバーしない。`resource:*` は照合では受理する形にしてあるが、発行はできない。
- **`*:write` は発行できない**。「全部入りトークン」は全スコープの明示列挙で発行する。理由: (1) 監査・失効の単位をスコープ単位で追える、(2) 将来スコープが増えたときに、既発行トークンへ無言で権限が広がらない。

### 全部入りトークンの発行例（管理者セッションで1回だけ）

```js
fetch('/api/setup/agent-tokens', {
  method: 'POST',
  headers: {'Content-Type': 'application/json'},
  body: JSON.stringify({agent_name: 'Muse', scopes: [
    '*:read',
    'tasks:write', 'schedule:write', 'notifications:write', 'work:write',
    'coding:write', 'jobs:write', 'memory:write', 'delegations:write',
    'conversations:write', 'core:restart', 'display:wake'
  ]})
}).then(r => r.json()).then(d => console.log(d.token))
```

## 認証の流れ

1. 外部エージェントが `Authorization: Bearer petit_agent_...` を付けて `/api/*` を呼ぶ。
2. ミドルウェアが接頭辞を見て agent-token 経路に入り、ハッシュで照合する（無効・失効は401）。
3. メソッド・パス（Tool呼び出しはTool名）から必要スコープを求め（`required_scope_for`）、対応がない場合とスコープ不足はいずれも403。
4. 通過したリクエストは通常のハンドラへ進み、結果ステータスが監査に記録される。
5. Bearer を付けないリクエストは従来通り（管理者Cookieが必要）。不正な `petit_agent_` トークンは管理者セッションがあっても fail-closed で401。
6. ルーター自体が管理者依存を持つ coding_api は、依存側でも同じ判定（管理者セッション **または** スコープを満たすトークン）を通す（`setup_api._admin_or_agent_token`）。第1段階ではこの依存が `coding:read` を401にしていたため、第3段階で修正した。

## Tool 呼び出し（第2・3段階）

- `POST /api/agent/tools/{tool}`: body は Tool の引数オブジェクト。Tool 名がパスに含まれるため、ミドルウェアの静的対応でスコープ判定でき、ホワイトリスト（`TOOL_SCOPES`）に無い Tool は403。
- `POST /api/agent/tasks`（要 `tasks:write`）: 第2段階のタスク作成専用エンドポイント。互換のため残し、内部は汎用実行部を共用する。body は `{title（必須）, due_date, priority, area, reason}` のみ。

agent-bridge は Turn 束縛の短期トークン前提のため恒常トークンからは直接呼べない。代わりに `backend/agent_tokens.py` の薄いアダプタが、エージェント専用の内部 Thread/Turn（Thread ID は `agent-token-<token id>`、タイトルは「外部エージェント: <名前>」）を発行し、agent-bridge と同じ手順で Tool を呼ぶ:

1. 公開 catalog の schema で引数を検証する（未知の項目は検証側で拒否）。
2. `tools.requires_confirmation(tool)` が True なら `store.propose` で**承認待ちにして止める**（202 `awaiting_user_approval`）。承認と消費は既存の確認APIが担い、承認なしに実行されることはない。トークン側から承認・却下を決定する経路は無い。
3. False なら `brain.execute` で実行する（200 `completed`）。effect receipt と各Toolの同期キュー（Notion同期など）は既存経路そのまま。実行が失敗したら 422 `failed`。
4. 呼び出しは Turn の messages に残り、Turn は `waiting_approval` / `completed` / `failed` で閉じる。監査（`agent_token_audit`）にもメソッド・パス・スコープ・結果ステータス・Tool名（detail）が残る。
5. 検証・実行で例外が出た場合も Turn は必ず終端状態（`failed`）へ倒す。Turn が `running` のまま残ると、その Thread への後続呼び出しが 429（thread_busy）で拒否され続け、1回の誤った引数でトークンが恒常的に使えなくなるため。プロセス異常終了時の残存分は起動時リカバリ（`conversation_store.recover`）が受け持つ。

### 承認消費時の束縛（#597 レビュー修正）

エージェント由来 Turn の承認は、通常の会話 Turn と同じ確認API（`conversation_api.decide`）で消費されるが、実行範囲は提案時に束縛される:

- 承認レコード（`turn_approvals`）が保持する **対象Toolと引数そのもの** だけが実行される。承認後に Turn を `brain.run` で継続することはしない（継続するとモデルが管理者権限でスコープ外の追加Toolを呼べてしまうため）。却下された場合は実行せず Turn を `cancelled` で閉じる。
- エージェントの識別は内部 Thread ID（`agent-token-<token id>`）に束縛されている。承認消費の時点でトークンを再検証し、**失効している、または対象Toolのスコープを失っている場合は、承認済みでも実行しない**（Turn は `failed` で閉じる）。

risk 判定は既存設計に従う。たとえば `create_task` は `low_risk_write` のため通常は即時実行され、`add_schedule` や `create_reminder`、`cancel_coding_task` は `confirm_write` のため承認待ちになる。アダプタ側で独自に緩めたり厳しくしたりはしていない。risk 分類が変われば同じコードのまま振る舞いが追随する。

### スキーマ参照（第4段階）

- `GET /api/agent/tools`: 呼び出しトークンのスコープがカバーするホワイトリスト内Toolだけについて、`{name, description, parameters, scope}` を返す。あわせて、そのトークンの `allowed_repositories`（後述）と `auto_approve_delegation`（後述）も返す。ホワイトリスト外のToolは存在自体を返さない。認証は「何らかの読み取りスコープを持つ有効なトークン」で、応答は常に呼び出し元トークンの権限範囲に絞られる。
- 外部エージェントは委任系Toolの引数を推測せず、この経路で確定仕様を取得してから呼ぶ。

### CLI委任（第4段階）

開発・調査の委任には2つの経路があり、役割が異なる。どちらも `coding:write` とリポジトリ許可リストの両方を満たさないと使えない。

| 経路 | 形 | ユーザーゲート |
| --- | --- | --- |
| `propose_development_job`（提案経路・デフォルト） | ジョブを `proposed`（開始確認待ち）で登録する。`auto_approve_delegation` フラグ付きトークンは即 `queued`（#610） | ユーザーが開発画面で開始する（フラグ付きトークンはなし） |
| `delegate_coding_task`（即時委任経路） | provider と base_commit を明示して直接委任する | PETIT の承認（`requires_confirmation`）で止まり、承認後に即キュー入り。ただし `auto_approve_delegation` フラグ付きトークンの開発モードは承認待ちなし（後述） |

**開発スレッド（#610）**: 外部トークンからの委任は、依頼ごとに新しい開発スレッド（Develop タブに出る）を作る。続きにしたい場合だけ `dev_thread_id` を指定すると、同じ作業場所・CLIセッションを引き継ぐ（スレッドの対象リポジトリと `repository` が違えば拒否）。対象は許可リスト内のリポジトリ・開発フォルダから `repository` で選ぶ。既存スレッドは `GET /api/coding/threads`（`coding:read`）で探せる。

**応答（#610）**: 委任系の Tool 呼び出しが実行まで進んだ場合（200）、トップレベルに `job_id` と `dev_thread_id` を返す（`result` にも同じ値がある）。外部エージェントは `GET /api/coding/jobs/{job_id}` をポーリングし、`status` が `completed`（調査）/ `ready_for_review`・`checks_failed`（開発）/ `failed`・`cancelled` になったら `summary` などを回収する。完了の push 通知（Webhook）は無い。承認待ち（202）になった `delegate_coding_task` は、承認後に `GET /api/turns/{request_id}` の `effects[].result` に `job_id` が入る。

`delegate_coding_task` は公開 catalog（`brain.PUBLIC_TOOLS`）の外にあるため、アダプタはホワイトリスト内Toolに限り Tool Registry のスキーマで検証するフォールバックを持つ（公開 catalog 自体は変更していない）。実行は従来どおり registry dispatch + effect receipt。

**確定引数仕様**（`GET /api/agent/tools` でも取得できる）:

`propose_development_job`（必須: `repository`, `goal`）

| 引数 | 型 | 備考 |
| --- | --- | --- |
| `repository` | string | 登録名か登録済みの絶対パス。**外部エージェントでは必須**（空文字＝全PC対象は拒否） |
| `goal` | string (1–8000) | 依頼原文。利用者が言っていない制約・手順は足さない |
| `dev_thread_id` | string | 既存の開発スレッドを引き継ぐ場合のみ |
| `model_key` | enum | `auto` または開発モデルキー |
| `effort` | enum | 開発モデルの effort |
| `lightweight` | boolean | 軽量な読み取り調査向けのモデル選択ヒント（実行自体は読み取り専用にならない。調査専用は delegate の `research` を使う） |

`delegate_coding_task`（必須: `repository`, `goal`, `provider`, `base_commit`）

| 引数 | 型 | 備考 |
| --- | --- | --- |
| `repository` | string | 登録名か登録済みの絶対パス（許可リスト内のみ） |
| `goal` | string | 開発・調査の目的 |
| `provider` | enum | `codex` / `antigravity_cli` / `claude_code` |
| `base_commit` | string | 開始時点の HEAD コミット（変わっていると作成時にエラー） |
| `task_id` | integer | 紐付けるタスク（任意） |
| `project_id` | string | 紐付けるプロジェクト（任意） |
| `research` | boolean | 調査モード（後述）。既定 false |
| `dev_thread_id` | string | 既存の開発スレッドの続きにする場合のみ（#610）。省略で新規スレッド |

結果の取得は従来の読み取り経路のまま: `GET /api/coding/jobs` / `GET /api/coding/jobs/{id}`（`coding:read`）で summary / checks / tests / branch が読める。リポジトリ・provider・モデルの一覧は `GET /api/coding/config`（`coding:read`）。

### レビュー完了・PRマージ同期（`coding:write`）

- PRが外部でマージされた開発ジョブ（`ready_for_review` / `checks_failed` / `interrupted`）は自動クローズせず `merged_for_review`（マージ済み・レビュー待ち）へ遷移する（定期同期または `POST /api/coding/jobs/{job_id}/sync-pr` / `POST /api/coding/jobs/sync-prs`）。
- 外部エージェントは `complete_coding_task` ツール（`POST /api/agent/tools/complete_coding_task`）または `POST /api/coding/jobs/{job_id}/complete`（ともに `coding:write` スコープ）で `ready_for_review` / `merged_for_review` / `checks_failed` / `interrupted` のジョブを理由メモ（`reason`）付きで `completed` に閉じられる。実施者（`reviewed_by = "agent:<agent_name>"`）と日時（`reviewed_at`）、メモ（`review_note`）がジョブに記録される。

### リポジトリ許可リスト（委任の安全弁）

- トークンごとに `allowed_repositories`（解決済みの絶対パス配列）を持つ。**管理APIでのみ**設定でき、トークン側からは変更できない。発行時は登録名でも指定でき、保存されるのは解決済みのルートパス。
- **空（未設定）= 委任不可**（fail-closed）。PETIT 全体の登録済みフォルダ制限（`coding_roots`）は土台として維持し、許可リストはその部分集合としてエージェントごとに絞る。
- 検証は2時点で実施する: (1) Tool 呼び出し時 — `repository` を解決して照合し、不一致・未登録・未指定は **Turn も承認待ちも作らずに** 400 で拒否。(2) 承認消費時 — `approval_block_reason` が承認時点の許可リストで再検証し、提案後に外れていたら承認済みでも実行しない。
- `add_coding_repository`（フォルダ登録）は許可リストを広げない。登録だけでは委任できず、委任には管理者による許可リスト追加が別途必要。

### 委任の自動承認（第7段階）

- トークン属性 `auto_approve_delegation`（真偽値、既定 false）が有効なトークンからの `delegate_coding_task` は、**開発モードに限り**承認待ちを作らずにそのままキュー入りする。根拠は、委任が開始時HEADの隔離コピーで作業し Push / PR / merge をせず、レビューが `ready_for_review` 段階にあるため、開始前の承認ゲートは不要というユーザーの決定。応答は通常の実行結果（200 `completed`）に `auto_approved: true` が付く。
- **research モードは対象外**（フラグ有効でも従来通り承認待ち）。他の確認付きToolも従来通りで、承認フロー全般は無効化しない。`propose_development_job` は同じフラグで開始待ち（`proposed`）を省き即 `queued` になる（#610）。
- **再検証は飛ばさない**: 承認待ちを挟まない代わりに、承認消費時に行っていた再検証（`approval_block_reason`: トークンの有効性・対象Toolのスコープ・許可リスト照合）を、DBから読み直した最新のレコードで**キュー入りの前に**実施する。ブロックされた場合は実行せず Turn を `failed` で閉じる（承認消費時のブロックと同じ扱い）。呼び出し時点の検証（スコープ判定・許可リスト照合）も従来通りで、二重の防御は変えない。
- **設定は管理APIのみ**: `PATCH /api/setup/agent-tokens/{id}/auto-approve-delegation`（発行時の指定も可、再発行時は引き継ぐ）。許可リストと同じく、トークン保持者自身が自分のトークンに付与する経路は無い（権限昇格になるため）。
- **監査**: 自動承認で開始した呼び出しは detail が `tool=delegate_coding_task auto_approved` になり、通常承認（202）と後から区別できる。

### 調査モード（research）

- `delegate_coding_task` の `research=true` で作るジョブは調査専用: 開始時HEADの隔離クローンで作業し、**ブランチを作成しない**（元リポジトリは無変更）。CLI への指示には「調査専用・ファイル変更禁止・結果報告のみ」を明示する。静的チェックは実行せず、終了ステータスは `completed` で、回収するのは summary のみ（レビュー待ちにしない）。
- 開発モード（`research=false`）は Develop の現行方式（ダイレクト作業方式、#456）で動く: **登録リポジトリそのものを作業場所とし、現在のブランチ上で**編集・commitし、通常の開発ジョブと同様に（`GIT_NATIVE_NOTE` で）変更を伴う作業が終われば push と PR 作成を行う（merge は依頼時のみ。外部トークン経由のジョブは新規の開発スレッドに紐づく。#610）。チェック後に `ready_for_review` になり、差分は Develop で確認できる。レビュー仕様は変更していない。

### 会話経路の制約（conversations:write）

スレッド作成とメッセージ送信は REST で開放するが、この経路の Turn は `is_admin` が管理者Cookieでのみ立つ既存仕様のため、**トークン単独では非管理者モードの会話として処理され、Tool は一切使われない**。会話経由でTool実行へ権限昇格する抜け道にはしない。Tool実行はスコープ付きの Tool 呼び出し経路だけ。

### 予定の位置づけ（schedule:write）

予定の正本は TimeTree で、書き込みは TimeTree 側が原則という運用方針がある。PETIT 自身の書き込みも既存設計どおりローカル予定だけ（architecture §2.6）。そのため外部トークン経路でも `add_schedule` の `destination` は `local` に固定し、TimeTree へ直接書く実装はしない。予定の変更・削除は PETIT 側に Tool が無いため対象外。

### Core再起動（第5段階）

- `POST /api/agent/core/restart`（要 `core:restart`）は、setup 操作の中で唯一トークンに開けたもの。実行は管理者用エンドポイントと同じ機構（`core_restart.requested` を立てるだけ）で、第二の再起動経路は作らない。要求が受理された時点で 202 を返し、その後 managed ランチャーがワーカーを入れ替える。ランチャー管理外なら管理者用と同じ 409。要求の連打は Event の set が冪等なので二重に効かない。
- 管理者用にある `instance` 照合は持ち込まない。あれは古い画面からの誤操作防止であり、トークンの要求は応答している Core 自身に宛てられるため対象が自明だから。
- **ガード**: コーディングジョブが実行系を占有している間は再起動しない。数える状態は `running` と `queued`（取消要求なし）の2つ。再起動は `running` を `interrupted` に倒して自動再実行しない（`coding_jobs.start()` のリカバリ）ため直接の実害があり、`queued` はディスパッチャが順に claim する確定待ちで、再起動要求と claim の競合を避けるため。`proposed` / `waiting_approval` / `ready_for_review` / `checks_failed` はユーザーの判断待ちで実行しておらず、再起動後もそのまま残るため数えない。ブロック時は 409 で状態別件数を本文と監査 detail（`core_restart blocked queued=N running=M`）に残す。
- **スコープの後付け**: スコープは発行時に焼き込まれるが、この段階のために再発行（値の入れ替え）を強いるのは避ける。管理者は `PATCH /api/setup/agent-tokens/{id}/scopes` で既存トークンのスコープを値据え置きのまま差し替えできる（検証は発行時と同じ。`*:write` はここでも付与できない）。手順は: 一覧で現在のスコープを確認 → `core:restart` を足した全量を PATCH → 既存の平文のまま再起動が使える。

### ディスプレイ復帰（第6段階）

PC は起きているのにディスプレイだけが落ちていると、外部エージェントが PC 側の操作（Chrome拡張経由のブラウザ操作など）をできずに詰まる。その復帰だけを開ける。

- `POST /api/agent/display/wake`（要 `display:wake`）: 実装は `backend/display_power.py`。復帰手段は **SendInput によるマウス微移動（+1px → −1px、移動量ネットゼロ）**。実入力として扱われてアイドルタイマがリセットされ、画面オフから復帰する。WM_SYSCOMMAND / SC_MONITORPOWER(-1) のブロードキャストは、現在の Windows では無視されることが多くブロードキャスト送信自体もブロックし得るため不採用。`mouse_event` は SendInput の旧APIのため不採用。
- **切り分け**: 対象は「PCは起きているが映像出力だけ止まっている」状態だけ。PC自体がスリープしていれば Core が応答しないため、このAPIはタイムアウトし、それ自体が呼び出し側の判別手段になる。レスポンスは事実だけを返す: `host_awake`（Coreが応答した時点で PC はスリープしていない）、`idle_seconds_before`（復帰試行直前の最終入力からの経過秒。GetLastInputInfo 由来、取れない環境では null）、`attempted` / `method` / `input_injected`、`supported` / `platform`。
- **制約**: 復帰は「点灯」までで、**ロック解除はしない**（ロック画面が点くだけ）。モニター本体の電源オフ・入力切替違いはソフトウェアでは解決できない。SendInput は Core が動くセッションでのみ効く（Core はユーザーのログオンセッション常駐が前提。セッション0では注入できず、その場合は 502 で「注入失敗」を返し、監査 detail は `display_wake failed` になる）。非Windowsでは `supported: false` を 200 で返し、何も操作しない。
- スコープの後付けは Core 再起動と同じ PATCH（値据え置き）で行う。

### ジョブ実行中のスリープ抑止（第6段階）

- コーディングジョブの実行中は、`coding_jobs.run_job` が実行スレッドで `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)` を保持し、終了時（正常・異常・取消を問わず finally）で `ES_CONTINUOUS` のみに戻す。実行中にディスプレイが落ちたり PC がスリープしたりして、後続の確認・操作が滞るのを防ぐ。
- 状態はスレッド単位のため、設定と解除はジョブを実行するスレッド自身が行う。常時抑止はしない（ジョブ実行中だけ）。抑止の失敗はジョブ実行を妨げない（best-effort、非Windowsでは何もしない）。

## 対象外（開けないもの）

| 対象 | 理由 |
| --- | --- |
| セットアップ / 認証情報・秘密値の読み書き（`/api/setup/*`）、トークン管理そのもの | 資格情報そのもの。発行・失効・再発行・監査閲覧は管理者専用のまま。**唯一の例外が Core 再起動**（`core:restart` スコープ＋専用経路＋ジョブガードつき、第5段階）で、それ以外の setup 操作は開けない |
| 承認・却下の決定 | 承認待ちを「作る」ことはできても、決定はユーザー専用 |
| データ全削除・初期化などの破壊的操作 | 取り返しがつかないため |
| 銀行・支払い等の金銭操作 | PETIT の対象外領域 |
| `write_home_file` / `edit_home_file` | PETIT Home への汎用ファイル書き込みは影響範囲が広く Tool 単位の統制になじまない。将来 `home:write` として別途検討 |
| `update_persona_file` | 人格設定の変更はユーザー専用 |
| `register_project` / プロジェクト紐付け系 | 設定性の強い操作。将来 `projects:write` 候補 |
| `send_discord_file` 等の外部送信 | 外部送信は承認モデルが別 |
| `find_projects` / `get_local_development_status` | 委任フローに不要なプロジェクトワークスペース情報まで含む。リポジトリ参照は `GET /api/coding/config` と `GET /api/agent/tools` の許可リストで足りる |
| Discord セッション専用 Tool（`create_discord_reminder` 等） | catalog の可用性が Discord セッション限定で、外部トークン経路では利用不可 |
| タスク削除・予定の変更/削除 | PETIT 側に対応機能が存在しない |

## 監査

- `agent_token_audit` テーブルに、エージェント名・メソッド・パス（クエリ文字列は除く）・必要スコープ・結果ステータス・時刻・detail（Tool呼び出し時は `tool=<名前>`）を記録する。リクエスト本文・トークン・秘密値は記録しない。
- 拒否（403）と承認待ち（202）も記録する。通過リクエストは `last_used_at` も更新する。
- ハンドラが理由を残す場合は detail が具体的になる。例: Core再起動のジョブガードによる拒否（409）は `core_restart blocked queued=N running=M`、自動承認で開始した委任（200）は `tool=delegate_coding_task auto_approved`。ミドルウェアは `request.state` に置かれた detail を既定値より優先する（ハンドラ側の上書きはこの用途だけ）。

## 管理API（管理者セッション必須、同一オリジン検査あり）

| メソッド | パス | 内容 |
| --- | --- | --- |
| POST | `/api/setup/agent-tokens` | 発行。body: `{agent_name, scopes, allowed_repositories?, auto_approve_delegation?}`。平文トークンを含む応答はこの1回だけ |
| GET | `/api/setup/agent-tokens` | 一覧（ハッシュ・平文は返さない） |
| PATCH | `/api/setup/agent-tokens/{id}/repositories` | リポジトリ許可リストの差し替え。body: `{allowed_repositories}`（登録名・パス可、解決済みルートで保存） |
| PATCH | `/api/setup/agent-tokens/{id}/scopes` | スコープの差し替え（トークン値は不変）。body: `{scopes}`（全量。検証は発行時と同じ） |
| PATCH | `/api/setup/agent-tokens/{id}/auto-approve-delegation` | 委任の自動承認フラグの設定・解除。body: `{auto_approve_delegation}`（真偽値） |
| POST | `/api/setup/agent-tokens/{id}/revoke` | 失効 |
| POST | `/api/setup/agent-tokens/{id}/reissue` | 再発行（旧トークン失効＋新トークンを1回だけ返す。スコープと許可リストは引き継ぐ） |
| GET | `/api/setup/agent-tokens/audit?agent_name=&limit=` | 監査ログ閲覧 |

UIは未実装。管理はこのAPI（と将来の設定画面）で行う。

## 段階計画

1. **書き込みスコープ（タスク作成）**: 実装済み（#590）。
2. **全機能のスコープ開放**: 実装済み（#597、本書）。汎用 Tool 呼び出し＋対象外の明示。
3. **Muse 側 Custom Connector**: 実装済み（読み取り＋書き込みコマンド、全部入りトークンで実測検証済み）。
4. **CLI委任の開通**: 実装済み（#602、本書）。委任系2経路＋許可リスト＋スキーマ参照＋調査モード。デプロイ後に実機で delegate→結果取得を通しで確認する。
5. **Core再起動の開放**: 実装済み（#604、本書）。ピンポイントスコープ `core:restart`＋実行中ジョブガード＋スコープの値据え置き差し替え（PATCH .../scopes）。デプロイ後に実機で、許可リスト登録済みトークンへのスコープ追加と再起動を通しで確認する。
6. **ディスプレイ復帰の開放**: 実装済み（#606、本書）。ピンポイントスコープ `display:wake`＋SendInput 微移動による復帰＋状態の区別情報。あわせてコーディングジョブ実行中だけのスリープ/画面オフ抑止。デプロイ後に実機で、画面を落とした状態からトークン経由で復帰できることと、ジョブ実行中にスリープへ移行しないことを確認する。
7. **委任の自動承認**: 実装済み（#608、本書）。トークン単位フラグ `auto_approve_delegation`（管理APIのみ設定）で、開発モードの `delegate_coding_task` だけ承認待ちを挟まずキュー入りする。再検証（承認消費時と同一）と監査の自動承認マークは維持。デプロイ後に、管理APIで Muse トークンへフラグを設定し、保留中の委任を投げ直して実機で確認する。
8. **依頼ごとの開発スレッドと job_id 返却**: 実装済み（#610、本書）。委任ごとに新しい開発スレッド（`dev_thread_id` で継続可）、応答に `job_id` / `dev_thread_id`、`propose_development_job` も自動承認フラグに従う。
9. **将来候補**: `projects:write`、`home:write`、エージェント間通信の拡張。いずれも本書の対象外リストの理由を解消してから別Issueで扱う。

## runtime-flows.md との関係

第1段階はミドルウェアの認証分岐と管理APIの追加のみで更新対象外だった。第2段階で外部トークンからの Tool 呼び出しを追加したため runtime-flows.md に節を設け、第3段階で汎用 Tool 呼び出しに合わせて更新した。
