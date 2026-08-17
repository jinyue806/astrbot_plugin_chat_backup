"""
跨插件协作适配层。

本模块让「聊天记录备份」插件（chat-backup）与两个互补插件协同工作，
而不是重复造轮子：

- astrbot_plugin_livingmemory   : 长期记忆"档案馆"（记忆原子 + 图谱 + 召回工具）
- astrbot_plugin_self_learning  : 风格/黑话/社交"学生"（few-shot + LLM 注入）

chat-backup 的角色是"全量保真的消息中枢/数据源"。本模块提供：

A. 历史消息回填（Backfill）：
   - 把备份的 JSONL 对话对批量回填给 self_learning 的 Hub API
   - 把备份导出为 LivingMemory 可导入的 memory_transfer 格式
   - 提供 `export` 子命令与导出文件，供手动/脚本导入

B. 能力检测协同（Detection）：
   - 检测 LivingMemory / self_learning 是否已加载
   - 存在时仅做"保真备份 + 检索"，把"提炼记忆 / 学习风格"明确委托给它们

C. 双向打通（Bidirectional）：
   - 用 `add_llm_tools`（与 LivingMemory 一致）优先注册检索工具，回退 `register_tool`
   - 暴露统一检索端点，供 LivingMemory / self_learning 在上下文注入时复用
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger("astrbot")

# 协同插件别名
LIVING_MEMORY_ALIASES = ("LivingMemory", "astrbot_plugin_livingmemory")
SELF_LEARNING_ALIASES = ("Self Learning", "Self-Learning", "astrbot_plugin_self_learning")

# self_learning Hub API
SELF_LEARNING_HUB_BASE = "/api/hub/v1"


class CollaborationManager:
    """跨插件协作管理器。"""

    def __init__(self, plugin: Any, config: dict[str, Any] | None = None) -> None:
        self.plugin = plugin
        self.config = config or {}
        self._context = getattr(plugin, "context", None)
        self._livingmemory = None
        self._self_learning = None
        self._detected = False

    # ------------------------------------------------------------------
    # B. 能力检测协同
    # ------------------------------------------------------------------
    def detect_plugins(self) -> dict[str, Any]:
        """检测 LivingMemory 与 self_learning 是否已加载。

        通过 AstrBot Star 注册表（get_registered_star / get_all_stars）查找，
        命中后缓存插件对象，供回填 / 协作使用。
        """
        self._livingmemory = self._find_active_star(LIVING_MEMORY_ALIASES)
        self._self_learning = self._find_active_star(SELF_LEARNING_ALIASES)
        self._detected = True

        status = {
            "livingmemory": self._livingmemory is not None,
            "self_learning": self._self_learning is not None,
        }

        if status["livingmemory"]:
            logger.info("🤝 检测到 LivingMemory，启用长期记忆协作（chat-backup 仅做保真备份）")
        else:
            logger.info("📡 未检测到 LivingMemory，长期记忆交由用户自行决定")

        if status["self_learning"]:
            logger.info("🤝 检测到 Self-Learning，启用风格学习协作（chat-backup 提供历史原料）")
        else:
            logger.info("📡 未检测到 Self-Learning，风格学习不激活")

        return status

    def status(self) -> dict[str, Any]:
        """返回协作状态（供 WebUI / 命令展示）。"""
        # 不缓存检测：插件加载有先后，__init__ 时 detect 会因时序误报。
        # 每次都重新扫描 star_registry，代价仅遍历一个 list。
        self.detect_plugins()
        return {
            "livingmemory_detected": self._livingmemory is not None,
            "self_learning_detected": self._self_learning is not None,
            "backfill_to_self_learning": bool(
                self.config.get("sync_to_self_learning", True)
            ),
            "export_to_livingmemory": bool(
                self.config.get("sync_to_livingmemory", True)
            ),
        }

    def _find_active_star(self, aliases: Iterable[Any]) -> Optional[Any]:
        """在 AstrBot Star 注册表中查找指定别名的插件实例。"""
        raw_aliases = [str(a).strip() for a in aliases if str(a or "").strip()]
        wanted = {a.lower() for a in raw_aliases}
        if not wanted or not self._context:
            return None

        # 先尝试精确注册表查找
        getter = getattr(self._context, "get_registered_star", None)
        if callable(getter):
            for alias in raw_aliases:
                try:
                    star = getter(alias)
                except Exception:
                    star = None
                if self._is_star(star, wanted):
                    return star

        # 再遍历全部已加载插件
        all_getter = getattr(self._context, "get_all_stars", None)
        if not callable(all_getter):
            return None
        try:
            stars = all_getter() or []
        except Exception:
            return None

        for star in stars:
            if self._is_star(star, wanted):
                return star
        return None

    def _is_star(self, star: Any, wanted: set[str]) -> bool:
        if star is None:
            return False
        candidates = {
            getattr(star, "name", None),
            getattr(star, "display_name", None),
            getattr(star, "root_dir_name", None),
            getattr(star, "module_path", None),
        }
        normalized = {str(c).strip().lower() for c in candidates if c}
        return bool(normalized & wanted)

    # ------------------------------------------------------------------
    # A. 历史消息回填
    # ------------------------------------------------------------------
    def export_dialogue_pairs(self, limit: int = 0) -> list[dict[str, Any]]:
        """导出 user→bot 对话对（供 self_learning / 其他插件消费）。

        Returns:
            list: 每条记录含 sender_id / sender_name / message / group_id /
                  timestamp / role / message_id。
        """
        engine = getattr(self.plugin, "engine", None)
        if engine is None or not getattr(engine, "data_dir", None):
            return []

        pairs: list[dict[str, Any]] = []
        data_dir: Path = engine.data_dir
        count = 0

        for file_path in sorted(data_dir.glob("*.jsonl")):
            if limit and count >= limit:
                break
            parts = file_path.stem.rsplit("_", 1)
            chat_id = parts[0] if parts else file_path.stem
            is_group = len(parts) == 2 and parts[1] == "group"
            group_id = chat_id if is_group else "private"

            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        content = rec.get("content", "")
                        if not content:
                            continue
                        role = rec.get("role", "user")
                        pairs.append(
                            {
                                "sender_id": rec.get("sender_id") or (
                                    group_id if role == "user" else "bot"
                                ),
                                "sender_name": rec.get("sender_name") or "",
                                "message": content,
                                "group_id": group_id,
                                "timestamp": rec.get("timestamp") or time.time(),
                                "role": role,
                                "message_id": rec.get("message_id"),
                            }
                        )
                        count += 1
                        if limit and count >= limit:
                            break
            except Exception as e:
                logger.warning(f"[协作导出] 读取 {file_path.name} 失败: {e}")

        return pairs

    def build_livingmemory_transfer(self, limit: int = 0) -> dict[str, Any]:
        """按 LivingMemory memory_transfer 格式导出备份记录。

        LivingMemory 的 parse_transfer_content 支持 {content/summary/memory} 键，
        故以每条备份消息的原文为 content，session_id 用 chat_id。
        """
        pairs = self.export_dialogue_pairs(limit=limit)
        memories = []
        for p in pairs:
            memories.append(
                {
                    "content": p["message"],
                    "importance": 0.5,
                    "session_id": p["group_id"],
                    "metadata": {
                        "role": p["role"],
                        "timestamp": p["timestamp"],
                        "sender_name": p.get("sender_name") or "",
                    },
                    "source_messages": [
                        {
                            "role": p["role"],
                            "content": p["message"],
                            "sender_name": p.get("sender_name") or "",
                            "timestamp": p["timestamp"],
                        }
                    ],
                }
            )
        return {
            "format": "livingmemory",
            "schema_version": 1,
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "memory_count": len(memories),
            "memories": memories,
        }

    # ------------------------------------------------------------------
    # self_learning HTTP 回填
    # ------------------------------------------------------------------
    async def backfill_to_self_learning(
        self,
        base_url: str,
        limit: int = 100,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        """把历史对话对批量回填给 self_learning 的 Hub API。

        Args:
            base_url: self_learning 独立 WebUI 的 base（如 http://127.0.0.1:7833）
            limit: 单次最多回填条数

        Returns:
            dict: 成功/失败统计。
        """
        pairs = self.export_dialogue_pairs(limit=limit)
        if not pairs:
            return {"ok": False, "error": "没有可回填的历史记录", "pushed": 0}

        base = base_url.rstrip("/")
        ingest_url = base + SELF_LEARNING_HUB_BASE + "/messages/ingest"

        try:
            import aiohttp
        except ImportError:
            return {
                "ok": False,
                "error": "缺少 aiohttp，无法回填",
                "pushed": 0,
            }

        pushed = 0
        failed = 0
        last_error = ""
        timeout_obj = aiohttp.ClientTimeout(total=timeout)

        async with aiohttp.ClientSession(timeout=timeout_obj) as session:
            for p in pairs:
                payload = {
                    "group_id": p["group_id"],
                    "sender_id": p["sender_id"],
                    "sender_name": p["sender_name"] or p["sender_id"],
                    "message": p["message"],
                    "timestamp": p["timestamp"],
                    "platform": "chat_backup",
                    "message_id": p.get("message_id"),
                }
                try:
                    async with session.post(ingest_url, json=payload) as resp:
                        if resp.status in (200, 201, 204):
                            pushed += 1
                        else:
                            failed += 1
                            if not last_error:
                                last_error = f"HTTP {resp.status}"
                except Exception as e:
                    failed += 1
                    if not last_error:
                        last_error = str(e)

        if not self.config.get("sync_to_self_learning", True):
            # 若配置关闭，则只导出不推送
            return {
                "ok": True,
                "pushed": 0,
                "exported": len(pairs),
                "note": "sync_to_self_learning 已关闭，仅导出对话对",
            }

        return {
            "ok": failed == 0,
            "pushed": pushed,
            "failed": failed,
            "error": last_error or None,
        }

    # ------------------------------------------------------------------
    # C. 双向打通 / 工具兼容
    # ------------------------------------------------------------------
    def register_search_tool(self, tool: Any) -> bool:
        """优先用 add_llm_tools 注册检索工具（与 LivingMemory 一致），回退 register_tool。

        Returns:
            bool: 是否注册成功。
        """
        if self._context is None:
            return False

        if hasattr(self._context, "add_llm_tools"):
            try:
                self._context.add_llm_tools(tool)
                logger.info("🔧 已通过 add_llm_tools 注册 Agent 工具（与 LivingMemory 一致）")
                return True
            except Exception as e:
                logger.warning(f"add_llm_tools 注册失败，回退 register_tool: {e}")

        if hasattr(self._context, "register_tool"):
            try:
                self._context.register_tool(tool)
                logger.info("🔧 已通过 register_tool 注册 Agent 工具")
                return True
            except Exception as e:
                logger.warning(f"register_tool 注册失败: {e}")
        return False


def export_pairs_to_json(pairs: list[dict[str, Any]], dest: Path) -> int:
    """把对话对写成 JSONL 文件，返回写入条数。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "w", encoding="utf-8") as f:
        for p in pairs:
            f.write(json.dumps(p, ensure_ascii=False, default=str) + "\n")
    return len(pairs)
