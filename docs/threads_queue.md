# Threads投稿キュー（2026-12-21から）

Threads（namikilog）には、Googleドライブ `AI連携/Threads投稿/` に置かれた**承認済みのファイルだけ**を出します。
中身は蟹ちゃん（Muse）が作り、Namikiさんがスペースで承認したものです。このジョブは文面の判断をしません。

- 投稿: `.github/workflows/threads_queue.yml` → `threads_queue.py`
  - cron-job.org から15分ごとに `workflow_dispatch` で起動（GitHubの時刻指定は数時間遅れるため）。毎時7分の schedule は予備
- `main.py` は `THREADS_QUEUE_START` の日から、Threadsへのセール・質問・ブログ紹介・実録・BF宣伝の自動投稿をしない
  - コメントへのAI自動返信も止める（返信は type 返信 のファイルで出す）。Xへの投稿、サイト更新と価格記録は続ける
  - 1日3回の更新のたびに、Threads投稿ジョブが90分以上動いていなければDiscordに知らせる

## ファイル

`YYYYMMDD-HHMM_種類.json`（例 `20261222-2000_質問.json`）。JSONのまま保存する（Googleドキュメントに変換しない）。

```json
{
  "scheduled_at": "2026-12-22T20:00:00+09:00",
  "type": "質問",
  "text": "本文（500文字以内。絵文字は4文字として数える）",
  "image": "画像/20261222_xxx.png",
  "topic": "",
  "reply_to_id": "",
  "reply_to_file": "",
  "quote_id": "",
  "quote_file": "",
  "status": "投稿待ち",
  "post_id": "", "posted_at": "", "error": "", "attempts": 0
}
```

| 項目 | 内容 |
| --- | --- |
| type | 質問／集計／判定／業界話／セール／返信／テスト／削除 |
| image | `Threads投稿/` からの相対パス。JPEGかPNG、8MBまで。threads-media ブランチに置いて公開URLにしてから投稿する |
| topic | Threadsのトピック（任意・1つ） |
| reply_to_file / reply_to_id | 返信として出す。ファイル名を書くと、そのファイルの post_id を使う |
| quote_file / quote_id | 引用投稿として出す（集計など）。返信とは同時に使えない |

返信先・引用先がまだ「投稿待ち」なら待つ。「失敗」「削除済み」なら、このファイルも「失敗」にして通知する。

### 状態の書き戻し

- 出す直前に `status: 投稿中`、出した後に `投稿済み`・`post_id`・`posted_at`
- 失敗: その場で1回やり直し、だめなら `error`・`attempts` を書いて次の回に再試行。3回失敗、または予定から3時間過ぎたら `失敗` にしてDiscordに通知
- `投稿中` のまま残っていたら（前の回が途中で止まった）、Threadsの自分の投稿から同じ本文を探して post_id を取り戻す。無ければ二重投稿を避けて `失敗`
- 投稿後7日間、毎日9時以降の最初の回で `insights`（views/likes/replies/reposts/quotes/shares, updated_at）を書き足す
- 投稿後7日間、**毎回（15分ごと）** 付いた返信を読み、`replies_text` と `replies_updated_at` を更新する
  - 1件ごと: `id`, `username`, `text`, `timestamp`, `replied_to`（何への返信か）, `question`（？を含むか）, `answered`（自分が返信済みか）
  - 自分の返信は入れない。新しい返信があれば「新しい返信が○件（うち質問らしいもの○件）」とまとめてDiscordに通知

### コメントへの返信

`YYYYMMDD-HHMM_返信.json` に `"type": "返信"`、`"reply_to_id": "相手の返信のid"`（replies_text の id）を書く。同じ相手にもう返信していたら、二重返信を防ぐため `失敗` にする。

### 削除

`{"type": "削除", "target_file": "消したい投稿のファイル名", "scheduled_at": "...", "status": "投稿待ち"}` を置くと、Threadsから消して対象を `削除済み`、このファイルを `完了` にする。トークンに `threads_delete` 権限が無いと失敗になる（その時はアプリから消す）。

## その他のファイル

- `AI連携/Threads投稿/_status.json`: 最後に動いた時刻（last_checked）など。手で編集しない
- `AI連携/価格履歴/最新.json`: `data/products.json` の要約。毎日1回書き換える。最安・最高は記録を始めた日（records_since）からの値
- サービスアカウントは新しいファイルを作れない（保存容量が無い）。この2つは人の側で作ってあり、ジョブは中身を書き換えるだけ
- 予約（投稿待ち）が2日先まで無くなったら、毎日1回Discordに知らせる

## 必要な設定

- Secret `GOOGLE_SA_JSON`: サービスアカウントの鍵（JSON）。`AI連携` フォルダをこのアカウントに編集者で共有する
- cron-job.org: `POST https://api.github.com/repos/anzmanzyu/auto-deal-bot/actions/workflows/threads_queue.yml/dispatches`、本文 `{"ref":"main"}`、Actions書き込み権限だけのトークン
