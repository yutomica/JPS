
import pandas as pd
import logging
from datetime import date
import math
from sqlalchemy import text


def find_missing_spd_dates(engine, target_date):
    """個別株・指数の元データと保存済み主キーを照合する。"""
    sql = """
        WITH trading_dates AS (
            SELECT Date FROM org.daily_prices
            WHERE Date <= :target_date
            GROUP BY Date HAVING COUNT(Close) > 0
        )
        SELECT DISTINCT p.Date AS missing_date
        FROM org.daily_prices p JOIN trading_dates t ON t.Date = p.Date
        LEFT JOIN jps.sp_d d ON d.scode = SUBSTR(p.Code, 1, 4) AND d.date = p.Date
        WHERE p.Code LIKE '%0' AND d.scode IS NULL
        UNION
        SELECT i.Date FROM org.indices_topix i
        LEFT JOIN jps.sp_d d ON d.scode = '0002' AND d.date = i.Date
        WHERE i.Date <= :target_date AND d.scode IS NULL
        UNION
        SELECT i.Date FROM org.indices_n225 i
        LEFT JOIN jps.sp_d d ON d.scode = '0001' AND d.date = i.Date
        WHERE i.Date <= :target_date AND d.scode IS NULL
        ORDER BY missing_date
    """
    with engine.connect() as conn:
        return [date.fromisoformat(str(d)[:10]) for d in
                conn.execute(text(sql), {"target_date": target_date}).scalars()]


