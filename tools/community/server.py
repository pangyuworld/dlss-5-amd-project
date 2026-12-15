"""Store and serve community MZ5 presets using the Python standard library."""

import argparse
import base64
import binascii
from contextlib import closing
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import unicodedata
from urllib.parse import parse_qs, urlsplit


API_PATH = "/api/presets"
USE_PATH = re.compile(r"/api/presets/([1-9][0-9]{0,18})/uses")
CLIENT_KEY = re.compile(r"[0-9a-f]{64}")
MAX_CODE_BYTES = 64 * 1024
MAX_REQUEST_BYTES = 72 * 1024
MAX_USE_REQUEST_BYTES = 256
LIST_LIMIT = 25
SCHEMA_VERSION = 3
MACHINE_USAGE_SCOPE = "windows-machine-v1"
PRESET_FIELDS = "id, game, gameName, code, createdAt, hardware, tags, use_count"
PRIORITY_TAGS = {"balanced", "quality", "performance"}
ALLOWED_TAGS = PRIORITY_TAGS | {"natural", "vivid", "warm", "cool", "low-light"}
GLOBAL_SECTIONS = {
    "network", "cc_silver_aardwold_optimized", "cc_small_fp8_optimized",
    "renodx", "preprocess", "wilsjo2", "hudfix", "nrcontrol",
}
PARAMETER_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?: [A-Za-z0-9_]+)*")


class LegacyUsageProtocol(ValueError):
    pass


def has_control(text):
    return any(unicodedata.category(char) in ("Cc", "Cs") for char in text)


def validate_game(game):
    if (not isinstance(game, str) or not game.strip() or len(game) > 255
            or has_control(game) or any(char in '\\/:<>*?"|' for char in game)):
        raise ValueError("A normalized game executable tag is required.")
    return game.casefold()


