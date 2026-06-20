from pathlib import Path
import shutil
import time
import logging
import yaml
import sqlite3
import os
import sys
import msvcrt
from datetime import datetime

BASE_DIR = Path(__file__).parent


# =========================
# config
# =========================

def load_config():
    with open(BASE_DIR / "config.yaml", "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


config = load_config()

SOURCE_DIR = Path(config["source_dir"])
DEST_DIR = Path(config["dest_dir"])

DAILY_LIMIT_BYTES = int(float(config["daily_limit_gb"]) * 1000**3)

BANDWIDTH_LIMIT_BPS = int(
    float(config.get("bandwidth_limit_mb_per_sec", 0)) * 1000**2
)

MIN_FREE_SPACE_BYTES = int(
    float(config.get("min_free_space_gb", 0)) * 1000**3
)

MIN_AGE_SECONDS = int(
    config.get("min_age_minutes", 30)
) * 60

DELETE_SOURCE = bool(
    config.get("delete_source", True)
)

SIDECAR_SUFFIXES = config.get(
    "sidecar_suffixes",
    [".err", ".program.txt"]
)

SELECTION_MODE = config.get(
    "selection_mode",
    "fit"
)

COPY_MAX_RETRIES = int(
    config.get("copy_max_retries", 5)
)

COPY_RETRY_WAIT_SECONDS = int(
    config.get("copy_retry_wait_seconds", 10)
)

LOG_DIR = BASE_DIR / config.get("log_dir", "logs")
LOG_DIR.mkdir(exist_ok=True)

DB_PATH = BASE_DIR / config.get("db_path", "mover.db")


# =========================
# logging
# =========================

logging.basicConfig(
    filename=str(LOG_DIR / "mover.log"),
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

console = logging.StreamHandler()
console.setLevel(logging.INFO)
logging.getLogger().addHandler(console)


# =========================
# single instance lock
# =========================

class SingleInstanceLock:
    def __init__(self):
        self.lock_file = None

    def __enter__(self):
        lock_path = BASE_DIR / ".mover.lock"

        self.lock_file = open(lock_path, "w")

        try:
            msvcrt.locking(
                self.lock_file.fileno(),
                msvcrt.LK_NBLCK,
                1
            )

        except OSError:
            logging.error("another mover.py is already running")
            sys.exit(1)

        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.lock_file.seek(0)

            msvcrt.locking(
                self.lock_file.fileno(),
                msvcrt.LK_UNLCK,
                1
            )

        except Exception:
            pass

        try:
            self.lock_file.close()
        except Exception:
            pass


# =========================
# database
# =========================

def init_db():
    conn = sqlite3.connect(DB_PATH)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS transfer_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_path TEXT NOT NULL,
            dest_path TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            mtime REAL NOT NULL,
            status TEXT NOT NULL,
            transferred_at TEXT NOT NULL,
            error TEXT
        )
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_history_source
        ON transfer_history(source_path, size_bytes, mtime, status)
    """)

    conn.commit()

    return conn


def already_transferred(conn, path: Path) -> bool:
    stat = path.stat()

    row = conn.execute("""
        SELECT 1
        FROM transfer_history
        WHERE source_path = ?
          AND size_bytes = ?
          AND mtime = ?
          AND status = 'success'
        LIMIT 1
    """, (
        str(path),
        stat.st_size,
        stat.st_mtime
    )).fetchone()

    return row is not None


def record_history(
    conn,
    src: Path,
    dst: Path,
    status: str,
    error=None
):
    stat = src.stat() if src.exists() else None

    conn.execute("""
        INSERT INTO transfer_history (
            source_path,
            dest_path,
            size_bytes,
            mtime,
            status,
            transferred_at,
            error
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        str(src),
        str(dst),
        stat.st_size if stat else 0,
        stat.st_mtime if stat else 0,
        status,
        datetime.now().isoformat(timespec="seconds"),
        error,
    ))

    conn.commit()


