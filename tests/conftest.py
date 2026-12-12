"""Каждый файл тестов — самостоятельный скрипт, который подменяет функции бота при импорте.
Чтобы подмены не протекали между файлами, pytest запускает каждый файл в отдельном процессе."""
import os
import subprocess
import sys

import pytest


def pytest_collect_file(parent, file_path):
    if file_path.suffix == ".py" and file_path.name.startswith("test_"):
        return ScriptFile.from_parent(parent, path=file_path)


class ScriptFile(pytest.File):
    def collect(self):
        yield ScriptItem.from_parent(self, name=self.path.name)


class ScriptItem(pytest.Item):
    def runtest(self):
        env = dict(os.environ)
        env.pop("TELEGRAM_TOKEN", None)
        env.pop("TELEGRAM_CHAT_ID", None)
        r = subprocess.run([sys.executable, str(self.path)], capture_output=True, text=True, timeout=300,
                           cwd=str(self.path.parent.parent), env=env)
        if r.returncode:
            raise AssertionError(f"{self.path.name} упал (код {r.returncode}):\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}")

    def reportinfo(self):
        return self.path, 0, self.name
