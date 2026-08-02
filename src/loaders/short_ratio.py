from datetime import datetime, date, timedelta
from sqlalchemy import select, func, text
from .base_loader import BaseLoader

class ShortRatioLoader(BaseLoader):
    """
    業種別空売り比率（Short Ratio）を取得・更新するローダー
    """
    def run(self, target_date=None):
        self.logger.info("Fetching short ratio data...")
        date_to_fetch = self.get_target_date(target_date)
        if isinstance(date_to_fetch, datetime):
            date_to_fetch = date_to_fetch.date()
        elif not isinstance(date_to_fetch, date):
            date_to_fetch = datetime.strptime(date_to_fetch.replace("-", ""), "%Y%m%d").date()
        with self.db_manager.engine.connect() as conn:
            latest_date = conn.execute(select(func.max(self.db_manager.short_ratio.c.Date))).scalar()
            missing_dates = list(conn.execute(text("""
                SELECT p.Date
                FROM (SELECT DISTINCT Date FROM daily_prices WHERE Date <= :target_date) p
                LEFT JOIN (SELECT DISTINCT Date FROM short_ratio) s ON s.Date = p.Date
                WHERE s.Date IS NULL
            """), {"target_date": date_to_fetch}).scalars())
        current_date = latest_date + timedelta(days=1) if latest_date else date_to_fetch
        while current_date <= date_to_fetch:
            missing_dates.append(current_date)
            current_date += timedelta(days=1)

        for current_date in sorted(set(missing_dates)):
            response = self.api_client.get("/markets/short-ratio", params={"date": current_date.strftime("%Y%m%d")})

            # DB用データリストの作成
            # APIのレスポンスキーとDBのカラム名が一致しているか確認しながらマッピング
            records = []
            for item in response.get('data', []):
                record = {
                    "Date": item.get("Date"),
                    "S33": item.get("S33"),
                    "SellExShortVa": item.get("SellExShortVa"),
                    "ShrtWithResVa": item.get("ShrtWithResVa"),
                    "ShrtNoResVa": item.get("ShrtNoResVa"),
                }
                records.append(record)

            # DBへ保存
            self.db_manager.upsert("short_ratio", records)
