# 外部エージェント向けトークン認証

> Status: **現行（第1段階＝読み取り専用、第2段階＝タスク作成のみ書き込みを実装）** / 関連: [#584](https://github.com/Soso2e/PETIT/issues/584)・[#590](https://github.com/Soso2e/PETIT/issues/590)
>
> 実装: `backend/agent_tokens.py`（保存・スコープ・監査・管理API・タスク作成アダプタ）と `backend/setup_api.py` のミドルウェア（認証分岐）。

Muse や Dots など外部AIエージェントが、PETIT Core を共通実行基盤として使うための恒常的なトークン認証。単なる読み取りAPIキーではなく、エージェントごとの発行・権限・失効・履歴を持つ仕組みとして設計し、段階的に書き込みやCLI実行へ広げる。

## 既存認証との関係（置き換えない）

| 認証 | 用途 | 今回の扱い |
| --- | --- | --- |
| 管理者セッションCookie（scrypt + HttpOnly） | 本人の管理操作全般 | **維持**。トークンの発行・失効・再発行・監査閲覧は管理者だけ |
| agent-bridge トークン | CLIエージェント向け、Turn単位・TTL 30分・最大40コール | **変更しない**。将来、外部トークン認証の先でこのTool呼び出し境界を再利用する（段階計画 §4） |
| Discord等のサービストークン | チャネルBot → Core の共有シークレット | **変更しない** |

## トークン

- 形式: `petit_agent_` 接頭辞 + ランダム値。agent-bridge や Discord のトークンと判別できる。
- 保存: SQLite（`storage/app.db`）の `agent_tokens` テーブルに **sha256ハッシュのみ**。平文は発行・再発行時のレスポンスで1回だけ返す。表示用に接頭辞の一部（`token_prefix`）だけを残す。
- エージェントごとに独立して発行でき、失効（revoke）と再発行（reissue＝旧トークンを失効して新規発行）ができる。再発行した時点で旧トークンは即座に401になる。
- 発行時に有効期限は設けない（失効で止める運用）。期限付き発行は将来の拡張候補。

## スコープ

- 形式は `resource:action`（例: `tasks:read`）。パス→必要スコープの対応表は `backend/agent_tokens.py` の `_SCOPE_BY_PREFIX` の1か所だけに置く。
- 対応表にないパスはトークンでは通らない（管理者のみ）。新しいエンドポイントは既定で fail-closed。
- ワイルドカード: 発行時に受理するのは `*:read`（全リソースの読み取り）のみ。照合でも `*:read` は読み取りにしか効かず、書き込みをカバーしない。`resource:*` は照合では受理する形にしてあるが、発行はできない。
- **第2段階の書き込み境界**: 発行できる書き込みスコープは `tasks:write` のみで、開放する経路も `POST /api/agent/tasks` の1つだけ。それ以外の書き込みスコープ（`schedule:write`、`*:write` 等）は発行自体を拒否し、対応表にないメソッド・パスは引き続き403にする。

初期カバー範囲（既存GET）:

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

## 認証の流れ

1. 外部エージェントが `Authorization: Bearer petit_agent_...` を付けて `/api/*` を呼ぶ。
2. ミドルウェアが接頭辞を見て agent-token 経路に入り、ハッシュで照合する（無効・失効は401）。
3. メソッド・パスから必要スコープを求め（`required_scope_for`）、対応がない場合とスコープ不足はいずれも403。
4. 通過したリクエストは通常のハンドラへ進み、結果ステータスが監査に記録される。
5. Bearer を付けないリクエストは従来通り（管理者Cookieが必要）。不正な `petit_agent_` トークンは管理者セッションがあっても fail-closed で401。

## タスク作成（第2段階・#590）

`POST /api/agent/tasks`（要 `tasks:write`）。body は `{title（必須）, due_date, priority, area, reason}` のみで、未知の項目は拒否する。

agent-bridge は Turn 束縛の短期トークン前提のため恒常トークンからは直接呼べない。代わりに `backend/agent_tokens.py` の薄いアダプタが、エージェント専用の内部 Thread/Turn（Thread ID は `agent-token-<token id>`、タイトルは「外部エージェント: <名前>」）を発行し、agent-bridge と同じ手順で `create_task` Tool を呼ぶ:

1. 公開 catalog の schema で引数を検証する。
2. `tools.requires_confirmation("create_task")` が True なら `store.propose` で**承認待ちにして止める**（202 `awaiting_user_approval` を返す）。承認と消費は既存の確認APIが担い、承認なしに実行されることはない。
3. False なら `brain.execute` で実行する。effect receipt、楽観的ローカル保存、Notion同期キューは既存の `create_task` 経路そのまま（201 `created`）。
4. 呼び出しは Turn の messages に残り、Turn は `waiting_approval` / `completed` / `failed` で閉じる。監査（`agent_token_audit`）にもメソッド・パス・スコープ・結果ステータスが残る。

現行の `create_task` は `low_risk_write` のため通常は即時実行される。これは既存設計の判定に従ったもので、アダプタ側で独自に緩めたり厳しくしたりはしていない。risk が `confirm_write` へ変われば同じコードのまま承認待ち経路に倒れる。

## 監査

- `agent_token_audit` テーブルに、エージェント名・メソッド・パス（クエリ文字列は除く）・必要スコープ・結果ステータス・時刻を記録する。リクエスト本文・トークン・秘密値は記録しない。
- 拒否（403）も記録する。通過リクエストは `last_used_at` も更新する。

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

1. **書き込みスコープ（タスク作成）**: 実装済み（#590）。上記「タスク作成」参照。
2. **タスク完了・削除・更新**: `create_task` と同じアダプタ方式で、対象Toolごとにスコープを分けて開放する。削除は `destructive` として承認必須のままにする。
3. **予定変更**: `schedule:write`。TimeTree書き込みとの役割分担（予定の正本はTimeTree、PETITは読み取り同期）を整理してから開放する。
4. **CLI実行**: Coding Job の参照→開始をスコープ分けし、開始は承認必須にする。
5. **エージェント間通信**: エージェント宛のメッセージ／委譲を監査可能な形で追加する。
6. **Muse 側 Custom Connector**: 読み取り接続は検証済み。タスク作成への対応は、本段階のマージ・デプロイ後に Muse 用トークンへ `tasks:write` を追加発行して行う。

## runtime-flows.md との関係

第1段階はミドルウェアの認証分岐と管理APIの追加のみで更新対象外だった。第2段階は外部トークンからの Tool 呼び出し（確認付き書き込み・承認の消費・effect receipt の既存フローへの合流）を追加するため、runtime-flows.md に「外部エージェントトークンからのタスク作成」節を追加した。
