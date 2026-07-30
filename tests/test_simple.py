"""最简单的测试脚本：验证环境与基础断言。"""


def test_trivial() -> None:
    """最简断言：恒为真。"""
    assert True


def test_basic_math() -> None:
    """简单运算。"""
    assert 1 + 1 == 2
