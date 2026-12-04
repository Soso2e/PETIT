# 外部エージェント向けトークン認証

> Status: **現行（第1段階＝読み取り、第2段階＝タスク作成、第3段階＝全機能のスコープ開放を実装）** / 関連: [#584](https://github.com/Soso2e/PETIT/issues/584)・[#590](https://github.com/Soso2e/PETIT/issues/590)・[#597](https://github.com/Soso2e/PETIT/issues/597)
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
| `coding:write` | Tool: `propose_development_job` / `add_coding_repository` / `cancel_coding_task` |
| `jobs:write` | Tool: `delegate_background_research`、REST: `POST /api/agent-tasks/{id}/cancel`（対応Toolが無いためこの1経路だけREST開放。開始はTool経由） |
| `memory:write` | Tool: `save_memory` |
| `delegations:write` | Tool: `delegate_to_agent` / `cancel_delegation`（catalogの可用性は既存ルールで文脈依存。可否は実行時に決まる） |
| `conversations:write` | REST: `POST /api/threads`、`POST /api/threads/{id}/turns`、`PATCH /api/threads/{id}`、`POST /api/turns/{id}/cancel`（対応Toolが無いためREST開放。後述の非管理者制約つき） |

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
    'conversations:write'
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

### 会話経路の制約（conversations:write）

スレッド作成とメッセージ送信は REST で開放するが、この経路の Turn は `is_admin` が管理者Cookieでのみ立つ既存仕様のため、**トークン単独では非管理者モードの会話として処理され、Tool は一切使われない**。会話経由でTool実行へ権限昇格する抜け道にはしない。Tool実行はスコープ付きの Tool 呼び出し経路だけ。

### 予定の位置づけ（schedule:write）

予定の正本は TimeTree で、書き込みは TimeTree 側が原則という運用方針がある。PETIT 自身の書き込みも既存設計どおりローカル予定だけ（architecture §2.6）。そのため外部トークン経路でも `add_schedule` の `destination` は `local` に固定し、TimeTree へ直接書く実装はしない。予定の変更・削除は PETIT 側に Tool が無いため対象外。

## 対象外（開けないもの）

| 対象 | 理由 |
| --- | --- |
| セットアップ / 認証情報・秘密値の読み書き（`/api/setup/*`）、トークン管理そのもの | 資格情報そのもの。発行・失効・再発行・監査閲覧は管理者専用のまま |
| 承認・却下の決定 | 承認待ちを「作る」ことはできても、決定はユーザー専用 |
| データ全削除・初期化などの破壊的操作 | 取り返しがつかないため |
| 銀行・支払い等の金銭操作 | PETIT の対象外領域 |
| `write_home_file` / `edit_home_file` | PETIT Home への汎用ファイル書き込みは影響範囲が広く Tool 単位の統制になじまない。将来 `home:write` として別途検討 |
| `update_persona_file` | 人格設定の変更はユーザー専用 |
| `register_project` / プロジェクト紐付け系 | 設定性の強い操作。将来 `projects:write` 候補 |
| `send_discord_file` 等の外部送信 | 外部送信は承認モデルが別 |
| `delegate_coding_task` | 公開 catalog 外のため Tool 呼び出し経路の対象にできない（開発開始の公開経路は `propose_development_job`） |
| Discord セッション専用 Tool（`create_discord_reminder` 等） | catalog の可用性が Discord セッション限定で、外部トークン経路では利用不可 |
| タスク削除・予定の変更/削除 | PETIT 側に対応機能が存在しない |

## 監査

- `agent_token_audit` テーブルに、エージェント名・メソッド・パス（クエリ文字列は除く）・必要スコープ・結果ステータス・時刻・detail（Tool呼び出し時は `tool=<名前>`）を記録する。リクエスト本文・トークン・秘密値は記録しない。
- 拒否（403）と承認待ち（202）も記録する。通過リクエストは `last_used_at` も更新する。

## 管理API（管理者セッション必須、同一オリジン検査あり）

| メソッド | パス | 内容 |
| --- | --- | --- |
| POST | `/api/setup/agent-tokens` | 発行。body: `{agent_name, scopes}`。平文トークンを含む応答はこの1回だけ |
| GET | `/api/setup/agent-tokens` | 一覧（ハッシュ・平文は返さない） |
| POST | `/api/setup/agent-tokens/{id}/revoke` | 失効 |
| POST | `/api/setup/agent-tokens/{id}/reissue` | 再発行（旧トークン失効＋新トークンを1回だけ返す） |
| GET | `/api/setup/agent-tokens/audit?agent_name=&limit=` | 監査ログ閲覧 |

UIは未実装。管理はこのAPI（と将来の設定画面）で行う。

## 段階計画

1. **書き込みスコープ（タスク作成）**: 実装済み（#590）。
2. **全機能のスコープ開放**: 実装済み（#597、本書）。汎用 Tool 呼び出し＋対象外の明示。
3. **Muse 側 Custom Connector**: 読み取り接続は検証済み。本段階のマージ・デプロイ後に、全部入りトークン（全スコープ明示列挙）を1回発行し、コネクタへ書き込みコマンドを追加する。
4. **将来候補**: `projects:write`、`home:write`、エージェント間通信の拡張。いずれも本書の対象外リストの理由を解消してから別Issueで扱う。

## runtime-flows.md との関係

第1段階はミドルウェアの認証分岐と管理APIの追加のみで更新対象外だった。第2段階で外部トークンからの Tool 呼び出しを追加したため runtime-flows.md に節を設け、第3段階で汎用 Tool 呼び出しに合わせて更新した。
