"""`rai credential --set` reads the token Claude Code draws, however few rows the pane has."""
import re

import pytest

from rai.__main__ import _drawn

TOKEN = "sk-ant-oat01-" + "Ab3_-xYz9Q" * 9 + "AA"
SHOWN = ("Your OAuth token (valid for 1 year):\r\n\r\n\x1b[33m" + TOKEN + "\x1b[39m\r\n\r\n"
         "Store this token securely.\r\n\r\n"
         "Use this token by setting: export CLAUDE_CODE_OAUTH_TOKEN=<token>\r\n\r\n")


@pytest.mark.parametrize("lines", [2, 4, 6, 12, 45])
def test_the_token_is_read_after_it_scrolled_away(lines):
    assert re.findall(r"sk-ant-[A-Za-z0-9_-]+", _drawn(SHOWN, 120, lines)) == [TOKEN]
