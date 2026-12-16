"""记录机器人自己发出去的消息 id / ref_idx（持久化到 localstore）。

官方 QQ 回复消息时：
- 事件里经常不下发 ``msg_elements`` 或 ``QQReplyMessage.author``，导致适配器认不出
  「被回复的那条是机器人发的」；
- 会话缓冲 :mod:`.buffer` 只有最近一两百条且不落库，重启或热群翻篇后就查不到了；
- 除 ``chat`` 之外（Worker 交付卡片、``zssm``、``bili_parser``、``/hhsh`` 等）发出的
  消息也不会进 ``recorder``。

这里通过 ``Bot.on_called_api`` 统一记下本进程各机器人发出去的消息 id / ``ref_idx``
（含 QQ 官方、QQ 频道、Discord、飞书），并在 localstore 里留最近若干条，回复判断
就能可靠地认出「对方回复的是我们发过的消息」。
"""

from collections import OrderedDict
import json
from pathlib import Path
from typing import Any

from nonebot import logger, require
from nonebot.adapters import Bot

require("nonebot_plugin_localstore")
import nonebot_plugin_localstore as store

MAX_SENT_REFS = 2000
"""最多记住多少条机器人发出的消息 id/ref_idx，超出后淘汰最久未命中的"""

_QQ_SEND_APIS = frozenset(
    {
        "post_group_messages",
        "post_c2c_messages",
        "post_messages",
        "post_dms_messages",
    }
)
_DISCORD_SEND_APIS = frozenset({"create_message"})


def _extract_ids(api: str, data: dict[str, Any], result: Any) -> list[str]:
    """从发送消息 API 的返回对象里抽出所有可用于回复匹配的消息 id / ref_idx。"""
    if result is None:
        return []

    ids: list[str] = []

    if api in _QQ_SEND_APIS:
        if ref_idx := getattr(getattr(result, "ext_info", None), "ref_idx", None):
            ids.append(str(ref_idx))
        if msg_id := getattr(result, "id", None):
            ids.append(str(msg_id))
        return ids

    if api in _DISCORD_SEND_APIS:
        if msg_id := getattr(result, "id", None):
            ids.append(str(msg_id))
        return ids

    # 飞书：POST im/v1/messages 或 im/v1/messages/{id}/reply
    if (
        isinstance(result, dict)
        and data.get("method") == "POST"
        and api.startswith("im/v1/messages")
    ):
        data_field = result.get("data")
        payload = data_field if isinstance(data_field, dict) else result
        for key in ("message_id", "msg_id", "id"):
            if (value := payload.get(key)) is not None:
                ids.append(str(value))
                break
        return ids

    return ids


class SentRefStore:
    """按 ``(bot_id, ref_id)`` 记住机器人发过的消息标识，持久化到 localstore。"""

    def __init__(self, *, max_entries: int = MAX_SENT_REFS) -> None:
        self.max_entries = max_entries
        self._refs: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._file: Path | None = None
        self._loaded = False

    def _resolve_file(self) -> Path | None:
        if self._file is not None:
            return self._file
        try:
            self._file = store.get_plugin_data_file("sent_refs.json")
        except Exception:
            return None
        return self._file

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        file = self._resolve_file()
        if file is None or not file.exists():
            return
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except Exception as e:
            logger.opt(exception=e).warning(f"已发消息索引读取失败：{file}")
            return
        if not isinstance(raw, list):
            return
        for item in raw[-self.max_entries :]:
            if isinstance(item, list) and len(item) == 2:
                bot_id, ref_id = str(item[0]), str(item[1])
                if bot_id and ref_id:
                    self._refs[(bot_id, ref_id)] = None

    def _save(self) -> None:
        file = self._resolve_file()
        if file is None:
            return
        try:
            file.parent.mkdir(parents=True, exist_ok=True)
            tmp = file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    [[bot_id, ref_id] for bot_id, ref_id in self._refs],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            tmp.replace(file)
        except Exception as e:
            logger.opt(exception=e).debug(f"已发消息索引写入失败：{file}")

    def record(self, bot_id: str, *ref_ids: str) -> None:
        self._ensure_loaded()
        changed = False
        bot_key = str(bot_id)
        for ref_id in ref_ids:
            if not ref_id:
                continue
            key = (bot_key, str(ref_id))
            self._refs[key] = None
            self._refs.move_to_end(key)
            changed = True
        if not changed:
            return
        while len(self._refs) > self.max_entries:
            self._refs.popitem(last=False)
        self._save()

    def contains(self, bot_id: str, ref_id: str) -> bool:
        if not ref_id:
            return False
        self._ensure_loaded()
        key = (str(bot_id), str(ref_id))
        if key in self._refs:
            self._refs.move_to_end(key)
            return True
        return False


sent_refs = SentRefStore()


@Bot.on_called_api
async def _track_sent_messages(
    bot: Bot,
    exception: Exception | None,
    api: str,
    data: dict[str, Any],
    result: Any,
) -> None:
    if exception is not None:
        return
    if ids := _extract_ids(api, data, result):
        sent_refs.record(bot.self_id, *ids)
