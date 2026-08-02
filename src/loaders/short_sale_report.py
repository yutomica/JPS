from datetime import datetime, date, timedelta
from sqlalchemy import select, func
from .base_loader import BaseLoader

class ShortSaleReportLoader(BaseLoader):
    """
    空売り残高報告（Short Sale Report）を取得・更新するローダー
    """
    def run(self, target_date=None):
        self.logger.info("Fetching short sale report data...")
        date_to_fetch = self.get_target_date(target_date)
        if isinstance(date_to_fetch, datetime):
            date_to_fetch = date_to_fetch.date()
        elif not isinstance(date_to_fetch, date):
            date_to_fetch = datetime.strptime(date_to_fetch.replace("-", ""), "%Y%m%d").date()
        with self.db_manager.engine.connect() as conn:
            latest_date = conn.execute(select(func.max(self.db_manager.short_sale_report.c.CalcDate))).scalar()
        current_date = latest_date - timedelta(days=7) if latest_date else date_to_fetch - timedelta(days=14)

        while current_date <= date_to_fetch:
            response = self.api_client.get("/markets/short-sale-report", params={"calc_date": current_date.strftime("%Y%m%d")})

            # DB用データリストの作成
            # APIのレスポンスキーとDBのカラム名が一致しているか確認しながらマッピング
            records = []
            for item in response.get('data', []):
                record = {
                    "DiscDate": item.get("DiscDate"),
                    "CalcDate": item.get("CalcDate"),
                    "Code": item.get("Code"),
                    "SSName": item.get("SSName"),
                    "SSAddr": item.get("SSAddr"),
                    "DICName": item.get("DICName"),
                    "DICAddr": item.get("DICAddr"),
                    "FundName": item.get("FundName"),
                    "ShrtPosToSO": item.get("ShrtPosToSO"),
                    "ShrtPosShares": item.get("ShrtPosShares"),
                    "ShrtPosUnits": item.get("ShrtPosUnits"),
                    "PrevRptDate": item.get("PrevRptDate"),
                    "PrevRptRatio": item.get("PrevRptRatio"),
                    "Notes": item.get("Notes")
                }
                records.append(record)

            # DBへ保存
            self.db_manager.upsert("short_sale_report", records)
            current_date += timedelta(days=1)
