"""Маршруты основного юзербота в веб-админке.

Код лежит в пакете botadmin. Этот файл оставлен точкой входа: ecoflow_web импортирует его через ссылку в /opt/ecoflow.
"""
import importlib
import sys
from pathlib import Path

_ADMIN = str(Path(__file__).resolve().parent)
if _ADMIN not in sys.path:
    sys.path.insert(0, _ADMIN)

for _name in ("userbot.host", "userbot.status", "userbot.keys", "userbot.models", "userbot.live", "userbot.search", "userbot.google_login", "userbot.limits", "userbot.lona", "quotas"):
    _mod = importlib.import_module("botadmin." + _name)
    globals().update({k: v for k, v in vars(_mod).items() if not k.startswith("__")})