class SPDProcessor:

    def __init__(self, db_manager_org, db_manager_jps):
        self.db_manager_org = db_manager_org
        self.db_manager_jps = db_manager_jps
        self.logger = logging.getLogger(self.__class__.__name__)
    
    def run(self, target_date=None):
        self.logger.info("Updating sp_d ...")
        with self.db_manager_jps.engine.connect() as conn:
            existing_codes = set(conn.execute(text(
                "SELECT scode FROM sp_d WHERE date = :target_date"
            ), {"target_date": target_date}).scalars())
        sql = """
            SELECT t1.Code, 'T' as mcode, t1.CompanyName as sname, t1.MarketCodeName as market,
                t2.Open, t2.High, t2.Low, t2.Close, COALESCE(t2.VolumeExact, CAST(t2.Volume AS DOUBLE)) AS Volume, t2.Turnover as Volume_p,t2.Date as date
            FROM org.listed_info t1 INNER JOIN org.daily_prices t2 ON t1.Code = t2.Code
            WHERE t1.Date = :target_date AND t2.Date = :target_date AND t2.Code like '%%0'
        """
        with self.db_manager_org.engine.connect() as conn:
            df = pd.read_sql(text(sql), con=conn, params={"target_date": target_date})
        df['scode'] = [x[:4] for x in df['Code']]
        with self.db_manager_org.engine.connect() as conn:
            expected_codes = {code[:4] for code in conn.execute(text("""
                SELECT Code FROM daily_prices
                WHERE Date = :target_date AND Code LIKE '%0'
            """), {"target_date": target_date}).scalars()}
        missing_master = expected_codes - set(df['scode']) - existing_codes
        if missing_master:
            raise RuntimeError(
                f"Missing listed_info for {target_date}: {sorted(missing_master)}"
            )
        # 既存の調整済み価格を再計算せず、不足する主キーだけを追加する。
        df = df.loc[~df['scode'].isin(existing_codes)].copy()

        # 既に実行済みの分割・併合だけを適用する。未実行分は後段の
        # revise_SPX が処理する。適用日は同処理の date <= exe_date に合わせる。
        if not df.empty:
            with self.db_manager_jps.engine.connect() as conn:
                revisions = conn.execute(text("""
                    SELECT scode, ratio FROM sp_rev_log
                    WHERE exe_date >= :target_date ORDER BY exe_date
                """), {"target_date": target_date}).all()
            factors = {}
            stock_codes = set(df['scode'])
            for scode, ratio in revisions:
                if scode not in stock_codes:
                    continue
                if ratio is None or not math.isfinite(ratio) or ratio <= 0:
                    raise ValueError(f"Invalid applied split ratio for {scode}: {ratio}")
                factors[scode] = factors.get(scode, 1.0) * ratio
            adjustment = df['scode'].map(factors).fillna(1.0)
            for col in ['Open', 'High', 'Low', 'Close']:
                df[col] = pd.to_numeric(df[col]) / adjustment

        # ---------------------------------------------------------
        # 取引なし銘柄（VolumeがNULL）の補完処理
        # ---------------------------------------------------------
        # 1. VolumeがNULL（NaN）になっている行を特定
        no_trade_mask = df['Volume'].isnull()
        # 取引なし銘柄が存在する場合のみ実行
        if no_trade_mask.any():
            self.logger.info(f"Found {no_trade_mask.sum()} records with NULL Volume. Filling with previous close prices.")
            # 2. 前営業日の終値を jps.sp_d から取得するためのSQL
            # date < target_date の条件で最も新しい日付（前営業日）のデータを取得します
            # ※全銘柄分取得しても軽量なため、IN句で絞り込まず日付で一括取得します
            prev_sql = """
                SELECT scode, Close as prev_close
                FROM jps.sp_d
                WHERE date = (
                    SELECT MAX(date) FROM jps.sp_d WHERE date < :target_date
                )
            """
            with self.db_manager_jps.engine.connect() as conn:
                prev_df = pd.read_sql(text(prev_sql), con=conn, params={"target_date": target_date})
            # 3. メインのdfに前日終値をマージ（scodeをキーにする）
            # how='left'で元のdfの行数を維持します
            df = df.merge(prev_df, on='scode', how='left')
            # 前日終値は既に調整済み。上で原価格を調整した後に補完し、二重調整を防ぐ。
            target_cols = ['Open', 'High', 'Low', 'Close']
            for col in target_cols:
                # 対象カラムがNULLの場合、prev_closeの値で埋める
                df[col] = df[col].fillna(df['prev_close'])
            # 5. VolumeとTurnover(Volume_p)は0で埋める
            df['Volume'] = df['Volume'].fillna(0)
            df['Volume_p'] = df['Volume_p'].fillna(0)
            # 6. 不要になった一時カラム(prev_close)を削除
            df = df.drop(columns=['prev_close'])
            # df = df.dropna()
        df = df[['scode', 'mcode', 'sname', 'market', 'Open', 'High', 'Low', 'Close', 'Volume', 'Volume_p', 'date']]

        # ---------------------------------------------------------
        # TOPIX指数データの追加
        # ---------------------------------------------------------
        sql = """
            SELECT Date as date, Open, High, Low, Close
            FROM org.indices_topix
            WHERE date = :target_date
        """
        with self.db_manager_org.engine.connect() as conn:
            _df = pd.read_sql(text(sql), con=conn, params={"target_date": target_date})
        _df['scode'] = '0002'
        _df['sname'] = 'TOPIX（東証株価指数）'
        _df['mcode'] = 'T'
        _df['market'] = '東証'
        _df['Volume'] = 0
        _df['Volume_p'] = 0
        df = pd.concat([df, _df[['scode', 'mcode', 'sname', 'market', 'Open', 'High', 'Low', 'Close', 'Volume', 'Volume_p', 'date']]], ignore_index=True)

        # ---------------------------------------------------------
        # N225データの追加
        # ---------------------------------------------------------
        sql = """
            SELECT Date as date, Open, High, Low, Close, Volume
            FROM org.indices_n225
            WHERE date = :target_date
        """
        with self.db_manager_org.engine.connect() as conn:
            _df = pd.read_sql(text(sql), con=conn, params={"target_date": target_date})
        _df['scode'] = '0001'
        _df['sname'] = '日経平均株価（日経225）'
        _df['mcode'] = 'T'
        _df['market'] = '東証'
        _df['Volume'] = 0
        _df['Volume_p'] = 0
        df = pd.concat([df, _df[['scode', 'mcode', 'sname', 'market', 'Open', 'High', 'Low', 'Close', 'Volume', 'Volume_p', 'date']]], ignore_index=True)

        # DB用データリストの作成
        records = []
        for _, row in df.iterrows():
            if row['scode'] in existing_codes:
                continue
            # NaN (Not a Number) を None に変換するヘルパー関数
            def clean_float(val):
                if pd.isna(val): return None
                return float(val)
            record = {
                "scode": str(row['scode']),
                "mcode": str(row['mcode']),
                "sname": str(row['sname']),
                "market": str(row['market']),
                "Open": clean_float(row['Open']),
                "High": clean_float(row['High']),
                "Low": clean_float(row['Low']),
                "Close": clean_float(row['Close']),
                "Volume": int(row['Volume']),
                "Volume_p": int(row['Volume_p']),
                "date": row['date']
            }
            records.append(record)
        
        # DBへ保存
        self.db_manager_jps.upsert("sp_d", records, update_existing=False)
