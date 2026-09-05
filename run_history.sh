#!/bin/bash

# 日次処理と同様に未定義変数をエラー化します。対象日ごとの失敗は記録して後続日を
# 継続するためset -eは使用せず、最後にバッチ全体の終了コードを明示的に返します。
set -u
umask 077

# ==========================================
# J-Quants Historical Data Loader (MacOS版)
# ==========================================

# 実行対象日（YYYY-MM-DD形式）
# 必要な日付をこのリストに追加してください。
TARGET_DATES=(
  "2026-08-31"
  "2026-09-01"
  "2026-09-02"
  "2026-09-03"
)

# cron・手動シェルのどちらから起動しても同じ仮想環境とログ位置を使うよう、
# カレントディレクトリやPATHに依存しない絶対パスへ統一します。
PROJECT_DIR="/Users/yuu/Projects/JPS"
LOG_FILE="${PROJECT_DIR}/logs/history_load.log"
PYTHON_CMD="${PROJECT_DIR}/.venv/bin/python"

cd "$PROJECT_DIR" || exit 1
mkdir -p "${PROJECT_DIR}/logs"

if [ ! -x "$PYTHON_CMD" ]; then
    echo "Error: Python executable not found or not executable: $PYTHON_CMD" >&2
    exit 1
fi

# 実行開始ログ
echo "=== Batch Process Started: ${#TARGET_DATES[@]} date(s) ===" > "$LOG_FILE"
echo "Log file: $LOG_FILE"

# リストに定義された日付を順番に処理
BATCH_EXIT_CODE=0
for TARGET_DATE in "${TARGET_DATES[@]}"; do
    
    echo "Processing Date: $TARGET_DATE" | tee -a "$LOG_FILE"
    
    # ---------------------------------------------------------
    # Pythonスクリプト実行
    # 標準出力(1)と標準エラー出力(2)をログファイルに追記(>>)する
    # ---------------------------------------------------------
    "$PYTHON_CMD" src/main.py --date "$TARGET_DATE" >> "$LOG_FILE" 2>&1
    EXIT_CODE=$?
    
    # 実行結果の簡易チェック（直前のコマンドが成功したか）
    if [ $EXIT_CODE -eq 0 ]; then
        echo "  -> Success" | tee -a "$LOG_FILE"
    elif [ $EXIT_CODE -eq 75 ]; then
        # 先行する日次・履歴・手動ETLが実行中なら、残りの日付もすべて同じロックで
        # 失敗するため即時中断します。先行処理の終了後に履歴バッチを再実行してください。
        echo "  -> Skipped: another JPS ETL process is running; aborting history batch" | tee -a "$LOG_FILE"
        exit 75
    else
        echo "  -> Failed with exit code $EXIT_CODE (Check logs)" | tee -a "$LOG_FILE"
        BATCH_EXIT_CODE=$EXIT_CODE
    fi

    # ---------------------------------------------------------
    # レートリミット対策 (重要)
    # APIへの負荷を避けるため、次のリクエストまで少し待機します
    # ---------------------------------------------------------
    sleep 2

done

echo "=== Batch Process Completed ===" | tee -a "$LOG_FILE"
exit $BATCH_EXIT_CODE
