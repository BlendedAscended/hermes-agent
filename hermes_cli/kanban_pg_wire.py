"""Minimal stdlib-only PostgreSQL v3 wire protocol client for Hermes Kanban.

Why this exists:
The live Hermes runtime (Python 3.14.9) ships without ``psycopg``, ``psycopg2``,
``pg8000``, ``asyncpg``, or ``sqlalchemy``. This module speaks PostgreSQL protocol
3.0 directly over TCP, TLS (``SSLRequest``), or Unix domain sockets (Cloud SQL
Auth Proxy ``?host=/cloudsql/...``), supporting ``SCRAM-SHA-256`` and
cleartext authentication with zero third-party dependencies.

Exception classes inherit from ``sqlite3.Error`` so existing Kanban callers
catching ``sqlite3.IntegrityError``, ``sqlite3.OperationalError``, or
``sqlite3.DatabaseError`` handle PostgreSQL failures uniformly.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import ssl
import struct
import threading
from typing import Any, Sequence
from urllib.parse import parse_qs, unquote, urlsplit


# --- Exception hierarchy compatible with sqlite3 catches ---


class PgDatabaseError(sqlite3.DatabaseError):
    """PostgreSQL database error carrying SQLSTATE when available."""

    def __init__(self, message: str, *, sqlstate: str | None = None, detail: str | None = None) -> None:
        self.sqlstate = sqlstate
        self.detail = detail
        full = f"{message} ({detail})" if detail else message
        if sqlstate:
            full = f"[{sqlstate}] {full}"
        super().__init__(full)


class PgOperationalError(sqlite3.OperationalError):
    """PostgreSQL operational/transient/connection error."""

    def __init__(self, message: str, *, sqlstate: str | None = None, detail: str | None = None) -> None:
        self.sqlstate = sqlstate
        self.detail = detail
        full = f"{message} ({detail})" if detail else message
        if sqlstate:
            full = f"[{sqlstate}] {full}"
        super().__init__(full)


class PgIntegrityError(sqlite3.IntegrityError):
    """PostgreSQL integrity constraint violation (SQLSTATE 23xxx)."""

    def __init__(self, message: str, *, sqlstate: str | None = None, detail: str | None = None) -> None:
        self.sqlstate = sqlstate
        self.detail = detail
        full = f"{message} ({detail})" if detail else message
        if sqlstate:
            full = f"[{sqlstate}] {full}"
        super().__init__(full)


def map_pg_error(
    message: str,
    *,
    sqlstate: str | None = None,
    detail: str | None = None,
) -> sqlite3.Error:
    """Map a PostgreSQL SQLSTATE to a sqlite3-compatible exception instance."""
    code = (sqlstate or "").upper()
    if code.startswith("23"):
        return PgIntegrityError(message, sqlstate=sqlstate, detail=detail)
    if (
        code.startswith("40")
        or code.startswith("53")
        or code.startswith("57")
        or code.startswith("08")
        or code == "55P03"
        or code == "42501"
    ):
        return PgOperationalError(message, sqlstate=sqlstate, detail=detail)
    return PgDatabaseError(message, sqlstate=sqlstate, detail=detail)


# --- DSN parsing ---


_SUPPORTED_SCHEMES = frozenset({"postgresql", "postgres", "postgresql+psycopg2", "postgresql+psycopg"})
_SSL_REQUEST_CODE = 80877103
_PROTOCOL_V3 = 196608

_OID_BOOL = 16
_OID_BYTEA = 17
_OID_INT8 = 20
_OID_INT2 = 21
_OID_INT4 = 23
_OID_TEXT = 25
_OID_OID = 26
_OID_FLOAT4 = 700
_OID_FLOAT8 = 701
_OID_NUMERIC = 1700


@dataclass(frozen=True)
class PgConnectParams:
    """Normalized PostgreSQL connection parameters (safe to inspect without printing password)."""

    user: str
    password: str
    dbname: str
    host: str
    port: int
    sslmode: str = "prefer"
    connect_timeout: float = 15.0


def parse_pg_dsn(dsn: str) -> PgConnectParams:
    """Parse a PostgreSQL URI DSN (including ``?host=/cloudsql/...`` Unix socket URIs)."""
    raw = (dsn or "").strip()
    if not raw:
        raise PgOperationalError("PostgreSQL DSN is empty")
    parts = urlsplit(raw)
    if parts.scheme.lower() not in _SUPPORTED_SCHEMES:
        raise PgOperationalError(f"Unsupported PostgreSQL DSN scheme: {parts.scheme!r}")
    qs = parse_qs(parts.query, keep_blank_values=False)

    user = unquote(parts.username) if parts.username is not None else (qs.get("user", [""])[0] or os.environ.get("PGUSER", ""))
    password = unquote(parts.password) if parts.password is not None else (qs.get("password", [""])[0] or os.environ.get("PGPASSWORD", ""))
    dbname = unquote(parts.path.lstrip("/")) if parts.path and parts.path != "/" else (qs.get("dbname", ["postgres"])[0] or "postgres")

    host_param = qs.get("host", [""])[0]
    host = unquote(host_param) if host_param else (parts.hostname or "127.0.0.1")

    port_val = parts.port
    if port_val is None and qs.get("port"):
        port_val = int(qs["port"][0])
    port = int(port_val or 5432)

    sslmode = (qs.get("sslmode", ["prefer"])[0] or "prefer").strip().lower()
    timeout_raw = qs.get("connect_timeout", ["15"])[0]
    try:
        connect_timeout = max(1.0, float(timeout_raw))
    except ValueError:
        connect_timeout = 15.0

    return PgConnectParams(
        user=user,
        password=password,
        dbname=dbname,
        host=host,
        port=port,
        sslmode=sslmode,
        connect_timeout=connect_timeout,
    )


# --- Wire helpers ---


def _pack_msg(msg_type: bytes, payload: bytes) -> bytes:
    return msg_type + struct.pack("!I", len(payload) + 4) + payload


def _parse_error_fields(payload: bytes) -> tuple[str | None, str, str | None]:
    fields: dict[bytes, str] = {}
    pos = 0
    end = len(payload)
    while pos < end:
        code = payload[pos : pos + 1]
        if code == b"\x00":
            break
        nul = payload.find(b"\x00", pos + 1)
        if nul < 0:
            break
        fields[code] = payload[pos + 1 : nul].decode("utf-8", errors="replace")
        pos = nul + 1
    return fields.get(b"C"), fields.get(b"M", "PostgreSQL error"), fields.get(b"D")


def _encode_param(value: Any) -> tuple[int, bytes]:
    if isinstance(value, bool):
        return _OID_BOOL, b"t" if value else b"f"
    if isinstance(value, int):
        return _OID_INT8, str(value).encode("ascii")
    if isinstance(value, float):
        return _OID_FLOAT8, repr(value).encode("ascii")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _OID_BYTEA, b"\\x" + bytes(value).hex().encode("ascii")
    text = str(value)
    if "\x00" in text:
        text = text.replace("\x00", "")
    return _OID_TEXT, text.encode("utf-8", errors="replace")


def _decode_value(raw: bytes, type_oid: int) -> Any:
    if type_oid == _OID_BOOL:
        return raw in (b"t", b"true", b"1", b"TRUE")
    if type_oid in (_OID_INT8, _OID_INT4, _OID_INT2, _OID_OID):
        return int(raw)
    if type_oid in (_OID_FLOAT4, _OID_FLOAT8, _OID_NUMERIC):
        return float(raw)
    if type_oid == _OID_BYTEA:
        if raw.startswith(b"\\x"):
            return bytes.fromhex(raw[2:].decode("ascii"))
        return raw
    return raw.decode("utf-8", errors="replace")


def _parse_command_rowcount(tag: str) -> int:
    if not tag:
        return -1
    parts = tag.split()
    if parts and parts[-1].isdigit():
        return int(parts[-1])
    return -1


def _parse_row_description(payload: bytes) -> list[tuple[str, int]]:
    count = struct.unpack("!h", payload[:2])[0]
    pos = 2
    cols: list[tuple[str, int]] = []
    for _ in range(count):
        nul = payload.find(b"\x00", pos)
        name = payload[pos:nul].decode("utf-8", errors="replace")
        pos = nul + 1
        # table_oid(I), attr_num(h), type_oid(I), type_size(h), type_mod(i), format(h)
        _tbl, _attr, type_oid, _sz, _mod, _fmt = struct.unpack("!IhIhih", payload[pos : pos + 18])
        pos += 18
        cols.append((name, type_oid))
    return cols


def _parse_data_row(payload: bytes, col_specs: list[tuple[str, int]]) -> tuple[Any, ...]:
    count = struct.unpack("!h", payload[:2])[0]
    pos = 2
    values: list[Any] = []
    for i in range(count):
        length = struct.unpack("!i", payload[pos : pos + 4])[0]
        pos += 4
        if length == -1:
            values.append(None)
        else:
            raw = payload[pos : pos + length]
            pos += length
            type_oid = col_specs[i][1] if i < len(col_specs) else _OID_TEXT
            values.append(_decode_value(raw, type_oid))
    return tuple(values)


class WireConnection:
    """Thread-safe stdlib PostgreSQL v3 wire connection (autocommit by default)."""

    def __init__(self, params: PgConnectParams) -> None:
        self.params = params
        self._lock = threading.RLock()
        self._sock: socket.socket | ssl.SSLSocket | None = None
        self._buf = bytearray()
        self._tx_status = b"I"
        self.closed = False
        self.backend_pid: int | None = None
        self._open()

    @property
    def in_transaction(self) -> bool:
        return self._tx_status in (b"T", b"E")

    def _open(self) -> None:
        p = self.params
        if p.host.startswith("/"):
            if not hasattr(socket, "AF_UNIX"):
                raise PgOperationalError("Unix domain sockets are unsupported on this platform")
            sock_path = str(Path(p.host) / f".s.PGSQL.{p.port}")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(p.connect_timeout)
            try:
                sock.connect(sock_path)
            except OSError as exc:
                sock.close()
                raise PgOperationalError(f"Failed to connect to PostgreSQL socket {sock_path}: {exc}") from exc
            self._sock = sock
        else:
            try:
                sock = socket.create_connection((p.host, p.port), timeout=p.connect_timeout)
            except OSError as exc:
                raise PgOperationalError(f"Failed to connect to PostgreSQL {p.host}:{p.port}: {exc}") from exc
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            want_ssl = p.sslmode in ("require", "verify-ca", "verify-full") or (
                p.sslmode == "prefer" and p.host not in ("127.0.0.1", "localhost", "::1")
            )
            if want_ssl:
                sock.sendall(struct.pack("!II", 8, _SSL_REQUEST_CODE))
                resp = sock.recv(1)
                if resp == b"S":
                    ctx = ssl.create_default_context()
                    if p.sslmode in ("prefer", "require"):
                        ctx.check_hostname = False
                        ctx.verify_mode = ssl.CERT_NONE
                    elif p.sslmode == "verify-ca":
                        ctx.check_hostname = False
                    try:
                        sock = ctx.wrap_socket(sock, server_hostname=p.host)
                    except ssl.SSLError as exc:
                        sock.close()
                        raise PgOperationalError(f"PostgreSQL TLS handshake failed: {exc}") from exc
                elif resp == b"N":
                    if p.sslmode != "prefer":
                        sock.close()
                        raise PgOperationalError(f"PostgreSQL server rejected TLS (sslmode={p.sslmode})")
                else:
                    sock.close()
                    raise PgOperationalError("Unexpected PostgreSQL SSLRequest response")
            self._sock = sock

        try:
            self._startup()
        except Exception:
            self.close()
            raise

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            try:
                chunk = self._sock.recv(max(4096, n - len(self._buf)))
            except OSError as exc:
                raise PgOperationalError(f"PostgreSQL receive failed: {exc}") from exc
            if not chunk:
                raise PgOperationalError("PostgreSQL server closed the connection unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_msg(self) -> tuple[bytes, bytes]:
        header = self._recv_exact(5)
        msg_type = header[:1]
        length = struct.unpack("!I", header[1:5])[0]
        if length < 4:
            raise PgOperationalError(f"Malformed PostgreSQL message length: {length}")
        payload = self._recv_exact(length - 4) if length > 4 else b""
        return msg_type, payload

    def _send_all(self, data: bytes) -> None:
        if self.closed or self._sock is None:
            raise PgOperationalError("PostgreSQL connection is closed")
        try:
            self._sock.sendall(data)
        except OSError as exc:
            raise PgOperationalError(f"PostgreSQL send failed: {exc}") from exc

    def _startup(self) -> None:
        p = self.params
        kv = [
            b"user",
            p.user.encode("utf-8"),
            b"database",
            p.dbname.encode("utf-8"),
            b"client_encoding",
            b"UTF8",
            b"application_name",
            b"hermes_kanban",
        ]
        body = struct.pack("!I", _PROTOCOL_V3) + b"\x00".join(kv) + b"\x00\x00"
        self._send_all(struct.pack("!I", len(body) + 4) + body)

        scram_state: dict[str, Any] = {}
        while True:
            msg_type, payload = self._read_msg()
            if msg_type == b"R":
                auth_code = struct.unpack("!I", payload[:4])[0]
                if auth_code == 0:
                    continue
                if auth_code == 3:
                    pw = p.password.encode("utf-8") + b"\x00"
                    self._send_all(_pack_msg(b"p", pw))
                elif auth_code == 10:
                    mechs_raw = payload[4:].split(b"\x00")
                    mechs = [m.decode("ascii", errors="ignore") for m in mechs_raw if m]
                    if "SCRAM-SHA-256" not in mechs:
                        raise PgOperationalError(f"Unsupported PostgreSQL SASL mechanisms: {mechs}")
                    client_nonce = base64.b64encode(secrets.token_bytes(18)).decode("ascii")
                    client_first_bare = f"n=,r={client_nonce}"
                    client_first = f"n,,{client_first_bare}".encode()
                    scram_state["nonce"] = client_nonce
                    scram_state["client_first_bare"] = client_first_bare
                    init_payload = (
                        b"SCRAM-SHA-256\x00"
                        + struct.pack("!I", len(client_first))
                        + client_first
                    )
                    self._send_all(_pack_msg(b"p", init_payload))
                elif auth_code == 11:
                    server_first = payload[4:].decode("utf-8")
                    attrs = dict(part.split("=", 1) for part in server_first.split(",") if "=" in part)
                    full_nonce = attrs.get("r", "")
                    if not full_nonce.startswith(scram_state.get("nonce", "\x00")):
                        raise PgOperationalError("SCRAM-SHA-256 nonce mismatch")
                    salt = base64.b64decode(attrs["s"])
                    iters = int(attrs["i"])
                    salted_pw = hashlib.pbkdf2_hmac("sha256", p.password.encode("utf-8"), salt, iters)
                    client_key = hmac.new(salted_pw, b"Client Key", hashlib.sha256).digest()
                    stored_key = hashlib.sha256(client_key).digest()
                    client_final_no_proof = f"c=biws,r={full_nonce}"
                    auth_msg = f"{scram_state['client_first_bare']},{server_first},{client_final_no_proof}".encode()
                    client_sig = hmac.new(stored_key, auth_msg, hashlib.sha256).digest()
                    proof = bytes(a ^ b for a, b in zip(client_key, client_sig))
                    server_key = hmac.new(salted_pw, b"Server Key", hashlib.sha256).digest()
                    scram_state["expected_server_sig"] = hmac.new(server_key, auth_msg, hashlib.sha256).digest()
                    client_final = f"{client_final_no_proof},p={base64.b64encode(proof).decode('ascii')}".encode()
                    self._send_all(_pack_msg(b"p", client_final))
                elif auth_code == 12:
                    server_final = payload[4:].decode("utf-8")
                    attrs = dict(part.split("=", 1) for part in server_final.split(",") if "=" in part)
                    sig_b64 = attrs.get("v", "")
                    expected = scram_state.get("expected_server_sig")
                    if expected is None or not hmac.compare_digest(base64.b64decode(sig_b64), expected):
                        raise PgOperationalError("SCRAM-SHA-256 server signature verification failed")
                else:
                    raise PgOperationalError(f"Unsupported PostgreSQL auth code: {auth_code}")
            elif msg_type == b"K":
                if len(payload) >= 4:
                    self.backend_pid = struct.unpack("!I", payload[:4])[0]
            elif msg_type in (b"S", b"N"):
                continue
            elif msg_type == b"E":
                sqlstate, msg, detail = _parse_error_fields(payload)
                raise map_pg_error(msg, sqlstate=sqlstate, detail=detail)
            elif msg_type == b"Z":
                self._tx_status = payload[:1] or b"I"
                return

    def execute_query(
        self,
        sql: str,
        params: Sequence[Any] = (),
    ) -> tuple[list[str], list[tuple[Any, ...]], int]:
        """Execute SQL and return ``(column_names, rows, rowcount)``."""
        with self._lock:
            if self.closed:
                raise PgOperationalError("PostgreSQL connection is closed")
            if not params:
                return self._execute_simple(sql)
            return self._execute_extended(sql, params)

    def _execute_simple(self, sql: str) -> tuple[list[str], list[tuple[Any, ...]], int]:
        self._send_all(_pack_msg(b"Q", sql.encode("utf-8") + b"\x00"))
        col_specs: list[tuple[str, int]] = []
        rows: list[tuple[Any, ...]] = []
        rowcount = -1
        pending_err: sqlite3.Error | None = None
        while True:
            msg_type, payload = self._read_msg()
            if msg_type == b"T":
                col_specs = _parse_row_description(payload)
                rows = []
            elif msg_type == b"D":
                rows.append(_parse_data_row(payload, col_specs))
            elif msg_type == b"C":
                tag = payload.rstrip(b"\x00").decode("utf-8", errors="replace")
                rc = _parse_command_rowcount(tag)
                if rc >= 0:
                    rowcount = rc
            elif msg_type in (b"I", b"N", b"S"):
                continue
            elif msg_type == b"E":
                sqlstate, msg, detail = _parse_error_fields(payload)
                if pending_err is None:
                    pending_err = map_pg_error(msg, sqlstate=sqlstate, detail=detail)
            elif msg_type == b"Z":
                self._tx_status = payload[:1] or b"I"
                break
        if pending_err is not None:
            raise pending_err
        return [name for name, _ in col_specs], rows, rowcount

    def _execute_extended(
        self,
        sql: str,
        params: Sequence[Any],
    ) -> tuple[list[str], list[tuple[Any, ...]], int]:
        encoded = [_encode_param(v) for v in params]
        parse_payload = b"\x00" + sql.encode("utf-8") + b"\x00" + struct.pack("!h", len(encoded))
        for oid, _ in encoded:
            parse_payload += struct.pack("!I", oid)

        bind_payload = (
            b"\x00\x00"  # unnamed portal, unnamed statement
            + struct.pack("!h", 0)  # all parameter formats text
            + struct.pack("!h", len(encoded))
        )
        for _oid, raw in encoded:
            bind_payload += struct.pack("!i", len(raw)) + raw
        bind_payload += struct.pack("!h", 0)  # all result formats text

        describe_payload = b"P\x00"
        execute_payload = b"\x00" + struct.pack("!i", 0)  # unlimited rows

        pipeline = (
            _pack_msg(b"P", parse_payload)
            + _pack_msg(b"B", bind_payload)
            + _pack_msg(b"D", describe_payload)
            + _pack_msg(b"E", execute_payload)
            + _pack_msg(b"S", b"")
        )
        self._send_all(pipeline)

        col_specs: list[tuple[str, int]] = []
        rows: list[tuple[Any, ...]] = []
        rowcount = -1
        pending_err: sqlite3.Error | None = None
        while True:
            msg_type, payload = self._read_msg()
            if msg_type in (b"1", b"2", b"n", b"s", b"I", b"N", b"S"):
                continue
            if msg_type == b"T":
                col_specs = _parse_row_description(payload)
            elif msg_type == b"D":
                rows.append(_parse_data_row(payload, col_specs))
            elif msg_type == b"C":
                tag = payload.rstrip(b"\x00").decode("utf-8", errors="replace")
                rc = _parse_command_rowcount(tag)
                if rc >= 0:
                    rowcount = rc
            elif msg_type == b"E":
                sqlstate, msg, detail = _parse_error_fields(payload)
                if pending_err is None:
                    pending_err = map_pg_error(msg, sqlstate=sqlstate, detail=detail)
            elif msg_type == b"Z":
                self._tx_status = payload[:1] or b"I"
                break
        if pending_err is not None:
            raise pending_err
        return [name for name, _ in col_specs], rows, rowcount

    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
            sock = self._sock
            self._sock = None
            if sock is not None:
                try:
                    sock.sendall(_pack_msg(b"X", b""))
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass
