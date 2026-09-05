
import pandas as pd
import logging
import os
import uuid
from datetime import datetime
from sqlalchemy import inspect, text
from sqlalchemy.types import CHAR, DATE, FLOAT, BIGINT, VARCHAR

class scode_listProcessor:

    def __init__(self, db_manager_org, db_manager_jps):
        self.db_manager_org = db_manager_org
        self.db_manager_jps = db_manager_jps
        self.logger = logging.getLogger(self.__class__.__name__)
    
    def run(self, target_date=None):
        self.logger.info("Updating scode_list ...")
        sql = """
            WITH li AS (
                SELECT Left(Code,4) as scode, Close, Date as date
                FROM org.daily_prices
                WHERE Date = :target_date AND Right(Code,1) = '0'
            ),
            fin_latest AS (
                SELECT *
                FROM (
                    SELECT 
                        Left(f.Code, 4) as scode, 
                        f.ShOutFY, 
                        ROW_NUMBER() OVER (PARTITION BY f.Code ORDER BY f.DiscDate DESC, f.DiscTime DESC, f.DiscNo DESC) AS rn
                    FROM financials f
                    WHERE f.DiscDate <= :target_date AND f.ShOutFY IS NOT NULL
                ) x
                WHERE x.rn = 1
            ),
            stock_info AS (
                SELECT Left(Code,4) as scode, CompanyName as sname, MarketCodeName as market, Sector33CodeName as gyoshu, Sector33Code as sector33_code
                FROM org.listed_info 
                WHERE Date = :target_date AND Right(Code,1) = '0'
            )
            SELECT 
                li.scode,
                li.Close,
                li.date,
                stock_info.sname,
                stock_info.market,
                fin_latest.ShOutFY,
                stock_info.gyoshu,
                stock_info.sector33_code
            FROM li
            JOIN fin_latest ON li.scode = fin_latest.scode
            JOIN stock_info ON li.scode = stock_info.scode
        """
        # 1. データ取得
        with self.db_manager_org.engine.connect() as conn:
            df = pd.read_sql(text(sql), con=conn, params={"target_date": target_date})
        if df.empty:
            self.logger.warning("No data found for scode_list.")
            return

        # 2. データ加工
        df['mcode'] = 'T'
        # 時価総額計算 (終値 * 発行済株式数)
        df['Zikasougaku'] = df['Close'] * df['ShOutFY']
        
        # カラムの選択と並べ替え
        target_cols = ['scode', 'mcode', 'sname', 'market', 'sector33_code', 'gyoshu', 'Close', 'Zikasougaku', 'date']
        df = df[target_cols]

        # 3. テーブル作成とインサート (jps.scode_list)
        # 本番テーブルへ直接if_exists='replace'を行うと、DROPとCREATEの間にテーブルが
        # 存在しない時間が生じ、同時実行時には互いのテーブルを削除する競合も発生します。
        # そこで一意なステージングテーブルへ全件を書き込み、書き込み完了後に本番名へ
        # 切り替えます。MySQLでは複数テーブルのRENAME TABLEがアトミックなので、参照側は
        # 更新前または更新後の完全なテーブルだけを参照し、途中状態を参照しません。
        # カラムの型定義 (適切な型でテーブルを作成するため)
        dtype_mapping = {
            'scode': CHAR(4),
            'mcode': CHAR(1),
            'sname': VARCHAR(255),
            'market': VARCHAR(255),
            'sector33_code': CHAR(4),
            'gyoshu': VARCHAR(255),
            'Close': FLOAT(),
            'Zikasougaku': BIGINT(), # 時価総額は桁が大きいためBIGINT推奨
            'date': DATE()
        }
        target_table = "scode_list"
        unique_suffix = f"{os.getpid()}_{uuid.uuid4().hex[:8]}"
        staging_table = f"{target_table}_staging_{unique_suffix}"
        backup_table = f"{target_table}_backup_{unique_suffix}"
        engine = self.db_manager_jps.engine

        try:
            with engine.begin() as conn:
                dialect_name = conn.dialect.name
                if dialect_name in {"mysql", "mariadb"}:
                    ddl_lock_wait = int(os.getenv("JPS_DDL_LOCK_WAIT_SECONDS", "60"))
                    if ddl_lock_wait < 1:
                        raise ValueError("JPS_DDL_LOCK_WAIT_SECONDS must be at least 1.")
                    # プロセス排他をすり抜ける別ホストの処理や、手動SQLがメタデータ
                    # ロックを保持していても無期限には待ちません。60秒で明示的に失敗し、
                    # cronの失敗通知と次回実行による回復へつなげます。
                    conn.execute(
                        text("SET SESSION lock_wait_timeout = :seconds"),
                        {"seconds": ddl_lock_wait},
                    )

                df.to_sql(
                    name=staging_table,
                    con=conn,
                    if_exists='fail',
                    index=False,
                    dtype=dtype_mapping
                )

                preparer = conn.dialect.identifier_preparer
                target_q = preparer.quote(target_table)
                staging_q = preparer.quote(staging_table)
                backup_q = preparer.quote(backup_table)
                target_exists = inspect(conn).has_table(target_table)

                if dialect_name in {"mysql", "mariadb"}:
                    if target_exists:
                        # 2組の名前変更を単一文で実行するため、本番名が一瞬消えることも、
                        # 新旧データが混在することもありません。旧テーブルは切替完了後に削除します。
                        conn.execute(text(
                            f"RENAME TABLE {target_q} TO {backup_q}, "
                            f"{staging_q} TO {target_q}"
                        ))
                        conn.execute(text(f"DROP TABLE {backup_q}"))
                    else:
                        conn.execute(text(f"RENAME TABLE {staging_q} TO {target_q}"))
                elif dialect_name == "sqlite":
                    # ローカル開発用SQLiteではDDLがトランザクション対象になるため、同じ
                    # トランザクション内で旧テーブル削除とステージング名変更を行います。
                    if target_exists:
                        conn.execute(text(f"DROP TABLE {target_q}"))
                    conn.execute(text(
                        f"ALTER TABLE {staging_q} RENAME TO {target_q}"
                    ))
                else:
                    raise RuntimeError(
                        f"Atomic scode_list replacement is unsupported for {dialect_name}."
                    )

            self.logger.info("Successfully updated jps.scode_list.")
            
        except Exception as e:
            self.logger.error(f"Failed to update scode_list: {e}")
            # 本番テーブル切替前に失敗した場合だけステージングが残る可能性があります。
            # クリーンアップは新しい接続で試み、元の例外を必ず再送出してmain.pyとcronへ
            # 失敗を伝えます。旧実装のようにログだけ出して成功扱いにはしません。
            try:
                with engine.begin() as cleanup_conn:
                    staging_q = cleanup_conn.dialect.identifier_preparer.quote(staging_table)
                    cleanup_conn.execute(text(f"DROP TABLE IF EXISTS {staging_q}"))
            except Exception as cleanup_error:
                self.logger.warning(
                    "Failed to remove staging table %s after error: %s",
                    staging_table,
                    cleanup_error,
                )
            raise
