"""Связь с основным приложением: проверка доступа и общие ответы."""
from ..core import HERE
from flask import Blueprint
import os


BASE_DIR = str(HERE)


bp = Blueprint("userbot_routes", __name__)


_host: dict = {}


def init(**deps) -> None:
    """admin_only, valid_tokens, role_from_cookie, ok, fail — из основного приложения."""
    _host.update(deps)


def admin_only():
    return _host["admin_only"]()


def valid_tokens():
    return _host["valid_tokens"]()


def _role_from_cookie(tokens):
    return _host["role_from_cookie"](tokens)


def ok(**kw):
    return _host["ok"](**kw)


def fail(e):
    return _host["fail"](e)
