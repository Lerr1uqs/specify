"""解析 tasks.md，并按任务编号更新复选框。"""

from __future__ import annotations

import re
from pathlib import Path

from ..errors import SpecifyError
from ..io import atomic_write
from ..models import Change, Task

TASK_PATTERN = re.compile(r"^\s*-\s*\[([ xX])\]\s+(\d+(?:\.\d+)*)\s+(.+?)\s*$")


class TaskParser:
    """读取任务文档并检查任务编号唯一性。"""

    def parse(self, source: str, path: str | None = None) -> list[Task]:
        """解析所有 checkbox 项，并指出格式错误的行号。"""

        tasks: list[Task] = []
        seen: set[str] = set()
        for line_number, line in enumerate(source.splitlines(), 1):
            if "[" not in line or "]" not in line:
                continue
            match = TASK_PATTERN.match(line)
            if not match:
                raise SpecifyError(f"第 {line_number} 行的 task 格式无效", path=path)
            state, number, text = match.groups()
            if number in seen:
                raise SpecifyError(f"task 编号重复：{number}", path=path)
            seen.add(number)
            tasks.append(Task(number, text, state.lower() == "x"))

        if not tasks:
            raise SpecifyError("tasks.md 至少需要一个 checkbox task", path=path)
        return tasks

    def parse_file(self, path: Path) -> list[Task]:
        """读取 UTF-8 tasks.md 并调用统一解析逻辑。"""

        return self.parse(path.read_text(encoding="utf-8"), path.as_posix())


_PARSER = TaskParser()


def parse_tasks(source: str, path: str | None = None) -> list[Task]:
    """解析任务 Markdown。"""

    return _PARSER.parse(source, path)


def parse_tasks_file(path: Path) -> list[Task]:
    """读取并解析一个任务文件。"""

    return _PARSER.parse_file(path)


def complete_task(change: Change, number: str) -> bool:
    """勾选 processing 中的单个任务，返回本次是否写入。"""

    if change.status != "processing":
        raise SpecifyError("只有 processing change 可以勾选任务")
    path = change.path / "tasks.md"
    if not path.is_file():
        raise SpecifyError("缺少 tasks.md", path=path.as_posix())

    # 用现有解析器校验编号唯一性和文档格式，同时保留原始换行。
    with path.open(encoding="utf-8", newline="") as handle:
        source = handle.read()
    tasks = parse_tasks(source, path.as_posix())
    task = next((task for task in tasks if task.number == number), None)
    if task is None:
        raise SpecifyError(f"找不到任务编号：{number}", path=path.as_posix())
    if task.done:
        return False

    # 按同一任务格式定位复选框，只替换方括号内的空格。
    lines = source.splitlines(keepends=True)
    for index, line in enumerate(lines):
        match = TASK_PATTERN.match(line)
        if match and match[2] == number:
            start, end = match.span(1)
            lines[index] = line[:start] + "x" + line[end:]
            break
    atomic_write(path, "".join(lines))
    return True
