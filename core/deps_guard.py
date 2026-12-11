"""运行时依赖的磁盘级自检与补齐。

**为什么不用 `importlib.util.find_spec`**：模块一旦被 import 过，就一直留在
`sys.modules` 里，`find_spec` 会直接回那份缓存——包在磁盘上已经被删掉（容器重建丢层、
`pip uninstall`、换了镜像）它照样报告「在位」。AstrBot 的自动安装也栽在同一个地方：
它只在插件**导入抛 `ModuleNotFoundError`** 时才装依赖，而缓存里的模块对象让这次导入
永远成功，于是「装不上」这件事被静默吞掉。所以这里查的是**磁盘上真的有没有文件**。

这里只负责「当前配置确实会用到的那些」，判定表放在 `core/health.py`（自检与补齐共用
同一份，免得两边说法不一致）。
"""

from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.metadata
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import logger

from ..domain.constants import PLUGIN_NAME
from . import health

# requirements.txt 就在插件根目录，与 main.py 同级
REQUIREMENTS_PATH = Path(__file__).resolve().parent.parent / "requirements.txt"
# 慢网下拉几十 MB 的 wheel 也可能很久，但不能无限期挂着后台任务
INSTALL_TIMEOUT = 1800
# 只允许一个安装流程：重载很快时上一轮的任务可能还没退出
_INSTALL_LOCK = asyncio.Lock()

_NAME_NORMALIZE = re.compile(r"[-_.]+")


@dataclass(frozen=True, slots=True)
class MissingDependency:
    """缺掉的依赖与它对应的 pip 包名。"""

    module: str
    package: str
    purpose: str


def module_on_disk(module: str) -> bool:
    """这个模块现在还能不能在磁盘上找到。

    绕开 `sys.modules` 缓存：直接查路径并要求文件真实存在。命名空间包没有具体文件，
    能定位到目录就算在位。
    """
    try:
        spec = importlib.machinery.PathFinder.find_spec(module, sys.path)
    except (ImportError, ValueError):
        return False
    if spec is None:
        return False
    origin = spec.origin
    if not origin or origin == "namespace":
        return bool(spec.submodule_search_locations)
    return os.path.exists(origin)


def _distribution_installed(names: tuple[str, ...]) -> bool:
    """这些分发名里有没有已安装的（读 dist-info，不看 import 名）。"""
    wanted = {_NAME_NORMALIZE.sub("-", name).lower() for name in names}
    try:
        distributions = importlib.metadata.distributions()
    except (OSError, ValueError) as exc:
        logger.debug(f"[{PLUGIN_NAME}] 读取已安装依赖失败，按「未安装」处理：{exc}")
        return False
    for distribution in distributions:
        meta = getattr(distribution, "metadata", None)
        name = meta["Name"] if meta is not None else None
        if name and _NAME_NORMALIZE.sub("-", name).lower() in wanted:
            return True
    return False


def dependency_on_disk(dependency: "health.Dependency") -> bool:
    """这份依赖是否真的装在这台机器上（同一份依赖可能有好几个 import 名）。"""
    for module in (dependency.module, *dependency.aliases):
        if module_on_disk(module):
            return True
    # PyMuPDF 2.x 的主模块叫 pymupdf、老版本叫 fitz；两个名字都不在时再看一眼包名
    return _distribution_installed((dependency.package,))


def _needed_modules(
    *,
    pack_format: str,
    channel_names: tuple[str, ...],
    image_search: bool,
) -> list["health.Dependency"]:
    """当前配置真的会用到的依赖（判定口径与 `/comic 测试` 的自检完全一致）。"""
    needed: list[health.Dependency] = []
    for dependency in health.DEPENDENCIES:
        if dependency.module == "pyzipper":
            # packer 顶层导入：只要插件要打包就得有
            needed.append(dependency)
        elif dependency.module == "fitz":
            if (pack_format or "").lower() == "pdf":
                needed.append(dependency)
        elif dependency.module == "jmcomic":
            if "jmcomic" in channel_names:
                needed.append(dependency)
        elif dependency.module == "httpx":
            if "picacg" in channel_names or image_search:
                needed.append(dependency)
        elif dependency.module == "cloudscraper":
            if any(name in channel_names for name in ("ehentai", "nhentai", "wnacg")):
                needed.append(dependency)
        else:
            # Pillow 这类加载期就要的依赖，永远算需要
            needed.append(dependency)
    return needed


def missing_dependencies(
    *,
    pack_format: str,
    channel_names: tuple[str, ...],
    image_search: bool,
) -> list[MissingDependency]:
    """列出当前配置需要、但磁盘上找不到的依赖。

    加密组件与 PDF 组件不看密码 / 格式：它们在打包模块顶层导入，没装就是加载期就炸，
    跟设没设密码、打什么格式无关（只有 PDF 组件还看格式，见 _needed_modules）。
    """
    return [
        MissingDependency(
            module=dependency.module,
            package=dependency.package,
            purpose=dependency.purpose,
        )
        for dependency in _needed_modules(
            pack_format=pack_format,
            channel_names=channel_names,
            image_search=image_search,
        )
        if not dependency_on_disk(dependency)
    ]


async def ensure_dependencies(
    missing: list[MissingDependency],
    *,
    requirements_path: Path = REQUIREMENTS_PATH,
) -> bool:
    """按 requirements.txt 把缺的依赖装回来。

    用整份 requirements.txt 而不是逐个包名：版本下限、镜像、约束都以文件为准，
    这里不另写一份清单，插件更新时也不需要改这里。

    Returns:
        bool: 装完复核全部在磁盘上返回 True；失败只记日志并返回 False，绝不影响
        插件其余功能。
    """
    if not missing:
        return True

    async with _INSTALL_LOCK:
        # 排队期间可能已经被另一轮装好了
        still = [item for item in missing if not module_on_disk(item.module)]
        if not still:
            return True

        names = "、".join(item.package for item in still)
        logger.info(f"[{PLUGIN_NAME}] 运行依赖在磁盘上缺失：{names}，后台按依赖清单补装…")
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-input",
            "--disable-pip-version-check",
            "-r",
            str(requirements_path),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (OSError, ValueError) as exc:
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 无法执行 pip 补装依赖（{exc}）；"
                f"请手动 pip install -r {requirements_path} 后重载插件"
            )
            return False

        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=INSTALL_TIMEOUT)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 补装依赖超过 {INSTALL_TIMEOUT} 秒未完成，已中止；"
                f"请手动 pip install -r {requirements_path} 后重载插件"
            )
            return False

        output = (stdout or b"").decode("utf-8", "replace")
        if proc.returncode != 0:
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 补装依赖失败（返回码 {proc.returncode}）："
                f"{output[-600:] or '无输出'}；"
                f"可手动 pip install -r {requirements_path} 后重载插件"
            )
            return False

        # 新装的包要清掉 import 缓存，本进程里才找得到
        importlib.invalidate_caches()
        unresolved = [item.package for item in still if not module_on_disk(item.module)]
        if unresolved:
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ pip 报告安装成功，但磁盘上仍找不到 {'、'.join(unresolved)}；"
                "建议重载插件后再试"
            )
            return False

        logger.info(f"[{PLUGIN_NAME}] 运行依赖已补装到磁盘：{names}")
        return True


__all__ = [
    "INSTALL_TIMEOUT",
    "MissingDependency",
    "REQUIREMENTS_PATH",
    "dependency_on_disk",
    "ensure_dependencies",
    "missing_dependencies",
    "module_on_disk",
]