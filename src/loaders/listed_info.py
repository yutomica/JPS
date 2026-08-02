from datetime import datetime, date
from sqlalchemy import text
from .base_loader import BaseLoader

class ListedInfoLoader(BaseLoader):
    """
    上場銘柄一覧（Master Data）を取得・更新するローダー
    """
    def run(self, target_date=None):
        self.logger.info("Fetching listed info (v2)...")
        date_to_fetch = self.get_target_date(target_date)
        if isinstance(date_to_fetch, datetime):
            date_to_fetch = date_to_fetch.date()
        elif not isinstance(date_to_fetch, date):
            date_to_fetch = datetime.strptime(date_to_fetch.replace("-", ""), "%Y%m%d").date()
        with self.db_manager.engine.connect() as conn:
            missing_dates = list(conn.execute(text("""
                SELECT DISTINCT p.Date
                FROM (SELECT DISTINCT Date FROM daily_prices WHERE Date <= :target_date) p
                LEFT JOIN (SELECT DISTINCT Date FROM listed_info) l ON l.Date = p.Date
                WHERE p.Date <= :target_date AND l.Date IS NULL
                ORDER BY p.Date
            """), {"target_date": date_to_fetch}).scalars())
        if date_to_fetch not in missing_dates:
            missing_dates.append(date_to_fetch)
        data = []
        for current_date in missing_dates:
            response = self.api_client.get("/equities/master", params={"date": current_date.strftime("%Y%m%d")})
            data.extend(response.get('data', []))
        if not data:
            self.logger.warning("No listed info data received.")
            return

        # DB用データリストの作成
        # APIのレスポンスキーとDBのカラム名が一致しているか確認しながらマッピング
        records = []
        for item in data:
            record = {
                "Code": item.get("Code"),
                "Date": item.get("Date"),
                "CompanyName": item.get("CoName"),
                "CompanyNameEnglish": item.get("CoNameEn"),
                "Sector17Code": item.get("S17"),
                "Sector17CodeName": item.get("S17Nm"),
                "Sector33Code": item.get("S33"),
                "Sector33CodeName": item.get("S33Nm"),
                "ScaleCategory": item.get("ScaleCat"),
                "MarketCode": item.get("Mkt"),
                "MarketCodeName": item.get("MktNm"),
                "MarginCode": item.get("Mrgn"),
                "MarginCodeName": item.get("MrgnNm"),
            }
            records.append(record)

        # DBへ保存
        self.db_manager.upsert("listed_info", records)
