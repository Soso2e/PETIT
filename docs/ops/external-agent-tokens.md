# 外部エージェント向けトークン認証

> Status: **現行（初期段階＝読み取り専用を実装）** / 関連: [#584](https://github.com/Soso2e/PETIT/issues/584)
>
> 実装: `backend/agent_tokens.py`（保存・スコープ・監査・管理API）と `backend/setup_api.py` のミドルウェア（認証分岐）。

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
- ワイルドカード: 発行時に受理するのは `*:read`（全リソースの読み取り）のみ。照合では `resource:*` も受理する形にしてあるが、初期段階では発行できない。
- **初期段階の強制**: action が `read` 以外のスコープは発行自体を拒否し、認証時も GET/HEAD 以外のメソッドはスコープに関わらず403にする。二重に読み取り専用を守る。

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
3. メソッドが GET/HEAD 以外、対応表にないパス、スコープ不足はいずれも403。
4. 通過したリクエストは通常のハンドラへ進み、結果ステータスが監査に記録される。
5. Bearer を付けないリクエストは従来通り（管理者Cookieが必要）。不正な `petit_agent_` トークンは管理者セッションがあっても fail-closed で401。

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

## 段階計画（未実装）

1. **書き込みスコープ**: `tasks:write` 等を、既存の確認・承認・effect receipt の境界を通す形でのみ開放する。トークン単独で無承認の書き込みは行わない。
2. **agent-bridge 再利用**: 外部トークンで認証したエージェントが、Tool catalog・risk・承認を通る Tool 呼び出しを使えるようにする。
3. **CLI実行**: Coding Job の参照→開始をスコープ分けし、開始は承認必須にする。
4. **エージェント間通信**: エージェント宛のメッセージ／委譲を監査可能な形で追加する。
5. **Muse 側 Custom Connector**: 本APIを土台に Muse 側のコネクタを作り、実機の稼働中Coreで読み取り接続を検証する（PETIT側のマージ・デプロイ後）。

## runtime-flows.md との関係

今回の変更は `/api/chat`・Thread/Turn API・Tool実行フローのいずれにも触れず、ミドルウェアの認証分岐と管理APIの追加のみのため、runtime-flows.md の更新対象外。