# =========================
# remote check
# =========================

def check_remote_available() -> bool:
    if not SOURCE_DIR.exists():
        logging.error(
            f"source dir not available: {SOURCE_DIR}"
        )
        return False

    try:
        next(SOURCE_DIR.iterdir(), None)
        return True

    except Exception as e:
        logging.error(
            f"source dir access failed: "
            f"{SOURCE_DIR} : {e}"
        )
        return False


# =========================
# file checks
# =========================

def is_stable_ts_file(path: Path) -> bool:
    if not path.is_file():
        return False

    if path.suffix.lower() != ".ts":
        return False

    age = time.time() - path.stat().st_mtime

    return age >= MIN_AGE_SECONDS


def get_related_files(ts_file: Path):
    files = [ts_file]

    for suffix in SIDECAR_SUFFIXES:
        sidecar = Path(str(ts_file) + suffix)

        if sidecar.exists() and sidecar.is_file():
            files.append(sidecar)

    return files


def group_total_size(files):
    return sum(f.stat().st_size for f in files)


def has_enough_free_space(required_bytes: int) -> bool:
    usage = shutil.disk_usage(DEST_DIR)

    free_after_copy = usage.free - required_bytes

    return free_after_copy >= MIN_FREE_SPACE_BYTES


# =========================
# selection algorithms
# =========================

def select_groups_oldest(groups, limit_bytes):
    selected = []
    total = 0

    groups = sorted(
        groups,
        key=lambda g: g["ts_file"].stat().st_mtime
    )

    for group in groups:
        size = group["total_size"]

        if total + size <= limit_bytes:
            selected.append(group)
            total += size

    return selected


def select_groups_near_limit(groups, limit_bytes):
    groups = sorted(
        groups,
        key=lambda g: g["total_size"],
        reverse=True
    )

    selected = []
    selected_size = 0

    for group in groups:
        size = group["total_size"]

        if selected_size + size <= limit_bytes:
            selected.append(group)
            selected_size += size

    improved = True

    while improved:
        improved = False

        remaining = limit_bytes - selected_size

        unselected = [
            g for g in groups
            if g not in selected
        ]

        candidates = [
            g for g in unselected
            if g["total_size"] <= remaining
        ]

        if candidates:
            best = max(
                candidates,
                key=lambda g: g["total_size"]
            )

            selected.append(best)
            selected_size += best["total_size"]

            improved = True

    return selected


# =========================
# copy
# =========================

def copy_with_limit(src: Path, dst: Path):
    dst.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temp_dst = dst.with_name(
        dst.name + ".partial"
    )

    if temp_dst.exists():
        temp_dst.unlink()

    chunk_size = 1024 * 1024

    logging.info(
        f"COPY START: {src} -> {dst}"
    )

    for attempt in range(
        1,
        COPY_MAX_RETRIES + 1
    ):
        try:
            copied = 0

            start_time = time.monotonic()

            with open(
                src,
                "rb",
                buffering=0
            ) as rf, open(
                temp_dst,
                "wb",
                buffering=0
            ) as wf:

                while True:
                    chunk = rf.read(chunk_size)

                    if not chunk:
                        break

                    wf.write(chunk)

                    copied += len(chunk)

                    if BANDWIDTH_LIMIT_BPS > 0:
                        expected_elapsed = (
                            copied / BANDWIDTH_LIMIT_BPS
                        )

                        actual_elapsed = (
                            time.monotonic() - start_time
                        )

                        if expected_elapsed > actual_elapsed:
                            time.sleep(
                                expected_elapsed - actual_elapsed
                            )

                wf.flush()
                os.fsync(wf.fileno())

            src_size = src.stat().st_size
            dst_size = temp_dst.stat().st_size

            if src_size != dst_size:
                raise RuntimeError(
                    f"size mismatch: "
                    f"src={src_size}, "
                    f"dst={dst_size}"
                )

            temp_dst.replace(dst)

            logging.info(
                f"COPY DONE: {src} "
                f"({src_size / 1000**3:.2f} GB)"
            )

            return

        except Exception as e:
            logging.warning(
                f"COPY RETRY "
                f"{attempt}/{COPY_MAX_RETRIES}: "
                f"{src} : {e}"
            )

            try:
                temp_dst.unlink(missing_ok=True)
            except Exception:
                pass

            if attempt >= COPY_MAX_RETRIES:
                raise

            time.sleep(
                COPY_RETRY_WAIT_SECONDS
            )


