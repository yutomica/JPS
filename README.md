# JPS

JPSは、日本株の市場データ・銘柄情報・財務情報を収集し、分析用データへ加工してMySQLに蓄積するバッチプロジェクトです。

主なデータはJ-Quants APIから取得します。日経平均株価はYahoo Finance、株式分割・併合情報は`secjp.co.jp`の公開ページも参照します。取得した原本相当のデータを`org`データベースへ保存し、日次株価や業種別リターンなどの分析用データを`jps`データベースへ生成します。

## 処理の全体像

```mermaid
flowchart LR
    A[J-Quants API] --> D[loaders]
    B[Yahoo Finance] --> D
    C[secjp.co.jp] --> D
    D --> E[(org DB)]
    E --> F[processors]
    F --> G[(jps DB)]
    H[cron] --> I[run_daily.sh]
    I --> J[src/main.py]
    J --> D
    J --> F
    J --> K[logs]
    I --> L[src/run_daily_with_email.py]
    L --> M[SMTP]
```

日次処理では、指定された基準日とDBに保存済みのデータを比較します。対象ローダーは、APIで取得可能な不足期間がある場合にその範囲を取得するため、一時的なAPIエラーや公開遅延などにより生じた不足データも、ローダーごとの検索範囲内で後続実行時に補完できます。

## ディレクトリ構成

```text
.
├── run_daily.sh                 # 日次バッチ
├── run_history.sh               # 指定日の履歴バッチ
├── src
│   ├── main.py                  # 取得・加工処理のエントリーポイント
│   ├── run_daily_with_email.py  # 日次バッチの実行結果をメール送信
│   ├── api
│   │   └── client.py            # J-Quants APIクライアント
│   ├── db
│   │   ├── database_org.py      # org DBのテーブル定義・保存処理
│   │   └── database_jps.py      # jps DBのテーブル定義・保存処理
│   ├── loaders                  # 外部データの取得とorg DBへの保存
│   ├── processors               # org DBからjps DBへの加工処理
│   └── scripts
│       └── rebuild_sector_return.py
│                                  # 株価・業種別リターン再構築用の保守ツール
└── logs                         # 実行時に生成されるログ
```

### `src/loaders`

J-Quantsなどの外部データを取得し、`org` DBへ保存します。主要な対象は、銘柄情報、日次株価、財務情報、決算発表予定、投資部門別売買状況、信用取引残高、空売り関連情報、指数OHLCです。

### `src/processors`

`org` DBのデータを分析用途に加工し、`jps` DBへ保存します。

- `sp_d.py`: 個別銘柄、TOPIX、日経平均の日次価格を統合
- `scode_list.py`: 現在の銘柄一覧、業種、時価総額を生成
- `revise_SPX.py`: 株式分割・併合に応じて過去価格を調整
- `sector_return.py`: 東証33業種別の日次リターンを計算

## データベース

### `org` DB

外部から取得したデータを、原本に近い形で保存します。

| テーブル | 内容 |
| --- | --- |
| `listed_info` | 上場銘柄情報 |
| `daily_prices` | 個別銘柄の日次OHLC・出来高・調整済み価格 |
| `financials` | 財務情報・決算情報 |
| `earnings_calendar` | 決算発表予定 |
| `indices_topix` | TOPIXのOHLC |
| `indices_n225` | 日経平均のOHLC |
| `indices_ohlc` | J-Quantsが提供する指数OHLC |
| `investor_types` | 投資部門別売買状況 |
| `margin_interest` | 銘柄別の週次信用取引残高 |
| `margin_alert` | 日々公表される信用取引残高 |
| `short_ratio` | 業種別の空売り比率 |
| `short_sale_report` | 空売り残高報告 |
| `sp_rev_list` | 株式分割・併合情報 |

### `jps` DB

分析・参照用に加工したデータを保存します。

| テーブル | 内容 |
| --- | --- |
| `sp_d` | 個別銘柄・主要指数の日次価格 |
| `scode_list` | 銘柄、業種、時価総額の一覧 |
| `sp_rev_log` | 適用済みの分割・併合調整履歴 |
| `sector_return` | 東証33業種別の日次リターン |

`sp_d.AdjustedVolume` は2016年以降の個別銘柄について、実出来高 `Volume` を最新の収録営業日時点の株数単位に換算した値です。分割・併合の権利落ち日前の行に累積倍率を適用し、最後に小数第1位へ丸めます。日次処理は J-Quants の権利落種類 `ExRT` を保存し、ライツイシューを除外します。原データがない銘柄・期間では適用済みの分割・併合履歴を使います。上場廃止銘柄と遡及補完行も毎回照合し、差分だけを更新します。指数の調整済み出来高は NULL です。

既存の`sp_w`、`sp_m`は現在の日次処理では更新しません。

## セットアップ

### 前提環境

- Python 3.10以降
- MySQL
- J-Quants APIキー
- Yahoo FinanceおよびSEC公開ページへのインターネット接続

### Python環境

このリポジトリには依存関係ファイルが含まれていないため、仮想環境を作成して必要なパッケージをインストールします。

```bash
python3 -m venv .venv
.venv/bin/pip install requests python-dotenv SQLAlchemy PyMySQL pandas yfinance beautifulsoup4
```

### データベース作成

例として、同じMySQLサーバーに2つのデータベースを作成します。

```sql
CREATE DATABASE org CHARACTER SET utf8mb4;
CREATE DATABASE jps CHARACTER SET utf8mb4;
```

テーブルは初回実行時に自動作成されます。

### 環境変数

プロジェクト直下に`.env`を作成します。

