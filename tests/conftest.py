"""全局测试隔离：默认清掉真实凭据环境变量，网络一律由用例显式 mock。"""

import pytest

_CREDENTIAL_ENV = (
    "OPENAI_API_KEY",
    "MCBBS_USERNAME",
    "MCBBS_PASSWORD",
    "BILI_SESSDATA",
    "BILI_JCT",
)


@pytest.fixture(autouse=True)
def _clear_real_credentials(monkeypatch):
    for name in _CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
