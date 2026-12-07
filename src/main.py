import os
import sys
import logging
import logging.config
import argparse
from datetime import datetime, timedelta
from sqlalchemy import text
from dotenv import load_dotenv

try:
    # 通常のスクリプト実行時（python src/main.py とした時）
    file_path = os.path.abspath(__file__)
    project_root = os.path.dirname(os.path.dirname(file_path))
except NameError:
    # Jupyter Notebookやインタラクティブモード時
    # 現在の作業ディレクトリ（カレントディレクトリ）をプロジェクトルートとみなす
    project_root = os.path.abspath(os.getcwd())
if project_root not in sys.path:
    sys.path.append(project_root)

# 【注意】 以下のモジュールは、提案したフォルダ構成に基づいて
# 今後作成していくファイルをimportしています。
# 現時点ではファイルが存在しないためエラーになりますが、設計図として参照してください。
from src.api.client import JQuantsApiClient
from db.database_org import DatabaseManager_ORG
from db.database_jps import DatabaseManager_JPS
from src.loaders.listed_info import ListedInfoLoader
from src.loaders.prices import PricesLoader
from src.loaders.financials import FinancialsLoader
from src.loaders.earnings_calendar import EarningsCalendarLoader
from src.loaders.indices_topix import IndicesTopixLoader
from src.loaders.sp_rev_list import SPRevListLoader
from src.loaders.investor_types import InvestorTypesLoader
from src.loaders.margin_interest import MarginInterestLoader
from src.loaders.short_ratio import ShortRatioLoader
from loaders.short_sale_report import ShortSaleReportLoader
from src.loaders.margin_alert import MarginAlertLoader
from src.loaders.indices_ohlc import IndicesOHLCLoader
from src.loaders.indices_n225 import IndicesN225Loader
from src.processors.adjusted_volume import refresh_adjusted_volume
from src.processors.sp_d import SPDProcessor, find_missing_spd_dates
from src.processors.scode_list import scode_listProcessor
from src.processors.revise_SPX import revise_SPXProcessor
from src.processors.sector_return import SectorReturnProcessor
from src.process_lock import AlreadyRunningError, acquire_process_lock, release_process_lock


# sysexits.h の EX_TEMPFAIL と同じ75を重複起動専用の終了コードにします。
# run_daily.shはこの値を通常の処理失敗と区別して通知できます。
ALREADY_RUNNING_EXIT_CODE = 75

def setup_logging():
    """
    ログ設定を初期化します。
    コンソール出力とファイル出力（logs/daily_log.log）の両方を行います。
    """
    log_dir = os.path.join(project_root, 'logs')
    os.makedirs(log_dir, exist_ok=True)
    
    log_file = os.path.join(log_dir, 'daily_log.log')

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding='utf-8')
        ]
    )

def validate_date(date_str):
    """
    引数がYYYY-MM-DD形式であるか検証し、datetimeオブジェクトを返します。
    """
    try:
        return datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise argparse.ArgumentTypeError(f"Invalid date format: '{date_str}'. Expected format is YYYY-MM-DD.")

def parse_args():
    """
    コマンドライン引数を解析します。
    """
    parser = argparse.ArgumentParser(description="J-Quants Daily Data Loader")
    parser.add_argument(
        "--financials-from",
        type=validate_date,
        help="Re-fetch financial disclosures from this date, including older gaps.",
    )
    parser.add_argument(
        "--date",
        type=validate_date,
        help="Target date for data retrieval (Format: YYYY-MM-DD). If omitted, automatic date determination is used.",
        default=None
    )
    return parser.parse_args()

