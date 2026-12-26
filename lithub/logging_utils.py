"""Log redaction: bearer tokens and API tokens never reach log output.

Install :func:`install_log_redaction` early in every entry point (CLI, app,
uvicorn, and package import) and call :func:`redact` wherever a free-form
string could carry an Authorization header or token.

The filter is installed on logger objects **and their handlers**, and a
global :class:`logging.LogRecord` factory sanitizes the record message, args,
exception traceback text (``exc_text``) and stack info at creation time, so
records propagated from child loggers (e.g. ``lithub.errors`` / ``lithub.main``)
are covered too.
"""
from __future__ import annotations

import logging
import re
import traceback

_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_TOKEN_RE = re.compile(r"\blh_[A-Za-z0-9_-]{16,}\b")
_QUERY_TOKEN_RE = re.compile(
    r"(?i)((?:token|access_token|authorization|execution_token|session_token|"
    r"execution_ticket|ticket|ui_session|ui_session_token|cli_tty|"
    r"cli_tty_token)=)[^&\s\"'\x00]+")
_HEADER_TOKEN_RE = re.compile(
    r"(?i)([\"']?(?:x-lithub-ui-session|x-lithub-cli-tty|execution_token|"
    r"session_token|execution_ticket|ticket|ui_session_token|cli_tty_token)"
    r"[\"']?\s*[:=]\s*[\"']?)[^\s,;}\"'\x00]+")
# printf-style format specifiers used by logging %-formatting (including
# mapping keys, flags, width/precision stars, length modifiers and %%)
_PRINTF_RE = re.compile(
    r"%(?:\([^)]*\))?[#0\- +]*(?:\*|\d+)?(?:\.(?:\*|\d+))?[hlL]?[diouxXeEfFgGcrsa%]")
_FMT_MARK = "\x00FMT%d\x00"


def redact(text) -> str:
    s = "" if text is None else str(text)
    s = _BEARER_RE.sub(r"\1***", s)
    s = _TOKEN_RE.sub("lh_***", s)
    s = _QUERY_TOKEN_RE.sub(r"\1***", s)
    s = _HEADER_TOKEN_RE.sub(r"\1***", s)
    return s


def _redact_template(template: str) -> str:
    """Redact literal tokens in a %-template while preserving placeholders.

    A naive redaction of ``"token=%s"`` would eat the ``%s`` placeholder.
    Mask printf format specifiers with a sentinel excluded from the redaction
    character classes, redact the literal text, then restore the exact
    placeholders so logging/uvicorn formatters still see the original format
    string and argument tuple.
    """
    masks: dict[str, str] = {}

    def _keep(m):
        key = _FMT_MARK % len(masks)
        masks[key] = m.group(0)
        return key

    masked = _PRINTF_RE.sub(_keep, template)
    cleaned = redact(masked)
    for key, original in masks.items():
        cleaned = cleaned.replace(key, original)
    return cleaned


def _redact_value(value):
    """Recursively redact strings inside logging args (tuple/list/dict)."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, tuple):
        return tuple(_redact_value(v) for v in value)
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    return value


def _sanitize_record(record: logging.LogRecord) -> None:
    try:
        # Keep the original template/args shape (uvicorn.access's
        # AccessFormatter unpacking record.args depends on it), but redact
        # literal tokens in the %-template (placeholder-aware) and every
        # string value inside args.  Runs in the global LogRecordFactory so
        # new child loggers and handlers created after install are covered.
        if isinstance(record.msg, str):
            record.msg = _redact_template(record.msg)
        elif record.msg is not None:
            record.msg = redact(str(record.msg))
        if record.args:
            record.args = _redact_value(record.args)
        exc_info = getattr(record, "exc_info", None)
        if exc_info:
            try:
                text = "".join(traceback.format_exception(*exc_info))
            except Exception:
                try:
                    text = str(exc_info[1])
                except Exception:
                    text = ""
            record.exc_text = redact(text)
        elif getattr(record, "exc_text", None):
            record.exc_text = redact(record.exc_text)
        stack_info = getattr(record, "stack_info", None)
        if isinstance(stack_info, str):
            record.stack_info = redact(stack_info)
    except Exception:
        pass


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        _sanitize_record(record)
        return True


_FACTORY_INSTALLED = False
_INSTALLED = False


def _install_record_factory() -> None:
    global _FACTORY_INSTALLED
    if _FACTORY_INSTALLED:
        return
    _FACTORY_INSTALLED = True
    original = logging.getLogRecordFactory()

    def _factory(*args, **kwargs):
        record = original(*args, **kwargs)
        _sanitize_record(record)
        return record

    logging.setLogRecordFactory(_factory)


def _add_filter(logger_or_handler) -> None:
    if not any(isinstance(f, RedactingFilter)
               for f in getattr(logger_or_handler, "filters", ())):
        logger_or_handler.addFilter(RedactingFilter())


def install_log_redaction(*, logger_names: tuple[str, ...] = (
        "", "uvicorn", "uvicorn.error", "uvicorn.access", "lithub",
        "lithub.api.legacy", "lithub.errors", "lithub.main")) -> None:
    _install_record_factory()
    global _INSTALLED
    _INSTALLED = True
    names = set(logger_names)
    # Attach filters to existing lithub / server loggers and their current
    # handlers.  New handlers added later are still safe because the global
    # LogRecordFactory sanitizes every record at creation time.
    for name, obj in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger) and (name in names
                                                or name.startswith("lithub")):
            names.add(name)
    for name in names:
        lg = logging.getLogger(name)
        _add_filter(lg)
        for handler in list(lg.handlers):
            _add_filter(handler)
    for handler in list(logging.getLogger().handlers):
        _add_filter(handler)


def uvicorn_log_config(level: str = "info") -> dict:
    """uvicorn dictConfig that writes every log line to stderr.

    CLI --json contracts require stdout to stay a single JSON document; the
    default uvicorn logging setup can attach to the current stdout when the
    logging config is built under redirection.
    """
    lvl = str(level or "info").upper()
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "()": "uvicorn.logging.DefaultFormatter",
                "fmt": "%(levelprefix)s %(message)s",
                "use_colors": False,
            },
            "access": {
                "()": "uvicorn.logging.AccessFormatter",
                "fmt": '%(client_addr)s - "%(request_line)s" %(status_code)s',
                "use_colors": False,
            },
        },
        "handlers": {
            "default": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stderr",
            },
            "access": {
                "formatter": "access",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stderr",
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": lvl,
                        "propagate": False},
            "uvicorn.error": {"level": lvl},
            "uvicorn.access": {"handlers": ["access"], "level": lvl,
                               "propagate": False},
        },
    }
