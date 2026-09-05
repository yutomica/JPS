#!/bin/bash

# 未定義変数を即座にエラーにし、cronの限定された環境でも意図しない空パスを
# 使用しないようにします。各コマンドの終了コードは下で個別に通知するため、
# set -eは使用せず、メール送信まで確実に到達させます。
set -u
umask 077

# ========================================================
# 設定エリア: 環境に合わせてパスを確認・修正してください
# ========================================================

# 1. プロジェクトのルートディレクトリ
PROJECT_DIR="/Users/yuu/Projects/JPS"

# 2. Pythonの実行パス
PYTHON_EXE="${PROJECT_DIR}/.venv/bin/python"

# 3. ログファイルの保存場所
LOG_FILE="${PROJECT_DIR}/logs/cron_execution.log"

# 4. 実行結果のメール送信スクリプト
EMAIL_SCRIPT="${PROJECT_DIR}/src/run_daily_with_email.py"

# ========================================================
# 実行処理
# ========================================================

# ログディレクトリがない場合は作成
mkdir -p "${PROJECT_DIR}/logs"

# メール本文へ今回の実行ログだけを載せるため、実行前のサイズを記録
if [ -f "$LOG_FILE" ]; then
    LOG_START_SIZE=$(wc -c < "$LOG_FILE" | tr -d ' ')
else
    LOG_START_SIZE=0
fi

# 実行日時点の日付を取得 (YYYY-MM-DD形式)
TARGET_DATE=$(date "+%Y-%m-%d")

# 開始ログ
echo "-----------------------------------------------------" >> "$LOG_FILE"
echo "Daily Batch Started at: $(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"
echo "Target Date: $TARGET_DATE" >> "$LOG_FILE"

# プロジェクトディレクトリに移動
cd "$PROJECT_DIR" || {
    echo "Error: Failed to change directory to $PROJECT_DIR" >> "$LOG_FILE"
    exit 1
}

# cronは対話シェルとPATHや仮想環境が異なるため、絶対パスで指定したPythonが
# 実行可能かを事前確認します。失敗理由をログへ明示し、曖昧なcommand not foundを防ぎます。
if [ ! -x "$PYTHON_EXE" ]; then
    echo "Error: Python executable not found or not executable: $PYTHON_EXE" >> "$LOG_FILE"
    exit 1
fi

# Pythonスクリプトの実行
# 【修正箇所】取得した日付を --date 引数で渡す
"$PYTHON_EXE" src/main.py --date "$TARGET_DATE" >> "$LOG_FILE" 2>&1
EXIT_CODE=$?

# 終了ログ
if [ $EXIT_CODE -eq 0 ]; then
    echo "Daily Batch Completed Successfully at: $(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"
elif [ $EXIT_CODE -eq 75 ]; then
    # main.pyの共通flockを取得できなかった場合です。先行処理を妨害せず終了し、
    # メールではSKIPPED_ALREADY_RUNNINGとして通常障害と区別して通知します。
    echo "Daily Batch Skipped: another JPS ETL process is running at: $(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"
else
    echo "Daily Batch Failed with exit code $EXIT_CODE at: $(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"
fi

# 今回の実行結果をメール送信
"$PYTHON_EXE" "$EMAIL_SCRIPT" \
    --exit-code "$EXIT_CODE" \
    --log-offset "$LOG_START_SIZE" >> "$LOG_FILE" 2>&1
MAIL_EXIT_CODE=$?

if [ $MAIL_EXIT_CODE -ne 0 ]; then
    echo "Result email failed with exit code $MAIL_EXIT_CODE at: $(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"
fi

if [ $EXIT_CODE -ne 0 ]; then
    exit $EXIT_CODE
fi
exit $MAIL_EXIT_CODE
