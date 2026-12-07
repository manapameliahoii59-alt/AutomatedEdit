"""公共模块包。

这里只做一件必须赶早的事：预加载 onnxruntime。

PySide6 会先加载自己的一套 MSVC 运行时 DLL；一旦 Qt 先于 onnxruntime 进入进程，
onnxruntime 的扩展模块就会报「DLL 初始化例程失败」，导致 RapidOCR 无法使用
（项目原有的片尾字样检测就是这样静默失效的）。反向顺序则两者共存正常，
因此必须在任何 Qt 导入之前把 onnxruntime 拉起来。
"""

try:  # 缺少 onnxruntime 时不影响其它功能
    import onnxruntime as _onnxruntime  # noqa: F401
except Exception:
    pass
