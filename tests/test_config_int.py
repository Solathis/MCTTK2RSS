"""test_config_int.py — 配置里的整数读取容错。"""

from mcttk.core.config import config_int


class TestConfigInt:
    def test_valid_value(self):
        assert config_int("5", 3, name="x", minimum=1) == 5

    def test_invalid_value_falls_back_to_default(self):
        assert config_int("oops", 3, name="x", minimum=1) == 3
        assert config_int(None, 3, name="x", minimum=1) == 3

    def test_below_minimum_and_above_maximum_clamped(self):
        assert config_int(0, 3, name="x", minimum=1) == 1
        assert config_int(9999, 3, name="x", minimum=1, maximum=32) == 32
