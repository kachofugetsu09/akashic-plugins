"""Load NumPy and fix BLAS order before the first vector operation."""

import numpy as np
from threadpoolctl import threadpool_limits

__all__ = ["np"]

# BLAS 的规约次序随线程数变化：同一份日志在不同核数的机器上会学出不同的图。
# 进程内固定单线程，在线学习、查询与任何机器上的重建才是同一个函数（ADR 0138）。
# 不用临时限制再恢复：查询与多张图的学习在不同线程并发，恢复会改掉别人正在用的线程数。
_ = threadpool_limits(limits=1, user_api="blas")