```dotenv
JQ_API_KEY=your_jquants_api_key
DB_CONNECTION_ORG=mysql+pymysql://user:password@localhost:3306/org?charset=utf8mb4
DB_CONNECTION_JPS=mysql+pymysql://user:password@localhost:3306/jps?charset=utf8mb4
```

`.env`はGitの追跡対象外です。APIキーやDBパスワードをコミットしないでください。

## 実行方法

### 指定日を基準に実行

```bash
.venv/bin/python src/main.py --date 2026-08-02
```

`--date`には`YYYY-MM-DD`形式の日付を指定します。この日を取得範囲の上限として、各テーブルの保存状況に応じて不足分を取得・加工します。

日足株価の取得後に、その保存日を使って銘柄情報の不足日を補完します。`sp_d`は
個別株・指数の銘柄と日付の組み合わせで不足を検出し、既存行を保持したまま追加します。
追加する過去株価には`sp_rev_log`に記録済みの分割・併合を反映します。
前日終値で補完する値は既に調整済みのため、重ねて調整しません。

財務情報は、基準日の7日前と保存済み最終開示日の7日前のうち、早い日から取得します。
長期停止分を取得するとともに、公開遅延や訂正に備えて直近期間を再取得します。
初回取得時は基準日の7日前からが既定です。最新開示日より前に残った欠損や、
さらに古い期間を取得する場合は、開始日を明示してください。

```bash
.venv/bin/python src/main.py --date 2026-12-04 --financials-from 2026-11-17
```

`--date`を省略した場合は、昨日を基準日として使用します。

### 日次バッチ

```bash
./run_daily.sh
```

実行日を`--date`へ渡し、結果を`logs/cron_execution.log`へ追記します。バッチ終了後は`src/run_daily_with_email.py`を呼び出し、今回分の実行結果とログをメール送信します。`run_daily.sh`の`PROJECT_DIR`は絶対パスで定義されているため、プロジェクトを別の場所へ移した場合は修正してください。

`src/main.py`は`logs/jps_etl.lock`を使ってプロセス全体を排他制御します。日次、履歴、手動実行のいずれかが動作中の場合、後から起動した処理は終了コード75で終了します。ロックはプロセス終了時にOSが解放するため、異常終了後にロックファイルが残っていても手動削除は不要です。

cronの設定例です。

```cron
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
0 18 * * * /bin/bash /Users/yuu/Projects/JPS/run_daily.sh >> /Users/yuu/Projects/JPS/logs/cron_wrapper.log 2>&1
```

J-Quants APIとMySQLの待機上限は`.env`で任意に調整できます。未設定時は以下の値が使用されます。

```dotenv
JQ_CONNECT_TIMEOUT_SECONDS=15
JQ_READ_TIMEOUT_SECONDS=120
JQ_MAX_RETRIES=3
JQ_RETRY_BACKOFF_SECONDS=1
JPS_DDL_LOCK_WAIT_SECONDS=60
```

### 実行結果をメール送信

`run_daily.sh`から結果メールを送信するため、`.env`へSMTP設定を追加します。

```dotenv
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USER=your_user
SMTP_PASSWORD=your_password
SMTP_FROM=jps@example.com
SMTP_TO=recipient@example.com
SMTP_USE_SSL=false
SMTP_STARTTLS=true
```

`SMTP_TO`にはカンマ区切りで複数の宛先を指定できます。SSL接続を使う場合は一般に`SMTP_USE_SSL=true`、`SMTP_STARTTLS=false`とします。

cronでは、これまでどおり`run_daily.sh`を実行します。メール送信スクリプトをcronへ直接登録する必要はありません。日次処理に失敗した場合はその終了コードを維持し、日次処理が成功してメール送信だけに失敗した場合はメール送信の終了コードを返します。重複起動は`SKIPPED_ALREADY_RUNNING`、その他のエラーは`FAILED`として通知され、いずれも`logs/cron_execution.log`へ記録されます。

### 指定した複数日の履歴取得

`run_history.sh`の`TARGET_DATES`を編集してから実行します。Pythonはプロジェクトの`.venv/bin/python`を絶対パスで使用します。

```bash
./run_history.sh
```

結果は`logs/history_load.log`へ出力されます。

## 保守用の再構築処理

`src/scripts/rebuild_sector_return.py`は、Bulk APIを用いて調整済み日次株価と業種別リターンを再構築する保守ツールです。通常の日次処理には含まれません。

```bash
.venv/bin/python src/scripts/rebuild_sector_return.py --help
```

本番テーブルを入れ替える`--swap`は、ステージングテーブルの作成と検証後に実行されます。実行前にDBバックアップを取得し、まず`--swap`なしで検証してください。

## ログ

| ファイル | 内容 |
| --- | --- |
| `logs/daily_log.log` | `src/main.py`の処理ログ |
| `logs/cron_execution.log` | 日次バッチの開始・終了と標準出力 |
| `logs/history_load.log` | 履歴バッチの処理結果 |

## 運用上の注意

- APIで取得できる期間と項目はJ-Quantsの契約プランに依存します。
- 市場休業日やデータ公開前は0件となる場合があります。後続の日次実行時に不足期間が再確認されます。
- `scode_list`は履歴テーブルではなく、実行時点の最新スナップショットとして置き換えられます。
- APIやDBへの接続に失敗した場合はログを確認し、同じ基準日で再実行してください。保存処理は主に主キーを用いたupsertで行われます。
- `src/loaders/fx_usdjpy.py`はUSD/JPY取得用の補助実装ですが、現在の`src/main.py`からは呼び出されず、DBにも保存されません。
