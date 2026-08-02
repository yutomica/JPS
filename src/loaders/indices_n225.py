from datetime import datetime, date, timedelta
import yfinance as yf
import pandas as pd
from sqlalchemy import select, func
from .base_loader import BaseLoader

def fetch_nikkei_225_daily(start_date, end_date):
    """
    Nikkei 225の日足データを取得する。
    Args:
        start_date (str): 開始日 (YYYY-MM-DD)
        end_date (str): 終了日 (YYYY-MM-DD)
    Returns:
        pd.DataFrame: 取得したデータ
    Raises:
        RuntimeError: データの取得に失敗した場合、またはデータが空の場合
    """
    ticker_symbol = "^N225"
    try:
        # yfinanceを使用してデータをダウンロード
        # interval="1d" で日足データを指定
        df = yf.download(ticker_symbol, start=start_date, end=end_date, interval="1d")
        
        # yfinance(v0.2.40以降)の仕様変更により、単一銘柄でもカラムがMultiIndexになる場合の対策
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
            
        return df
    except Exception as e:
        # 2. ネットワークエラー、レート制限(Rate Limit)、APIの仕様変更などによるエラー処理
        # 先ほど発生していた 'Too Many Requests' もここでキャッチされます
        raise RuntimeError(f"APIコール中にエラーが発生しました: {str(e)}")


class IndicesN225Loader(BaseLoader):
    """
    日経平均株価四本値（N225 OHLC）を取得・更新するローダー
    """
    def run(self, target_date=None):
        self.logger.info("Fetching N225 index data...")
        date_to_fetch = self.get_target_date(target_date)
        if isinstance(date_to_fetch, datetime):
            date_to_fetch = date_to_fetch.date()
        elif not isinstance(date_to_fetch, date):
            date_to_fetch = datetime.strptime(date_to_fetch.replace("-", ""), "%Y%m%d").date()
        with self.db_manager.engine.connect() as conn:
            latest_date = conn.execute(select(func.max(self.db_manager.indices_n225.c.Date))).scalar()
        current_date = latest_date + timedelta(days=1) if latest_date and latest_date < date_to_fetch else date_to_fetch

        while current_date <= date_to_fetch:
            # yfinanceからダウンロード
            start = current_date.strftime("%Y-%m-%d")
            end = (current_date + timedelta(days=1)).strftime("%Y-%m-%d")
            try:
                nikkei_data = fetch_nikkei_225_daily(start, end)
            except RuntimeError as error:
                # ここでスクリプト内のエラーメッセージをキャッチして表示します
                self.logger.warning(f"Cannot fetch Nikkei 225 data: {error}")
                current_date += timedelta(days=1)
                continue

            # データが空（祝日など）の場合はスキップ
            if nikkei_data.empty:
                self.logger.info(f"No Nikkei 225 data found for {start}. (Market holiday?)")
                current_date += timedelta(days=1)
                continue

            # DB用データリストの作成
            # APIのレスポンスキーとDBのカラム名が一致しているか確認しながらマッピング
            records = []
            for row in nikkei_data.itertuples():
                record = {
                    "Date": row.Index.strftime('%Y-%m-%d'),
                    "Open": float(row.Open),
                    "High": float(row.High),
                    "Low": float(row.Low),
                    "Close": float(row.Close),
                    "Volume": float(row.Volume),
                }
                records.append(record)

            # DBへ保存
            self.db_manager.upsert("indices_n225", records)
            current_date += timedelta(days=1)
