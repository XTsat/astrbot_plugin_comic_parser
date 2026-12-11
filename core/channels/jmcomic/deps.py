"""禁漫天堂渠道的依赖按需安装。

`jmcomic` 只在渠道真正用到时才 import（缺失时给「请联系管理员」而不是让插件起不来），
所以插件的导入永远不会因为缺它而失败——AstrBot 那条「导入失败 → 替你装依赖」的路径也就
永远不会走。渠道启用着却缺依赖时，由这里在后台补装一次；渠道关掉就不管，不打扰人。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys

from astrbot.api import logger

from ....domain.constants import PLUGIN_NAME

# 与 requirements.txt 的 jmcomic 下限一致
JMCOMIC_PACKAGE = "jmcomic>=2.5.0"
# 慢网下几十 MB 的 wheel 也可能拉很久，但不能无限期挂着后台任务
INSTALL_TIMEOUT = 900
# 只允许一个安装流程：重载很快时上一轮的任务可能还没退出
_INSTALL_LOCK = asyncio.Lock()


def jmcomic_installed() -> bool:
    """依赖是否就位。用 find_spec 而不是 import，省掉几十 MB 的加载开销。"""
    try:
        return importlib.util.find_spec("jmcomic") is not None
    except (ImportError, ValueError):
        return False


async def ensure_jmcomic() -> bool:
    """确保 jmcomic 可用，缺了就现场装。

    Returns:
        bool: 能否继续用这个渠道。装失败只记日志并返回 False——上层渠道会照常报
        「缺少运行依赖」，不影响其它渠道。
    """
    if jmcomic_installed():
        return True

    async with _INSTALL_LOCK:
        # 排队期间可能已经被另一轮装好了
        if jmcomic_installed():
            return True

        logger.info(
            f"[{PLUGIN_NAME}] 禁漫天堂渠道已启用但缺少 jmcomic，"
            f"后台安装 {JMCOMIC_PACKAGE}…"
        )
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-input",
            "--disable-pip-version-check",
            JMCOMIC_PACKAGE,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (OSError, ValueError) as exc:
            # 镜像里没有 pip、或解释器路径不可执行：只能让用户手动装
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 无法执行 pip 安装 jmcomic（{exc}）；"
                "请手动 pip install jmcomic 后重载插件"
            )
            return False

        try:
            stdout, _ = await asyncio.wait_for(
                proc.communicate(), timeout=INSTALL_TIMEOUT
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 安装 jmcomic 超过 {INSTALL_TIMEOUT} 秒未完成，已中止；"
                "请手动 pip install jmcomic 后重载插件"
            )
            return False

        output = (stdout or b"").decode("utf-8", "replace")
        if proc.returncode != 0:
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ jmcomic 安装失败（返回码 {proc.returncode}）："
                f"{output[-600:] or '无输出'}；可手动 pip install jmcomic 后重载插件"
            )
            return False

        # 新装的包要清掉 import 缓存，否则本进程里 find_spec 还看不到
        importlib.invalidate_caches()
        if not jmcomic_installed():
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ pip 报告安装成功，但本进程仍找不到 jmcomic；"
                "建议重载插件后再试"
            )
            return False

        logger.info(f"[{PLUGIN_NAME}] jmcomic 安装完成，禁漫天堂渠道可以用了")
        return True


__all__ = ["ensure_jmcomic", "jmcomic_installed"]