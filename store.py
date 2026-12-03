import hashlib
import json
import secrets
import sqlite3
import time
from dataclasses import dataclass


TOKEN_TTL_SECONDS = 15 * 60


@dataclass(frozen=True)
class Endpoint:
    platform: str
    endpoint_id: int
    kind: str = "chat"


class PairStore:
    def __init__(self, path: str) -> None:
        self.connection = sqlite3.connect(path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")

    def initialize(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS pairings (
                max_id INTEGER NOT NULL,
                max_kind TEXT NOT NULL,
                telegram_id INTEGER NOT NULL,
                UNIQUE(max_id, max_kind),
                UNIQUE(telegram_id)
            );
            CREATE TABLE IF NOT EXISTS pairing_tokens (
                token_hash TEXT PRIMARY KEY,
                platform TEXT NOT NULL,
                endpoint_id INTEGER NOT NULL,
                endpoint_kind TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS delivered_messages (
                platform TEXT NOT NULL,
                message_id TEXT NOT NULL,
                PRIMARY KEY(platform, message_id)
            );
            CREATE TABLE IF NOT EXISTS message_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_platform TEXT NOT NULL,
                source_message_id TEXT NOT NULL,
                destination_platform TEXT NOT NULL,
                destination_id INTEGER NOT NULL,
                destination_kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at INTEGER NOT NULL,
                UNIQUE(source_platform, source_message_id)
            );
            """
        )
        self.connection.commit()

    def enqueue_delivery(
        self,
        source_platform: str,
        source_message_id: str,
        destination: Endpoint,
        payload: dict[str, object],
    ) -> int:
        self.connection.execute(
            """INSERT OR IGNORE INTO message_queue (
                source_platform, source_message_id, destination_platform,
                destination_id, destination_kind, payload, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                source_platform,
                source_message_id,
                destination.platform,
                destination.endpoint_id,
                destination.kind,
                json.dumps(payload, ensure_ascii=False),
                int(time.time()),
            ),
        )
        row = self.connection.execute(
            "SELECT id FROM message_queue WHERE source_platform = ? AND source_message_id = ?",
            (source_platform, source_message_id),
        ).fetchone()
        self.connection.commit()
        return int(row["id"])

    def queue_item(self, item_id: int) -> dict[str, object] | None:
        row = self.connection.execute(
            "SELECT * FROM message_queue WHERE id = ?", (item_id,)
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["payload"] = json.loads(item["payload"])
        return item

    def queued_deliveries(self, limit: int = 20) -> list[dict[str, object]]:
        rows = self.connection.execute(
            "SELECT * FROM message_queue ORDER BY created_at, id LIMIT ?", (limit,)
        ).fetchall()
        items: list[dict[str, object]] = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            items.append(item)
        return items

    def due_queue_item_ids(self, limit: int = 20) -> list[int]:
        rows = self.connection.execute(
            "SELECT id FROM message_queue WHERE next_attempt_at <= ? ORDER BY created_at, id LIMIT ?",
            (int(time.time()), limit),
        ).fetchall()
        return [int(row["id"]) for row in rows]

    def record_queue_failure(self, item_id: int, error: str, delay: int) -> None:
        self.connection.execute(
            """UPDATE message_queue SET attempts = attempts + 1,
                next_attempt_at = ?, last_error = ? WHERE id = ?""",
            (int(time.time()) + delay, error[:1000], item_id),
        )
        self.connection.commit()

    def complete_queue_item(self, item_id: int) -> bool:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            row = self.connection.execute(
                "SELECT source_platform, source_message_id FROM message_queue WHERE id = ?",
                (item_id,),
            ).fetchone()
            if row is None:
                self.connection.rollback()
                return False
            self.connection.execute(
                "INSERT OR IGNORE INTO delivered_messages VALUES (?, ?)",
                (row["source_platform"], row["source_message_id"]),
            )
            self.connection.execute("DELETE FROM message_queue WHERE id = ?", (item_id,))
            self.connection.commit()
            return True
        except Exception:
            self.connection.rollback()
            raise

    def delete_queue_item(self, item_id: int) -> bool:
        return self.complete_queue_item(item_id)

    def create_token(self, endpoint: Endpoint) -> str:
        self.connection.execute("DELETE FROM pairing_tokens WHERE expires_at <= ?", (int(time.time()),))
        token = secrets.token_hex(4).upper()
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        self.connection.execute(
            "INSERT INTO pairing_tokens VALUES (?, ?, ?, ?, ?)",
            (token_hash, endpoint.platform, endpoint.endpoint_id, endpoint.kind,
             int(time.time()) + TOKEN_TTL_SECONDS),
        )
        self.connection.commit()
        return token

    def connect(self, token: str, target: Endpoint) -> Endpoint | None:
        token_hash = hashlib.sha256(token.upper().encode()).hexdigest()
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            row = self.connection.execute(
                "SELECT * FROM pairing_tokens WHERE token_hash = ? AND expires_at > ?",
                (token_hash, int(time.time())),
            ).fetchone()
            if row is None or row["platform"] == target.platform:
                self.connection.rollback()
                return None

            source = Endpoint(row["platform"], row["endpoint_id"], row["endpoint_kind"])
            max_endpoint = source if source.platform == "max" else target
            telegram_endpoint = source if source.platform == "telegram" else target
            self.connection.execute(
                "DELETE FROM pairings WHERE (max_id = ? AND max_kind = ?) OR telegram_id = ?",
                (max_endpoint.endpoint_id, max_endpoint.kind, telegram_endpoint.endpoint_id),
            )
            self.connection.execute(
                "INSERT INTO pairings (max_id, max_kind, telegram_id) VALUES (?, ?, ?)",
                (max_endpoint.endpoint_id, max_endpoint.kind, telegram_endpoint.endpoint_id),
            )
            self.connection.execute("DELETE FROM pairing_tokens WHERE token_hash = ?", (token_hash,))
            self.connection.commit()
            return source
        except Exception:
            self.connection.rollback()
            raise

    def peer_for(self, endpoint: Endpoint) -> Endpoint | None:
        if endpoint.platform == "max":
            row = self.connection.execute(
                "SELECT telegram_id FROM pairings WHERE max_id = ? AND max_kind = ?",
                (endpoint.endpoint_id, endpoint.kind),
            ).fetchone()
            return Endpoint("telegram", row["telegram_id"]) if row else None
        row = self.connection.execute(
            "SELECT max_id, max_kind FROM pairings WHERE telegram_id = ?",
            (endpoint.endpoint_id,),
        ).fetchone()
        return Endpoint("max", row["max_id"], row["max_kind"]) if row else None

    def paired_max_endpoints(self) -> list[Endpoint]:
        rows = self.connection.execute(
            "SELECT DISTINCT max_id, max_kind FROM pairings ORDER BY max_id, max_kind"
        ).fetchall()
        return [Endpoint("max", row["max_id"], row["max_kind"]) for row in rows]

    def disconnect(self, endpoint: Endpoint) -> bool:
        if endpoint.platform == "max":
            cursor = self.connection.execute(
                "DELETE FROM pairings WHERE max_id = ? AND max_kind = ?",
                (endpoint.endpoint_id, endpoint.kind),
            )
        else:
            cursor = self.connection.execute(
                "DELETE FROM pairings WHERE telegram_id = ?", (endpoint.endpoint_id,)
            )
        self.connection.commit()
        return cursor.rowcount > 0

    def was_delivered(self, platform: str, message_id: str) -> bool:
        return self.connection.execute(
            "SELECT 1 FROM delivered_messages WHERE platform = ? AND message_id = ?",
            (platform, message_id),
        ).fetchone() is not None

    def mark_delivered(self, platform: str, message_id: str) -> None:
        self.connection.execute(
            "INSERT OR IGNORE INTO delivered_messages VALUES (?, ?)", (platform, message_id)
        )
        self.connection.commit()
