import json
from typing import Literal

from nonebot import get_driver, get_plugin_config, logger
import nonebot_plugin_localstore as store
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_ai.settings import ModelSettings

from src.providers.llm import ModelEndpoint, list_models, resolve_endpoint
from src.providers.settings import register


class ScopedConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    model: str | None = Field(default=None, json_schema_extra={"model_ref": True})
    """对话使用的模型（模型注册表里的别名）；未配置时插件不响应。
    也可以用 /llm model 切换"""
    name: str = ""
    """自称；留空则取全局 NICKNAME 的第一个"""
    prompt: str = Field(
        default="", json_schema_extra={"prompt": True, "multiline": True}
    )
    """追加在内置要求之后的人设"""
    context_size: int = Field(default=25, gt=0)
    """拼进提示词的最近消息条数（缓冲大小与单条截断长度见 CHAT_HISTORY__*）"""
    timeout: int = Field(default=100, gt=0)
    """请求超时（秒）"""
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, gt=1)
    """单次回答的最大 token 数；anthropic 协议不设时只有 4096，长回答会被截断"""
    web_search: bool = False
    """启用服务商内置的联网搜索（需模型与调用协议支持，见 providers.llm）"""
    source_display: Literal["on_request", "inline", "append"] = "on_request"
    """联网搜索来源展示方式：on_request 默认隐藏自动行内引用，用户追问/索要时再发链接；
    inline 保留清理后的行内链接；append 剥离行内引用并在末尾统一附参考来源"""
    max_images: int = Field(default=4, ge=0)
    """单次最多交给模型几张图片（仅对支持图片输入的模型生效），0 为不看图"""
    render_image: bool = True
    """允许在真正需要时（表格、公式、超长折叠或按需卡片）以图片形式折叠；关闭时始终发纯文本分段"""
    segment_max_chars: int = Field(default=350, ge=80, le=2000)
    """分段发送时单条纯文本消息的目标字数上限；超出会按段落或句子拆成多条发送"""
    max_segments: int = Field(default=4, ge=1, le=10)
    """单次回答最多分成几条消息发出（QQ 官方群聊受被动回复上限限制，自动不超额）"""
    fold_length: int = Field(default=1200, ge=200)
    """纯文本正文总字数超过此阈值时自动折叠为图片（需开启 render_image）"""
    segment_delay_ms: int = Field(default=350, ge=0, le=3000)
    """分段发送相邻消息之间的短暂间隔（毫秒），保证到达顺序并更像自然聊天"""
    send_thinking: bool = False
    """长回答折叠成图片排版时附上思维链（不会因为有思维链就把普通回复转图）"""
    blacklist: set[str] = Field(default_factory=set)
    """不接话的账号 id：群里其它机器人写在这里，免得两边你一句我一句聊起来。

    本进程自己连着的账号、带平台 bot 标记的账号会自动忽略，不用往这里写。
    """
    wake_by_nickname: bool = True
    """允许在群聊中用昵称/唤醒词唤醒对话（无需 @）"""
    wake_words: list[str] = Field(default_factory=list)
    """自定义唤醒词（不区分大小写）；留空时默认使用自称（name）和全局 NICKNAME"""
    wake_match_mode: Literal["anywhere", "prefix"] = "anywhere"
    """唤醒词匹配方式：anywhere 正文任意位置出现（非叫自己时静默）；prefix 仅限句首"""

    @field_validator("name", "prompt", mode="before")
    @classmethod
    def _empty_when_unset(cls, value: object) -> object:
        # .env 里只写键名不写值表示「不配置」，取到的是 None
        return "" if value is None else value

    @field_validator("blacklist", mode="before")
    @classmethod
    def _as_id_set(cls, value: object) -> object:
        if value is None or value == "":
            return set()
        # QQ 号写成数字也收，统一按字符串比对
        if isinstance(value, list | set | tuple):
            return {str(item) for item in value}
        return value

    @field_validator("wake_words", mode="before")
    @classmethod
    def _as_word_list(cls, value: object) -> object:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            return [s.strip() for s in value.replace("，", ",").split(",") if s.strip()]
        if isinstance(value, list | set | tuple):
            seen: set[str] = set()
            words: list[str] = []
            for item in value:
                word = str(item).strip()
                key = word.casefold()
                if word and key not in seen:
                    seen.add(key)
                    words.append(word)
            return words
        return value

    def model_settings(self) -> ModelSettings:
        settings = ModelSettings(timeout=self.timeout)
        if self.temperature is not None:
            settings["temperature"] = self.temperature
        if self.max_tokens is not None:
            settings["max_tokens"] = self.max_tokens
        return settings


class Config(BaseModel):
    chat: ScopedConfig = Field(default_factory=ScopedConfig)
    """Chat Plugin Config"""


def _legacy_runtime_model() -> str | None:
    """以前 /llm model 切换的结果存在 localstore 的 runtime.json 里，迁进库时一起带上"""
    file = store.get_plugin_config_file("runtime.json")
    if not file.exists():
        return None
    try:
        model = json.loads(file.read_text(encoding="utf-8")).get("model")
    except Exception as e:
        logger.opt(exception=e).error(f"对话运行时配置读取失败：{file}")
        return None
    # 注册表改过、别名没了的话就当没切换过，免得插件一声不吭
    return model if model in list_models() else None


def _env_config() -> ScopedConfig:
    config = get_plugin_config(Config).chat
    if model := _legacy_runtime_model():
        config = config.model_copy(update={"model": model})
    return config


chat_config = register(
    "chat",
    ScopedConfig,
    title="群聊对话",
    description="被 @、被回复或命中唤醒词时接话",
    env=_env_config,
)


def current_model() -> str | None:
    """当前生效的对话模型引用"""
    return chat_config.model


def get_endpoint() -> ModelEndpoint | None:
    """解析对话模型端点；未配置或配置有误时返回 None"""
    if not (model := current_model()):
        return None
    return resolve_endpoint(model)


def self_name() -> str:
    """机器人的自称。

    NICKNAME 在 nonebot 里是 set，取「第一个」并不稳定（字符串哈希每进程随机），
    所以排序后取定的那个，想指定就配 CHAT__NAME。
    """
    if chat_config.name:
        return chat_config.name
    return next(iter(sorted(get_driver().config.nickname)), "我")


def wake_words() -> list[str]:
    """当前生效的唤醒词列表（按长度降序，优先匹配更具体的称呼）。

    配置了 ``chat.wake_words`` 时以它为准；留空则合并自称（``chat.name``）与
    全局 ``NICKNAME``。
    """
    raw = (
        chat_config.wake_words
        if chat_config.wake_words
        else [chat_config.name, *sorted(get_driver().config.nickname)]
    )
    seen: set[str] = set()
    words: list[str] = []
    for item in raw:
        word = item.strip()
        key = word.casefold()
        if word and key not in seen:
            seen.add(key)
            words.append(word)
    return sorted(words, key=len, reverse=True)
