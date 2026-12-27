from __future__ import annotations

import pytest
from mornye.core import solver


class _Pydoll2ShadowRoot:
    @property
    async def inner_html(self) -> str:
        return "pydoll 2"


class _Pydoll3ShadowRoot:
    async def inner_html(self) -> str:
        return "pydoll 3"


@pytest.mark.asyncio
async def test_shadow_root_html_supports_pydoll_2_and_3() -> None:
    assert await solver._shadow_root_html(_Pydoll2ShadowRoot()) == "pydoll 2"
    assert await solver._shadow_root_html(_Pydoll3ShadowRoot()) == "pydoll 3"
