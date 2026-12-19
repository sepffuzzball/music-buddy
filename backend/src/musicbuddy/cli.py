"""Command line entrypoint: musicbuddy {web,migrate,worker}."""

from __future__ import annotations

import argparse
import copy
import ctypes
import errno
import json
import logging
import logging.config
import os
import re
import shutil
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
from uvicorn.config import LOGGING_CONFIG
from uvicorn.logging import AccessFormatter, DefaultFormatter

from musicbuddy.core import settings_store
from musicbuddy.core.config import Settings, load_settings
from musicbuddy.core.fsutil import DIRECTORY_FSYNC_ERRNOS
from musicbuddy.db.session import (
    create_engine_from_url,
    make_session_factory,
    run_migrations,
    seed_bootstrap_admin,
)
from musicbuddy.jobs.worker import run_worker
from musicbuddy.main import create_app

_PLEX_WEBHOOK_PATH_RE = re.compile(r"^(/hooks/plex/)[^/]+")
_REDACTED = "[redacted]"
_SECRET_FIELD_NAMES = {
    "api_key",
    "api-key",
    "apikey",
    "api_secret",
    "api-key-secret",
    "api_sig",
    "authorization",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "session",
    "session_key",
    "sessionkey",
    "sk",
    "secret",
    "password",
}
_AUTH_VALUE_RE = re.compile(
    r"(?i)(?P<prefix>\bauthorization['\"]?\s*[:=]\s*['\"]?)"
    r"(?P<value>(?!%)(?:(?:Bearer|Token|Basic)\s+)?"
    r"(?:\[redacted\]|[^'\"\s,}\[\]]+))"
)
_SECRET_PARAM_RE = re.compile(
    r"(?i)(?P<key>(?<![A-Za-z0-9_])"
    r"(?:api[_-]?key|api_sig|access_token|refresh_token|id_token|"
    r"session_key|sessionkey|session|sk|token))"
    r"(?P<sep>['\"]?\s*[:=]\s*)(?P<quote>['\"]?)"
    r"(?P<value>(?!%)(?:\[redacted\]|[^'\"\s&,}\[\]]+))(?P=quote)"
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(?P<scheme>Bearer|Token)\s+"
    r"(?P<value>(?!%)(?:\[redacted\]|[A-Za-z0-9._~+/-]{4,}=*))"
)


def _redact_text(value: str) -> str:
    result = _AUTH_VALUE_RE.sub(
        lambda match: f"{match.group('prefix')}{_REDACTED}", value
    )
    result = _SECRET_PARAM_RE.sub(
        lambda match: (
            f"{match.group('key')}{match.group('sep')}"
            f"{match.group('quote')}{_REDACTED}{match.group('quote')}"
        ),
        result,
    )
    return _BEARER_TOKEN_RE.sub(
        lambda match: f"{match.group('scheme')} {_REDACTED}", result
    )


