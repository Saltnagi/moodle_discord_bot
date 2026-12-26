# Moodle通知Bot（LINE版）

Discord版（ルート直下の `bot.py` など）は**変更していません**。LINE版は、既存の
`moodle.py` / `database.py` / `health.py` / `syllabus.py` / `config.py` をそのまま再利用し、
`line_bot/` に新規ファイルだけを追加しています。DBはDiscord版と別（`data_line/`）です。

## 構成

| ファイル | 役割 |
|---|---|
| `line_bot/main.py` | 起動。ループ（新着・リマインド／定刻通知／日次メンテナンス）とWebhookを動かす |
| `line_bot/webhook.py` | LINEからの通知の受け口（署名検証・再送の重複除去・返信） |
| `line_bot/commands.py` | メッセージ（コマンド）の処理。Discord版の設定コマンドと同じ挙動 |
| `line_bot/jobs.py` | 通知ロジックと**送信数の管理**（優先度・月間上限・管理者への警告） |
| `line_bot/format_line.py` / `texts.py` | LINE用の通知文・案内文（Markdownなし。1通4800文字まで） |
| `line_bot/store.py` | LINE専用のテーブル（LINEのID↔内部ID、送信数の記録、確認待ちの状態） |
| `line_bot/line_api.py` | Messaging APIの薄いクライアント、署名検証 |
| `line_bot/admin.py` | 運用・動作確認用コマンド |
| `tests_line/` | テスト（46件） |

## 送信数を減らす設計（LINEはPushの通数に上限・課金がある）
- コマンドへの返信は Reply API（課金対象外）を使う。登録直後の予定一覧も返信で見せる。
- 新着は、**期限が近いものだけ即時**に送り、残りは次の定刻通知にまとめる（`【新】`付き）。
- その日2回目以降の定刻通知は、新着か「24時間以内の予定」があるときだけ送る。予定が無い回は送らない。
- 1通に4800文字まで詰める（LINEの上限は5000文字）。
- 月の上限の95%を超えたら、期限リマインドと運用連絡以外を止める。100%で全停止。管理者に1回だけ知らせる。
- 友だちをブロックした人（unfollow）には送らない。届かない人は120時間見送る。

## セットアップ
1. LINE Developersでプロバイダーと**Messaging APIチャネル**を作る（LINE公式アカウントが必要）。
2. チャネルシークレットと、チャネルアクセストークン（長期）を控える。
3. LINE Official Account Managerの応答設定で、**応答メッセージ・あいさつメッセージ・チャットをオフ**、**Webhookをオン**にする
   （応答メッセージ等が有効だと、Bot以外の返信が混ざる）。
4. `.env.line.example` を参考に `.env` を作る。
5. `pip install -r requirements-line.txt` → `python -m line_bot`
6. Webhook URL（`https://〜/callback`）をLINE Developersに設定して「検証」を押す。

## Webhookが使えない環境でも、先に確かめられること
LINEは、Botのサーバーに**LINE側から**通信してくる。Discord版と違い、外向きの通信だけでは友だち追加・登録・コマンドは動かない。
受け口が用意できるまでは、次の手順で「通知の送信」だけ確認できる。

```
LINE_WEBHOOK_ENABLED=0 を .env に書く
python -m line_bot.admin push-test <自分のLINEユーザーID>      # 外向きの通信とトークンの確認（1通消費）
python -m line_bot.admin register <自分のLINEユーザーID> <カレンダーURL>
python -m line_bot                                              # 通知が届くか確認
python -m line_bot.admin status                                 # 件数・今月の送信数
```
（自分のユーザーIDは、LINE Developersのチャネル基本設定の「あなたのユーザーID」で分かる）

## まだ実機で確認していないこと（要確認）
- LINE API の `/v2/bot/message/quota` と `/quota/consumption`（上限・使用数の取得）。取得に失敗しても、手元の記録で動く。
- 通数の数え方（LINEの仕様に合わせ「1リクエスト（最大5吹き出し）×対象人数=1通」として数える）。
- ブロックされた相手へのPushの応答コード。現状は、401/403以外の4xxを「届かない」として扱う。
- 返信トークンの有効時間。登録直後の予定表示は、15秒で打ち切る。
- 外部の人がURLをLINEのトークに貼る運用そのもの（URLはLINEのサーバーを経由し、運営者のサーバーに保存される。暗号化は未実装）。

## 今回、作っていないもの
- 提出済みボタン（段階3）。コア（判定・保存）の設計は共通化できるが、LINEはボタンの作りが異なる（Flex Message／クイック返信）。
- リッチメニュー（画面下のボタン）と、案内の画像。画像を用意してから追加する。
- 研究用の記録・同意・アンケート（倫理審査の結果が出るまで保留）。
- URLの暗号化。
