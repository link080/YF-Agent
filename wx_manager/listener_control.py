"""在管理台运行期间，由主线程启动和停止微信监听。"""
import threading
import traceback

from .notebook_runner import ListenerAlreadyRunning, run_notebook


class ListenerStopped(SystemExit):
    """在微信操作间退出，跳过单条消息的异常处理。"""


class ListenerControl:
    def __init__(self, notebook, config_path):
        self.notebook = notebook
        self.config_path = config_path
        self._condition = threading.Condition()
        self._state = "stopped"
        self._detail = ""

    def _status(self):
        return {"state": self._state, "detail": self._detail}

    def status(self):
        with self._condition:
            return self._status()

    def start(self):
        with self._condition:
            if self._state in {"stopped", "error"}:
                self._state = "starting"
                self._detail = ""
                self._condition.notify()
            return self._status()

    def stop(self):
        with self._condition:
            if self._state in {"starting", "running"}:
                self._state = "stopping"
            return self._status()

    def checkpoint(self):
        with self._condition:
            if self._state == "stopping":
                raise ListenerStopped()

    def ready(self):
        with self._condition:
            self.checkpoint()
            self._state = "running"
        print("微信监听已启动。", flush=True)

    def run_next(self):
        """主线程等待启动请求，运行 notebook，退出后更新状态。"""
        with self._condition:
            if self._state not in {"starting", "stopping"}:
                self._condition.wait_for(lambda: self._state in {"starting", "stopping"}, timeout=0.5)
            if self._state not in {"starting", "stopping"}:
                return
        detail = ""
        try:
            self.checkpoint()
            run_notebook(self.notebook, self.config_path, checkpoint=self.checkpoint, ready=self.ready)
        except SystemExit as exc:
            # 网页停止与 notebook 的「关闭」指令都只退出监听。
            if exc.code not in (None, 0):
                detail = str(exc.code)
        except ListenerAlreadyRunning:
            detail = "已有微信监听在运行，请在原窗口停止后重试。"
            print(detail, flush=True)
        except Exception as exc:
            detail = str(exc) or type(exc).__name__
            print("【微信监听启动或运行失败】", flush=True)
            traceback.print_exc()
        finally:
            with self._condition:
                self._detail = detail if self._state != "stopping" else ""
                self._state = "error" if self._detail else "stopped"
        print("微信监听已停止，管理台仍可使用。", flush=True)