def main():
    # 初期設定
    setup_logging()
    logger = logging.getLogger('JPS')
    
    # 引数の解析
    args = parse_args()
    target_date = args.date or datetime.combine(
        (datetime.now() - timedelta(days=1)).date(), datetime.min.time()
    )
    if args.financials_from and args.financials_from > target_date:
        logger.error("--financials-from must not be after --date.")
        return 1
    
    lock_file = None
    api_client = None

    try:
        # 排他制御を共通入口であるmain.pyに置くことで、cronのrun_daily.shだけでなく、
        # run_history.shや手動実行を含む全経路の同時起動を防ぎます。シェルごとの個別ロックでは
        # 別経路からの起動を防げないため、この位置でETL全体のロックを取得します。
        lock_file = acquire_process_lock(
            os.path.join(project_root, "logs", "jps_etl.lock")
        )
    except AlreadyRunningError as error:
        logger.error("JPS ETL was not started: %s", error)
        return ALREADY_RUNNING_EXIT_CODE

    try:
        if target_date:
            logger.info(f"=== JPS ETL Process Started (Target Date: {target_date.strftime('%Y-%m-%d')}) ===")
        else:
            logger.info("=== JPS ETL Process Started (Auto Mode) ===")

        # タイムアウトと再試行回数は.envから調整可能にしつつ、安全な有限値を既定値にします。
        # 障害時に設定ミスも明示的な失敗として通知されるよう、この初期化もtry内で行います。
        load_dotenv(os.path.join(project_root, '.env'))
        jq_api_key = os.getenv("JQ_API_KEY")
        api_client = JQuantsApiClient(
            api_key=jq_api_key,
            connect_timeout=float(os.getenv("JQ_CONNECT_TIMEOUT_SECONDS", "15")),
            read_timeout=float(os.getenv("JQ_READ_TIMEOUT_SECONDS", "120")),
            max_retries=int(os.getenv("JQ_MAX_RETRIES", "3")),
            backoff_factor=float(os.getenv("JQ_RETRY_BACKOFF_SECONDS", "1")),
        )

        # 共通コンポーネントの初期化
        
        # DBマネージャー（接続確立）
        # logger.info("Initializing Database Connection...")
        db_manager_org = DatabaseManager_ORG(os.getenv("DB_CONNECTION_ORG", "sqlite:///jquants.db"))
        db_manager_org.init_database()
        db_manager_jps = DatabaseManager_JPS(os.getenv("DB_CONNECTION_JPS", "sqlite:///jquants.db"))
        db_manager_jps.init_database()

        # 各ローダーの実行
        # 日足株価
        logger.info(">>> Processing Daily Prices...")
        loader_prices = PricesLoader(api_client, db_manager_org)
        loader_prices.run(target_date=target_date) 

        # 銘柄情報の不足日は保存済み株価から求めるため、株価取得後に補完する。
        logger.info(">>> Processing Listed Info...")
        loader_info = ListedInfoLoader(api_client, db_manager_org)
        loader_info.run(target_date=target_date)

        # 財務情報
        logger.info(">>> Processing Financial Statements...")
        loader_financials = FinancialsLoader(api_client, db_manager_org)
        loader_financials.run(target_date=target_date, start_date=args.financials_from)

        # 決算カレンダー
        logger.info(">>> Processing Earnings Calendar...")
        loader_earnings = EarningsCalendarLoader(api_client, db_manager_org)
        loader_earnings.run(target_date=target_date)

        # TOPIX指数
        logger.info(">>> Processing TOPIX Index...")
        loader_indices_topix = IndicesTopixLoader(api_client, db_manager_org)
        loader_indices_topix.run(target_date=target_date)

        # 株式分割・併合情報
        logger.info(">>> Processing Stock Split/Merger Info...")
        loader_sp_rev = SPRevListLoader(api_client, db_manager_org)
        loader_sp_rev.run()

        # 財務部門別売買動向
        logger.info(">>> Processing Investor Types...")
        loader_investor_types = InvestorTypesLoader(api_client, db_manager_org)
        loader_investor_types.run(target_date=target_date)

        # 信用週取引残高
        logger.info(">>> Processing Margin Interest...")
        loader_margin_interest = MarginInterestLoader(api_client, db_manager_org)
        loader_margin_interest.run(target_date=target_date)
        
        # 業種別空売り比率
        logger.info(">>> Processing Short Ratio...")
        loader_short_ratio = ShortRatioLoader(api_client, db_manager_org)
        loader_short_ratio.run(target_date=target_date)
        
        # 空売り残高報告
        logger.info(">>> Processing Short Sale Report...")
        loader_short_sale = ShortSaleReportLoader(api_client, db_manager_org)
        loader_short_sale.run(target_date=target_date)
        
        # 日々公表信用取引残高
        logger.info(">>> Processing Margin Alert...")
        loader_margin_alert = MarginAlertLoader(api_client, db_manager_org)
        loader_margin_alert.run(target_date=target_date)

        # 指数四本値
        logger.info(">>> Processing Indices OHLC...")
        loader_indices_ohlc = IndicesOHLCLoader(api_client, db_manager_org)
        loader_indices_ohlc.run(target_date=target_date)
        
        # 日経平均株価
        logger.info(">>> Processing N225 Index...")
        loader_indices_n225 = IndicesN225Loader(api_client, db_manager_org)
        loader_indices_n225.run(target_date=target_date)
        
        ## 各プロセッサの実行
        # sp_d更新
        logger.info(">>> Updating sp_d Table in JPS Database...")
        processor_spd = SPDProcessor(db_manager_org, db_manager_jps)
        missing_dates = find_missing_spd_dates(db_manager_org.engine, target_date)
        for missing_date in missing_dates:
            processor_spd.run(target_date=missing_date)

        # scode_list更新
        logger.info(">>> Updating scode_list Table in JPS Database...")
        processor_scode_list = scode_listProcessor(db_manager_org, db_manager_jps)
        processor_scode_list.run(target_date=target_date)

        # SPXデータの修正処理
        logger.info(">>> Revising SPX Data in JPS Database...")
        processor_revise_spx = revise_SPXProcessor(db_manager_jps)
        processor_revise_spx.run(target_date=target_date)

        refresh_adjusted_volume(db_manager_jps.engine, api_client)

        # セクターリターン更新
        logger.info(">>> Updating sector_return Table in JPS Database...")
        processor_sector_return = SectorReturnProcessor(db_manager_org, db_manager_jps)
        with db_manager_org.engine.connect() as conn:
            missing_dates = list(conn.execute(text("""
                SELECT p.Date
                FROM (
                    SELECT Date FROM org.daily_prices
                    WHERE Date <= :target_date
                    AND Date > (SELECT MIN(date) FROM jps.sector_return)
                    GROUP BY Date HAVING COUNT(AdjustmentClose) > 0
                ) p
                LEFT JOIN jps.sector_return s ON s.date = p.Date
                WHERE s.date IS NULL
                ORDER BY p.Date
            """), {"target_date": target_date}).scalars())
        for missing_date in missing_dates:
            processor_sector_return.run(target_date=missing_date)
        
        logger.info("=== All tasks completed successfully ===")
        return 0

    except Exception as e:
        logger.exception(f"An unexpected error occurred: {e}")
        # エラー時は非ゼロを返し、run_daily.shからcron通知へ正確に伝播させます。
        return 1
    finally:
        if api_client is not None:
            api_client.close()
        if lock_file is not None:
            # finallyで必ず閉じることで通常終了時に即時解放します。異常終了時もOSが
            # ファイル記述子を閉じるため、次回cronが古いロックに阻害されません。
            release_process_lock(lock_file)

if __name__ == "__main__":
    sys.exit(main())
