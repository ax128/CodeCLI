"""
项目统一日志。

用法：
    from cli_orchestrator.logger import logger
    logger.info("started")
    logger.error("failed: %s", err)

日志文件: logs/codecli_YYYYMMDD.log，单文件上限 10MB 自动轮转。
"""

import logging
import os
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler

LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs")

_fmt = logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

logger = logging.getLogger("codecli")
logger.setLevel(logging.DEBUG)


def _make_file_handler() -> RotatingFileHandler | None:
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        date_str = datetime.now().strftime("%Y%m%d")
        path = os.path.join(LOG_DIR, f"codecli_{date_str}.log")
        fh = RotatingFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
        fh.setFormatter(_fmt)
        return fh
    except OSError as e:
        # Fall back to stderr-only logging if file handler fails
        print(f"Warning: cannot create log file in {LOG_DIR}: {e}", file=sys.stderr)
        return None


_fh = _make_file_handler()
if _fh:
    logger.addHandler(_fh)

# Console handler — off by default
_ch = None


def enable_console(level: int = logging.INFO):
    global _ch
    if _ch is None:
        _ch = logging.StreamHandler(sys.stdout)
        _ch.setFormatter(_fmt)
    _ch.setLevel(level)
    if _ch not in logger.handlers:
        logger.addHandler(_ch)


def disable_console():
    if _ch and _ch in logger.handlers:
        logger.removeHandler(_ch)


# --- P2-2: 统一日志与审计字段 ---

def audit_extra(
    request_id: str | None = None,
    session_id: int | None = None,
    provider: str | None = None,
    external_session_id: str | None = None,
    turn_id: str | None = None,
    error_code: str | None = None,
    approval_type: str | None = None,
    **kwargs: object,
) -> dict[str, object]:
    """Build extra dict for structured/audit logging. Pass to logger.info(..., extra=audit_extra(...))."""
    out: dict[str, object] = dict(kwargs)
    if request_id is not None:
        out["request_id"] = request_id
    if session_id is not None:
        out["session_id"] = session_id
    if provider is not None:
        out["provider"] = provider
    if external_session_id is not None:
        out["external_session_id"] = external_session_id
    if turn_id is not None:
        out["turn_id"] = turn_id
    if error_code is not None:
        out["error_code"] = error_code
    if approval_type is not None:
        out["approval_type"] = approval_type
    return out
