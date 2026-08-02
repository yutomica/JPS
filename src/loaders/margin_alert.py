from datetime import datetime, date, timedelta
from sqlalchemy import select, func, text
from .base_loader import BaseLoader

class MarginAlertLoader(BaseLoader):
    """
    日々公表信用取引残高（Margin Alert）を取得・更新するローダー
    """
    def run(self, target_date=None):
        self.logger.info("Fetching margin alert data...")
        date_to_fetch = self.get_target_date(target_date)
        if isinstance(date_to_fetch, datetime):
            date_to_fetch = date_to_fetch.date()
        elif not isinstance(date_to_fetch, date):
            date_to_fetch = datetime.strptime(date_to_fetch.replace("-", ""), "%Y%m%d").date()
        with self.db_manager.engine.connect() as conn:
            latest_date = conn.execute(select(func.max(self.db_manager.margin_alert.c.PubDate))).scalar()
            missing_dates = list(conn.execute(text("""
                SELECT p.Date
                FROM (SELECT DISTINCT Date FROM daily_prices WHERE Date <= :target_date) p
                LEFT JOIN (SELECT DISTINCT PubDate FROM margin_alert) m ON m.PubDate = p.Date
                WHERE m.PubDate IS NULL
            """), {"target_date": date_to_fetch}).scalars())
        current_date = latest_date + timedelta(days=1) if latest_date else date_to_fetch
        while current_date <= date_to_fetch:
            missing_dates.append(current_date)
            current_date += timedelta(days=1)

        for current_date in sorted(set(missing_dates)):
            response = self.api_client.get("/markets/margin-alert", params={"date": current_date.strftime("%Y%m%d")})

            # DB用データリストの作成
            # APIのレスポンスキーとDBのカラム名が一致しているか確認しながらマッピング
            records = []
            for item in response.get('data', []):
                pubreason = item.get("PubReason", {})
                pubreason_val = None
                for k, v in pubreason.items():
                    if v=="1": pubreason_val = k
                record = {
                    "PubDate": item.get("PubDate"),
                    "Code": item.get("Code"),
                    "AppDate": item.get("AppDate"),
                    "PubReason": pubreason_val if pubreason_val else None,
                    "ShrtOut": item.get("ShrtOut"),
                    "ShrtOutChg": item.get("ShrtOutChg"),
                    "ShrtOutRatio": item.get("ShrtOutRatio"),
                    "LongOut": item.get("LongOut"),
                    "LongOutChg": item.get("LongOutChg"),
                    "LongOutRatio": item.get("LongOutRatio"),
                    "SLRatio": item.get("SLRatio"),
                    "ShrtNegOut": item.get("ShrtNegOut"),
                    "ShrtNegOutChg": item.get("ShrtNegOutChg"),
                    "ShrtStdOut": item.get("ShrtStdOut"),
                    "ShrtStdOutChg": item.get("ShrtStdOutChg"),
                    "LongNegOut": item.get("LongNegOut"),
                    "LongNegOutChg": item.get("LongNegOutChg"),
                    "LongStdOut": item.get("LongStdOut"),
                    "LongStdOutChg": item.get("LongStdOutChg"),
                    "TSEMrgnRegCls": item.get("TSEMrgnRegCls"),
                }
                records.append(record)

            # DBへ保存
            self.db_manager.upsert("margin_alert", records)
