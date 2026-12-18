import sys


def test_python_is_recent_enough() -> None:
    assert sys.version_info >= (3, 12)
