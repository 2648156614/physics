"""Validate client numbers before grading or writing existing MySQL FLOAT fields."""
import math

# Keep compatibility with existing installations without running ALTER TABLE
# against an examination's live answer table. This is a storage bound, not a
# grading tolerance or a rounding rule.
FLOAT_MAX = 3.4028234663852886e38


def parse_answer(value, index=1):
    try:
        if value is None or isinstance(value, bool):
            raise ValueError()
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(f'答案{index}请输入有效数字') from None
    if not math.isfinite(number):
        raise ValueError(f'答案{index}请输入有限数值，请检查科学计数法的指数')
    if abs(number) > FLOAT_MAX:
        raise ValueError(f'答案{index}数值过大，请检查科学计数法的指数')
    return number


def parse_time(value):
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError('答题用时格式无效，请刷新后重试') from None
    if not math.isfinite(number):
        raise ValueError('答题用时格式无效，请刷新后重试')
    return 3600.0 if number > 86400 else max(number, 0.0)
