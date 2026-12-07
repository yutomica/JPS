from datetime import datetime, date, timedelta
from sqlalchemy import select, func
from .base_loader import BaseLoader

class PricesLoader(BaseLoader):
    """
    日足株価（Daily Quotes）を取得・更新するローダー
    """
    def run(self, target_date=None):
        date_to_fetch = self.get_target_date(target_date)
        if isinstance(date_to_fetch, datetime):
            date_to_fetch = date_to_fetch.date()
        elif not isinstance(date_to_fetch, date):
            date_to_fetch = datetime.strptime(date_to_fetch.replace("-", ""), "%Y%m%d").date()
        with self.db_manager.engine.connect() as conn:
            latest_date = conn.execute(select(func.max(self.db_manager.daily_prices.c.Date))).scalar()
        current_date = latest_date + timedelta(days=1) if latest_date and latest_date < date_to_fetch else date_to_fetch

        while current_date <= date_to_fetch:
            date_str = current_date.strftime("%Y%m%d")
            self.logger.info(f"Fetching daily prices (v2) for date: {date_str}")
            response = self.api_client.get("/equities/bars/daily", params={"date": date_str})

            quotes = list(response.get("data", []))
            while response.get("pagination_key"):
                response = self.api_client.get("/equities/bars/daily", params={
                    "date": date_str, "pagination_key": response["pagination_key"],
                })
                quotes.extend(response.get("data", []))

            # DB用データリストの作成
            records = []
            for q in quotes:
                # APIの戻り値は全て文字列の場合があるため、適切な型変換を行うと安全ですが、
                # SQLAlchemyがある程度吸収してくれます。ここでは明示的にキーを選択します。
                record = {
                    "Date": datetime.strptime(q.get("Date"), "%Y-%m-%d").date(), # DB側がDate型の場合
                    "Code": q.get("Code"),
                    "Open": q.get("O"),
                    "High": q.get("H"),
                    "Low": q.get("L"),
                    "Close": q.get("C"),
                    "UpperLimit": q.get("UL"),
                    "LowerLimit": q.get("LL"),
                    "Volume": q.get("Vo"),
                    "VolumeExact": q.get("Vo"),
                    "Turnover": q.get("Va"),
                    "ExRT": q.get("ExRT"),
                    "AdjustmentFactor": q.get("AdjFactor"),
                    "AdjustmentOpen": q.get("AdjO"),
                    "AdjustmentHigh": q.get("AdjH"),
                    "AdjustmentLow": q.get("AdjL"),
                    "AdjustmentClose": q.get("AdjC"),
                    "AdjustmentVolume": q.get("AdjVo"),
                }
                records.append(record)

            # DBへ保存
            self.db_manager.upsert("daily_prices", records)
            current_date += timedelta(days=1)
