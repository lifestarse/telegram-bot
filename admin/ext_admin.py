"""Гостевая админка экземпляра юзербота: /ext/<токен>/.

Код лежит в пакете botadmin. Этот файл оставлен точкой входа: ecoflow_web импортирует его через ссылку в /opt/ecoflow.
"""
import importlib
import sys
from pathlib import Path

_ADMIN = str(Path(__file__).resolve().parent)
if _ADMIN not in sys.path:
    sys.path.insert(0, _ADMIN)

for _name in ("core", "usage_db", "runtime", "settings_schema", "people", "assist", "auth", "profile", "chats", "keys", "settings", "templates", "voice", "diplomacy", "usage", "browser", "system", "wipe", "joke", "helper", "providers"):
    _mod = importlib.import_module("botadmin." + _name)
    globals().update({k: v for k, v in vars(_mod).items() if not k.startswith("__")})
