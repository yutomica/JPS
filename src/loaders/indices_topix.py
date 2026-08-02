
from datetime import datetime, date, timedelta
from sqlalchemy import select, func
from .base_loader import BaseLoader

class IndicesTopixLoader(BaseLoader):
    """
    TOPIX指数データを取得・更新するローダー
    """
    def run(self, target_date=None):
        date_to_fetch = self.get_target_date(target_date)
        if isinstance(date_to_fetch, datetime):
            date_to_fetch = date_to_fetch.date()
        elif not isinstance(date_to_fetch, date):
            date_to_fetch = datetime.strptime(date_to_fetch.replace("-", ""), "%Y%m%d").date()
        with self.db_manager.engine.connect() as conn:
            latest_date = conn.execute(select(func.max(self.db_manager.metadata.tables['indices_topix'].c.Date))).scalar()
        date_from = latest_date + timedelta(days=1) if latest_date and latest_date < date_to_fetch else date_to_fetch
        date_str = date_to_fetch.strftime("%Y%m%d")
        self.logger.info("Fetching TOPIX index data...")
        response = self.api_client.get("/indices/bars/daily/topix", params={"from": date_from.strftime("%Y%m%d"), "to": date_str})
        if len(response) == 0:
            self.logger.warning("No TOPIX index data received.")
            return

        # DB用データリストの作成
        # APIのレスポンスキーとDBのカラム名が一致しているか確認しながらマッピング
        records = []
        for item in response['data']:
            record = {
                "Date": item.get("Date"),
                "Open": item.get("O"),
                "High": item.get("H"),
                "Low": item.get("L"),
                "Close": item.get("C"),
            }
            records.append(record)

        # DBへ保存
        self.db_manager.upsert("indices_topix", records)
