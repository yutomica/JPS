import logging
import math
from sqlalchemy import text


class revise_SPXProcessor:
    def __init__(self, db_manager_jps):
        self.db_manager_jps = db_manager_jps
        self.logger = logging.getLogger(self.__class__.__name__)

    def run(self, target_date=None):
        # Keep the existing watermark policy; older source lists can contain cancelled events.
        with self.db_manager_jps.engine.begin() as conn:
            revisions = conn.execute(text("""
                SELECT ID, exe_date, scode, sname, ratio, type FROM org.sp_rev_list
                WHERE exe_date > COALESCE((SELECT MAX(exe_date) FROM jps.sp_rev_log), '1000-01-01')
                  AND exe_date <= :target ORDER BY exe_date, scode
            """), {"target": target_date}).mappings().all()
            for event in revisions:
                if event["ratio"] is None or not math.isfinite(event["ratio"]) or event["ratio"] <= 0:
                    raise ValueError(f"Invalid adjustment ratio for {event['ID']}")
                conn.execute(text("""
                    UPDATE jps.sp_d SET Open=Open/:ratio, High=High/:ratio,
                        Low=Low/:ratio, Close=Close/:ratio
                    WHERE scode=:scode AND date<=:exe_date
                """), event)
                conn.execute(text("""
                    INSERT INTO jps.sp_rev_log (ID, exe_date, scode, sname, ratio, type)
                    VALUES (:ID, :exe_date, :scode, :sname, :ratio, :type)
                """), event)
        self.logger.info("Applied %s price revisions", len(revisions))
