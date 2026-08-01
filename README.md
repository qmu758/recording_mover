# Recording Mover v1.1

Windows環境で、VPN経由で接続されたリモート録画サーバーの録画ファイルを、自宅サーバーへ毎日自動転送するためのPythonスクリプトです。

---

## 開発背景

このツールは、自宅外に設置したリモート録画サーバーを運用する中で生まれました。

リモート録画サーバー側のインターネット回線には**1日あたりの通信量制限**があり、一度に大量の録画ファイルを転送すると通信制限に達してしまいます。また、録画サーバー側のストレージ容量も限られているため、録画データを長期間保存しておくことはできません。

そこで、

* 1日あたりの転送量を制限しながら少しずつ転送する
* 転送が正常に完了した録画ファイルはリモート録画サーバーから自動削除する
* 録画サーバーの空き容量を確保しつつ、自宅サーバーへ安全に集約する

という運用を実現するため、このツールを作成しました。

毎日タスクスケジューラから自動実行することで、通信量制限を超えない範囲で録画データを継続的に移動し、リモート録画サーバーの容量不足を防ぐことを目的としています。

---

## 動作環境

* Windows 10 / Windows 11
* Python 3.10以上推奨
* タスクスケジューラ
* VPN接続済み
* SMB共有

---

## 必要ライブラリ

```powershell
pip install -r requirements.txt
```

requirements.txt

```
PyYAML
```

---

## フォルダ構成

```
recording_mover
│
├─ mover.py
├─ config.yaml
├─ requirements.txt
├─ LICENSE
├─ mover.db           ← 初回実行時に自動生成
│
└─ logs
      mover.log
```

---

## config.yaml

主な設定項目

| 項目                         | 説明             |
| -------------------------- | -------------- |
| source_dir                 | 録画サーバー(SMB共有)  |
| dest_dir                   | 保存先フォルダ        |
| daily_limit_gb             | 1日あたりの転送上限     |
| bandwidth_limit_mb_per_sec | 帯域制限(MB/s)     |
| min_free_space_gb          | 最低空き容量         |
| min_age_minutes            | 録画終了判定時間       |
| delete_source              | コピー後に削除するか     |
| selection_mode             | fit または oldest |
| copy_max_retries           | コピー失敗時リトライ回数   |
| copy_retry_wait_seconds    | リトライ待機時間       |
| sidecar_suffixes           | 関連ファイル         |
| discord_webhook_url        | Discord Webhook URL（空欄で無効） |

---

## Discord通知

Discordチャンネルの「連携サービス」からWebhookを作成し、`config.yaml`へURLを設定すると、コンソールと`logs/mover.log`へ出力されるすべてのログ（INFO以上）がDiscordへEmbed形式で通知されます。

* 正常時（INFO・WARNING）：緑色のEmbed
* エラー時（ERROR・CRITICAL）：赤色のEmbed

```yaml
discord_webhook_url: "https://discord.com/api/webhooks/WEBHOOK_ID/WEBHOOK_TOKEN"
```

通知を使用しない場合は空文字のままにしてください。

```yaml
discord_webhook_url: ""
```

Discordへの通知に失敗しても、ファイル転送処理は継続します。Webhook URLは第三者へ公開しないでください。

---

## 転送対象

以下を1セットとして扱います。

```
sample.ts
sample.ts.err
sample.ts.program.txt
```

`.ts` が存在する場合のみ転送対象になります。

---

## 転送方法

### fit

容量上限ギリギリまで転送します。

例

```
上限30GB

18GB
12GB
15GB
```

↓

```
18GB
12GB
```

合計30GB

---

### oldest

更新日時が古い順に転送します。

---

## 安全機能

### SQLite履歴管理

転送履歴は

```
mover.db
```

へ保存されます。

初回実行時に自動生成されます。

---

### .partial

コピー中は

```
movie.ts.partial
```

として保存されます。

コピー完了後に

```
movie.ts
```

へリネームされます。

途中で失敗しても完成ファイルとして扱われません。

---

### サイズチェック

コピー後

```
元サイズ
=
コピー先サイズ
```

を確認します。

一致しない場合は失敗になります。

---

### コピー失敗リトライ

通信エラーなどが発生した場合

```
copy_max_retries
```

回まで自動リトライします。

---

### 帯域制限

SMBコピー速度を制限できます。

例

```
bandwidth_limit_mb_per_sec: 5
```

約5MB/sになります。

```
0
```

で無制限です。

---

### 空き容量チェック

コピー後に

```
min_free_space_gb
```

以上の空き容量が残らない場合は転送を停止します。

---

### 録画中ファイル除外

更新日時が

```
min_age_minutes
```

以内のファイルは録画中と判断してスキップします。

---

### リモート接続確認

起動時に

```
source_dir
```

へアクセスできない場合

```
転送しない
```

で終了します。

対象例

* VPN切断
* NAS停止
* SMB共有停止
* 認証エラー

---

### 多重起動防止

Windowsのファイルロック機能を利用しています。

同時起動した場合

```
another mover.py is already running
```

となり終了します。

残骸ファイルは作成されません。

---

## ログ

ログは

```
logs/mover.log
```

へ出力されます。

例

```
COPY START
COPY DONE
COPY RETRY
group failed
finished
```

---

## タスクスケジューラ設定

### プログラム

```
C:\Users\ユーザー名\AppData\Local\Programs\Python\Python312\python.exe
```

または

```
C:\Windows\py.exe
```

---

### 引数

```
Pythonスクリプト保存先ファイルパスに合わせてください。以下は例です。
"D:\recording_mover\mover.py"
```

---

### 開始

```
Pythonスクリプト保存先フォルダパスに合わせてください。以下は例です。
D:\recording_mover
```

---

### 実行時間

```
毎日 1:00
```

推奨

---

## SMB共有

UNCパス

```
\\\\192.168.1.1\\record
```

ドライブレター

```
T:\\
```

どちらにも対応しています。

---

## mover.dbについて

SQLiteデータベースです。

プログラムが自動生成します。

削除すると次回起動時に再生成されます。

ただし転送履歴は消えます。

---

## エラー発生時

まず

```
logs/mover.log
```

を確認してください。

転送先に指定したフォルダが存在しない場合は、異常終了せず次のようなエラーが`logs/mover.log`に残ります。

```text
destination directory not found: D:\rec(remote-server)
```

転送先がフォルダではない場合やアクセスできない場合も、原因がログへ記録されます。

コピー途中で失敗した場合でも

```
.partial
```

は削除されます。

---

## バージョン

Recording Mover v1.1

v1.1で追加した機能

* Discord Webhookによる全ログ通知
* 転送先が存在しない場合のエラーログ出力
* LICENSE追加

主な機能

* config.yaml対応
* SQLite履歴管理
* 帯域制限
* 空き容量チェック
* 安全コピー
* リトライ
* fit / oldest
* Windowsタスクスケジューラ対応
* SMB共有対応
* VPN対応
