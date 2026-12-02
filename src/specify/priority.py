"""优先级写入：CLI 与 Web Review 共用同一套规则。"""

from __future__ import annotations

from datetime import datetime

from .config import dump_yaml
from .errors import EnvironmentError, ExitCode, SpecifyError
from .models import CHANGE_PRIORITIES
from .paths import RepoPaths, find_change
from .validate.changes import read_metadata


class ChangeNotFound(SpecifyError):
    """表示请求的 change ID 在当前项目中不存在。"""

    def __init__(self, change_id: str):
        """保留 CLI 原有的“找不到 change”措辞与环境错误退出码。"""

        super().__init__(f"找不到 change：{change_id}", ExitCode.ENVIRONMENT)


class ArchivedChange(SpecifyError):
    """表示 change 已归档，优先级被冻结。"""

    def __init__(self, change_id: str):
        """归档是永久状态，因此按验证错误向调用方报告。"""

        super().__init__(f"{change_id} 已归档，不能调整优先级")


def set_change_priority(paths: RepoPaths, change_id: str, priority: str) -> bool:
    """校验并写入 change 优先级，返回是否真正改写了文件。

    优先级属于排期元数据，调整时无需重新校验可能已经过期的 delta；
    只有值发生变化时才刷新 `updatedAt`，避免重复点击制造无意义的版本。
    """

    if priority not in CHANGE_PRIORITIES:
        raise SpecifyError(f"priority 必须是 {', '.join(CHANGE_PRIORITIES)} 之一")
    try:
        change = find_change(paths, change_id)
    except EnvironmentError as error:
        raise ChangeNotFound(change_id) from error
    if change.status == "archived":
        raise ArchivedChange(change_id)

    metadata = read_metadata(change)
    # 与 CLI 原有行为一致：缺少字段的旧 change 在首次选择 P2 时补写该字段。
    if metadata.get("priority") == priority:
        return False

    metadata["priority"] = priority
    metadata["updatedAt"] = datetime.now().astimezone().isoformat(timespec="seconds")
    dump_yaml(change.path / "meta-data.yaml", metadata)
    return True
