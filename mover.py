from pathlib import Path
import shutil
import time
import logging
import yaml
import sqlite3
import os
import sys
import msvcrt
import json
import urllib.request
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

# 設定ファイルでは読みやすいGB・MB単位を使い、内部では比較しやすい
# バイト単位へ変換して扱う（本プログラムでは1GB = 1000^3バイト）。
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

DISCORD_WEBHOOK_URL = str(
    config.get("discord_webhook_url", "") or ""
).strip()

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


class DiscordWebhookHandler(logging.Handler):
    """通常のログレコードをDiscord Webhookへ転送するハンドラー。"""

    def __init__(self, webhook_url: str, timeout: int = 10):
        super().__init__()
        self.webhook_url = webhook_url
        self.timeout = timeout

    def emit(self, record):
        try:
            # ファイルログと同じ形式へ整形してからDiscord Embed用JSONを作る。
            message = self.format(record)

            # Embedのdescription上限は4,096文字なので、コードブロック分を
            # 見込んで3,900文字までに切り詰める。
            if len(message) > 3900:
                message = message[:3897] + "..."

            is_error = record.levelno >= logging.ERROR

            # Discordの色は10進数のRGB値で指定する。
            # ERROR以上は赤、それ以外のログは正常通知として緑にする。
            color = 0xE74C3C if is_error else 0x2ECC71
            title = (
                "Recording Mover - エラー"
                if is_error
                else "Recording Mover - 正常"
            )

            payload = json.dumps(
                {
                    "embeds": [
                        {
                            "title": title,
                            "description": (
                                f"```text\n{message}\n```"
                            ),
                            "color": color,
                        }
                    ]
                }
            ).encode("utf-8")

            request = urllib.request.Request(
                self.webhook_url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "recording-mover/1.1",
                },
                method="POST",
            )

            with urllib.request.urlopen(
                request,
                timeout=self.timeout,
            ):
                pass

        except Exception as e:
            # ここでloggingを使うと、このハンドラーが再度呼ばれて無限ループに
            # なるため、Discordの障害は標準エラーへ直接表示する。
            try:
                sys.stderr.write(
                    f"Discord log notification failed: {e}\n"
                )
            except Exception:
                pass


log_formatter = logging.Formatter(
    "%(asctime)s [%(levelname)s] %(message)s"
)

console = logging.StreamHandler()
console.setLevel(logging.INFO)
console.setFormatter(log_formatter)
logging.getLogger().addHandler(console)

if DISCORD_WEBHOOK_URL:
    # URLが空ならハンドラー自体を登録せず、Discord通知を完全に無効化する。
    discord = DiscordWebhookHandler(DISCORD_WEBHOOK_URL)
    discord.setLevel(logging.INFO)
    discord.setFormatter(log_formatter)
    logging.getLogger().addHandler(discord)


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
            # ロックファイルの先頭1バイトを非待機モードでロックする。
            # すでに別プロセスが保持していれば、待たずに多重起動として終了する。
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
            # 正常終了・例外終了のどちらでもロックを解放する。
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

    # パスだけでは同名ファイルの録り直しを区別できないため、サイズと更新日時も
    # 一致し、かつ成功履歴がある場合だけ「転送済み」と判断する。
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
        # exists()だけではSMB共有の認証エラー等を検出できないため、実際に
        # ディレクトリ列挙を1回行って読み取り可能か確認する。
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

    # 最終更新から設定時間が経過したものだけを録画完了済みとして扱う。
    return age >= MIN_AGE_SECONDS


def get_related_files(ts_file: Path):
    # TS本体と「sample.ts.err」のような付随ファイルを1グループとして扱い、
    # 転送上限の計算やコピーをまとめて行う。
    files = [ts_file]

    for suffix in SIDECAR_SUFFIXES:
        sidecar = Path(str(ts_file) + suffix)

        if sidecar.exists() and sidecar.is_file():
            files.append(sidecar)

    return files


def group_total_size(files):
    return sum(f.stat().st_size for f in files)


def has_enough_free_space(required_bytes: int) -> bool:
    if not DEST_DIR.exists():
        logging.error(
            f"destination directory not found: {DEST_DIR}"
        )
        return False

    if not DEST_DIR.is_dir():
        logging.error(
            f"destination path is not a directory: {DEST_DIR}"
        )
        return False

    try:
        usage = shutil.disk_usage(DEST_DIR)

    except OSError as e:
        logging.error(
            f"destination directory access failed: "
            f"{DEST_DIR} : {e}"
        )
        return False

    free_after_copy = usage.free - required_bytes

    # 現在の空き容量ではなく、今回のコピー完了後にも設定値以上の空きが
    # 残るかどうかで転送可否を決める。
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
    # まず大きいグループから貪欲に詰める。厳密な全組み合わせ探索を避け、
    # ファイル数が多い場合でも短時間で上限に近い組み合わせを得る。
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

    # まだ隙間へ収まる未選択グループがあれば、その中で最大のものを追加する。
    # 追加できなくなった時点で選択を終了する。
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

    # コピー途中のファイルを完成品と誤認しないよう、まず.partialへ書き込む。
    # 前回の異常終了で残っていた.partialはリトライ開始前に削除する。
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
                        # コピー済みバイト数から本来かけるべき時間を計算し、
                        # 実測時間が短ければ差分だけ待って平均速度を制限する。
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
                # PythonのバッファだけでなくOSの書き込みキャッシュも反映させ、
                # サイズ確認前にデータを確実に保存する。
                os.fsync(wf.fileno())

            src_size = src.stat().st_size
            dst_size = temp_dst.stat().st_size

            if src_size != dst_size:
                raise RuntimeError(
                    f"size mismatch: "
                    f"src={src_size}, "
                    f"dst={dst_size}"
                )

            # サイズ一致を確認できたものだけ正式なファイル名へ置き換える。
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

        # コピーとサイズ検証が完了してから元ファイルを削除する。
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

            # TS本体と付随ファイルをまとめ、グループ全体の容量で候補を判定する。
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

                    # 転送元配下の相対パスを維持し、転送先にも同じ階層を作る。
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
