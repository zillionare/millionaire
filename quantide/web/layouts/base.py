from typing import Any

from fasthtml.common import *
from fasthtml.common import (
    Container,
    Title,
)
from monsterui.all import *

from quantide.config.branding import get_branding


class BaseLayout:
    """基础布局类

    用于不需要侧边栏的简单页面，如登录页、初始化向导等。
    """

    def __init__(self, *content: Any, page_title: str | None = None) -> None:
        """初始化基础布局

        Args:
            content: 页面主要内容
            page_title: 页面标题
        """
        self.content = content
        self.page_title = page_title or get_branding().product_name

    def render(self) -> tuple[Any, Any]:
        """渲染页面（返回顶层元组，确保 FastHTML 将 Title 提升到 <head>）."""
        return Title(self.page_title), Container(
            *self.content,
            cls="min-h-screen bg-gray-50 dark:bg-gray-900 py-8",
        )

    def __ft__(self) -> Any:
        """兼容组件形式渲染。"""
        return self.render()
