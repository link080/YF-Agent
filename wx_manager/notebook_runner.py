"""用当前 Python 解释器运行 wx.ipynb 的配置和监听单元格。"""
import ast
import errno
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from .config import DEFAULT_CONFIG
from .install_notebook import enable_live_trigger_templates, find_listener_loop, update_notification_cell


LISTENER_LOCK = DEFAULT_CONFIG.with_name("listener.lock")
CONFIG_ENV = "WX_MANAGER_CONFIG_FILE"
_session = threading.local()


class ListenerAlreadyRunning(RuntimeError):
    pass


@contextmanager
def listener_session(lock_path=LISTENER_LOCK):
    """同一 Windows 用户的启动器和 notebook 手动监听共用进程锁。"""
    path = Path(lock_path).resolve()
    previous = getattr(_session, "path", None)
    if previous == path:
        yield  # 启动器已加锁，同一线程可进入 notebook 的监听单元格。
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise ListenerAlreadyRunning("已有微信监听在运行") from None
            raise
        _session.path = path
        try:
            yield
        finally:
            _session.path = previous
        # 关闭文件会释放锁，进程意外退出后也可重新启动。


def _listener_hook(name, node):
    return ast.copy_location(ast.Expr(value=ast.Call(func=ast.Name(id=name, ctx=ast.Load()),
                                                      args=[], keywords=[])), node)


class ListenerHooks(ast.NodeTransformer):
    """在监听循环和微信操作之间加入启动、停止检查。"""

    def __init__(self, loop=None):
        self.loop = loop

    def visit_FunctionDef(self, node):
        if node.name in {"safe_send_text", "add_listener"}:
            offset = 1 if ast.get_docstring(node) is not None else 0
            node.body.insert(offset, _listener_hook("_wx_listener_checkpoint", node))
        return node

    def visit_While(self, node):
        if node is not self.loop:
            return self.generic_visit(node)
        for batching_loop in ast.walk(node):
            if isinstance(batching_loop, ast.For):
                batching_loop.body.insert(0, _listener_hook("_wx_listener_checkpoint", batching_loop))
        node.body.insert(0, _listener_hook("_wx_listener_checkpoint", node))
        return [_listener_hook("_wx_listener_ready", node), node]


def listener_program(notebook, controlled=False):
    """先校验所有需要的代码，且只运行到第一个监听单元格。"""
    notebook = Path(notebook)
    cells = json.loads(notebook.read_bytes())["cells"]
    program = []
    required = {"reload_wx_manager_config", "safe_send_text", "select_reply_accounts"}
    for index, cell in enumerate(cells, start=1):
        if cell["cell_type"] != "code":
            continue
        source = update_notification_cell("".join(cell.get("source", [])))
        if not source.strip():
            continue
        filename = f"{notebook}（单元格 {index}）"
        tree = ast.parse(source, filename=filename)
        required.difference_update(node.name for node in tree.body if isinstance(node, ast.FunctionDef))
        if any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == "GetListenMessage" for node in ast.walk(tree)):
            if required:
                raise ValueError("桌面 wx.ipynb 缺少管理台、发送或 CD 修复，请重新加载已接入的版本")
            tree = ast.parse(enable_live_trigger_templates(source), filename=filename)
            if controlled:
                tree = ast.fix_missing_locations(ListenerHooks(find_listener_loop(tree)).visit(tree))
            program.append(compile(tree, filename, "exec"))
            return program
        if controlled:
            tree = ast.fix_missing_locations(ListenerHooks().visit(tree))
        program.append(compile(tree, filename, "exec"))
    raise ValueError("没有找到 wx.ipynb 的微信监听单元格")


def run_notebook(notebook, config_path, *, checkpoint=None, ready=None):
    notebook = Path(notebook).resolve()
    with listener_session():
        program = listener_program(notebook, controlled=checkpoint is not None)
        previous_config = os.environ.get(CONFIG_ENV)
        os.environ[CONFIG_ENV] = str(Path(config_path).resolve())
        try:
            print(f"开始运行微信监听 {notebook.name}", flush=True)
            namespace = {"__name__": "__main__", "__file__": str(notebook)}
            if checkpoint is not None:
                namespace.update(_wx_listener_checkpoint=checkpoint, _wx_listener_ready=ready)
            for cell in program:
                if checkpoint is not None:
                    checkpoint()
                exec(cell, namespace)
        finally:
            if previous_config is None:
                os.environ.pop(CONFIG_ENV, None)
            else:
                os.environ[CONFIG_ENV] = previous_config
