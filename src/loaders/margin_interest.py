from datetime import datetime, date, timedelta
from sqlalchemy import select, func
from .base_loader import BaseLoader

class MarginInterestLoader(BaseLoader):
    """
    信信用週取引残高（Margin Interest）を取得・更新するローダー
    """
    def run(self, target_date=None):
        self.logger.info("Fetching margin interest data...")
        date_to_fetch = self.get_target_date(target_date)
        if isinstance(date_to_fetch, datetime):
            date_to_fetch = date_to_fetch.date()
        elif not isinstance(date_to_fetch, date):
            date_to_fetch = datetime.strptime(date_to_fetch.replace("-", ""), "%Y%m%d").date()

        with self.db_manager.engine.connect() as conn:
            latest_date = conn.execute(
                select(func.max(self.db_manager.margin_interest.c.Date))
            ).scalar()

        data = []
        while latest_date is None or date_to_fetch > latest_date:
            date_str = date_to_fetch.strftime("%Y%m%d")
            response = self.api_client.get("/markets/margin-interest", params={"date": date_str})
            if response.get('data'):
                data.extend(response['data'])
                if latest_date is None:
                    break
            date_to_fetch -= timedelta(days=1)
        if not data:
            self.logger.info("The latest margin interest data is already stored.")
            return

        # DB用データリストの作成
        # APIのレスポンスキーとDBのカラム名が一致しているか確認しながらマッピング
        records = []
        for item in data:
            record = {
                "Date": item.get("Date"),
                "Code": item.get("Code"),
                "ShrtVol": item.get("ShrtVol"),
                "LongVol": item.get("LongVol"),
                "ShrtNegVol": item.get("ShrtNegVol"),
                "LongNegVol": item.get("LongNegVol"),
                "ShrtStdVol": item.get("ShrtStdVol"),
                "LongStdVol": item.get("LongStdVol"),
                "IssType": item.get("IssType"),
            }
            records.append(record)

        # DBへ保存
        self.db_manager.upsert("margin_interest", records)
