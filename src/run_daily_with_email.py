#!/usr/bin/env python3
"""Email the result and log produced by run_daily.sh."""

from __future__ import annotations

import argparse
import os
import smtplib
import socket
import ssl
import sys
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from dotenv import load_dotenv


PROJECT_DIR = Path(__file__).resolve().parent.parent
DAILY_LOG = PROJECT_DIR / "logs" / "cron_execution.log"


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def smtp_settings() -> tuple[str, int, str, str, str, list[str], bool, bool]:
    host = os.getenv("SMTP_HOST", "").strip()
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", "").strip() or user
    recipients = [
        address.strip()
        for address in os.getenv("SMTP_TO", "").split(",")
        if address.strip()
    ]
    use_ssl = env_bool("SMTP_USE_SSL", False)
    starttls = env_bool("SMTP_STARTTLS", not use_ssl)
    port = int(os.getenv("SMTP_PORT", "465" if use_ssl else "587"))

    missing = []
    if not host:
        missing.append("SMTP_HOST")
    if not sender:
        missing.append("SMTP_FROM (or SMTP_USER)")
    if not recipients:
        missing.append("SMTP_TO")
    if user and not password:
        missing.append("SMTP_PASSWORD")
    if missing:
        raise ValueError("Missing mail settings: " + ", ".join(missing))

    return host, port, user, password, sender, recipients, use_ssl, starttls


def appended_log(start_size: int) -> str:
    if not DAILY_LOG.exists():
        return "run_daily.sh did not create cron_execution.log."

    current_size = DAILY_LOG.stat().st_size
    offset = start_size if current_size >= start_size else 0
    with DAILY_LOG.open("rb") as log_file:
        log_file.seek(offset)
        content = log_file.read()
    return content.decode("utf-8", errors="replace").strip()


def send_mail(subject: str, body: str) -> None:
    host, port, user, password, sender, recipients, use_ssl, starttls = smtp_settings()
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content(body)

    context = ssl.create_default_context()
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            if starttls:
                smtp.starttls(context=context)
                smtp.ehlo()
            if user:
                smtp.login(user, password)
            smtp.send_message(message)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Email the result and log produced by run_daily.sh."
    )
    parser.add_argument(
        "--exit-code",
        type=int,
        required=True,
        help="Exit code returned by src/main.py.",
    )
    parser.add_argument(
        "--log-offset",
        type=int,
        default=0,
        help="Byte offset where the current execution starts in the daily log.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_dotenv(PROJECT_DIR / ".env")
    # 終了コード75は処理失敗ではなく、先行ETLがロックを保持していたため実行を
    # 見送った状態です。通常障害と区別した件名にすることで、運用者が不要な再実行を
    # 行ってさらに競合させることを防ぎます。
    if args.exit_code == 0:
        status = "SUCCESS"
    elif args.exit_code == 75:
        status = "SKIPPED_ALREADY_RUNNING"
    else:
        status = "FAILED"
    sent_at = datetime.now().astimezone()
    subject = f"[JPS Daily][{status}] {sent_at:%Y-%m-%d} ({socket.gethostname()})"
    log_text = appended_log(args.log_offset) or "No log output was written."
    body = (
        f"JPS daily batch result\n\n"
        f"Status: {status}\n"
        f"Exit code: {args.exit_code}\n"
        f"Sent: {sent_at.isoformat()}\n"
        f"Host: {socket.gethostname()}\n\n"
        f"--- cron_execution.log (this run) ---\n"
        f"{log_text}\n"
    )
    send_mail(subject, body)
    print("Daily batch result email sent successfully.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"run_daily_with_email.py failed: {error}", file=sys.stderr)
        sys.exit(1)
