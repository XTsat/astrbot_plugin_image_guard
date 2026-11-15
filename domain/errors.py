"""插件内可预期错误。

异常的 message 都是**面向用户**的中文一句话，接口层可以直接塞进响应体，不需要再翻译；
内部细节（哪个文件、哪一行）走 logger。

只有「需要给前端 400 / 404」的情形才用 :class:`PanelError`：其它内部失败一律自己兜住，
按契约里的 `failed` + `error` 字段回给页面，不往调用方抛。
"""

from __future__ import annotations


class PanelError(Exception):
    """插件面板没法继续：message 是直接显示在页面上的中文文案。"""


__all__ = ["PanelError"]
