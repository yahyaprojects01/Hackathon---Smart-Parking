import re
import string

from core.config import APP_DIR
from core.i18n import catalog, translate


def _fields(s):
    return sorted(f for _, f, _, _ in string.Formatter().parse(s) if f)


def test_same_keys_in_both_languages():
    assert catalog("ru").keys() == catalog("kk").keys()
    assert len(catalog("ru")) >= 199


def test_placeholders_match():
    for key, ru in catalog("ru").items():
        assert _fields(ru) == _fields(catalog("kk")[key]), key


def test_no_empty_strings():
    for lang in ("ru", "kk"):
        assert all(v.strip() for v in catalog(lang).values())


def test_translate_with_params_and_fallbacks():
    assert translate("ru", "common.demo_banner", k=60) == "Демо-режим: ускоренное время ×60"
    assert translate("kk", "mon.free_places", n=3, total=10) == "Бос орын: 3 / 10"
    assert translate("xx", "login.submit") == "Войти"
    assert translate("ru", "no.such_key") == "no.such_key"


TEMPLATE_KEY = re.compile(r"t\(\s*['\"]([a-z0-9_]+\.[a-z0-9_]+)['\"]")
CODE_KEY = re.compile(r"['\"]((?:nav|login|common|role|set|journal|plate|delivery|rec|xlsx|session|ch|tg|users|cabinet)\.(?!html['\"])[a-z0-9_]+)['\"]")


def test_every_used_key_exists():
    used = set()
    for path in (APP_DIR / "templates").rglob("*.html"):
        used |= set(TEMPLATE_KEY.findall(path.read_text(encoding="utf-8")))
    for path in (APP_DIR / "web").rglob("*.py"):
        used |= set(CODE_KEY.findall(path.read_text(encoding="utf-8")))
    assert used, "ключи не найдены"
    missing = sorted(used - catalog("ru").keys())
    assert not missing, missing
