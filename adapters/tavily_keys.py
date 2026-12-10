"""插件实例共享的 Tavily 密钥轮换；状态查询不会推进轮次。"""
from collections.abc import Callable
import os
from pathlib import Path
import tempfile
from threading import Lock

from ..engine.ports import logger


class TavilyKeys:
    MAX_KEYS = 32

    def __init__(self, path: Path, fallback: Callable[[], str | None]):
        self.path = path
        self.fallback = fallback
        self._lock = Lock()
        self._cursor = 0

    @staticmethod
    def _key(value: object) -> str:
        key = value.strip() if isinstance(value, str) else ""
        if 0 < len(key) <= 4096 and key.isascii() and key.isprintable() and " " not in key:
            return key
        return ""

    def _local(self) -> list[str]:
        # 仍使用原来的文件：每行一把，旧的单密钥天然是第一把。
        message = "无法读取已保存的 Tavily 密钥，请在管理密钥中替换。"
        limit = self.MAX_KEYS * (4096 + 2) + 3  # 包含 CRLF 和可选的 UTF-8 BOM。
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError(message)
            lines = raw.decode("utf-8-sig").split("\n")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError):
            raise ValueError(message) from None
        keys = list(dict.fromkeys(self._key(line) for line in lines if line.strip()))
        if "" in keys or len(keys) > self.MAX_KEYS:
            raise ValueError(message)
        return keys

    def status(self) -> dict:
        with self._lock:
            try:
                count = len(self._local())
            except ValueError:
                # null 表示本地文件读失败；configured 仍反映能否使用宿主备用配置。
                count = None
        return {"tavily_configured": bool(count or self.fallback()), "tavily_key_count": count}

    def next_key(self) -> str | None:
        with self._lock:
            try:
                keys = self._local()
            except ValueError:
                logger.warning("无法读取本地 Tavily 密钥，尝试使用 KiraAI 搜索插件的备用密钥。")
                keys = []
            if keys:
                index = self._cursor % len(keys)
                self._cursor = (index + 1) % len(keys)
                return keys[index]
        return self.fallback()

    def save(self, mode: str, values: list) -> int:
        if mode not in ("append", "replace") or not isinstance(values, list) or not 1 <= len(values) <= self.MAX_KEYS:
            raise ValueError("请追加或替换 1 到 32 把 Tavily 密钥。")
        incoming = []
        for value in values:
            key = self._key(value)
            if not key:
                raise ValueError("每一栏请填写一把有效的密钥，不要包含空格或换行。")
            incoming.append(key)
        with self._lock:
            old = self._local() if mode == "append" else []
            updated = list(dict.fromkeys([*old, *incoming]))
            if len(updated) > self.MAX_KEYS:
                raise ValueError("本插件最多保存 32 把 Tavily 密钥，原配置未改变。")
            if old == updated:
                return len(old)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=self.path.parent, delete=False) as stream:
                    tmp = Path(stream.name)
                    stream.write("\n".join(updated) + "\n")
                os.replace(tmp, self.path)
            finally:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
            if mode == "replace":
                self._cursor = 0
            return len(updated)