def _redact_argument(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, Mapping):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            key_text = str(key).strip().lower()
            if key_text in _SECRET_FIELD_NAMES and item is not None:
                redacted[key] = _REDACTED
            else:
                redacted[key] = _redact_argument(item)
        return redacted
    if isinstance(value, tuple):
        return tuple(_redact_argument(item) for item in value)
    if isinstance(value, list):
        return [_redact_argument(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _redact_text(str(value))


def _redact_field(key: str, value: Any) -> Any:
    if key.strip().lower() in _SECRET_FIELD_NAMES and value is not None:
        return _REDACTED
    return _redact_argument(value)


class SecretRedactingFilter(logging.Filter):
    """Remove API keys, tokens, authorization headers and session keys."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact_text(record.msg)
        elif record.msg is not None:
            record.msg = _redact_text(str(record.msg))
        record.args = _redact_argument(record.args)
        return True


class SecretRedactingFormatter(logging.Formatter):
    """Formatter that redacts secrets in formatted exceptions and stacks."""

    def format(self, record: logging.LogRecord) -> str:
        if record.exc_text:
            record.exc_text = _redact_text(record.exc_text)
        return super().format(record)

    def formatException(self, ei: Any) -> str:
        return _redact_text(super().formatException(ei))

    def formatStack(self, stack_info: str) -> str:
        return _redact_text(super().formatStack(stack_info))


class SecretRedactingDefaultFormatter(SecretRedactingFormatter, DefaultFormatter):
    """Uvicorn default formatter with secret redaction for tracebacks."""


class QuerylessAccessFormatter(SecretRedactingFormatter, AccessFormatter):
    """Access log formatter that never logs query strings or webhook secrets."""

    def formatMessage(self, record: logging.LogRecord) -> str:
        record = copy.copy(record)
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            path = str(args[2]).split("?", 1)[0]
            path = _PLEX_WEBHOOK_PATH_RE.sub(r"\1[redacted]", path)
            record.args = (*args[:2], path, *args[3:])
        return super().formatMessage(record)


_LOG_RECORD_SKIP = frozenset(
    {
        "args",
        "asctime",
        "color_message",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


def _json_timestamp(record: logging.LogRecord) -> str:
    created = datetime.fromtimestamp(record.created, UTC)
    return created.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class JsonLogFormatter(SecretRedactingFormatter):
    """One JSON object per line, with secret redaction for every field."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _json_timestamp(record),
            "level": record.levelname,
            "logger": record.name,
            "msg": _redact_text(record.getMessage()),
        }
        for key, value in record.__dict__.items():
            if key in _LOG_RECORD_SKIP:
                continue
            payload[key] = _redact_field(key, value)
        exc_text: str | None = None
        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
        elif record.exc_text:
            exc_text = _redact_text(record.exc_text)
        if exc_text:
            payload["exc"] = exc_text
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        return json.dumps(
            payload, ensure_ascii=True, default=str, separators=(",", ":")
        )


class JsonAccessFormatter(SecretRedactingFormatter):
    """Uvicorn access log formatter that emits one JSON line per request."""

    def format(self, record: logging.LogRecord) -> str:
        args = record.args if isinstance(record.args, tuple) else ()
        extra = record.__dict__
        client_raw = extra.get("client", args[0] if len(args) > 0 else "")
        method_raw = extra.get("method", args[1] if len(args) > 1 else "")
        path_raw = extra.get("path", args[2] if len(args) > 2 else "")
        status_raw = extra.get("status", args[4] if len(args) > 4 else "")
        duration_raw = extra.get("duration_ms", args[5] if len(args) > 5 else 0.0)
        path = str(path_raw).split("?", 1)[0]
        path = _PLEX_WEBHOOK_PATH_RE.sub(r"\1[redacted]", path)
        path = _redact_text(path)
        method = _redact_text(str(method_raw))
        client = _redact_text(str(client_raw))
        status: int | str
        try:
            status = int(status_raw)
        except (TypeError, ValueError):
            status = _redact_text(str(status_raw))
        try:
            duration_ms = float(duration_raw)
        except (TypeError, ValueError):
            duration_ms = 0.0
        payload: dict[str, Any] = {
            "ts": _json_timestamp(record),
            "level": record.levelname,
            "logger": record.name,
            "msg": f"{method} {path} {status}",
            "method": method,
            "path": path,
            "status": status,
            "duration_ms": round(duration_ms, 3),
            "client": client,
        }
        return json.dumps(
            payload, ensure_ascii=True, default=str, separators=(",", ":")
        )


def queryless_log_config(log_format: str = "json") -> dict[str, Any]:
    config: dict[str, Any] = copy.deepcopy(LOGGING_CONFIG)
    if str(log_format).strip().lower() == "text":
        config["formatters"]["default"]["()"] = (
            "musicbuddy.cli.SecretRedactingDefaultFormatter"
        )
        config["formatters"]["access"]["()"] = (
            "musicbuddy.cli.QuerylessAccessFormatter"
        )
    else:
        config["formatters"]["default"] = {
            "()": "musicbuddy.cli.JsonLogFormatter"
        }
        config["formatters"]["access"] = {
            "()": "musicbuddy.cli.JsonAccessFormatter"
        }
    config.setdefault("filters", {})["redact_secrets"] = {
        "()": "musicbuddy.cli.SecretRedactingFilter"
    }
    for handler in config.get("handlers", {}).values():
        filters = list(handler.get("filters", []))
        if "redact_secrets" not in filters:
            filters.append("redact_secrets")
        handler["filters"] = filters
    loggers = config.setdefault("loggers", {})
    for name in ("httpx", "httpcore", "requests", "urllib3"):
        entry = loggers.setdefault(name, {})
        entry["level"] = "WARNING"
        entry["filters"] = ["redact_secrets"]
        entry.setdefault("propagate", True)
    config["root"] = {"level": "INFO", "handlers": ["default"]}
    return config


def configure_logging(
    config: dict[str, Any] | None = None,
    log_format: str = "json",
) -> None:
    """Install the redacting logging configuration for non-uvicorn commands."""
    logging.config.dictConfig(
        config if config is not None else queryless_log_config(log_format)
    )


def uvicorn_run_options(settings: Settings) -> dict[str, Any]:
    options: dict[str, Any] = {
        "proxy_headers": False,
        "log_config": queryless_log_config(settings.log_format),
    }
    trusted = settings.trusted_proxy_ip_list
    if trusted:
        options["proxy_headers"] = True
        options["forwarded_allow_ips"] = ",".join(trusted)
    return options


def _migrate_and_seed(settings: Settings) -> None:
    if settings.demo_mode:
        return
    run_migrations(settings.database_url)
    engine = create_engine_from_url(settings.database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            settings_store.encrypt_legacy(db, settings.app_key)
        seed_bootstrap_admin(factory, settings)
    finally:
        engine.dispose()


_FSCHECK_OK = "OK"
_FSCHECK_FAIL = "FAIL"
_FSCHECK_UNSUPPORTED = "UNSUPPORTED"
_FSCHECK_INFO = "INFO"
_FSCHECK_UNSUPPORTED_RENAME_ERRNOS = frozenset(
    {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
)
_FSCHECK_LINK_FALLBACK_ERRNOS = frozenset(
    {errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK}
)
_FSCHECK_CHMOD_ERRNOS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP})
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2


@dataclass
class FsCheckResult:
    check: str
    status: str
    errno_name: str
    detail: str


def _fscheck_errno_name(code: int | None) -> str:
    if code is None:
        return "-"
    return errno.errorcode.get(code, str(code))


def _fscheck_create_file(base: Path, name: str) -> Path:
    path = base / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        os.write(fd, b"musicbuddy-fscheck")
    finally:
        os.close(fd)
    return path


def _fscheck_renameat2(base: Path, flags: int, label: str) -> FsCheckResult:
    first = base / f"{label}-first"
    second = base / f"{label}-second"
    try:
        first.write_bytes(b"first")
        second.write_bytes(b"second")
    except OSError as exc:
        return FsCheckResult(label, _FSCHECK_FAIL, _fscheck_errno_name(exc.errno), str(exc))
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        return FsCheckResult(label, _FSCHECK_UNSUPPORTED, "ENOSYS", "renameat2 missing")
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    ctypes.set_errno(0)
    result = renameat2(
        _AT_FDCWD,
        os.fsencode(first),
        _AT_FDCWD,
        os.fsencode(second),
        flags,
    )
    if result == 0:
        return FsCheckResult(label, _FSCHECK_OK, "-", "supported")
    code = ctypes.get_errno()
    errno_name = _fscheck_errno_name(code)
    if flags == _RENAME_NOREPLACE and code == errno.EEXIST:
        return FsCheckResult(label, _FSCHECK_OK, "-", "supported (EEXIST as expected)")
    if code in _FSCHECK_UNSUPPORTED_RENAME_ERRNOS:
        return FsCheckResult(
            label, _FSCHECK_UNSUPPORTED, errno_name, os.strerror(code)
        )
    return FsCheckResult(label, _FSCHECK_FAIL, errno_name, os.strerror(code))


def _fscheck_target(
    path: Path, library_path: Path, staging_path: Path
) -> list[FsCheckResult]:
    base = path / f".mb-fscheck-{uuid.uuid4().hex}"
    try:
        base.mkdir()
    except OSError as exc:
        return [
            FsCheckResult(
                "temp directory",
                _FSCHECK_FAIL,
                _fscheck_errno_name(exc.errno),
                str(exc),
            )
        ]
    results: list[FsCheckResult] = []
    try:
        try:
            probe = base / "probe.bin"
            fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                os.write(fd, b"musicbuddy-fscheck")
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            results.append(
                FsCheckResult(
                    "create+write+file fsync",
                    _FSCHECK_FAIL,
                    _fscheck_errno_name(exc.errno),
                    str(exc),
                )
            )
        else:
            results.append(
                FsCheckResult("create+write+file fsync", _FSCHECK_OK, "-", "ok")
            )

        try:
            chmod_file = _fscheck_create_file(base, "chmod.bin")
            os.chmod(chmod_file, 0o600)
        except OSError as exc:
            status = (
                _FSCHECK_UNSUPPORTED
                if exc.errno in _FSCHECK_CHMOD_ERRNOS
                else _FSCHECK_FAIL
            )
            results.append(
                FsCheckResult(
                    "chmod", status, _fscheck_errno_name(exc.errno), str(exc)
                )
            )
        else:
            results.append(FsCheckResult("chmod", _FSCHECK_OK, "-", "ok"))

        try:
            owner_file = base / "probe.bin"
            if not owner_file.exists():
                owner_file = _fscheck_create_file(base, "owner.bin")
            info = os.stat(owner_file)
            process = f"{os.getuid()}:{os.getgid()}"
            owner = f"{info.st_uid}:{info.st_gid}"
            if owner == process:
                results.append(
                    FsCheckResult(
                        "owner uid:gid",
                        _FSCHECK_OK,
                        "-",
                        f"file {owner} matches process {process}",
                    )
                )
            else:
                results.append(
                    FsCheckResult(
                        "owner uid:gid",
                        _FSCHECK_INFO,
                        "-",
                        f"file {owner} differs from process {process}",
                    )
                )
        except OSError as exc:
            results.append(
                FsCheckResult(
                    "owner uid:gid",
                    _FSCHECK_FAIL,
                    _fscheck_errno_name(exc.errno),
                    str(exc),
                )
            )

        try:
            link_source = _fscheck_create_file(base, "link-source.bin")
            os.link(link_source, base / "link-target.bin")
        except OSError as exc:
            status = (
                _FSCHECK_UNSUPPORTED
                if exc.errno in _FSCHECK_LINK_FALLBACK_ERRNOS
                else _FSCHECK_FAIL
            )
            results.append(
                FsCheckResult(
                    "hard link", status, _fscheck_errno_name(exc.errno), str(exc)
                )
            )
        else:
            results.append(FsCheckResult("hard link", _FSCHECK_OK, "-", "ok"))

        try:
            rename_source = _fscheck_create_file(base, "rename-source.bin")
            os.rename(rename_source, base / "rename-target.bin")
        except OSError as exc:
            results.append(
                FsCheckResult(
                    "rename",
                    _FSCHECK_FAIL,
                    _fscheck_errno_name(exc.errno),
                    str(exc),
                )
            )
        else:
            results.append(FsCheckResult("rename", _FSCHECK_OK, "-", "ok"))

        results.append(
            _fscheck_renameat2(base, _RENAME_NOREPLACE, "renameat2 NOREPLACE")
        )
        results.append(
            _fscheck_renameat2(base, _RENAME_EXCHANGE, "renameat2 EXCHANGE")
        )

        try:
            dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            dir_fd = os.open(base, dir_flags)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as exc:
            status = (
                _FSCHECK_UNSUPPORTED
                if exc.errno in DIRECTORY_FSYNC_ERRNOS
                else _FSCHECK_FAIL
            )
            results.append(
                FsCheckResult(
                    "directory fsync",
                    status,
                    _fscheck_errno_name(exc.errno),
                    str(exc),
                )
            )
        else:
            results.append(FsCheckResult("directory fsync", _FSCHECK_OK, "-", "ok"))

        try:
            library_dev = os.stat(library_path).st_dev
            staging_dev = os.stat(staging_path).st_dev
        except OSError as exc:
            results.append(
                FsCheckResult(
                    "cross-device (staging -> library)",
                    _FSCHECK_UNSUPPORTED,
                    _fscheck_errno_name(exc.errno),
                    str(exc),
                )
            )
        else:
            if library_dev == staging_dev:
                detail = f"same device ({library_dev})"
            else:
                detail = (
                    f"different devices (staging {staging_dev}, library {library_dev})"
                )
            results.append(
                FsCheckResult(
                    "cross-device (staging -> library)",
                    _FSCHECK_OK,
                    "-",
                    detail,
                )
            )
    finally:
        shutil.rmtree(base, ignore_errors=True)
    return results


def _print_fscheck_table(label: str, results: list[FsCheckResult]) -> None:
    print(f"Filesystem check: {label}")
    rows = [
        (result.check, result.status, result.errno_name, result.detail)
        for result in results
    ]
    headers = ("check", "status", "errno", "detail")
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        for index in range(len(headers))
    ]
    print("  ".join(headers[index].ljust(widths[index]) for index in range(4)))
    print("  ".join("-" * widths[index] for index in range(4)))
    for row in rows:
        print("  ".join(row[index].ljust(widths[index]) for index in range(4)))
    print()


