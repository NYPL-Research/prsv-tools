import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Iterable, Tuple

CATEGORY_FOLDERS = ("Film", "Audio", "Data", "Video")


class ValidationDB:

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS validations (
                    id TEXT PRIMARY KEY,
                    batch TEXT,
                    source_path TEXT,
                    validation_date TEXT,
                    result TEXT,
                    fail_reason TEXT,
                    log_name TEXT,
                    type TEXT
                )
                """
            )
            try:
                cursor.execute("ALTER TABLE validations ADD COLUMN type TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists

    def get_valid_ids(self) -> set[str]:
        """Returns the package IDs marked 'valid' in the database."""
        try:
            with self._connect() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT id FROM validations WHERE result = 'valid'")
                return {row[0] for row in cursor.fetchall()}
        except Exception as e:
            logging.error(f"Error querying database for previously valid packages: {e}")
            return set()

    @staticmethod
    def infer_batch_name(source_path: str | Path) -> str:
        path = Path(source_path)
        if any(cat in path.parent.name for cat in CATEGORY_FOLDERS):
            return f"{path.parent.parent.name}_{path.parent.name}"
        return path.parent.name

    def record_results(
        self,
        entries: Iterable[Tuple[str, str, str, str]],
        log_name: str,
        pkg_type: str,
        run_time: str = None,
    ) -> None:
        """
        Batch-upserts validation rows.
        Each item in `entries` is a tuple of: (pkg_id, source_path, result_str, fail_reason).
        """
        timestamp = run_time or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rows_to_write = [
            (
                pkg_id,
                self.infer_batch_name(source_path),
                str(source_path),
                timestamp,
                result_str,
                reason,
                log_name,
                pkg_type,
            )
            for pkg_id, source_path, result_str, reason in entries
        ]

        if not rows_to_write:
            return

        try:
            logging.info(f"Updating database @ {self.db_path}")
            with self._connect() as conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO validations
                        (id, batch, source_path, validation_date, result, fail_reason, log_name, type)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_write,
                )
        except Exception as e:
            logging.error(f"Failed to update database: {e}")