# -*- coding: utf-8 -*-
"""共通配置で更新担当者が管理する業務ルール設定。"""

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)
COMMON_SETTINGS_PATH = Path(__file__).resolve().parents[2] / "config" / "ch_kanban_common_settings.json"


def is_size17_2500mm_exception_enabled() -> bool:
    """サイズ17の2,500mm特例が共通設定で有効か返す。不正・未設定時は安全側で無効。"""
    try:
        with COMMON_SETTINGS_PATH.open("r", encoding="utf-8") as settings_file:
            settings = json.load(settings_file)
        value = settings.get("size17_2500mm_exception_enabled", False)
        if type(value) is not bool:
            logger.warning("共通設定のサイズ17特例フラグがboolではないためOFF扱いにします")
            return False
        return value
    except FileNotFoundError:
        logger.warning("共通設定ファイルがないためサイズ17特例をOFF扱いにします: %s", COMMON_SETTINGS_PATH)
    except (OSError, json.JSONDecodeError, AttributeError) as exc:
        logger.warning("共通設定を読めないためサイズ17特例をOFF扱いにします: %s", exc)
    return False
