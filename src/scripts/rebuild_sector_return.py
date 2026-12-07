#!/usr/bin/env python3
"""Rebuild adjusted daily prices and sector returns from J-Quants bulk data.

The live tables are not changed until all staging data has been loaded and
validated.  The final swap is an atomic MySQL RENAME TABLE operation across
the ORG and JPS schemas.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import logging
import math
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any, Iterable

import requests
from dotenv import load_dotenv
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection, Engine


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.append(PROJECT_ROOT)

API_BASE_URL = "https://api.jquants.com/v2"
LOCK_NAME = "jps_sector_return_rebuild"

ORG_RAW_STAGE = "daily_prices_rebuild_raw"
ORG_ADJUSTED_STAGE = "daily_prices_rebuild"
ORG_FACTOR_STAGE = "daily_prices_rebuild_factors"
ORG_PROGRESS = "sector_return_rebuild_files"
JPS_SECTOR_STAGE = "sector_return_rebuild"

ORG_BACKUP = "daily_prices_pre_rebuild"
JPS_BACKUP = "sector_return_pre_rebuild"

TEMP_TABLES = (
    ("ORG", ORG_RAW_STAGE),
    ("ORG", ORG_FACTOR_STAGE),
    ("ORG", ORG_PROGRESS),
    ("JPS", JPS_SECTOR_STAGE),
)

IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def quote_identifier(value: str) -> str:
    if not IDENTIFIER_PATTERN.fullmatch(value):
        raise ValueError(f"Unsafe SQL identifier: {value!r}")
    return f"`{value}`"


def parse_iso_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def chunked(values: list[dict[str, Any]], size: int) -> Iterable[list[dict[str, Any]]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def blank_to_none(value: Any) -> Any:
    return None if value in (None, "") else value


class SectorReturnRebuilder:
    def __init__(
        self,
        *,
        api_key: str,
        org_connection: str,
        jps_connection: str,
        start_date: date,
        restart: bool,
        swap: bool,
    ) -> None:
        self.logger = logging.getLogger(self.__class__.__name__)
        self.start_date = start_date
        self.restart = restart
        self.swap = swap

        self.session = requests.Session()
        self.session.headers.update({"x-api-key": api_key})

        self.org_engine = create_engine(org_connection, pool_pre_ping=True)
        self.jps_engine = create_engine(jps_connection, pool_pre_ping=True)
        self.org_schema = self._database_name(self.org_engine)
        self.jps_schema = self._database_name(self.jps_engine)
        if self.org_schema.lower() != "org" or self.jps_schema.lower() != "jps":
            raise RuntimeError(
                "Refusing to run because DB_CONNECTION_ORG/JPS do not point to "
                f"the expected schemas: {self.org_schema!r}, {self.jps_schema!r}"
            )

        self.org_q = quote_identifier(self.org_schema)
        self.jps_q = quote_identifier(self.jps_schema)
        self.lock_connection: Connection | None = None
        self.end_date: date | None = None
        self.expected_price_rows = 0
        self.expected_sector_rows = 0

    @staticmethod
    def _database_name(engine: Engine) -> str:
        with engine.connect() as conn:
            database_name = conn.execute(text("SELECT DATABASE()")).scalar_one()
        return str(database_name)

    def acquire_lock(self) -> None:
        self.lock_connection = self.org_engine.connect()
        acquired = self.lock_connection.execute(
            text("SELECT GET_LOCK(:name, 0)"), {"name": LOCK_NAME}
        ).scalar_one()
        if acquired != 1:
            self.lock_connection.close()
            self.lock_connection = None
            raise RuntimeError("Another sector-return rebuild is already running.")

    def release_lock(self) -> None:
        if self.lock_connection is None:
            return
        try:
            try:
                self.lock_connection.execute(
                    text("SELECT RELEASE_LOCK(:name)"), {"name": LOCK_NAME}
                )
            except Exception:
                # A server restart or dropped connection releases MySQL named
                # locks automatically. Do not mask the original rebuild error.
                self.logger.warning(
                    "Could not explicitly release the MySQL rebuild lock; "
                    "the connection has already been lost.",
                    exc_info=True,
                )
        finally:
            self.lock_connection.close()
            self.lock_connection = None

    def close(self) -> None:
        self.release_lock()
        self.session.close()
        self.org_engine.dispose()
        self.jps_engine.dispose()

    def _request(
        self,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        authenticated: bool = True,
        max_attempts: int = 8,
    ) -> requests.Response:
        url = (
            path_or_url
            if path_or_url.startswith(("http://", "https://"))
            else f"{API_BASE_URL}{path_or_url}"
        )
        headers = None if authenticated else {}
        for attempt in range(1, max_attempts + 1):
            response = self.session.get(
                url, params=params, headers=headers, timeout=(15, 180)
            )
            if response.status_code == 200:
                return response
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = response.headers.get("Retry-After")
                delay = (
                    int(retry_after)
                    if retry_after and retry_after.isdigit()
                    else min(30, 2**attempt)
                )
                self.logger.warning(
                    "HTTP %s from %s; retrying in %ss (%s/%s)",
                    response.status_code,
                    path_or_url,
                    delay,
                    attempt,
                    max_attempts,
                )
                time.sleep(delay)
                continue
            raise RuntimeError(
                f"J-Quants request failed: HTTP {response.status_code}: "
                f"{response.text[:500]}"
            )
        raise RuntimeError(f"J-Quants request failed after retries: {path_or_url}")

    def _api_data(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        query = dict(params or {})
        all_rows: list[dict[str, Any]] = []
        while True:
            payload = self._request(path, params=query).json()
            all_rows.extend(payload.get("data", []))
            pagination_key = payload.get("pagination_key")
            if not pagination_key:
                return all_rows
            query["pagination_key"] = pagination_key

    def list_bulk_price_files(self) -> list[dict[str, Any]]:
        rows = self._api_data(
            "/bulk/list", params={"endpoint": "/equities/bars/daily"}
        )
        if not rows:
            raise RuntimeError("No J-Quants bulk daily-price files are available.")
        return sorted(rows, key=lambda row: row["Key"])

    def _table_exists(self, engine: Engine, schema: str, table: str) -> bool:
        sql = text(
            """
            SELECT COUNT(*)
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = :schema AND TABLE_NAME = :table
            """
        )
        with engine.connect() as conn:
            return bool(
                conn.execute(sql, {"schema": schema, "table": table}).scalar_one()
            )

    def _assert_no_backup_tables(self) -> None:
        backups = (
            (self.org_engine, self.org_schema, ORG_BACKUP),
            (self.jps_engine, self.jps_schema, JPS_BACKUP),
        )
        existing = [
            f"{schema}.{table}"
            for engine, schema, table in backups
            if self._table_exists(engine, schema, table)
        ]
        if existing:
            raise RuntimeError(
                "Backup table(s) already exist; refusing to overwrite them: "
                + ", ".join(existing)
            )

    def prepare_staging(self) -> None:
        self._assert_no_backup_tables()
        if self.restart:
            self.logger.info("Removing prior staging tables (--restart).")
            with self.org_engine.begin() as conn:
                conn.execute(
                    text(
                        f"DROP TABLE IF EXISTS "
                        f"{self.org_q}.{quote_identifier(ORG_RAW_STAGE)}, "
                        f"{self.org_q}.{quote_identifier(ORG_ADJUSTED_STAGE)}, "
                        f"{self.org_q}.{quote_identifier(ORG_FACTOR_STAGE)}, "
                        f"{self.org_q}.{quote_identifier(ORG_PROGRESS)}"
                    )
                )
            with self.jps_engine.begin() as conn:
                conn.execute(
                    text(
                        f"DROP TABLE IF EXISTS "
                        f"{self.jps_q}.{quote_identifier(JPS_SECTOR_STAGE)}"
                    )
                )

        with self.org_engine.begin() as conn:
            conn.execute(
                text(
                    f"CREATE TABLE IF NOT EXISTS "
                    f"{self.org_q}.{quote_identifier(ORG_RAW_STAGE)} "
                    f"LIKE {self.org_q}.`daily_prices`"
                )
            )
            stage_columns = inspect(conn).get_columns(ORG_RAW_STAGE, schema=self.org_schema)
            if not any(col["name"] == "VolumeExact" for col in stage_columns):
                conn.execute(text(
                    f"ALTER TABLE {self.org_q}.{quote_identifier(ORG_RAW_STAGE)} "
                    "ADD VolumeExact BIGINT UNSIGNED"
                ))
            conn.execute(
                text(
                    f"""
                    CREATE TABLE IF NOT EXISTS
                    {self.org_q}.{quote_identifier(ORG_PROGRESS)} (
                        `Key` VARCHAR(255) NOT NULL PRIMARY KEY,
                        `LastModified` VARCHAR(64) NOT NULL,
                        `RowsLoaded` BIGINT NOT NULL,
                        `CompletedAt` DATETIME NOT NULL
                    ) ENGINE=InnoDB
                    """
                )
            )

    def _completed_files(self) -> dict[str, str]:
        if not self._table_exists(self.org_engine, self.org_schema, ORG_PROGRESS):
            return {}
        with self.org_engine.connect() as conn:
            rows = conn.execute(
                text(
                    f"SELECT `Key`, `LastModified` FROM "
                    f"{self.org_q}.{quote_identifier(ORG_PROGRESS)}"
                )
            ).all()
        return {str(key): str(last_modified) for key, last_modified in rows}

    def _download_bulk_file(self, key: str) -> bytes:
        payload = self._request("/bulk/get", params={"key": key}).json()
        download_url = payload.get("url")
        if not download_url:
            raise RuntimeError(f"No download URL returned for bulk key {key!r}")
        # The signed download URL does not require the J-Quants API header.
        response = requests.get(download_url, timeout=(15, 240))
        response.raise_for_status()
        return response.content

    def _price_insert_sql(self) -> Any:
        return text(
            f"""
            INSERT INTO {self.org_q}.{quote_identifier(ORG_RAW_STAGE)} (
                `Date`, `Code`, `Open`, `High`, `Low`, `Close`,
                `UpperLimit`, `LowerLimit`, `Volume`, `VolumeExact`, `Turnover`,
                `AdjustmentFactor`, `AdjustmentOpen`, `AdjustmentHigh`,
                `AdjustmentLow`, `AdjustmentClose`, `AdjustmentVolume`
            ) VALUES (
                :Date, :Code, :Open, :High, :Low, :Close,
                :UpperLimit, :LowerLimit, :Volume, :Volume, :Turnover,
                :AdjustmentFactor, NULL, NULL, NULL, NULL, NULL
            )
            ON DUPLICATE KEY UPDATE
                `Open` = VALUES(`Open`),
                `High` = VALUES(`High`),
                `Low` = VALUES(`Low`),
                `Close` = VALUES(`Close`),
                `UpperLimit` = VALUES(`UpperLimit`),
                `LowerLimit` = VALUES(`LowerLimit`),
                `Volume` = VALUES(`Volume`),
                `VolumeExact` = VALUES(`VolumeExact`),
                `Turnover` = VALUES(`Turnover`),
                `AdjustmentFactor` = VALUES(`AdjustmentFactor`)
            """
        )

    @staticmethod
    def _map_price_row(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "Date": row["Date"],
            "Code": row["Code"],
            "Open": blank_to_none(row.get("O")),
            "High": blank_to_none(row.get("H")),
            "Low": blank_to_none(row.get("L")),
            "Close": blank_to_none(row.get("C")),
            "UpperLimit": blank_to_none(row.get("UL")),
            "LowerLimit": blank_to_none(row.get("LL")),
            "Volume": blank_to_none(row.get("Vo")),
            "Turnover": blank_to_none(row.get("Va")),
            "AdjustmentFactor": blank_to_none(row.get("AdjFactor")) or "1",
        }

    def load_bulk_prices(self) -> None:
        bulk_files = self.list_bulk_price_files()
        completed = self._completed_files()
        insert_sql = self._price_insert_sql()
        start_iso = self.start_date.isoformat()

        self.logger.info(
            "Loading %s bulk price files from %s.", len(bulk_files), start_iso
        )
        for index, item in enumerate(bulk_files, start=1):
            key = str(item["Key"])
            last_modified = str(item.get("LastModified", ""))
            if completed.get(key) == last_modified:
                self.logger.info("[%s/%s] Already loaded: %s", index, len(bulk_files), key)
                continue

            compressed = self._download_bulk_file(key)
            rows_loaded = 0
            batch: list[dict[str, Any]] = []
            with self.org_engine.begin() as conn:
                with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as gz_file:
                    with io.TextIOWrapper(gz_file, encoding="utf-8-sig", newline="") as stream:
                        for row in csv.DictReader(stream):
                            if row["Date"] < start_iso:
                                continue
                            batch.append(self._map_price_row(row))
                            if len(batch) >= 5_000:
                                conn.execute(insert_sql, batch)
                                rows_loaded += len(batch)
                                batch.clear()
                        if batch:
                            conn.execute(insert_sql, batch)
                            rows_loaded += len(batch)

                conn.execute(
                    text(
                        f"""
                        INSERT INTO {self.org_q}.{quote_identifier(ORG_PROGRESS)}
                            (`Key`, `LastModified`, `RowsLoaded`, `CompletedAt`)
                        VALUES (:key, :last_modified, :rows_loaded, NOW())
                        ON DUPLICATE KEY UPDATE
                            `LastModified` = VALUES(`LastModified`),
                            `RowsLoaded` = VALUES(`RowsLoaded`),
                            `CompletedAt` = VALUES(`CompletedAt`)
                        """
                    ),
                    {
                        "key": key,
                        "last_modified": last_modified,
                        "rows_loaded": rows_loaded,
                    },
                )
            self.logger.info(
                "[%s/%s] Loaded %s rows: %s",
                index,
                len(bulk_files),
                f"{rows_loaded:,}",
                key,
            )

        with self.org_engine.connect() as conn:
            stats = conn.execute(
                text(
                    f"""
                    SELECT MIN(`Date`) AS min_date, MAX(`Date`) AS max_date,
                           COUNT(*) AS rows_count,
                           COUNT(DISTINCT `Date`) AS dates_count
                    FROM {self.org_q}.{quote_identifier(ORG_RAW_STAGE)}
                    """
                )
            ).mappings().one()
        if stats["min_date"] != self.start_date:
            raise RuntimeError(
                f"Unexpected first staged price date: {stats['min_date']} "
                f"(expected {self.start_date})"
            )
        self.end_date = stats["max_date"]
        self.expected_price_rows = int(stats["rows_count"])
        self.logger.info("Raw price staging statistics: %s", dict(stats))

    def load_exact_adjustment_factors(self) -> None:
        factor_q = quote_identifier(ORG_FACTOR_STAGE)
        if self._table_exists(self.org_engine, self.org_schema, ORG_FACTOR_STAGE):
            with self.org_engine.connect() as conn:
                existing_count = conn.execute(
                    text(f"SELECT COUNT(*) FROM {self.org_q}.{factor_q}")
                ).scalar_one()
            columns = inspect(self.org_engine).get_columns(ORG_FACTOR_STAGE, schema=self.org_schema)
            with self.org_engine.connect() as conn:
                expected = conn.execute(text(
                    f"SELECT COUNT(*) FROM {self.org_q}.{quote_identifier(ORG_RAW_STAGE)} "
                    "WHERE AdjustmentFactor <> 1"
                )).scalar_one()
            if existing_count == expected and any(col["name"] == "ExRT" for col in columns):
                self.logger.info(
                    "Reusing %s exact adjustment factors from staging.",
                    f"{existing_count:,}",
                )
                return

        with self.org_engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {self.org_q}.{factor_q}"))
            conn.execute(
                text(
                    f"""
                    CREATE TABLE {self.org_q}.{factor_q} (
                        `Date` DATE NOT NULL,
                        `Code` VARCHAR(10) NOT NULL,
                        `AdjustmentFactor` DECIMAL(40, 20) NOT NULL,
                        `ExRT` CHAR(1) NOT NULL,
                        PRIMARY KEY (`Date`, `Code`),
                        INDEX `idx_factor_code_date` (`Code`, `Date`)
                    ) ENGINE=InnoDB
                    """
                )
            )

        insert_sql = text(
            f"""
            INSERT INTO {self.org_q}.{factor_q}
                (`Date`, `Code`, `AdjustmentFactor`, `ExRT`)
            VALUES (:Date, :Code, :AdjustmentFactor, :ExRT)
            ON DUPLICATE KEY UPDATE
                `ExRT` = VALUES(`ExRT`),
                `AdjustmentFactor` = VALUES(`AdjustmentFactor`)
            """
        )
        bulk_files = self.list_bulk_price_files()
        start_iso = self.start_date.isoformat()
        factors_loaded = 0
        self.logger.info(
            "Loading exact adjustment factors from %s bulk files.",
            len(bulk_files),
        )
        for index, item in enumerate(bulk_files, start=1):
            compressed = self._download_bulk_file(str(item["Key"]))
            factors: list[dict[str, Any]] = []
            with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as gz_file:
                with io.TextIOWrapper(
                    gz_file, encoding="utf-8-sig", newline=""
                ) as stream:
                    for row in csv.DictReader(stream):
                        if row["Date"] < start_iso:
                            continue
                        factor_value = row.get("AdjFactor") or "1"
                        if Decimal(factor_value) == Decimal(1):
                            continue
                        if row.get("ExRT") not in ("1", "2", "3"):
                            raise ValueError(f"Unknown ExRT for {row['Code']} on {row['Date']}")
                        factors.append(
                            {
                                "Date": row["Date"],
                                "Code": row["Code"],
                                "AdjustmentFactor": Decimal(factor_value),
                                "ExRT": row["ExRT"],
                            }
                        )
            if factors:
                with self.org_engine.begin() as conn:
                    conn.execute(insert_sql, factors)
                factors_loaded += len(factors)
            if index % 20 == 0 or index == len(bulk_files):
                self.logger.info(
                    "Scanned %s/%s bulk files for exact factors "
                    "(%s event rows).",
                    index,
                    len(bulk_files),
                    f"{factors_loaded:,}",
                )

        with self.org_engine.connect() as conn:
            staged_count = conn.execute(
                text(f"SELECT COUNT(*) FROM {self.org_q}.{factor_q}")
            ).scalar_one()
        if staged_count != factors_loaded:
            raise RuntimeError(
                "Exact adjustment-factor staging count mismatch: "
                f"{staged_count} != {factors_loaded}"
            )

    def build_adjusted_prices(self) -> None:
        if self.end_date is None:
            raise RuntimeError("Price staging statistics have not been collected.")

        adjusted_q = quote_identifier(ORG_ADJUSTED_STAGE)
        raw_q = quote_identifier(ORG_RAW_STAGE)
        factor_q = quote_identifier(ORG_FACTOR_STAGE)
        self.logger.info(
            "Building consistently adjusted price history through %s.", self.end_date
        )
        with self.org_engine.begin() as conn:
            conn.execute(
                text(f"DROP TABLE IF EXISTS {self.org_q}.{adjusted_q}")
            )
            conn.execute(
                text(
                    f"CREATE TABLE {self.org_q}.{adjusted_q} "
                    f"LIKE {self.org_q}.`daily_prices`"
                )
            )
            columns = inspect(conn).get_columns(ORG_ADJUSTED_STAGE, schema=self.org_schema)
            if not any(col["name"] == "VolumeExact" for col in columns):
                conn.execute(text(f"ALTER TABLE {self.org_q}.{adjusted_q} ADD VolumeExact BIGINT UNSIGNED"))
            if not any(col["name"] == "ExRT" for col in columns):
                conn.execute(text(f"ALTER TABLE {self.org_q}.{adjusted_q} ADD ExRT CHAR(1)"))
            conn.execute(
                text(
                    f"""
                    ALTER TABLE {self.org_q}.{adjusted_q}
                    MODIFY `AdjustmentFactor` DOUBLE NULL
                        COMMENT '調整係数',
                    MODIFY `AdjustmentOpen` DOUBLE NULL
                        COMMENT '調整後始値',
                    MODIFY `AdjustmentHigh` DOUBLE NULL
                        COMMENT '調整後高値',
                    MODIFY `AdjustmentLow` DOUBLE NULL
                        COMMENT '調整後安値',
                    MODIFY `AdjustmentClose` DOUBLE NULL
                        COMMENT '調整後終値',
                    MODIFY `AdjustmentVolume` DOUBLE NULL
                        COMMENT '調整後出来高',
                    ADD INDEX `idx_rebuild_code_date` (`Code`, `Date`)
                    """
                )
            )

        with self.org_engine.connect() as conn:
            months = [
                str(value)
                for value in conn.execute(
                    text(
                        f"""
                        SELECT DISTINCT DATE_FORMAT(`Date`, '%Y-%m')
                        FROM {self.org_q}.{raw_q}
                        ORDER BY 1
                        """
                    )
                ).scalars()
            ]

        copy_sql = text(
            f"""
            INSERT INTO {self.org_q}.{adjusted_q} (
                `Date`, `Code`, `Open`, `High`, `Low`, `Close`,
                `UpperLimit`, `LowerLimit`, `Volume`, `VolumeExact`, `Turnover`,
                `AdjustmentFactor`, `AdjustmentOpen`, `AdjustmentHigh`,
                `AdjustmentLow`, `AdjustmentClose`, `AdjustmentVolume`
            )
            SELECT
                `Date`, `Code`, `Open`, `High`, `Low`, `Close`,
                `UpperLimit`, `LowerLimit`, `Volume`, `VolumeExact`, `Turnover`,
                `AdjustmentFactor`,
                ROUND(CAST(`Open` AS DECIMAL(30, 10)), 1),
                ROUND(CAST(`High` AS DECIMAL(30, 10)), 1),
                ROUND(CAST(`Low` AS DECIMAL(30, 10)), 1),
                ROUND(CAST(`Close` AS DECIMAL(30, 10)), 1),
                ROUND(CAST(COALESCE(`VolumeExact`, `Volume`) AS DECIMAL(30, 10)), 0)
            FROM {self.org_q}.{raw_q}
            WHERE `Date` >= :month_start
              AND `Date` < :next_month
            """
        )
        for index, year_month in enumerate(months, start=1):
            month_start = datetime.strptime(f"{year_month}-01", "%Y-%m-%d").date()
            if month_start.month == 12:
                next_month = date(month_start.year + 1, 1, 1)
            else:
                next_month = date(month_start.year, month_start.month + 1, 1)
            with self.org_engine.begin() as conn:
                result = conn.execute(
                    copy_sql,
                    {"month_start": month_start, "next_month": next_month},
                )
            self.logger.info(
                "[%s/%s] Copied %s raw rows into adjusted staging: %s",
                index,
                len(months),
                f"{result.rowcount:,}",
                year_month,
            )

        with self.org_engine.connect() as conn:
            event_rows = conn.execute(
                text(
                    f"""
                    SELECT `Code`, `Date`, `AdjustmentFactor`, `ExRT`
                    FROM {self.org_q}.{factor_q}
                    ORDER BY `Code`, `Date`
                    """
                )
            ).all()

        events_by_code: dict[str, list[tuple[date, Fraction, str]]] = defaultdict(list)
        for code, event_date, adjustment_factor, kind in event_rows:
            events_by_code[str(code)].append(
                (
                    event_date,
                    Fraction(Decimal(adjustment_factor)).limit_denominator(1_000_000),
                    kind,
                )
            )

        update_sql = text(
            f"""
            UPDATE {self.org_q}.{adjusted_q}
            SET
                `AdjustmentOpen` = ROUND(
                    CAST(`Open` AS DECIMAL(30, 10))
                    * CAST(:multiplier_numerator AS DECIMAL(30, 0))
                    / CAST(:multiplier_denominator AS DECIMAL(30, 0)),
                    1
                ),
                `AdjustmentHigh` = ROUND(
                    CAST(`High` AS DECIMAL(30, 10))
                    * CAST(:multiplier_numerator AS DECIMAL(30, 0))
                    / CAST(:multiplier_denominator AS DECIMAL(30, 0)),
                    1
                ),
                `AdjustmentLow` = ROUND(
                    CAST(`Low` AS DECIMAL(30, 10))
                    * CAST(:multiplier_numerator AS DECIMAL(30, 0))
                    / CAST(:multiplier_denominator AS DECIMAL(30, 0)),
                    1
                ),
                `AdjustmentClose` = ROUND(
                    CAST(`Close` AS DECIMAL(30, 10))
                    * CAST(:multiplier_numerator AS DECIMAL(30, 0))
                    / CAST(:multiplier_denominator AS DECIMAL(30, 0)),
                    1
                ),
                `AdjustmentVolume` = ROUND(
                    CAST(COALESCE(`VolumeExact`, `Volume`) AS DECIMAL(30, 10))
                    * CAST(:volume_denominator AS DECIMAL(30, 0))
                    / NULLIF(
                        CAST(:volume_numerator AS DECIMAL(30, 0)), 0
                    ),
                    1
                )
            WHERE `Code` = :code
              AND `Date` >= :interval_start
              AND `Date` < :interval_end
            """
        )
        codes = sorted(events_by_code)
        intervals_updated = 0
        rows_updated = 0
        for batch_start in range(0, len(codes), 100):
            code_batch = codes[batch_start : batch_start + 100]
            with self.org_engine.begin() as conn:
                for code in code_batch:
                    events = events_by_code[code]
                    multiplier = Fraction(1)
                    volume_factor = Fraction(1)
                    for _, factor, kind in events:
                        multiplier *= factor
                        if kind != "3":
                            volume_factor *= factor
                    interval_start = self.start_date
                    for event_date, factor, kind in events:
                        if interval_start < event_date and (multiplier != 1 or volume_factor != 1):
                            result = conn.execute(
                                update_sql,
                                {
                                    "multiplier_numerator": multiplier.numerator,
                                    "multiplier_denominator": multiplier.denominator,
                                    "volume_numerator": volume_factor.numerator,
                                    "volume_denominator": volume_factor.denominator,
                                    "code": code,
                                    "interval_start": interval_start,
                                    "interval_end": event_date,
                                },
                            )
                            intervals_updated += 1
                            rows_updated += result.rowcount
                        interval_start = event_date
                        multiplier /= factor
                        if kind != "3":
                            volume_factor /= factor
            self.logger.info(
                "Adjusted event intervals for %s/%s codes "
                "(%s intervals, %s rows so far).",
                min(batch_start + len(code_batch), len(codes)),
                len(codes),
                f"{intervals_updated:,}",
                f"{rows_updated:,}",
            )

        with self.org_engine.begin() as conn:
            conn.execute(
                text(
                    f"""
                    UPDATE {self.org_q}.{adjusted_q} prices
                    INNER JOIN {self.org_q}.{factor_q} factors
                        ON factors.`Date` = prices.`Date`
                       AND factors.`Code` = prices.`Code`
                    SET prices.`AdjustmentFactor`
                        = factors.`AdjustmentFactor`, prices.`ExRT` = factors.`ExRT`
                    """
                )
            )
            conn.execute(
                text(
                    f"""
                    ALTER TABLE {self.org_q}.{adjusted_q}
                    DROP INDEX `idx_rebuild_code_date`
                    """
                )
            )

    def _price_stats(self, table: str) -> dict[str, Any]:
        with self.org_engine.connect() as conn:
            return dict(
                conn.execute(
                    text(
                        f"""
                        SELECT MIN(`Date`) AS min_date, MAX(`Date`) AS max_date,
                               COUNT(*) AS rows_count,
                               COUNT(DISTINCT `Date`) AS dates_count,
                               SUM(`AdjustmentClose` IS NULL) AS null_adj_close,
                               SUM(`Close` IS NULL) AS null_close
                        FROM {self.org_q}.{quote_identifier(table)}
                        """
                    )
                ).mappings().one()
            )

    def _validate_adjusted_prices_against_api(self, dates: list[date]) -> None:
        adjusted_q = quote_identifier(ORG_ADJUSTED_STAGE)
        for target_date in dates:
            api_rows = self._api_data(
                "/equities/bars/daily",
                params={"date": target_date.strftime("%Y%m%d")},
            )
            with self.org_engine.connect() as conn:
                db_rows = conn.execute(
                    text(
                        f"""
                        SELECT `Code`, `AdjustmentClose`
                        FROM {self.org_q}.{adjusted_q}
                        WHERE `Date` = :target_date
                        """
                    ),
                    {"target_date": target_date},
                ).all()
            db_by_code = {str(code): adj_close for code, adj_close in db_rows}
            mismatches: list[tuple[str, Any, Any]] = []
            for row in api_rows:
                code = str(row["Code"])
                api_value = row.get("AdjC")
                db_value = db_by_code.get(code)
                if api_value is None and db_value is None:
                    continue
                if api_value is None or db_value is None:
                    mismatches.append((code, api_value, db_value))
                    continue
                if not math.isclose(
                    float(api_value), float(db_value), rel_tol=0, abs_tol=1e-7
                ):
                    mismatches.append((code, api_value, db_value))
            if mismatches:
                raise RuntimeError(
                    f"AdjustmentClose validation failed for {target_date}: "
                    f"{len(mismatches)} mismatch(es), sample={mismatches[:5]}"
                )
            self.logger.info(
                "AdjustmentClose matches the API for %s (%s rows).",
                target_date,
                len(api_rows),
            )

    def validate_adjusted_prices(self) -> None:
        if self.end_date is None:
            raise RuntimeError("Price staging statistics have not been collected.")
        stats = self._price_stats(ORG_ADJUSTED_STAGE)
        if int(stats["rows_count"]) != self.expected_price_rows:
            raise RuntimeError(
                "Adjusted price row count differs from raw staging: "
                f"{stats['rows_count']} != {self.expected_price_rows}"
            )
        if stats["min_date"] != self.start_date or stats["max_date"] != self.end_date:
            raise RuntimeError(f"Unexpected adjusted price date range: {stats}")
        if int(stats["null_adj_close"]) != int(stats["null_close"]):
            raise RuntimeError(
                "AdjustmentClose null count differs from raw Close null count: "
                f"{stats}"
            )

        with self.org_engine.connect() as conn:
            missing_master_dates = conn.execute(
                text(
                    f"""
                    SELECT COUNT(*)
                    FROM (
                        SELECT DISTINCT prices.`Date`
                        FROM {self.org_q}.{quote_identifier(ORG_ADJUSTED_STAGE)} prices
                        LEFT JOIN (
                            SELECT DISTINCT `Date`
                            FROM {self.org_q}.`listed_info`
                        ) listed_dates
                            ON listed_dates.`Date` = prices.`Date`
                        WHERE listed_dates.`Date` IS NULL
                    ) missing
                    """
                )
            ).scalar_one()
        if missing_master_dates:
            raise RuntimeError(
                f"listed_info is missing {missing_master_dates} staged price date(s)."
            )

        with self.org_engine.connect() as conn:
            first_comparable_date = conn.execute(
                text(
                    f"""
                    SELECT MIN(`Date`)
                    FROM {self.org_q}.{quote_identifier(ORG_ADJUSTED_STAGE)}
                    WHERE `Date` > :start_date
                    """
                ),
                {"start_date": self.start_date},
            ).scalar_one()

        validation_dates = [
            first_comparable_date,
            date(2017, 9, 27),
            date(2018, 9, 26),
            date(2026, 6, 29),
            self.end_date,
        ]
        validation_dates = sorted(
            {
                value
                for value in validation_dates
                if self.start_date <= value <= self.end_date
            }
        )
        self._validate_adjusted_prices_against_api(validation_dates)
        self.logger.info("Adjusted price staging validation passed: %s", stats)

    def build_sector_returns(self) -> None:
        sector_q = quote_identifier(JPS_SECTOR_STAGE)
        adjusted_q = quote_identifier(ORG_ADJUSTED_STAGE)
        self.logger.info("Calculating sector returns for the complete staged period.")
        with self.jps_engine.begin() as conn:
            conn.execute(
                text(f"DROP TABLE IF EXISTS {self.jps_q}.{sector_q}")
            )
            conn.execute(
                text(
                    f"CREATE TABLE {self.jps_q}.{sector_q} "
                    f"LIKE {self.jps_q}.`sector_return`"
                )
            )
            conn.execute(
                text(
                    f"""
                    INSERT INTO {self.jps_q}.{sector_q}
                        (`sector33_code`, `date`, `sector_return`)
                    SELECT
                        stock_returns.`sector33_code`,
                        stock_returns.`date`,
                        AVG(stock_returns.`stock_return`) AS sector_return
                    FROM (
                        SELECT
                            listed.`Sector33Code` AS sector33_code,
                            current_price.`Date` AS date,
                            (
                                current_price.`AdjustmentClose`
                                / previous_price.`AdjustmentClose`
                            ) - 1 AS stock_return
                        FROM (
                            SELECT
                                market_date,
                                LAG(market_date) OVER (
                                    ORDER BY market_date
                                ) AS previous_market_date
                            FROM (
                                SELECT DISTINCT `Date` AS market_date
                                FROM {self.org_q}.{adjusted_q}
                            ) distinct_dates
                        ) trading_dates
                        INNER JOIN {self.org_q}.{adjusted_q} current_price
                            ON current_price.`Date` = trading_dates.market_date
                        INNER JOIN {self.org_q}.{adjusted_q} previous_price
                            ON previous_price.`Date`
                                = trading_dates.previous_market_date
                           AND previous_price.`Code` = current_price.`Code`
                        INNER JOIN {self.org_q}.`listed_info` listed
                            ON listed.`Date` = current_price.`Date`
                           AND listed.`Code` = current_price.`Code`
                        WHERE current_price.`Code` LIKE '%%0'
                          AND current_price.`AdjustmentClose` IS NOT NULL
                          AND previous_price.`AdjustmentClose` IS NOT NULL
                          AND previous_price.`AdjustmentClose` <> 0
                          AND listed.`Sector33Code` IS NOT NULL
                          AND listed.`Sector33Code` <> ''
                    ) stock_returns
                    GROUP BY stock_returns.`date`, stock_returns.`sector33_code`
                    """
                )
            )

    def sector_stats(self, table: str) -> dict[str, Any]:
        with self.jps_engine.connect() as conn:
            return dict(
                conn.execute(
                    text(
                        f"""
                        SELECT MIN(`date`) AS min_date, MAX(`date`) AS max_date,
                               COUNT(*) AS rows_count,
                               COUNT(DISTINCT `date`) AS dates_count,
                               MAX(ABS(`sector_return`)) AS max_abs_return,
                               SUM(ABS(`sector_return`) > 0.10) AS over_10pct,
                               SUM(ABS(`sector_return`) > 0.20) AS over_20pct,
                               SUM(ABS(`sector_return`) > 0.50) AS over_50pct
                        FROM {self.jps_q}.{quote_identifier(table)}
                        """
                    )
                ).mappings().one()
            )

    def validate_sector_returns(self) -> None:
        stats = self.sector_stats(JPS_SECTOR_STAGE)
        if int(stats["rows_count"]) < 70_000:
            raise RuntimeError(f"Unexpectedly few sector-return rows: {stats}")
        if stats["max_date"] != self.end_date:
            raise RuntimeError(f"Unexpected last sector-return date: {stats}")
        if float(stats["max_abs_return"]) > 0.50:
            raise RuntimeError(f"Implausible adjusted sector return remains: {stats}")

        expected_examples = (
            (date(2016, 9, 28), "1050"),
            (date(2017, 9, 27), "5050"),
            (date(2018, 9, 26), "5150"),
            (date(2026, 6, 29), "1050"),
        )
        with self.jps_engine.connect() as conn:
            example_values: list[dict[str, Any]] = []
            for target_date, sector_code in expected_examples:
                if not (self.start_date <= target_date <= self.end_date):
                    continue
                row = conn.execute(
                    text(
                        f"""
                        SELECT `date`, `sector33_code`, `sector_return`
                        FROM {self.jps_q}.{quote_identifier(JPS_SECTOR_STAGE)}
                        WHERE `date` = :target_date
                          AND `sector33_code` = :sector_code
                        """
                    ),
                    {
                        "target_date": target_date,
                        "sector_code": sector_code,
                    },
                ).mappings().one_or_none()
                if row is None:
                    raise RuntimeError(
                        f"Missing validation sector return: "
                        f"{target_date} / {sector_code}"
                    )
                example = dict(row)
                example_values.append(example)
                if abs(float(example["sector_return"])) > 0.10:
                    raise RuntimeError(
                        f"Known corporate-action anomaly remains: {example}"
                    )

        self.expected_sector_rows = int(stats["rows_count"])
        self.logger.info("Sector-return staging statistics: %s", stats)
        self.logger.info("Known anomaly dates after rebuild: %s", example_values)

    def _validate_live_after_swap(self) -> None:
        price_stats = self._price_stats("daily_prices")
        sector_stats = self.sector_stats("sector_return")
        if int(price_stats["rows_count"]) != self.expected_price_rows:
            raise RuntimeError(f"Live daily_prices validation failed: {price_stats}")
        if int(sector_stats["rows_count"]) != self.expected_sector_rows:
            raise RuntimeError(f"Live sector_return validation failed: {sector_stats}")
        if (
            price_stats["min_date"] != self.start_date
            or price_stats["max_date"] != self.end_date
            or sector_stats["max_date"] != self.end_date
        ):
            raise RuntimeError(
                f"Live date-range validation failed: {price_stats}, {sector_stats}"
            )

    def swap_and_cleanup(self) -> None:
        self._assert_no_backup_tables()
        self.logger.info("Atomically swapping validated staging tables into production.")
        rename_sql = text(
            f"""
            RENAME TABLE
                {self.org_q}.`daily_prices`
                    TO {self.org_q}.{quote_identifier(ORG_BACKUP)},
                {self.org_q}.{quote_identifier(ORG_ADJUSTED_STAGE)}
                    TO {self.org_q}.`daily_prices`,
                {self.jps_q}.`sector_return`
                    TO {self.jps_q}.{quote_identifier(JPS_BACKUP)},
                {self.jps_q}.{quote_identifier(JPS_SECTOR_STAGE)}
                    TO {self.jps_q}.`sector_return`
            """
        )
        with self.org_engine.begin() as conn:
            conn.execute(rename_sql)

        try:
            self._validate_live_after_swap()
        except Exception:
            self.logger.exception("Post-swap validation failed; restoring prior tables.")
            with self.org_engine.begin() as conn:
                conn.execute(
                    text(
                        f"""
                        RENAME TABLE
                            {self.org_q}.`daily_prices`
                                TO {self.org_q}.{quote_identifier(ORG_ADJUSTED_STAGE)},
                            {self.org_q}.{quote_identifier(ORG_BACKUP)}
                                TO {self.org_q}.`daily_prices`,
                            {self.jps_q}.`sector_return`
                                TO {self.jps_q}.{quote_identifier(JPS_SECTOR_STAGE)},
                            {self.jps_q}.{quote_identifier(JPS_BACKUP)}
                                TO {self.jps_q}.`sector_return`
                        """
                    )
                )
            raise

        self.logger.info("Production validation passed; removing temporary tables.")
        with self.org_engine.begin() as conn:
            conn.execute(
                text(
                    f"""
                    DROP TABLE
                        {self.org_q}.{quote_identifier(ORG_BACKUP)},
                        {self.org_q}.{quote_identifier(ORG_RAW_STAGE)},
                        {self.org_q}.{quote_identifier(ORG_FACTOR_STAGE)},
                        {self.org_q}.{quote_identifier(ORG_PROGRESS)}
                    """
                )
            )
        with self.jps_engine.begin() as conn:
            conn.execute(
                text(
                    f"DROP TABLE {self.jps_q}.{quote_identifier(JPS_BACKUP)}"
                )
            )

    def run(self) -> None:
        self.acquire_lock()
        try:
            self.prepare_staging()
            self.load_bulk_prices()
            self.load_exact_adjustment_factors()
            self.build_adjusted_prices()
            self.validate_adjusted_prices()
            self.build_sector_returns()
            self.validate_sector_returns()
            if self.swap:
                self.swap_and_cleanup()
                self.logger.info("Sector-return rebuild completed successfully.")
            else:
                self.logger.info(
                    "Staging rebuild completed. Production was not changed "
                    "because --swap was not specified."
                )
        finally:
            self.release_lock()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rebuild adjusted daily prices and JPS sector returns safely."
    )
    parser.add_argument(
        "--start-date",
        type=parse_iso_date,
        required=True,
        help="First API-covered price date in YYYY-MM-DD format.",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="Discard any prior staging progress and rebuild from scratch.",
    )
    parser.add_argument(
        "--swap",
        action="store_true",
        help="Atomically replace production tables after all validations pass.",
    )
    return parser.parse_args()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
    required_environment = (
        "JQ_API_KEY",
        "DB_CONNECTION_ORG",
        "DB_CONNECTION_JPS",
    )
    missing = [name for name in required_environment if not os.getenv(name)]
    if missing:
        raise RuntimeError(
            "Missing required environment variable(s): " + ", ".join(missing)
        )

    rebuilder = SectorReturnRebuilder(
        api_key=os.environ["JQ_API_KEY"],
        org_connection=os.environ["DB_CONNECTION_ORG"],
        jps_connection=os.environ["DB_CONNECTION_JPS"],
        start_date=args.start_date,
        restart=args.restart,
        swap=args.swap,
    )
    try:
        rebuilder.run()
    finally:
        rebuilder.close()
    return 0


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(main())