def validate_code(code, game_key):
    if (not isinstance(code, str) or not code.startswith("MZ5:")
            or len(code) > MAX_CODE_BYTES or has_control(code)
            or len(code.encode("utf-8")) > MAX_CODE_BYTES):
        raise ValueError("A valid MZ5 preset is required.")

    payload, separator, checksum = code[4:].rpartition(";")
    if (not separator or not re.fullmatch(r"[0-9A-Fa-f]{4}", checksum)
            or binascii.crc_hqx(payload.encode("utf-8"), 0xFFFF) != int(checksum, 16)):
        raise ValueError("The MZ5 checksum is invalid.")

    fields = payload.split("|", 3)
    if len(fields) != 4 or fields[0] != "1" or fields[2]:
        raise ValueError("The MZ5 preset must use the current format and have no note.")
    embedded_game = fields[1].replace("~3B", ";").replace("~7C", "|").replace("~7E", "~")
    if validate_game(embedded_game) != game_key:
        raise ValueError("The MZ5 preset does not match the game executable tag.")

    try:
        entries = base64.b64decode(fields[3], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("The MZ5 parameter data is invalid.") from exc
    if not entries:
        return

    # The launcher validates individual keys and values against its supported
    # Mochizuki schema. Check the wire format before a preset enters the catalog.
    seen = set()
    for line in entries.split("\n"):
        columns = line.split("\t")
        if len(columns) != 4:
            raise ValueError("The MZ5 parameter data is invalid.")
        scope, section, key, value = columns
        if scope == "G" and section.lower() in GLOBAL_SECTIONS:
            entry = (scope, section.lower(), key.lower())
        elif (scope == "L" and re.fullmatch(r"[1-9][0-9]{0,9}", section)
                and int(section) <= 2147483647):
            entry = (scope, section, key.lower())
        else:
            raise ValueError("The MZ5 parameter section is invalid.")
        if (not PARAMETER_NAME.fullmatch(key) or not value.strip() or has_control(value)
                or ";" in value or "#" in value or entry in seen):
            raise ValueError("The MZ5 parameter data is invalid.")
        seen.add(entry)


def initialize(database):
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version == 2:
            db.execute("""
                ALTER TABLE preset_uses ADD COLUMN scope INTEGER NOT NULL DEFAULT 0
                CHECK (scope IN (0, 1))
            """)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return
        if version != 0:
            raise sqlite3.DatabaseError(f"Unsupported preset database schema {version}.")
        has_legacy_presets = db.execute("""
            SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'presets'
        """).fetchone() is not None
        if has_legacy_presets:
            db.execute("ALTER TABLE presets RENAME TO presets_legacy")

        db.execute("""
            CREATE TABLE presets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_key TEXT NOT NULL,
                game TEXT NOT NULL,
                gameName TEXT NOT NULL,
                code TEXT NOT NULL,
                createdAt TEXT NOT NULL,
                hardware TEXT NOT NULL DEFAULT 'null',
                tags TEXT NOT NULL DEFAULT '[]',
                use_count INTEGER NOT NULL DEFAULT 0 CHECK (use_count >= 0),
                UNIQUE (game_key, code, hardware, tags)
            )
        """)
        if has_legacy_presets:
            db.execute("""
                INSERT INTO presets (id, game_key, game, gameName, code, createdAt)
                SELECT id, game_key, game, gameName, code, createdAt FROM presets_legacy
            """)
            db.execute("DROP TABLE presets_legacy")

        db.execute("CREATE INDEX presets_by_game ON presets (game_key, id DESC)")
        db.execute("CREATE INDEX presets_by_use ON presets (use_count DESC, id DESC)")
        db.execute("CREATE INDEX presets_by_game_and_use ON presets (game_key, use_count DESC, id DESC)")
        db.execute("""
            CREATE TABLE preset_uses (
                preset_id INTEGER NOT NULL REFERENCES presets(id) ON DELETE CASCADE,
                client TEXT NOT NULL,
                scope INTEGER NOT NULL DEFAULT 0 CHECK (scope IN (0, 1)),
                PRIMARY KEY (preset_id, client)
            ) WITHOUT ROWID
        """)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def serialize_row(row):
    id_, game, name, code, created, hardware, tags, use_count = row
    return {
        "id": str(id_), "game": game, "gameName": name, "code": code, "createdAt": created,
        "hardware": json.loads(hardware), "tags": json.loads(tags), "useCount": use_count,
    }


def list_presets(database, game_key, sort="newest"):
    order = "use_count DESC, id DESC" if sort == "popular" else "id DESC"
    with closing(sqlite3.connect(database)) as db:
        if game_key is None:
            rows = db.execute(f"""
                SELECT {PRESET_FIELDS} FROM presets ORDER BY {order} LIMIT ?
            """, (LIST_LIMIT,)).fetchall()
        else:
            rows = db.execute(f"""
                SELECT {PRESET_FIELDS} FROM presets WHERE game_key = ?
                ORDER BY {order} LIMIT ?
            """, (game_key, LIST_LIMIT)).fetchall()
    return [serialize_row(row) for row in rows]


def normalize_hardware(hardware):
    if hardware is None:
        return None
    if not isinstance(hardware, dict) or set(hardware) != {"cpu", "gpu", "memoryGb"}:
        raise ValueError("Provide CPU, GPU and memory size for hardware details.")
    cpu, gpu, memory = hardware["cpu"], hardware["gpu"], hardware["memoryGb"]
    if (not isinstance(cpu, str) or len(cpu) > 120 or has_control(cpu)
            or not isinstance(gpu, str) or len(gpu) > 240 or has_control(gpu)
            or type(memory) is not int or not 0 <= memory <= 4096):
        raise ValueError("Hardware details must contain valid model names and memory size.")
    return {"cpu": cpu.strip(), "gpu": gpu.strip(), "memoryGb": memory}


def normalize_tags(tags):
    if (not isinstance(tags, list) or len(tags) > 3
            or any(not isinstance(tag, str) or tag not in ALLOWED_TAGS for tag in tags)
            or len(set(tags)) != len(tags) or len(PRIORITY_TAGS.intersection(tags)) > 1):
        raise ValueError("Choose up to three supported tags with at most one priority tag.")
    return sorted(tags)


def encode_metadata(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def publish(database, submitted):
    required = {"game", "gameName", "code"}
    if (not isinstance(submitted, dict) or not required.issubset(submitted)
            or set(submitted) - required - {"hardware", "tags"}):
        raise ValueError("Provide game, gameName and code, with optional hardware and tags.")
    game = submitted["game"]
    game_key = validate_game(game)
    name = submitted["gameName"]
    if not isinstance(name, str) or not name.strip() or len(name) > 255 or has_control(name):
        raise ValueError("A game name is required.")
    code = submitted["code"]
    validate_code(code, game_key)
    hardware = encode_metadata(normalize_hardware(submitted.get("hardware")))
    tags = encode_metadata(normalize_tags(submitted.get("tags", [])))

    created = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    with closing(sqlite3.connect(database)) as db, db:
        inserted = db.execute("""
            INSERT INTO presets (game_key, game, gameName, code, createdAt, hardware, tags)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (game_key, code, hardware, tags) DO NOTHING
        """, (game_key, game, name, code, created, hardware, tags)).rowcount == 1
        row = db.execute(f"""
            SELECT {PRESET_FIELDS} FROM presets
            WHERE game_key = ? AND code = ? AND hardware = ? AND tags = ?
        """, (game_key, code, hardware, tags)).fetchone()
    return serialize_row(row), inserted


def is_client_token(value):
    return isinstance(value, str) and CLIENT_KEY.fullmatch(value) is not None


def record_use(database, preset_id, submitted):
    if not isinstance(submitted, dict) or not is_client_token(submitted.get("client")):
        raise ValueError("A valid preset usage token is required.")
    if set(submitted) == {"client"}:
        raise LegacyUsageProtocol("Update the launcher to record uses per machine.")
    if (set(submitted) - {"client", "scope", "previous"}
            or submitted.get("scope") != MACHINE_USAGE_SCOPE):
        raise ValueError("A supported machine usage scope is required.")
    client = submitted["client"]
    previous = submitted.get("previous")
    if "previous" in submitted and (not is_client_token(previous) or previous == client):
        raise ValueError("The previous usage receipt must be a distinct valid token.")

    with closing(sqlite3.connect(database)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        inserted = db.execute("""
            INSERT INTO preset_uses (preset_id, client, scope)
            SELECT id, ?, 1 FROM presets WHERE id = ?
            ON CONFLICT (preset_id, client) DO NOTHING
        """, (client, preset_id)).rowcount
        if not inserted:
            db.execute("""
                UPDATE preset_uses SET scope = 1
                WHERE preset_id = ? AND client = ? AND scope = 0
            """, (preset_id, client))

        removed = 0
        if previous is not None:
            # The old receipt can be claimed only once, even if multiple versions
            # send it concurrently or retry after losing the response.
            removed = db.execute("""
                DELETE FROM preset_uses
                WHERE preset_id = ? AND client = ? AND scope = 0
            """, (preset_id, previous)).rowcount
        change = inserted - removed
        if change:
            db.execute("UPDATE presets SET use_count = use_count + ? WHERE id = ?", (change, preset_id))
        row = db.execute("SELECT use_count FROM presets WHERE id = ?", (preset_id,)).fetchone()
    return row[0] if row is not None else None


class PresetServer(ThreadingHTTPServer):
    def __init__(self, address, database):
        initialize(database)
        self.database = database
        super().__init__(address, PresetHandler)


class PresetHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def write_json(self, status, data):
        payload = encode_metadata(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        try:
            route = urlsplit(self.path)
            if route.path != API_PATH:
                return self.write_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint."})
            params = parse_qs(route.query, keep_blank_values=True, max_num_fields=2, errors="strict")
            if set(params) - {"game", "sort"} or any(len(values) != 1 for values in params.values()):
                raise ValueError("Use at most one game filter and one sort order.")
            game_key = validate_game(params["game"][0]) if "game" in params else None
            sort = params.get("sort", ["newest"])[0]
            if sort not in ("newest", "popular"):
                raise ValueError("Sort by newest or popular.")
            presets = list_presets(self.server.database, game_key, sort)
        except ValueError as exc:
            return self.write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except sqlite3.Error:
            return self.write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Preset storage is unavailable."})
        self.write_json(HTTPStatus.OK, {"presets": presets})

    def do_POST(self):
        match = USE_PATH.fullmatch(self.path)
        preset_id = int(match[1]) if match is not None else None
        if self.path != API_PATH and (preset_id is None or preset_id > 2**63 - 1):
            return self.write_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint."})
        if self.headers.get_content_type() != "application/json":
            return self.write_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Use application/json."})
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            return self.write_json(HTTPStatus.LENGTH_REQUIRED, {"error": "A valid Content-Length is required."})
        length = int(lengths[0])
        if length > (MAX_USE_REQUEST_BYTES if preset_id is not None else MAX_REQUEST_BYTES):
            return self.write_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "The preset request is too large."})
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete body")
            submitted = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            return self.write_json(HTTPStatus.BAD_REQUEST, {"error": "The request must contain valid UTF-8 JSON."})
        except TimeoutError:
            return self.write_json(HTTPStatus.REQUEST_TIMEOUT, {"error": "The request body timed out."})
        try:
            if preset_id is None:
                preset, inserted = publish(self.server.database, submitted)
                self.write_json(HTTPStatus.CREATED if inserted else HTTPStatus.OK, {"preset": preset})
                return
            use_count = record_use(self.server.database, preset_id, submitted)
        except LegacyUsageProtocol as exc:
            return self.write_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except ValueError as exc:
            return self.write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except sqlite3.Error:
            return self.write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Preset storage is unavailable."})
        if use_count is None:
            return self.write_json(HTTPStatus.NOT_FOUND, {"error": "Preset not found."})
        self.write_json(HTTPStatus.OK, {"useCount": use_count})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    default_database = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "OptScalerNR" / "community-presets.sqlite3"
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--db", type=Path, default=default_database, help="SQLite data file")
    args = parser.parse_args()
    with PresetServer((args.host, args.port), args.db.expanduser().resolve()) as server:
        host, port = server.server_address
        print(f"Community presets listening on http://{host}:{port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
