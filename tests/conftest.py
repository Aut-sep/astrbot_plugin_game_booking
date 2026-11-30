"""测试配置：将工作区根目录映射为包 astrbot_plugin_game_booking 以便相对导入正常解析。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "astrbot_plugin_game_booking"

if PKG_NAME not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        PKG_NAME,
        location=str(ROOT / "__init__.py"),
        submodule_search_locations=[str(ROOT)],
    )
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    module.__path__ = [str(ROOT)]
    sys.modules[PKG_NAME] = module
