from datetime import datetime, date, timedelta
from sqlalchemy import select, func, text
from .base_loader import BaseLoader

class IndicesOHLCLoader(BaseLoader):
    """
    指数四本値（Indices OHLC）を取得・更新するローダー
    """
    def run(self, target_date=None):
        self.logger.info("Fetching indices OHLC data...")
        date_to_fetch = self.get_target_date(target_date)
        if isinstance(date_to_fetch, datetime):
            date_to_fetch = date_to_fetch.date()
        elif not isinstance(date_to_fetch, date):
            date_to_fetch = datetime.strptime(date_to_fetch.replace("-", ""), "%Y%m%d").date()
        with self.db_manager.engine.connect() as conn:
            latest_date = conn.execute(select(func.max(self.db_manager.indices_ohlc.c.Date))).scalar()
            missing_dates = list(conn.execute(text("""
                SELECT p.Date
                FROM (SELECT DISTINCT Date FROM daily_prices WHERE Date <= :target_date) p
                LEFT JOIN (SELECT DISTINCT Date FROM indices_ohlc) i ON i.Date = p.Date
                WHERE i.Date IS NULL
            """), {"target_date": date_to_fetch}).scalars())
        current_date = latest_date + timedelta(days=1) if latest_date else date_to_fetch
        while current_date <= date_to_fetch:
            missing_dates.append(current_date)
            current_date += timedelta(days=1)

        for current_date in sorted(set(missing_dates)):
            response = self.api_client.get("/indices/bars/daily", params={"date": current_date.strftime("%Y%m%d")})

            # DB用データリストの作成
            # APIのレスポンスキーとDBのカラム名が一致しているか確認しながらマッピング
            records = []
            for item in response.get('data', []):
                record = {
                    "Date": item.get("Date"),
                    "Code": item.get("Code"),
                    "Open": item.get("O"),
                    "High": item.get("H"),
                    "Low": item.get("L"),
                    "Close": item.get("C"),
                }
                records.append(record)

            # DBへ保存
            self.db_manager.upsert("indices_ohlc", records)
