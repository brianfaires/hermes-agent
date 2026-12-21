"""The fork's own strings reach ``t()`` in every bundled language, with English's placeholders."""

import re

import pytest

from agent import i18n
from agent.i18n_fork import FORK_STRINGS


@pytest.mark.parametrize("lang", i18n.SUPPORTED_LANGUAGES)
def test_fork_strings_are_served_in_every_language(lang):
    english = FORK_STRINGS["en"]
    assert FORK_STRINGS[lang].keys() == english.keys()
    for key, text in FORK_STRINGS[lang].items():
        assert i18n.t(key, lang=lang) == text
        assert sorted(re.findall(r"{(\w+)}", text)) == sorted(re.findall(r"{(\w+)}", english[key]))
