"""Local SQLite state for product drafts, market evidence and guarded actions."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from avito_mcp.browser import AvitoError
from avito_mcp.domain import canonical_digest, utc_now

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS products (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    variant TEXT NOT NULL DEFAULT '',
    condition TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    search_query TEXT NOT NULL DEFAULT '',
    min_price INTEGER,
    photos_json TEXT NOT NULL DEFAULT '[]',
    attributes_json TEXT NOT NULL DEFAULT '{}',
    uncertainties_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT REFERENCES products(id) ON DELETE CASCADE,
    avito_item_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'competitor',
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    price INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    city TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    available TEXT NOT NULL DEFAULT 'unknown',
    review_status TEXT NOT NULL DEFAULT 'pending',
    review_reason TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_obs_product ON observations(product_id, id);
CREATE INDEX IF NOT EXISTS idx_obs_item ON observations(avito_item_id, id);
CREATE TABLE IF NOT EXISTS watches (
    item_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    current_price INTEGER NOT NULL,
    search_query TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    min_price INTEGER,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_actions_status ON actions(status, expires_at);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id TEXT,
    event TEXT NOT NULL,
    data_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
"""

PRODUCT_FIELDS = (
    "title", "description", "brand", "model", "variant", "condition", "city",
    "category", "search_query", "min_price", "photos", "attributes", "uncertainties",
)
PRODUCT_COLUMNS = {
    "photos": "photos_json",
    "attributes": "attributes_json",
    "uncertainties": "uncertainties_json",
}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _load(value: str) -> Any:
    return json.loads(value or "{}")


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextmanager
    def _connect(self):
        with self._lock, closing(self._connection()) as conn, conn:
            yield conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @staticmethod
    def _product(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        for field in ("photos", "attributes", "uncertainties"):
            result[field] = json.loads(result.pop(field + "_json"))
        return result

    def upsert_product(self, data: dict[str, Any], product_id: str | None = None) -> dict[str, Any]:
        now = utc_now()
        with self._connect() as conn:
            existing = self.get_product(product_id) if product_id else None
            merged = dict(existing or {})
            merged.update({key: value for key, value in data.items() if key in PRODUCT_FIELDS})
            pid = product_id or uuid.uuid4().hex[:12]
            columns = ["id", *PRODUCT_FIELDS, "created_at", "updated_at"]
            values: list[Any] = [pid]
            for field in PRODUCT_FIELDS:
                value = merged.get(field)
                if field in {"photos", "attributes", "uncertainties"}:
                    value = _json(value if value is not None else ([] if field != "attributes" else {}))
                elif field in {"title", "description", "brand", "model", "variant", "condition", "city", "category", "search_query"}:
                    value = value or ""
                values.append(value)
            values.extend([existing["created_at"] if existing else now, now])
            placeholders = ",".join("?" for _ in columns)
            physical = ["id", *(PRODUCT_COLUMNS.get(field, field) for field in PRODUCT_FIELDS), "created_at", "updated_at"]
            updates = ",".join(
                f"{PRODUCT_COLUMNS.get(field, field)}=excluded.{PRODUCT_COLUMNS.get(field, field)}"
                for field in PRODUCT_FIELDS
            ) + ",updated_at=excluded.updated_at"
            sql = f"INSERT INTO products ({','.join(physical)}) VALUES ({placeholders}) ON CONFLICT(id) DO UPDATE SET {updates}"
            conn.execute(sql, values)
        result = self.get_product(pid)
        assert result is not None
        return result

    def get_product(self, product_id: str | None) -> dict[str, Any] | None:
        if not product_id:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
        return self._product(row)

    def add_observations(self, product_id: str, items: Iterable[dict[str, Any]], *, source: str) -> list[dict[str, Any]]:
        added = []
        with self._connect() as conn:
            for item in items:
                now = utc_now()
                cur = conn.execute(
                    """INSERT INTO observations
                    (product_id,avito_item_id,kind,url,title,price,observed_at,city,source,available,details_json)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        product_id, str(item["id"]), "competitor", item["url"], item.get("title") or "",
                        int(item["price"]), now, item.get("location") or item.get("city") or "", source,
                        "available" if item.get("available", True) else "unknown", _json(item),
                    ),
                )
                added.append({"observation_id": cur.lastrowid, "avito_item_id": str(item["id"]), "url": item["url"],
                              "title": item.get("title") or "", "price": int(item["price"]), "review_status": "pending"})
        return added

    def review_observations(self, ids: list[int], *, include: bool, reason: str) -> int:
        if not ids or len(reason.strip()) < 3:
            raise AvitoError("Нужны observation_id и содержательная причина включения или исключения")
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE observations SET review_status=?,review_reason=? WHERE id IN ({','.join('?' for _ in ids)})",
                ("included" if include else "excluded", reason.strip(), *ids),
            )
            if cur.rowcount != len(set(ids)):
                raise AvitoError("Часть observation_id не найдена")
        return cur.rowcount

    def observations(self, product_id: str, *, included_only: bool = False, latest: bool = True) -> list[dict[str, Any]]:
        where = "product_id=?"
        if included_only:
            where += " AND review_status='included'"
        if latest:
            where += " AND id IN (SELECT MAX(latest.id) FROM observations AS latest WHERE latest.product_id=observations.product_id GROUP BY latest.avito_item_id)"
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM observations WHERE {where} ORDER BY id", (product_id,)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["details"] = json.loads(item.pop("details_json"))
            result.append(item)
        return result

    def upsert_watch(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO watches (item_id,url,title,current_price,search_query,city,min_price,metadata_json,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET
                url=excluded.url,title=excluded.title,current_price=excluded.current_price,
                search_query=excluded.search_query,city=excluded.city,min_price=excluded.min_price,
                metadata_json=excluded.metadata_json,updated_at=excluded.updated_at""",
                (str(data["item_id"]), data["url"], data.get("title") or "", int(data["current_price"]),
                 data.get("search_query") or "", data.get("city") or "", data.get("min_price"),
                 _json(data.get("metadata") or {}), now, now),
            )
        return self.get_watch(str(data["item_id"]))

    def get_watch(self, item_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM watches WHERE item_id=?", (str(item_id),)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        return result

    def list_watches(self) -> list[dict[str, Any]]:
        with self._lock, closing(self._connection()) as conn:
            rows = conn.execute("SELECT item_id FROM watches ORDER BY updated_at DESC").fetchall()
        return [watch for row in rows if (watch := self.get_watch(row["item_id"])) is not None]

    def record_watch_price(self, item_id: str, price: int, *, kind: str, title: str = "", url: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO observations (product_id,avito_item_id,kind,url,title,price,observed_at,source)
                VALUES (NULL,?,?,?,?,?,?,?)""",
                (str(item_id), kind, url, title, int(price), utc_now(), "watch_scan"),
            )
            if kind == "own":
                conn.execute("UPDATE watches SET current_price=?,updated_at=? WHERE item_id=?", (int(price), utc_now(), str(item_id)))

    def price_history(self, item_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id,kind,price,observed_at,url,title FROM observations WHERE avito_item_id=? ORDER BY id",
                (str(item_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    def create_action(self, kind: str, target_id: str, payload: dict[str, Any], *, ttl_minutes: int = 60) -> dict[str, Any]:
        now = datetime.now(UTC)
        action = {
            "id": uuid.uuid4().hex,
            "kind": kind,
            "target_id": str(target_id),
            "status": "pending",
            "payload": payload,
            "digest": canonical_digest(payload),
            "created_at": now.isoformat(timespec="seconds"),
            "expires_at": (now + timedelta(minutes=ttl_minutes)).isoformat(timespec="seconds"),
        }
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO actions (id,kind,target_id,status,payload_json,digest,created_at,expires_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                (action["id"], kind, action["target_id"], "pending", _json(payload), action["digest"],
                 action["created_at"], action["expires_at"], utc_now()),
            )
            self._event(conn, action["id"], "created", {"digest": action["digest"]})
        result = self.get_action(action["id"])
        assert result is not None
        return result

    @staticmethod
    def _event(conn: sqlite3.Connection, action_id: str | None, event: str, data: dict[str, Any] | None = None) -> None:
        conn.execute("INSERT INTO events (action_id,event,data_json,created_at) VALUES (?,?,?,?)",
                     (action_id, event, _json(data or {}), utc_now()))

    def get_action(self, action_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        result["result"] = json.loads(result.pop("result_json"))
        return result

    def claim_action(self, action_id: str, digest: str, *, expected: tuple[str, ...] = ("pending",)) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if not row:
                raise AvitoError("План не найден")
            if row["digest"] != digest:
                raise AvitoError("digest не совпадает: покажите пользователю план заново")
            if row["status"] not in expected:
                raise AvitoError(f"План в статусе {row['status']}; повторное выполнение запрещено")
            if datetime.fromisoformat(row["expires_at"]) <= datetime.now(UTC):
                conn.execute("UPDATE actions SET status='failed',error='expired',updated_at=? WHERE id=?", (utc_now(), action_id))
                raise AvitoError("Срок плана истёк. Создайте новый план на свежих данных")
            conn.execute("UPDATE actions SET status='claimed',updated_at=?,error='' WHERE id=?", (utc_now(), action_id))
            self._event(conn, action_id, "claimed")
        result = self.get_action(action_id)
        assert result is not None
        return result

    def set_action(self, action_id: str, status: str, *, error: str = "", result: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._connect() as conn:
            if result is None:
                conn.execute("UPDATE actions SET status=?,error=?,updated_at=? WHERE id=?", (status, error, utc_now(), action_id))
            else:
                conn.execute("UPDATE actions SET status=?,error=?,result_json=?,updated_at=? WHERE id=?",
                             (status, error, _json(result), utc_now(), action_id))
            self._event(conn, action_id, status, {"error": error, **(result or {})})
        action = self.get_action(action_id)
        assert action is not None
        return action

    def list_actions(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, closing(self._connection()) as conn:
            ids = conn.execute("SELECT id FROM actions ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 100)),)).fetchall()
        return [action for row in ids if (action := self.get_action(row["id"])) is not None]
