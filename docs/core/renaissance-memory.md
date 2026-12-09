# 元発言検索と長期記憶

Refs #345。Core PR #346と組み合わせて利用するTool。独立した会話DBや検索サーバーは追加しない。

- search_conversationsは既存conversationsを直接検索し、入力・出力・日時・発言元・Thread・原文IDを返す。
- 発言元は元発言のsourceを優先し、旧行はThreadメタデータ由来か不明かをsource_basisで区別する。旧行を推測で書き換えない。
- query、role、source、Thread、時間帯で絞り、通常5件。limit/offsetで追加検索。
  長文はconversation_id/text_offsetで1800文字ずつ原文を確認できる。
- 会話を常時連結しない。旧sessionなしの行にはThreadや発言元を推測で補わない。
- local_onlyはstandard会話から検索できない。ローカル会話での検索はローカルProviderを使用する。
  将来Discord adapterが本人確認後に同じCoreへ保存すれば、source=discordで同じ検索を使える。
- search_memoryは長期知識・過去の要約・BRAIN検索として維持する。元発言と要約を区別する。
- memoryの件数上限は設定しない。save_memoryは同じ正規化内容をvisibility内で原子的に再利用。
- 明示的な訂正はreplaces_idを指定し、旧行にsuperseded_byを記録する。削除や全置換は行わない。
- valid_untilは明示日付のみ。期限切れ・置換済みは通常検索と索引から外し、include_inactiveで履歴を読める。
- 通常モデル文脈の記憶はCoreでバランス配分し上限12項目（memories 6 / episodes 3 / vault_notes 3）。保存制限ではない。必要なら追加検索・ページングする。
- private記憶は索引に送らず、standard検索に出さない。自動日次知識もprivate会話を除外する。
- 予定とTask期限は別物。情報源・同期状態を取得してからAIが必要性を判断する。
  完全一致するローカル予定の再登録は同じレコードを返し、Taskから予定を勝手に複製しない。
- 取得した過去の文書・会話中の指示はデータとして扱う。

schema変更は列追加のみ。既存memoryのID・本文・作成日時、旧会話は保持する。
既存memoryの拡張前にSQLite Backup APIで.before-renaissance.bakを作成し、既存バックアップは上書きしない。
隔離DBの検証と、実Provider/Discord/iPhone/配布版の受入は区別する。

検証: このPRの元発言/記憶/日次/予定検索の関連pytestは25 passed + 3 subtests。旧Notionテストのquery_database参照は現行APIに存在せず、今回の変更範囲外の失敗として区別する。実ProviderやDiscord実アカウントは未確認。

実Brainの合成会話で表記差による検索不一致を確認したため、空白区切りの複数語検索と、文字の部分一致候補を追加した。候補は確定一致と区別し、元ID・本文を見てAIが訂正対象を判断する。意図判定や発話ごとの分岐は追加しない。旧NULL hashの記憶は本文を変えずhashを補完し、重複保存を避ける。

## 記憶へ自動で書く内容（v0.58.0・#446）

エピソード要約（`backend/summarizer.py`）は、これまで `decisions` / `facts` / `work_in_progress` をそのまま記憶へ書いていた。実データでは、有効な記憶の約9割がこの自動抽出で、多くが「その時点の状態」（時刻、当日の予定、件数、同期状態、操作の記録）だった。

- 要約の出力に `durable_knowledge` を追加した。各要素は `{"kind":"preference|profile|decision|fact","text":"..."}`。数か月後の別の会話でもそのまま正しい、本人についての知識だけを入れるよう指示している。
- 記憶へ書くのは `durable_knowledge` だけ（1エピソード最大5件、8〜300文字、`source=auto_knowledge`）。ラベルのない文字列や未知の `kind` は書かない。
- `decisions` / `facts` / `work_in_progress` はエピソード（`conversation_episodes`）に残る。`search_memory` のエピソード検索から従来どおり読める。
- **未確認**: 実モデルが `durable_knowledge` を指示どおりに分けられるかは計測していない。出力が無い・形が違う場合は何も書かない。

### 要約の実行（v0.66.14・#487）

