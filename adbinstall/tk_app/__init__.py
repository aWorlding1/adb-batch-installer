# -*- coding: utf-8 -*-
"""Tk 降级版界面（最小可用版，架构 §11.1）。

零第三方依赖，只用标准库 tkinter。核心缺失时启动即弹框说明并退出，不静默降级。
"""
from .main_window import TkApp, run_tk

__all__ = ["TkApp", "run_tk"]
