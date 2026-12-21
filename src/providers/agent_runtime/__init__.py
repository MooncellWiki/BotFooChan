"""SuperAgent 编排内核 Provider（票据板、WorkerPool、Codex 容器与审批层）。"""

from nonebot import require

require("nonebot_plugin_orm")
require("nonebot_plugin_apscheduler")
require("nonebot_plugin_alconna")
require("nonebot_plugin_htmlrender")

from . import board as board
from . import codex_runner as codex_runner
from . import config as config
from . import delivery as delivery
from . import diff_card as diff_card
from . import gateway as gateway
from . import models as models
from . import permissions as permissions
from . import pool as pool
from . import rules as rules
from . import stage as stage
from . import worker as worker
from .config import runtime_config as runtime_config
from .dispatcher import dispatcher as dispatcher

gateway.install_gateway()
