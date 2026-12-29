"""TTS 队列便捷函数：其他模块直接调用，不用关心单例。"""
from __future__ import annotations

from butler.logging_setup import get_logger
from butler.tts.singleton import get_queue

logger = get_logger("butler.tts.helper")


def _current_trace_id() -> str:
    """从 contextvar 取当前 trace_id（agent.py 里设置的）。"""
    try:
        from butler.core.agent import _current_trace_id
        return _current_trace_id.get() or ""
    except Exception:
        return ""


def enqueue_tts(text: str, *, priority: int = 3, device_id: str | None = None,
                device_ref: str = "", room: str = "", member: str = "",
                override_quiet: bool = True, trace_id: str = "",
                engine: str | None = None, source: str = "") -> bool:
    """往 TTS 队列塞一条消息。队列未初始化时 fallback 返回 False。

    `device_id`＝小爱云端 ubus id（播放腿直接吃）；`device_ref`＝登记表内部 id／HA entity_id，
    由 `tts/adapter.py` 解析成 ubus id（2026-12-12 AF-847，inbox `device` 定向播报用）。
    """
    q = get_queue()
    if q is None:
        logger.warning("TTS queue not initialized, enqueue skipped: %.30s", text)
        return False
    tid = trace_id or _current_trace_id()
    r = q.enqueue(text, priority=priority, device_id=device_id,
                  device_ref=device_ref,
                  room=room, member=member, override_quiet=override_quiet,
                  trace_id=tid, engine=engine, source=source)
    if r.accepted:
        logger.info("TTS enqueued P%d trace=%s: %.30s", priority, tid, text)
    else:
        logger.info("TTS enqueue rejected (%s): %.30s", r.reason, text)
    return r.accepted
