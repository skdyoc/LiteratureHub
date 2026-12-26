"""桌面 app 窗口(PySide6 / Qt 6):2.0-b1 起唯一界面(HTML 前端已删除)。

app 通过本地 HTTP(127.0.0.1)调用同一批 ``/api/v1``(兼容 ``/api``)接口,带 owner Bearer token。
两道护栏:

- ``tests/test_app_parity.py``:``paths.py`` 的每个接口路径都对应后端真实路由;
  ``features.FEATURES`` 登记的每一项功能都能解析到真实实现并被用到;
- ``tests/test_app_gui.py``:离屏模式(Qt 不开真窗口)把界面跑一遍。

分层(自下而上,上层才许 import 下层):

``qtsetup``   让 PySide6 能导入(见该模块 docstring),任何 ``import PySide6`` 之前先 ``ensure()``
``api``       HTTP 客户端:不读环境代理,传输层可替换(测试不开端口)
``paths``     全部接口路径(护栏测试的依据)
``features``  功能登记表(护栏测试解析它)
``logic``     纯 Python、不依赖 Qt:文案、筛选、链路编排、设置草稿、轮询
``ui``        界面:主窗口、各面板、各弹窗;``ui/workers.py`` 负责线程转交
``gui``       入口:QApplication + 主窗口 + 关窗流程(``lithub.desktop`` 在 app 模式下调它)

线程纪律:**所有接口调用都发生在工作线程,界面只在主线程改。**
编排代码在工作线程里顺序执行,要用到界面(弹窗、进度条、通知)时经
``ui.workers.ui_call`` / ``ui_post`` 转到主线程; ``MainWindow.run(name, fn, ...)`` 负责起线程、
登记在跑的任务(关窗口时据此询问)、把没接住的异常变成通知。
"""
