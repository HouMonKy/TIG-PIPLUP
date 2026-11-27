"""PIPLUP 通用工具函数。

这里只放可复用的底层 Token / 模板工具；聚类、路由和模板演化算法留在 PIPLUP.py。
"""

import regex as re
from functools import lru_cache


def _is_pure_wildcard(token):
    """判断 Token 是否为纯通配符（允许外层只有标点的形式，如 (<*> )）。

    与原 seqDist 保持一致：Token 含 <*> 且不含任何字母或数字，视为纯参数位。
    混合 Token（如 code=<*>、eth<*>）不是纯通配符，必须按完整 Token 比较。
    """
    token = str(token)
    return '<*>' in token and not any(ch.isalnum() for ch in token)


@lru_cache(maxsize=4096)
def _literal_parts(template):
    return tuple(part for part in template.split('<*>') if part)


@lru_cache(maxsize=4096)
def _template_pattern(template, raw=False):
    """原文比对允许空白伸缩并忽略大小写；路径覆盖比对严格保留二者。"""
    pattern = '.*?'.join(re.escape(part) for part in template.split('<*>'))
    flags = re.DOTALL
    if raw:
        pattern = pattern.replace(r'\ ', r'\s*')
        flags |= re.IGNORECASE
    return re.compile(pattern, flags)