def _run_fscheck(
    targets: list[Path], library_path: Path, staging_path: Path
) -> int:
    exit_code = 0
    for target in targets:
        results = _fscheck_target(target, library_path, staging_path)
        _print_fscheck_table(str(target), results)
        if any(result.status == _FSCHECK_FAIL for result in results):
            exit_code = 1
    return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="musicbuddy")
    sub = parser.add_subparsers(dest="command", required=True)
    web = sub.add_parser("web", help="Run the web/API server")
    web.add_argument("--host", default="0.0.0.0")
    web.add_argument("--port", type=int, default=8080)
    migrate = sub.add_parser("migrate", help="Run database migrations")
    migrate.add_argument("--noop", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("worker", help="Run the Procrastinate worker")
    fscheck = sub.add_parser(
        "fscheck", help="Check filesystem support for library publishing"
    )
    fscheck.add_argument("path", nargs="?", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings()
    if args.command == "web":
        app = create_app(settings)
        uvicorn.run(app, host=args.host, port=args.port, **uvicorn_run_options(settings))
        return 0
    if args.command == "migrate":
        configure_logging(log_format=settings.log_format)
        _migrate_and_seed(settings)
        return 0
    if args.command == "worker":
        configure_logging(log_format=settings.log_format)
        if settings.demo_mode:
            return 0
        _migrate_and_seed(settings)
        run_worker(settings.database_url)
        return 0
    if args.command == "fscheck":
        library_path = Path(settings.library_path)
        staging_path = Path(settings.staging_path)
        targets = [Path(args.path)] if args.path is not None else [library_path, staging_path]
        return _run_fscheck(targets, library_path, staging_path)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