# =========================
# move
# =========================

def move_one_file(
    conn,
    src: Path,
    dst: Path
):
    if already_transferred(conn, src):
        logging.info(
            f"already transferred, skip: {src}"
        )
        return

    if dst.exists():
        logging.warning(
            f"destination already exists, skip: {dst}"
        )
        return

    try:
        copy_with_limit(src, dst)

        if DELETE_SOURCE:
            src.unlink()

        record_history(
            conn,
            src,
            dst,
            "success"
        )

    except Exception as e:
        logging.exception(
            f"failed: {src}"
        )

        record_history(
            conn,
            src,
            dst,
            "failed",
            str(e)
        )

        raise


# =========================
# main
# =========================

def main():

    with SingleInstanceLock():

        if not check_remote_available():
            logging.info(
                "remote server unavailable. "
                "skip transfer."
            )
            return

        conn = init_db()

        ts_files = [
            p for p in SOURCE_DIR.rglob("*")
            if is_stable_ts_file(p)
        ]

        logging.info(
            f"found ts files: {len(ts_files)}"
        )

        groups = []

        for ts_file in ts_files:

            related_files = get_related_files(
                ts_file
            )

            total_size = group_total_size(
                related_files
            )

            if total_size > DAILY_LIMIT_BYTES:
                logging.warning(
                    f"too large, skip candidate: "
                    f"{ts_file} "
                    f"size={total_size / 1000**3:.2f}GB"
                )
                continue

            groups.append({
                "ts_file": ts_file,
                "related_files": related_files,
                "total_size": total_size,
            })

        if SELECTION_MODE == "oldest":
            selected_groups = select_groups_oldest(
                groups,
                DAILY_LIMIT_BYTES
            )

        else:
            selected_groups = select_groups_near_limit(
                groups,
                DAILY_LIMIT_BYTES
            )

        selected_total = sum(
            g["total_size"]
            for g in selected_groups
        )

        logging.info(
            f"selected groups: "
            f"{len(selected_groups)}, "
            f"total={selected_total / 1000**3:.2f}GB, "
            f"limit={DAILY_LIMIT_BYTES / 1000**3:.2f}GB, "
            f"mode={SELECTION_MODE}"
        )

        moved_bytes = 0

        for group in selected_groups:

            ts_file = group["ts_file"]

            related_files = group["related_files"]

            total_size = group["total_size"]

            if moved_bytes + total_size > DAILY_LIMIT_BYTES:
                logging.info(
                    "daily limit reached"
                )
                break

            if not has_enough_free_space(
                total_size
            ):
                logging.error(
                    "not enough free space"
                )
                break

            logging.info(
                f"transfer group: "
                f"{ts_file.name} "
                f"size={total_size / 1000**3:.2f}GB"
            )

            try:
                for src in related_files:

                    relative = src.relative_to(
                        SOURCE_DIR
                    )

                    dst = DEST_DIR / relative

                    move_one_file(
                        conn,
                        src,
                        dst
                    )

                moved_bytes += total_size

            except Exception:
                logging.error(
                    f"group failed: {ts_file}"
                )
                continue

        logging.info(
            f"finished. "
            f"moved={moved_bytes / 1000**3:.2f}GB"
        )


if __name__ == "__main__":
    main()