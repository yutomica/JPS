#!/bin/bash

# ==========================================
# J-Quants Historical Data Loader (MacOS版)
# ==========================================

# 実行対象日（YYYY-MM-DD形式）
# 必要な日付をこのリストに追加してください。
TARGET_DATES=(
  "2021-05-14"
  "2022-10-19"
  "2022-10-20"
  "2022-10-21"
  "2022-10-24"
  "2022-10-25"
  "2023-01-25"
  "2024-08-15"
  "2024-09-09"
  "2024-11-13"
  "2024-12-06"
  "2025-01-06"
  "2025-11-20"
  "2026-05-11"
)

LOG_FILE="./logs/history_load.log"
PYTHON_CMD="python" # 環境に合わせて "python3" や "venv/bin/python" に変更してください

# 実行開始ログ
echo "=== Batch Process Started: ${#TARGET_DATES[@]} date(s) ===" > "$LOG_FILE"
echo "Log file: $LOG_FILE"

# リストに定義された日付を順番に処理
for TARGET_DATE in "${TARGET_DATES[@]}"; do
    
    echo "Processing Date: $TARGET_DATE" | tee -a "$LOG_FILE"
    
    # ---------------------------------------------------------
    # Pythonスクリプト実行
    # 標準出力(1)と標準エラー出力(2)をログファイルに追記(>>)する
    # ---------------------------------------------------------
    "$PYTHON_CMD" src/main.py --date "$TARGET_DATE" >> "$LOG_FILE" 2>&1
    
    # 実行結果の簡易チェック（直前のコマンドが成功したか）
    if [ $? -eq 0 ]; then
        echo "  -> Success" | tee -a "$LOG_FILE"
    else
        echo "  -> Failed (Check logs)" | tee -a "$LOG_FILE"
    fi

    # ---------------------------------------------------------
    # レートリミット対策 (重要)
    # APIへの負荷を避けるため、次のリクエストまで少し待機します
    # ---------------------------------------------------------
    sleep 2

done

echo "=== Batch Process Completed ===" | tee -a "$LOG_FILE"
