"""神仙道标准日志转 EventBus 桥接模块

透明捕获受管 Python logging 框架日志，自动提取关联账号别名，
并打包为规范事件通过 EventBus 发布，供前端 Web 控制台实时 SSE 流式消费。

@author Ateng
@since 2026-10-16
"""

import logging
import re
import time
from typing import Optional, Dict, Any

from core.events import EventBus

ALIAS_PATTERN = re.compile(r"^\[([^\]]+)\]")
SENSITIVE_KV_PATTERN = re.compile(
    r"((?:token|access_token|password|passwd|secret|hash_code|se_token)\s*[=:]\s*)([^&\s'\",;]+)",
    re.IGNORECASE,
)
BEARER_PATTERN = re.compile(r"(Bearer\s+)([^\s'\",;]+)", re.IGNORECASE)
IGNORED_LOGGER_PREFIXES = ("uvicorn", "asyncio", "urllib3", "httpcore", "httpx", "multipart")


def redact_sensitive_text(text: str) -> str:
    """对日志文本中的访问口令、密码与鉴权令牌进行统一脱敏"""
    if not text:
        return text
    masked = SENSITIVE_KV_PATTERN.sub(r"\1<REDACTED>", text)
    masked = BEARER_PATTERN.sub(r"\1<REDACTED>", masked)
    return masked


class UvicornTokenRedactFilter(logging.Filter):
    """Uvicorn 访问日志查询口令脱敏过滤器，避免 ?token= 明文落盘

    @author Ateng
    @since 2026-12-23
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str) and "token=" in record.msg:
                record.msg = redact_sensitive_text(record.msg)
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        redact_sensitive_text(a) if isinstance(a, str) else a
                        for a in record.args
                    )
                elif isinstance(record.args, dict):
                    record.args = {
                        k: redact_sensitive_text(v) if isinstance(v, str) else v
                        for k, v in record.args.items()
                    }
        except Exception:
            pass
        return True


def install_uvicorn_token_filter() -> None:
    """为 uvicorn.access 日志器幂等挂载口令脱敏过滤器"""
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, UvicornTokenRedactFilter) for f in access_logger.filters):
        access_logger.addFilter(UvicornTokenRedactFilter())


class EventBusLogHandler(logging.Handler):
    """日志流转 EventBus 的桥接处理器

    @author Ateng
    @since 2026-10-16
    """

    def __init__(self, event_bus: EventBus, level: int = logging.INFO) -> None:
        """初始化日志桥接器

        Args:
            event_bus: 全局事件总线实例。
            level: 捕获的最低日志级别。
        """
        super().__init__(level=level)
        self.event_bus = event_bus

    def emit(self, record: logging.LogRecord) -> None:
        """格式化单条日志记录、脱敏敏感字段并分发至 EventBus"""
        try:
            if record.name.startswith(IGNORED_LOGGER_PREFIXES):
                return
            raw_msg = record.getMessage()
            msg = redact_sensitive_text(self.format(record) if self.formatter else raw_msg)

            # 1. 尝试从 record 显式属性中提取 alias，其次从消息头 [alias] 中解析
            alias: Optional[str] = getattr(record, "alias", None)
            if not alias:
                match = ALIAS_PATTERN.match(raw_msg)
                if match:
                    alias = match.group(1)

            payload: Dict[str, Any] = {
                "type": "log",
                "alias": alias,
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
                "timestamp": record.created or time.time(),
            }
            self.event_bus.publish("log", payload)
        except Exception:
            self.handleError(record)


def attach_log_bridge(
    event_bus: EventBus,
    logger_name: Optional[str] = None,
    level: int = logging.INFO,
) -> EventBusLogHandler:
    """为指定日志记录器挂载 EventBus 桥接处理器

    Args:
        event_bus: 全局事件总线实例。
        logger_name: 待挂载的 logger 名称（为 None 时挂载至 root logger）。
        level: 日志级别。

    Returns:
        已挂载的 EventBusLogHandler 实例。
    """
    target_logger = logging.getLogger(logger_name)
    handler = EventBusLogHandler(event_bus=event_bus, level=level)
    target_logger.addHandler(handler)
    return handler


def detach_log_bridge(
    handler: EventBusLogHandler,
    logger_name: Optional[str] = None,
) -> None:
    """卸载已挂载的 EventBus 桥接处理器

    Args:
        handler: 待卸载的处理器实例。
        logger_name: 对应的 logger 名称。
    """
    target_logger = logging.getLogger(logger_name)
    target_logger.removeHandler(handler)