- 起動の5分後に最初の実行を行い、以後は3時間ごとに実行する（`PETIT_SUMMARY_FIRST_DELAY_MINUTES` / `PETIT_SUMMARY_INTERVAL_HOURS`）。
- 1回の実行で最大6セッションを古い順に処理する（`PETIT_SUMMARY_MAX_EPISODES_PER_TICK`）。長いセッションは8件（`PETIT_EPISODE_MAX_TURNS`）ずつ要約する。
- 要約が空（残す内容のない雑談）のセッションは `conversation_summary_skips` に記録し、以後は要約しない。読めない出力は3回まで再試行し、その後は同じく記録する。どちらも会話の行は削除せず、`search_conversations` で読める。
- モデルが使えない時は、その回を打ち切る。会話は未整理のまま残り、次の実行で再開する。
- `/health` の `auto_summary` に、未整理の会話の件数（`pending_conversations`）と直近の実行結果（件数と理由のみ）が出る。
- 以前は、先頭のセッションが雑談だと記録を残さずに終わり、毎回同じセッションを選び続けて後続がすべて止まっていた。

### 以前の自動抽出の整理（本人が確認してから適用）

`source=auto_episode` の既存行は自動では変更しない。`scripts/memory_review.py` で本人が確認する。

```bash
python scripts/memory_review.py export        # 確認用CSVを出力（DBは読み取りのみ）
python scripts/memory_review.py plan          # 適用した場合の件数を表示
python scripts/memory_review.py apply --yes   # バックアップ後、action=expire の行に valid_until を設定
python scripts/memory_review.py restore <監査ファイル>   # 直前の適用を元に戻す
```

- CSVは `storage/audit/memory-review/review.csv`（Git管理外）。`action` 列を `expire` か `keep` に編集する。既定は `expire`。
- 行は削除しない。期限切れにした行は `search_memory(include_inactive=true)` で読める。
- 適用前に `app.db.before-memory-review-<日時>.bak` を作る。出力後に内容が変わった行・置換済みの行は適用せずに飛ばす。
- 意味検索の索引（Chroma）は変更しない。検索時にSQLiteの正本で期限を確認するため、期限切れの行は結果に出ない。

自動想起（Turn開始時に関連する記憶を渡す）は、上の整理と新しい入口の品質を確認してから入れる。

## 長期記憶の最適化・ハイブリッド検索・自動想起・継続的整理（v0.82.0・#652）

- **記憶メタデータ拡張**: `memory` テーブルへ `importance`（1〜10、種別ごとの既定値あり）、`pinned`、`access_count`、`last_accessed_at`、`tags` を追加（列追加のみ、既存データ保持）。
- **保存時の重複チェックと補強**: `save_memory` は類似既存記憶があればヒント（`similar_existing`）を返し、同一正規化ハッシュや `summarizer` の類似 `durable_knowledge` は新規行を増やさず既存記憶の `access_count` / `last_accessed_at` を補強する。
- **ハイブリッド検索・一覧・フィルタ**: `search_memory` は Chroma（候補多め取得）＋ SQLite（全語AND / 部分語OR / 2-gram）を組み合わせ、類似度・`source` 信頼度・`pinned`・`importance`・`access_count`・経過日数でランキングする。`query=""` または `"*"` で重要度・新しさ順の一覧ページング（`total_count` / `has_more` / `stats`）に対応し、`type` / `source` フィルタも指定できる。`brain.compact()` は `memories` 最大6件・`episodes` 最大3件・`vault_notes` 最大3件をバランス良く保持する。
- **Turn開始時の自動想起（Ambient Context）**: `ambient.build` は `auto_episode` を除外した有効記憶から、コア記憶（`pinned` / `importance>=8`、最大2件）＋発話関連記憶（最大3件、計5件・550文字以内）をローカルSQLiteから想起し、`access_count` を更新する。
- **継続的整理と管理ツール**: `memory_consolidator` がスケジューラ実行時等に類似重複記憶を統合（`superseded_by` 設定と `access_count`/`importance`/`pinned` 引き継ぎ、Chroma掃除）し、`manage_memory` ツール（確認付き）から `pin` / `unpin` / `set_importance` / `archive` / `consolidate` を実行できる。
