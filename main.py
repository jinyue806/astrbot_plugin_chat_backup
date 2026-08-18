"""
AstrBot Plugin: 聊天记录备份 v0.4.6
====================================
实时备份聊天记录，支持混合检索（BM25 + FAISS）语义搜索。

功能：
- 实时备份聊天记录（用户消息 + 机器人回复）
- SQLite + JSONL 双通道存储
- 混合检索：BM25 (FTS5) + FAISS 向量检索 (可选)，RRF 融合
- /backup 命令：search / delete / stats / rebuild / help
- Agent 工具：search_chat_backup
- WebUI 浏览与检索

作者: OmniTopia (https://github.com/Omnitopia)
"""

import asyncio
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.star import Context, Star

from .retrieval import HybridRetriever, RRFFusion, TextProcessor
from .retrieval.bm25_retriever import BM25Retriever
from .retrieval.vector_retriever import VectorRetriever


class BackupEngine:
    """聊天记录备份引擎：SQLite 索引 + JSONL 文件双通道存储"""

    def __init__(
        self,
        data_dir: Path,
        config: dict[str, Any] | None = None,
        context: Any | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config = config or {}
        self.context = context

        self.db_path = self.data_dir / "chat_backup.db"
        self.text_processor = TextProcessor()

        # 异步写入队列相关配置（实时备份解耦）
        self.queue_maxsize = max(int(self.config.get("queue_maxsize", 1000)), 1)
        self.batch_size = max(int(self.config.get("batch_size", 20)), 1)
        self.batch_interval_seconds = max(
            float(self.config.get("batch_interval_seconds", 2.0)), 0.1
        )
        self.save_message_chain = bool(self.config.get("save_message_chain", True))

        # 后台 writer task / 队列 / 停止标记 / 待写入去重集合
        self.queue: Optional[asyncio.Queue] = None
        self._writer_task: Optional[asyncio.Task] = None
        self._writer_stop: Optional[asyncio.Event] = None
        # 已入队但尚未落盘的消息_id 集合，用于异步窗口内的实时去重
        self._pending_message_ids: set = set()

        # 构建检索器
        self.bm25_retriever = BM25Retriever(
            str(self.db_path), self.text_processor
        )
        self.rrf_fusion = RRFFusion()

        # 向量检索器（初始不可用，待 initialize 时按需启用）
        self.vector_retriever = VectorRetriever(None, config=self.config)

        self.hybrid_retriever = HybridRetriever(
            self.bm25_retriever,
            self.vector_retriever,
            self.rrf_fusion,
            config=self.config,
        )

    def _get_embedding_provider(self) -> Any | None:
        """从 AstrBot 上下文获取 Embedding Provider（未配置返回 None）"""
        if self.context is None:
            return None
        try:
            providers = self.context.get_all_embedding_providers()
            if providers:
                return providers[0]
        except Exception:
            pass
        return None

    async def initialize(self):
        """初始化数据库和索引

        容错策略：即使 BM25/FTS5 不可用，也要让 JSONL 存储正常工作，
        避免"空壳子"——消息能存 JSONL、WebUI/自检能读到数据。
        """
        errors = []

        # 1. 初始化 FTS5 虚拟表（失败不阻塞，降级为纯 JSONL + documents 表）
        try:
            await self.bm25_retriever.initialize()
        except Exception as e:
            logger.error(f"⚠️ FTS5 索引初始化失败（将降级为纯 JSONL 存储）: {e}")
            errors.append(f"fts5: {e}")

        # 2. 创建 documents 表（如果 FTS5 失败，此表仍可独立创建，用于存检索记录）
        try:
            await self._create_documents_table()
        except Exception as e:
            logger.error(f"⚠️ documents 表创建失败: {e}")
            errors.append(f"documents: {e}")

        # 3. 初始化向量检索器（可选）
        try:
            await self._init_vector_retriever()
        except Exception as e:
            logger.error(f"⚠️ 向量检索初始化失败: {e}")
            errors.append(f"vector: {e}")

        # 4. 迁移历史 JSONL 到 SQLite（如果 SQLite 不可用则跳过，不阻塞启动）
        try:
            await self._migrate_jsonl_if_needed()
        except Exception as e:
            logger.error(f"⚠️ JSONL 迁移失败（不影响 JSONL 存储）: {e}")
            errors.append(f"migrate: {e}")

        # 5. 启动后台写入任务（监听与落盘解耦，批量写入）
        try:
            self.queue = asyncio.Queue(maxsize=self.queue_maxsize)
            self._writer_stop = asyncio.Event()
            self._writer_task = asyncio.create_task(self._writer_loop())
            logger.info(
                f"🔁 后台批量写入任务已启动 (queue_maxsize={self.queue_maxsize}, "
                f"batch_size={self.batch_size}, interval={self.batch_interval_seconds}s)"
            )
        except Exception as e:
            logger.error(f"⚠️ 后台写入任务启动失败（将退化为同步写入）: {e}")
            errors.append(f"writer: {e}")

        if errors:
            logger.warning(f"备份引擎部分初始化失败（{len(errors)} 项），JSONL 存储仍可用: {'; '.join(errors)}")
        else:
            logger.info("✅ 备份引擎初始化完成（SQLite + BM25 + 可选 FAISS）")

    async def _init_vector_retriever(self):
        """按需初始化向量检索器（未配置 Embedding Provider 时优雅降级为纯 BM25）"""
        try:
            embedding_provider = self._get_embedding_provider()
            if embedding_provider is None:
                logger.info("⚠️ 未配置 Embedding Provider，向量检索不可用，降级为纯 BM25 检索")
                self.vector_retriever = VectorRetriever(None, config=self.config)
                return

            from astrbot.core.db.vec_db.faiss_impl.vec_db import FaissVecDB

            faiss_db = FaissVecDB(
                str(self.data_dir / "chat_backup_docs.db"),
                str(self.data_dir / "chat_backup.index"),
                embedding_provider,
            )
            await faiss_db.initialize()
            self.vector_retriever = VectorRetriever(faiss_db, config=self.config)
            logger.info("✅ 向量检索已启用 (FAISS)")
        except Exception as e:
            logger.warning(f"⚠️ 向量检索不可用，降级为纯 BM25 检索: {e}")
            self.vector_retriever = VectorRetriever(None, config=self.config)

    @staticmethod
    async def _column_exists(db, table: str, column: str) -> bool:
        """检查表中是否存在指定列（用于 ALTER 加列的幂等守卫）"""
        cursor = await db.execute(f"PRAGMA table_info({table})")
        rows = await cursor.fetchall()
        return any(row[1] == column for row in rows)

    async def _create_documents_table(self):
        """创建 documents 表（若不存在），结构与 AstrBot FaissVecDB 兼容。

        新增 message_id / message_chain 列（nullable，老数据为 NULL，不影响已有搜索）。
        对已存在的表用 ALTER TABLE ADD COLUMN 加列，并先用 PRAGMA table_info
        判断列是否存在，避免重复 ALTER 报错。
        """
        async with self.bm25_retriever._connect() as db:
            # 打开 WAL 后补充 synchronous=NORMAL，兼顾可靠性（WAL 下仍可落盘）与写入吞吐
            await db.execute("PRAGMA synchronous = NORMAL")

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id TEXT,
                    text TEXT NOT NULL,
                    metadata TEXT DEFAULT '{}',
                    created_at TEXT,
                    updated_at TEXT,
                    message_id TEXT,
                    message_chain TEXT
                )
                """
            )

            # 兼容已有表：先检查列是否存在，避免重复 ALTER 报错
            if not await self._column_exists(db, "documents", "message_id"):
                await db.execute("ALTER TABLE documents ADD COLUMN message_id TEXT")
            if not await self._column_exists(db, "documents", "message_chain"):
                await db.execute("ALTER TABLE documents ADD COLUMN message_chain TEXT")

            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_doc_chat_id "
                "ON documents(json_extract(metadata, '$.chat_id'))"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_doc_timestamp "
                "ON documents(json_extract(metadata, '$.timestamp'))"
            )
            # 实时去重索引：message_id 非空的记录建立索引，加速幂等查询
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_doc_message_id "
                "ON documents(message_id) WHERE message_id IS NOT NULL"
            )
            await db.commit()

    # ------------------------------------------------------------------
    # 存储
    # ------------------------------------------------------------------

    def _get_file_path(self, chat_id: str, is_group: bool) -> Path:
        """获取备份文件路径"""
        msg_type = "group" if is_group else "private"
        filename = f"{chat_id}_{msg_type}.jsonl"
        return self.data_dir / filename

    def _get_file_size_mb(self, file_path: Path) -> float:
        """获取文件大小（MB）"""
        if not file_path.exists():
            return 0.0
        return file_path.stat().st_size / (1024 * 1024)

    def _should_rotate_file(self, file_path: Path) -> bool:
        """检查是否需要轮转文件"""
        max_size = self.config.get("max_file_size_mb", 10)
        return self._get_file_size_mb(file_path) > max_size

    def _rotate_file(self, file_path: Path) -> None:
        """轮转文件（重命名为带时间戳的文件）"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        new_name = file_path.stem + f"_{timestamp}" + file_path.suffix
        new_path = file_path.parent / new_name
        file_path.rename(new_path)
        logger.info(f"📁 备份文件已轮转: {new_name}")

    async def save_message(
        self,
        chat_id: str,
        is_group: bool,
        role: str,
        content: str,
        sender_id: Optional[str] = None,
        sender_name: Optional[str] = None,
        message_id: Optional[str] = None,
        message_chain: Optional[list] = None,
    ) -> Optional[int]:
        """保存单条消息（异步队列入队，由后台 writer 批量落盘 JSONL + SQLite）。

        幂等去重：
        - message_id 非空时：先查 documents 表是否已有相同 message_id，有则直接返回
          已有 doc_id（跳过重复写入）；同时检查是否已入队未落盘（异步窗口内去重）。
        - message_id 为空时：退化为 content + timestamp + chat_id 去重（复用 _doc_exists）。

        队列满时降级为同步写入当前消息（不丢消息）。

        Returns:
            Optional[int]: 数据库中的记录 ID（新消息入队时返回 None，落盘后 doc_id 未知；
            命中去重则返回已有 doc_id）
        """
        timestamp = datetime.now().isoformat()

        # 幂等去重
        if message_id:
            existing = await self._find_doc_by_message_id(message_id)
            if existing is not None:
                return existing
            if message_id in self._pending_message_ids:
                return None
        else:
            if await self._doc_exists(content, timestamp, chat_id):
                return None

        # 构造待写入消息对象
        save_chain = self.save_message_chain and bool(message_chain)
        message = {
            "chat_id": chat_id,
            "is_group": bool(is_group),
            "role": role,
            "content": content,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "message_id": message_id,
            "message_chain": message_chain if save_chain else None,
            "timestamp": timestamp,
        }

        # 后台队列未初始化（例如引擎尚未 initialize 完成），退化为同步写入
        if self.queue is None or self._writer_task is None:
            return await self._write_single(message)

        if message_id:
            self._pending_message_ids.add(message_id)

        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:
            # 队列满：降级为同步写入当前消息，不丢消息
            if message_id:
                self._pending_message_ids.discard(message_id)
            logger.warning(
                f"⚠️ 备份写入队列已满 (maxsize={self.queue.maxsize})，"
                "降级为同步写入当前消息"
            )
            return await self._write_single(message)

        return None

    # ------------------------------------------------------------------
    # 异步批量写入
    # ------------------------------------------------------------------

    async def _writer_loop(self):
        """后台写入任务：攒满 batch 或达到刷新间隔后批量落盘。

        terminate 时置位 _writer_stop 后，队列会先被排空再退出，不留僵尸任务。
        """
        while True:
            batch: list = []
            got = 0
            try:
                item = await asyncio.wait_for(
                    self.queue.get(), timeout=self.batch_interval_seconds
                )
                batch.append(item)
                got += 1
            except asyncio.TimeoutError:
                item = None

            # 同批次内尽量多取，直到攒满 batch_size
            if item is not None:
                while len(batch) < self.batch_size:
                    try:
                        batch.append(self.queue.get_nowait())
                        got += 1
                    except asyncio.QueueEmpty:
                        break

            if got:
                try:
                    await self._flush_batch(batch)
                finally:
                    for _ in range(got):
                        self.queue.task_done()
            elif self._writer_stop is not None and (
                self._writer_stop.is_set() and self.queue.empty()
            ):
                break

    async def _flush_batch(self, batch: list):
        """批量落盘一批消息：JSONL 按 chat_id 分组批量写；SQLite 批量写。

        任一通道失败时降级：SQLite 逐条独立写入（坏一条不丢整批）。
        """
        # 1. JSONL 按 chat_id 分组批量写（减少文件开关次数）
        try:
            await self._flush_jsonl(batch)
        except Exception as e:
            logger.error(f"❌ 批量写 JSONL 失败: {e}", exc_info=True)

        # 2. SQLite 批量写入
        try:
            await self._flush_sqlite(batch)
        except Exception as e:
            logger.error(f"❌ 批量写 SQLite 失败: {e}", exc_info=True)
            # 降级：逐条独立写入，坏一条不丢整批
            for item in batch:
                try:
                    await self._write_sqlite_single(item)
                except Exception as e2:
                    logger.error(f"❌ 单条降级写入失败: {e2}", exc_info=True)

    async def _flush_jsonl(self, batch: list):
        """JSONL 按 chat_id 分组，每组一次性 open/append/close。"""
        groups: dict[tuple, list] = {}
        for item in batch:
            key = (item["chat_id"], bool(item["is_group"]))
            groups.setdefault(key, []).append(item)

        for (chat_id, is_group), items in groups.items():
            file_path = self._get_file_path(chat_id, is_group)
            if self._should_rotate_file(file_path):
                self._rotate_file(file_path)
            lines = []
            for item in items:
                record = self._build_jsonl_record(item)
                lines.append(json.dumps(record, ensure_ascii=False) + "\n")
            with open(file_path, "a", encoding="utf-8") as f:
                f.writelines(lines)

    async def _flush_sqlite(self, batch: list):
        """SQLite 批量写入：逐条 add_memory（保持调用签名不变），
        再在单个事务内批量更新 message_id / message_chain 列。"""
        updated: list = []
        for item in batch:
            metadata = self._build_metadata(item)
            try:
                doc_id = await self.hybrid_retriever.add_memory(
                    item["content"], metadata
                )
                if item.get("message_id"):
                    self._pending_message_ids.discard(item["message_id"])
                updated.append((doc_id, item.get("message_id"), self._chain_to_json(item)))
            except Exception as e:
                logger.error(f"批量写入单条失败: {e}", exc_info=True)
                if item.get("message_id"):
                    self._pending_message_ids.discard(item["message_id"])

        # 批量更新 message_id / message_chain，单个事务包裹（BEGIN ... COMMIT）
        updates = [
            (doc_id, mid, chain)
            for (doc_id, mid, chain) in updated
            if mid or chain
        ]
        if updates:
            async with self.bm25_retriever._connect() as db:
                for doc_id, mid, chain in updates:
                    await db.execute(
                        "UPDATE documents SET message_id = ?, message_chain = ? "
                        "WHERE id = ?",
                        (mid, chain, doc_id),
                    )
                await db.commit()

    async def _write_single(self, message: dict) -> Optional[int]:
        """同步写入单条消息（队列不可用 / 队列满降级时使用）"""
        try:
            await self._write_jsonl_single(message)
        except Exception as e:
            logger.error(f"❌ 写入 JSONL 失败: {e}", exc_info=True)
        try:
            return await self._write_sqlite_single(message)
        except Exception as e:
            logger.error(f"❌ 写入 SQLite 失败: {e}", exc_info=True)
            return None

    async def _write_jsonl_single(self, message: dict):
        file_path = self._get_file_path(
            message["chat_id"], bool(message["is_group"])
        )
        if self._should_rotate_file(file_path):
            self._rotate_file(file_path)
        record = self._build_jsonl_record(message)
        with open(file_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    async def _write_sqlite_single(self, message: dict) -> Optional[int]:
        metadata = self._build_metadata(message)
        doc_id = await self.hybrid_retriever.add_memory(
            message["content"], metadata
        )
        chain_json = self._chain_to_json(message)
        if message.get("message_id") or chain_json:
            async with self.bm25_retriever._connect() as db:
                await db.execute(
                    "UPDATE documents SET message_id = ?, message_chain = ? "
                    "WHERE id = ?",
                    (message.get("message_id"), chain_json, doc_id),
                )
                await db.commit()
        if message.get("message_id"):
            self._pending_message_ids.discard(message["message_id"])
        return doc_id

    def _build_jsonl_record(self, message: dict) -> dict:
        """构造 JSONL 记录（message_chain 为空则不写该 key，保持老记录兼容）"""
        record = {
            "timestamp": message["timestamp"],
            "role": message["role"],
            "content": message["content"],
        }
        if self.config.get("save_system_info", True):
            if message.get("sender_id"):
                record["sender_id"] = message["sender_id"]
            if message.get("sender_name"):
                record["sender_name"] = message["sender_name"]
            if message.get("is_group"):
                record["group_id"] = message["chat_id"]
        if message.get("message_id"):
            record["message_id"] = message["message_id"]
        if message.get("message_chain"):
            record["message_chain"] = message["message_chain"]
        return record

    def _build_metadata(self, message: dict) -> dict:
        """构造 SQLite metadata（保留既有字段，新增 message_id）"""
        metadata = {
            "chat_id": message["chat_id"],
            "is_group": bool(message["is_group"]),
            "role": message["role"],
            "sender_id": message.get("sender_id"),
            "sender_name": message.get("sender_name"),
            "timestamp": message["timestamp"],
            "create_time": time.time(),
            "last_access_time": time.time(),
            "importance": 0.5,
        }
        if message.get("message_id"):
            metadata["message_id"] = message["message_id"]
        return metadata

    def _chain_to_json(self, message: dict) -> Optional[str]:
        """message_chain 序列化为 JSON 字符串（为空返回 None）"""
        chain = message.get("message_chain")
        if not chain:
            return None
        return json.dumps(chain, ensure_ascii=False)

    async def _find_doc_by_message_id(self, message_id: str) -> Optional[int]:
        """按 message_id 查询已有记录（幂等去重）"""
        try:
            async with self.bm25_retriever._connect() as db:
                cursor = await db.execute(
                    "SELECT id FROM documents WHERE message_id = ?", (message_id,)
                )
                row = await cursor.fetchone()
                return row[0] if row else None
        except Exception:
            return None

    async def terminate(self):
        """停止后台写入任务：先排空队列，再取消 writer task。"""
        if self._writer_task is not None and not self._writer_task.done():
            if self._writer_stop is not None:
                self._writer_stop.set()
            try:
                # 等待队列排空（writer 处理完所有已入队消息并调用 task_done）
                await asyncio.wait_for(self.queue.join(), timeout=5)
            except asyncio.TimeoutError:
                logger.warning("⚠️ 备份写入队列排空超时，强制关闭")
            except Exception as e:
                logger.warning(f"⚠️ 等待备份队列排空异常: {e}")
            try:
                await asyncio.wait_for(self._writer_task, timeout=5)
            except asyncio.TimeoutError:
                self._writer_task.cancel()
                try:
                    await self._writer_task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                pass
        self.queue = None
        self._writer_task = None

    async def stop(self):
        """stop 别名：与 terminate 等价，兼容不同生命周期调用方。"""
        await self.terminate()

    async def delete_message(self, doc_id: int) -> bool:
        """删除记录（SQLite 索引 + JSONL 同步清理）

        Args:
            doc_id: SQLite 中的记录 ID

        Returns:
            bool: 是否删除成功
        """
        # 先从 documents 表读取内容以定位 JSONL 行
        content = None
        metadata = {}
        try:
            async with self.bm25_retriever._connect() as db:
                cursor = await db.execute(
                    "SELECT text, metadata FROM documents WHERE id = ?", (doc_id,)
                )
                row = await cursor.fetchone()
                if row:
                    content = row[0]
                    try:
                        metadata = json.loads(row[1]) if row[1] else {}
                    except (json.JSONDecodeError, TypeError):
                        metadata = {}
        except Exception as e:
            logger.warning(f"[删除] 读取记录失败 (doc_id={doc_id}): {e}")

        # 从索引删除
        deleted = await self.hybrid_retriever.delete_memory(doc_id)

        # 从 JSONL 同步清理（尽力而为）
        if content is not None:
            await self._remove_from_jsonl(metadata, content)

        return deleted

    async def _remove_from_jsonl(
        self, metadata: dict[str, Any], content: str
    ) -> None:
        """从 JSONL 文件中删除匹配的记录"""
        chat_id = metadata.get("chat_id")
        is_group = metadata.get("is_group", False)
        role = metadata.get("role")
        timestamp = metadata.get("timestamp")
        sender_id = metadata.get("sender_id")

        if not chat_id or not timestamp:
            return

        file_path = self._get_file_path(str(chat_id), bool(is_group))
        if not file_path.exists():
            return

        try:
            lines = file_path.read_text(encoding="utf-8").splitlines()
            keep_lines = []
            removed = False
            for line in lines:
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    keep_lines.append(line)
                    continue

                # 精确匹配：timestamp + content + role 一致才删除
                if (
                    record.get("timestamp") == timestamp
                    and record.get("content") == content
                    and record.get("role") == role
                    and (sender_id is None or record.get("sender_id") == sender_id)
                ):
                    removed = True
                    continue

                keep_lines.append(line)

            if removed:
                file_path.write_text("\n".join(keep_lines) + "\n", encoding="utf-8")
                logger.info(f"🗑️ 已从 JSONL 删除记录 (doc_id 对应记录)")
        except Exception as e:
            logger.error(f"[删除] JSONL 清理失败: {e}")

    # ------------------------------------------------------------------
    # 检索
    # ------------------------------------------------------------------

    async def search(
        self,
        query: str,
        k: int = 10,
        chat_id: str | None = None,
        role: str | None = None,
    ) -> list:
        """执行混合检索"""
        return await self.hybrid_retriever.search(query, k, chat_id, role)

    async def stats(self) -> dict:
        """获取统计信息（含数据目录、最近备份时间与备份文件清单）"""
        stats = {
            "total_documents": 0,
            "total_chats": 0,
            "total_jsonl_messages": 0,
            "total_jsonl_files": 0,
            "total_size_mb": 0.0,
            "vector_enabled": self.vector_retriever.available,
            "data_dir": str(self.data_dir),
            "data_dir_exists": self.data_dir.exists(),
            "last_backup_time": None,
            "last_backup_message": None,
            "files": [],
        }

        try:
            async with self.bm25_retriever._connect() as db:
                cursor = await db.execute("SELECT COUNT(*) FROM documents")
                row = await cursor.fetchone()
                stats["total_documents"] = row[0] if row else 0
        except Exception as e:
            logger.error(f"统计 documents 失败: {e}")

        chat_ids = set()
        try:
            async with self.bm25_retriever._connect() as db:
                cursor = await db.execute(
                    "SELECT DISTINCT json_extract(metadata, '$.chat_id') FROM documents"
                )
                async for row in cursor:
                    if row[0]:
                        chat_ids.add(str(row[0]))
        except Exception:
            pass
        stats["total_chats"] = len(chat_ids)

        # 统计 JSONL
        if self.data_dir.exists():
            for f in sorted(self.data_dir.glob("*.jsonl")):
                fname = f.name
                if fname.startswith("collab_"):
                    continue
                stats["total_jsonl_files"] += 1
                size_mb = f.stat().st_size / (1024 * 1024)
                stats["total_size_mb"] += size_mb

                msg_count = 0
                last_ts = None
                last_content = None
                try:
                    with open(f, "r", encoding="utf-8") as fp:
                        for line in fp:
                            line = line.strip()
                            if not line:
                                continue
                            msg_count += 1
                            try:
                                record = json.loads(line)
                                if record.get("timestamp"):
                                    last_ts = record.get("timestamp")
                                    last_content = (record.get("content") or "")[:40]
                            except (json.JSONDecodeError, TypeError):
                                pass
                except Exception:
                    pass

                stats["total_jsonl_messages"] += msg_count

                # 解析聊天 ID / 类型
                parts = f.stem.rsplit("_", 1)
                chat_id = parts[0] if len(parts) == 2 else f.stem
                msg_type = parts[1] if len(parts) == 2 else "unknown"

                stats["files"].append(
                    {
                        "filename": fname,
                        "chat_id": chat_id,
                        "type": msg_type,
                        "size_kb": round(size_mb * 1024, 1),
                        "message_count": msg_count,
                        "last_time": last_ts,
                        "last_message": last_content,
                    }
                )

                # 记录全局最近备份时间
                if last_ts and (stats["last_backup_time"] is None or last_ts > stats["last_backup_time"]):
                    stats["last_backup_time"] = last_ts
                    stats["last_backup_message"] = last_content

        stats["total_size_mb"] = round(stats["total_size_mb"], 2)
        return stats

    async def rebuild_index(self) -> int:
        """重建索引：清空 FTS 并从 documents 表重新索引

        Returns:
            int: 重建的记录数
        """
        # 重建 FTS
        async with self.bm25_retriever._connect() as db:
            await db.execute(f"DELETE FROM {self.bm25_retriever.fts_table}")
            await db.commit()

        # 重新索引所有 documents
        async with self.bm25_retriever._connect() as db:
            cursor = await db.execute(
                "SELECT id, text, metadata FROM documents ORDER BY id"
            )
            rows = await cursor.fetchall()

        count = 0
        for row in rows:
            doc_id, text, metadata_json = row
            try:
                metadata = json.loads(metadata_json) if metadata_json else {}
            except (json.JSONDecodeError, TypeError):
                metadata = {}
            await self.bm25_retriever.add_document(doc_id, text, metadata)
            count += 1

        logger.info(f"🔄 索引重建完成，共 {count} 条记录")
        return count

    # ------------------------------------------------------------------
    # JSONL 迁移
    # ------------------------------------------------------------------

    async def _migrate_jsonl_if_needed(self) -> None:
        """启动时将历史 JSONL 记录索引进 SQLite（按内容幂等去重）"""
        if not self.data_dir.exists():
            return

        jsonl_files = sorted(self.data_dir.glob("*.jsonl"))
        if not jsonl_files:
            return

        # 判断是否需要迁移：documents 表为空且存在 jsonl
        async with self.bm25_retriever._connect() as db:
            cursor = await db.execute("SELECT COUNT(*) FROM documents")
            row = await cursor.fetchone()
            doc_count = row[0] if row else 0

        if doc_count > 0:
            logger.info("✅ SQLite 已有索引，跳过 JSONL 迁移")
            return

        migrated = 0
        for file_path in jsonl_files:
            parts = file_path.stem.rsplit("_", 1)
            if len(parts) == 2:
                chat_id, msg_type = parts
                is_group = msg_type == "group"
            else:
                chat_id = file_path.stem
                is_group = False

            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except (json.JSONDecodeError, TypeError):
                            continue

                        content = record.get("content", "")
                        if not content:
                            continue

                        role = record.get("role", "user")
                        sender_id = record.get("sender_id")
                        sender_name = record.get("sender_name")
                        timestamp = record.get("timestamp")

                        # 幂等去重：检查是否已存在相同内容 + 时间戳
                        if await self._doc_exists(content, timestamp, chat_id):
                            continue

                        metadata = {
                            "chat_id": chat_id,
                            "is_group": bool(is_group),
                            "role": role,
                            "sender_id": sender_id,
                            "sender_name": sender_name,
                            "timestamp": timestamp,
                            "create_time": self._parse_timestamp(timestamp),
                            "last_access_time": self._parse_timestamp(timestamp),
                            "importance": 0.5,
                        }

                        try:
                            await self.hybrid_retriever.add_memory(content, metadata)
                            migrated += 1
                        except Exception as e:
                            logger.error(f"迁移记录失败: {e}")
            except Exception as e:
                logger.error(f"读取 JSONL 失败 {file_path}: {e}")

        if migrated:
            logger.info(f"📥 已从 JSONL 迁移 {migrated} 条历史记录到 SQLite 索引")
        else:
            logger.info("📥 JSONL 迁移完成（无新增记录）")

    async def _doc_exists(self, content: str, timestamp: str, chat_id: str) -> bool:
        """检查记录是否已存在（幂等去重）"""
        try:
            async with self.bm25_retriever._connect() as db:
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM documents WHERE text = ? AND "
                    "json_extract(metadata, '$.timestamp') = ? AND "
                    "json_extract(metadata, '$.chat_id') = ?",
                    (content, timestamp, chat_id),
                )
                row = await cursor.fetchone()
                return (row[0] if row else 0) > 0
        except Exception:
            return False

    @staticmethod
    def _parse_timestamp(ts: str) -> float:
        """解析 ISO 时间戳为浮点数，失败时返回当前时间"""
        if not ts:
            return time.time()
        try:
            dt = datetime.fromisoformat(ts)
            return dt.timestamp()
        except (ValueError, TypeError):
            return time.time()


class Main(Star):
    """聊天记录备份插件 v0.4.6

    功能：
    - 实时监听并备份所有聊天消息（用户消息 + 机器人回复）
    - SQLite + JSONL 双通道存储
    - 混合检索（BM25 + FAISS 可选）
    - /backup 命令与 Agent 工具
    - WebUI 浏览与检索
    """

    def __init__(self, context: Context, config: dict = None):
        """初始化插件"""
        super().__init__(context)
        self.config = config or {}
        self.web_server = None
        self.engine: Optional[BackupEngine] = None
        self._search_tool = None
        self.collaboration = None
        self._page_api = None

        # 获取插件数据目录 - 遵循 AstrBot 插件存储规范
        # 注意：AstrBot 中 self.name 在不同版本可能返回 metadata.yaml 的 name
        # 或安装目录名（如 astrbot_plugin_chat_backup）。为兼容不同环境，
        # 这里同时考虑两种可能，并用"优先使用当前名、兼容旧目录"策略。
        plugin_name = getattr(self, "name", "astrbot_plugin_chat_backup")
        try:
            from astrbot.api.all import StarTools

            self.data_dir = StarTools.get_data_dir(plugin_name)
        except Exception:
            try:
                from astrbot.core.utils.astrbot_path import get_astrbot_data_path

                self.data_dir = (
                    Path(get_astrbot_data_path()) / "plugin_data" / plugin_name
                )
            except ImportError:
                self.data_dir = Path("data") / "plugin_data" / plugin_name

        # 兼容旧目录：如果旧目录 astrbot_plugin_history 存在且有数据，
        # 而当前目录不同且无数据，则优先使用旧目录（避免"检测不到旧备份"）。
        legacy_dir = None
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            legacy_dir = Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_history"
        except Exception:
            legacy_dir = Path("data") / "plugin_data" / "astrbot_plugin_history"

        if (
            legacy_dir is not None
            and legacy_dir != self.data_dir
            and legacy_dir.exists()
            and any(legacy_dir.glob("*.jsonl"))
            and not any(self.data_dir.glob("*.jsonl"))
        ):
            logger.info(f"🔀 检测到旧数据目录有备份，切换到: {legacy_dir}")
            self.data_dir = legacy_dir
        else:
            # 反向兼容：如果当前目录没有数据但旧目录有，也切换到旧目录
            pass

        self.data_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"📦 聊天记录备份插件 v0.4.6 已加载，数据目录: {self.data_dir}")

    async def initialize(self):
        """插件初始化：数据库 + 检索索引 + Agent 工具 + WebUI"""
        try:
            self.engine = BackupEngine(self.data_dir, self.config, context=self.context)
            await self.engine.initialize()
            logger.info("✅ 备份引擎初始化完成（SQLite + BM25 + 可选 FAISS）")
        except Exception as e:
            logger.error(f"❌ 备份引擎初始化失败: {e}", exc_info=True)

        # 初始化跨插件协作层（能力检测 + 历史回填 + 双向打通）
        self.collaboration = None
        try:
            from .collaboration import CollaborationManager

            self.collaboration = CollaborationManager(self, config=self.config)
            self.collaboration.detect_plugins()
        except Exception as e:
            logger.warning(f"跨插件协作层初始化失败（不影响插件主功能）: {e}")

        # 注册 Dashboard 官方插件页面 API（旧版 AstrBot 无该 API 时优雅降级）
        try:
            from .page_api import PluginPageApi

            self._page_api = PluginPageApi(self)
            self._page_api.register_routes()
            logger.info("🖥️ 已注册 Dashboard 内嵌插件页面 API")
        except Exception as e:
            logger.warning(f"Dashboard 内嵌页面 API 注册失败（不影响独立 WebUI）: {e}")

        # 注册 Agent 工具（优先 add_llm_tools，与 LivingMemory 一致，回退 register_tool）
        try:
            from .tools import SearchChatBackupTool

            self._search_tool = SearchChatBackupTool(context=self.context, engine=self.engine)
            registered = False
            if self.collaboration is not None:
                registered = self.collaboration.register_search_tool(self._search_tool)
            else:
                try:
                    self.context.register_tool(self._search_tool)
                    registered = True
                except Exception:
                    registered = False
            logger.info("🔧 已注册 Agent 工具: search_chat_backup" if registered
                        else "⚠️ Agent 工具注册失败（不影响插件主功能）")
        except Exception as e:
            logger.warning(f"Agent 工具注册失败（不影响插件主功能）: {e}")

        # 启动 WebUI
        if self.config.get("enable_webui", True):
            try:
                from .web_server import WebServer

                port = self.config.get("webui_port", 8866)
                password = self.config.get("webui_password", "")
                self.web_server = WebServer(self, port=port, password=password)
                await self.web_server.start()
            except Exception as e:
                logger.error(f"❌ WebUI 启动失败: {e}", exc_info=True)

    # ------------------------------------------------------------------
    # 命令处理
    # ------------------------------------------------------------------

    @filter.command("backup")
    async def backup_command(self, event: AstrMessageEvent):
        """处理 /backup 命令"""
        if not self.engine:
            yield event.plain_result("❌ 备份引擎尚未初始化完成，请稍后再试。")
            return

        message_str = (event.message_str or "").strip()
        # 移除命令前缀 /backup
        parts = re.sub(r"^/\w+\s*", "", message_str).strip().split(maxsplit=1)
        if not parts or not parts[0]:
            yield event.plain_result(self._backup_help())
            return

        sub_command = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else ""

        if sub_command == "search":
            if not arg:
                yield event.plain_result("❌ 用法: /backup search <关键词>")
                return
            async for msg in self._handle_search(event, arg):
                yield msg

        elif sub_command == "delete":
            if not arg:
                yield event.plain_result("❌ 用法: /backup delete <id>")
                return
            async for msg in self._handle_delete(event, arg):
                yield msg

        elif sub_command == "stats":
            yield event.plain_result(await self._handle_stats())

        elif sub_command == "files":
            yield event.plain_result(await self._handle_files())

        elif sub_command == "diag":
            yield event.plain_result(await self._handle_diag())

        elif sub_command == "rebuild":
            yield event.plain_result(await self._handle_rebuild())

        elif sub_command == "export":
            yield event.plain_result(await self._handle_export(arg))

        elif sub_command == "diag":
            yield event.plain_result(await self._handle_diag())

        elif sub_command == "status":
            yield event.plain_result(await self._handle_collab_status())

        else:
            yield event.plain_result(self._backup_help())

    async def _handle_search(self, event, query: str) -> Any:
        """处理 search 子命令"""
        try:
            results = await self.engine.search(query=query, k=10)
        except Exception as e:
            logger.error(f"检索失败: {e}", exc_info=True)
            yield event.plain_result(f"❌ 检索失败: {e}")
            return

        if not results:
            yield event.plain_result(f"🔍 未找到与「{query}」相关的聊天记录。")
            return

        lines = [f"🔍 与「{query}」相关的聊天记录（{len(results)} 条）：", ""]
        for i, r in enumerate(results, 1):
            metadata = r.metadata if isinstance(r.metadata, dict) else {}
            role_label = "🤖 Bot" if metadata.get("role") == "assistant" else "👤 用户"
            chat_label = metadata.get("chat_id", "?")
            group_label = "群聊" if metadata.get("is_group") else "私聊"
            ts = metadata.get("timestamp", "")
            sender = metadata.get("sender_name", "")
            content = (r.content or "").replace("\n", " ")
            if len(content) > 60:
                content = content[:60] + "…"
            score = round(r.final_score, 3)

            lines.append(
                f"{i}. [ID {r.doc_id}] ({group_label} {chat_label}) {role_label} "
                f"{sender} @{ts}"
            )
            lines.append(f"   「{content}」 相关度 {score}")
            lines.append("")

        yield event.plain_result("\n".join(lines))

    async def _handle_delete(self, event, id_str: str) -> Any:
        """处理 delete 子命令"""
        try:
            doc_id = int(id_str.strip())
        except (ValueError, TypeError):
            yield event.plain_result(f"❌ 无效的记录 ID: {id_str}")
            return

        try:
            ok = await self.engine.delete_message(doc_id)
        except Exception as e:
            logger.error(f"删除失败: {e}", exc_info=True)
            yield event.plain_result(f"❌ 删除失败: {e}")
            return

        if ok:
            yield event.plain_result(f"🗑️ 已删除记录 #{doc_id}（SQLite 索引 + JSONL 同步清理）")
        else:
            yield event.plain_result(f"⚠️ 记录 #{doc_id} 不存在或删除失败，可尝试 /backup rebuild 重建索引。")

    async def _handle_stats(self) -> str:
        """处理 stats 子命令：透明展示备份位置 / 时间 / 内容"""
        try:
            stats = await self.engine.stats()
        except Exception as e:
            logger.error(f"统计失败: {e}", exc_info=True)
            return f"❌ 统计失败: {e}"

        vector_state = "✅ 已启用" if stats["vector_enabled"] else "⚠️ 未配置（纯 BM25）"
        lines = [
            "📊 聊天记录备份统计",
            "----------------",
            "📍 备份位置：",
        ]
        if stats.get("data_dir_exists"):
            lines.append(f"   📁 {stats.get('data_dir')}")
        else:
            lines.append(f"   ⚠️ {stats.get('data_dir')}（目录不存在，尚未写入任何备份）")

        lines.append(f"🕐 最近备份时间：{stats.get('last_backup_time') or '暂无备份'}")
        if stats.get("last_backup_message"):
            lines.append(f"   💬 最近消息：{stats.get('last_backup_message')}")

        lines.append("")
        lines.append("📄 已备份内容：")
        lines.append(f"   • SQLite 索引记录: {stats['total_documents']} 条")
        lines.append(f"   • JSONL 消息: {stats['total_jsonl_messages']} 条")
        lines.append(f"   • 备份文件: {stats.get('total_jsonl_files', 0)} 个")
        lines.append(f"   • 会话数: {stats['total_chats']} 个")
        lines.append(f"   • 总占用: {stats['total_size_mb']} MB")
        lines.append(f"   • 向量检索: {vector_state}")
        lines.append("")
        lines.append("💡 想查看每个备份文件详情？用 /backup files")
        return "\n".join(lines)

    async def _handle_files(self) -> str:
        """处理 files 子命令：列出备份文件清单"""
        try:
            stats = await self.engine.stats()
        except Exception as e:
            logger.error(f"获取备份文件失败: {e}", exc_info=True)
            return f"❌ 获取备份文件失败: {e}"

        files = stats.get("files", [])
        if not files:
            return (
                "📂 暂无备份文件\n"
                "----------------\n"
                "插件会在收到消息时自动备份，请先和机器人对话试试。\n"
                f"数据目录：{stats.get('data_dir')}"
            )

        lines = ["📂 备份文件清单", "----------------"]
        for f in files:
            ftype = "👥 群聊" if f["type"] == "group" else ("👤 私聊" if f["type"] == "private" else "❓ 未知")
            lines.append(f"• {f['filename']} ({ftype})")
            lines.append(f"   💬 {f['message_count']} 条 | {f['size_kb']} KB | 更新于 {f['last_time'] or '未知'}")
            if f.get("last_message"):
                lines.append(f"   📝 最近: {f['last_message']}")
            lines.append("")
        lines.append(f"📍 数据目录：{stats.get('data_dir')}")
        return "\n".join(lines)

    async def _handle_diag(self) -> str:
        """处理 diag 子命令：在聊天中直接诊断插件各模块运行状态"""
        lines = ["🔬 插件诊断报告", "----------------"]

        # 1. 引擎状态
        if self.engine is None:
            lines.append("❌ 备份引擎: 未初始化")
        else:
            lines.append("✅ 备份引擎: 已初始化")

        # 2. 数据目录
        data_dir = getattr(self, "data_dir", None)
        if data_dir:
            exists = data_dir.exists()
            lines.append(f"📍 数据目录: {'✅ 存在' if exists else '⚠️ 不存在'}")
            lines.append(f"   📁 {data_dir}")
            if exists:
                jsonl_files = list(data_dir.glob("*.jsonl"))
                backup_files = [f for f in jsonl_files if not (f.name.startswith('collab_') or 'collab' in f.name)]
                lines.append(f"   📄 备份文件(JSONL): {len(backup_files)} 个")
                total_msgs = 0
                for f in backup_files:
                    try:
                        with open(f, "r", encoding="utf-8") as fp:
                            total_msgs += sum(1 for _ in fp)
                    except Exception:
                        pass
                lines.append(f"   💬 备份消息: {total_msgs} 条")
        else:
            lines.append("❌ 数据目录: 未设置")

        # 3. SQLite 索引
        if self.engine is not None:
            try:
                stats = await self.engine.stats()
                lines.append(f"🗄️ SQLite 索引: {stats['total_documents']} 条记录")
                vector_state = "✅ 已启用" if stats["vector_enabled"] else "⚠️ 未配置（纯 BM25）"
                lines.append(f"🧠 向量检索: {vector_state}")
            except Exception as e:
                lines.append(f"❌ SQLite 索引查询失败: {e}")

        # 4. WebUI 状态
        if self.web_server is not None:
            port = self.config.get("webui_port", 8866)
            pwd = self.config.get("webui_password", "")
            lines.append(f"🌐 WebUI: 已启动（端口 {port}）")
            lines.append(f"   🔒 密码保护: {'✅ 已启用' if pwd else '⚠️ 未启用'}")
        else:
            lines.append(f"⚠️ WebUI: 未启动（配置 enable_webui={self.config.get('enable_webui', True)}）")

        # 5. 跨插件协作
        if self.collaboration is not None:
            try:
                status = self.collaboration.status()
                lines.append(f"🤝 LivingMemory: {'✅ 已检测' if status.get('livingmemory_detected') else '❌ 未检测'}")
                lines.append(f"🤝 Self-Learning: {'✅ 已检测' if status.get('self_learning_detected') else '❌ 未检测'}")
            except Exception as e:
                lines.append(f"❌ 协作层状态查询失败: {e}")
        else:
            lines.append("⚠️ 跨插件协作层: 未初始化")

        # 6. 配置概览
        lines.append("")
        lines.append("⚙️ 配置概览：")
        lines.append(f"   • 私聊备份: {'开' if self.config.get('enable_private', True) else '关'}")
        lines.append(f"   • 群聊备份: {'开' if self.config.get('enable_group', True) else '关'}")
        lines.append(f"   • 保存系统信息: {'开' if self.config.get('save_system_info', True) else '关'}")
        lines.append(f"   • 备份上限: {self.config.get('max_file_size_mb', 10)} MB/文件")

        lines.append("")
        lines.append("💡 排查建议：")
        lines.append("   • 若数据目录存在但消息=0：先和机器人发消息，检查 enable_private/enable_group 开关")
        lines.append("   • 若数据目录不存在：插件尚未写入任何数据，同样先产生对话")
        lines.append("   • 若 SQLite 记录=0 但 JSONL 有消息：尝试 /backup rebuild 重建索引")
        return "\n".join(lines)

    async def _handle_rebuild(self) -> str:
        """处理 rebuild 子命令"""
        try:
            count = await self.engine.rebuild_index()
            return f"🔄 索引重建完成，共 {count} 条记录已重新索引。"
        except Exception as e:
            logger.error(f"重建失败: {e}", exc_info=True)
            return f"❌ 索引重建失败: {e}"

    async def _handle_export(self, arg: str) -> str:
        """处理 export 子命令：导出对话对供 LivingMemory / self_learning 回填。

        用法：
            /backup export              -> 导出到 data_dir/collab/export.jsonl
            /backup export backfill=<url> [limit=<n>]
                                        -> 直接回填给 self_learning Hub API
        """
        if self.collaboration is None:
            return "❌ 协作层未初始化，无法导出。"

        # 解析参数
        limit = 0
        backfill_url = None
        for token in (arg or "").split():
            if token.startswith("limit="):
                try:
                    limit = max(0, int(token.split("=", 1)[1]))
                except (ValueError, IndexError):
                    limit = 0
            elif token.startswith("backfill="):
                backfill_url = token.split("=", 1)[1].strip().strip('"\'')

        if backfill_url:
            result = await self.collaboration.backfill_to_self_learning(
                base_url=backfill_url, limit=limit or 200
            )
            lines = [f"📤 回填 self_learning 结果："]
            lines.append(f"✅ 成功推送: {result.get('pushed', 0)} 条")
            if result.get("failed"):
                lines.append(f"❌ 失败: {result.get('failed')} 条")
            if result.get("error"):
                lines.append(f"⚠️ 错误: {result.get('error')}")
            if result.get("exported"):
                lines.append(f"📦 已导出: {result.get('exported')} 条（sync 已关闭）")
            return "\n".join(lines)

        # 默认导出到 data_dir/collab/export.jsonl
        dest = self.data_dir / "collab" / "export.jsonl"
        try:
            pairs = self.collaboration.export_dialogue_pairs(limit=limit)
            from .collaboration import export_pairs_to_json

            written = export_pairs_to_json(pairs, dest)
            # 同时导出 LivingMemory 兼容格式
            transfer = self.collaboration.build_livingmemory_transfer(limit=limit)
            lm_dest = self.data_dir / "collab" / "livingmemory_transfer.json"
            lm_dest.parent.mkdir(parents=True, exist_ok=True)
            with open(lm_dest, "w", encoding="utf-8") as f:
                json.dump(transfer, f, ensure_ascii=False, indent=2, default=str)

            collab_status = self.collaboration.status()
            lines = [f"📦 已导出 {written} 条对话对："]
            lines.append(f"📁 通用对话对: {dest}")
            lines.append(f"🧠 LivingMemory 格式: {lm_dest}")
            lines.append(f"🤝 LivingMemory 检测: {'✅ 已加载' if collab_status['livingmemory_detected'] else '❌ 未加载'}")
            lines.append(f"🎓 Self-Learning 检测: {'✅ 已加载' if collab_status['self_learning_detected'] else '❌ 未加载'}")
            lines.append("")
            lines.append("💡 回填到 self_learning 可用：/backup export backfill=<独立WebUI地址> [limit=<n>]")
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"导出失败: {e}", exc_info=True)
            return f"❌ 导出失败: {e}"

    async def _handle_collab_status(self) -> str:
        """处理 status 子命令：展示跨插件协作状态。"""
        if self.collaboration is None:
            return "❌ 协作层未初始化。"
        status = self.collaboration.status()
        lines = [
            "🤝 跨插件协作状态",
            "----------------",
            f"LivingMemory: {'✅ 已加载' if status['livingmemory_detected'] else '❌ 未加载'}",
            f"Self-Learning: {'✅ 已加载' if status['self_learning_detected'] else '❌ 未加载'}",
            f"回填 self_learning: {'开' if status['backfill_to_self_learning'] else '关'}",
            f"导出 LivingMemory: {'开' if status['export_to_livingmemory'] else '关'}",
            "",
            "💡 本插件定位为『全量保真消息中枢』：",
            "   - 记忆提炼 -> 委托 LivingMemory",
            "   - 风格学习 -> 委托 Self-Learning",
            "   - 本插件只做保真备份 + 语义检索",
        ]
        return "\n".join(lines)

    def _backup_help(self) -> str:
        return (
            "📚 聊天记录备份插件 v0.4.6 命令帮助\n"
            "----------------\n"
            "🔍 /backup search <关键词> — 混合检索聊天记录（BM25+FAISS）\n"
            "🗑️ /backup delete <id> — 删除指定记录（ID 来自搜索结果）\n"
            "📊 /backup stats — 查看备份位置 / 时间 / 内容统计\n"
            "📂 /backup files — 查看备份文件清单\n"
            "🔬 /backup diag — 运行插件诊断，排查各模块状态\n"
            "🔄 /backup rebuild — 重建检索索引\n"
            "📦 /backup export [backfill=<url>] [limit=<n>] — 导出/回填对话对\n"
            "🤝 /backup status — 查看跨插件协作状态\n"
            "❓ /backup help — 显示本帮助\n"
        )

    # ------------------------------------------------------------------
    # 消息监听
    # ------------------------------------------------------------------

    def _extract_text(self, event: AstrMessageEvent) -> str:
        """从事件中提取纯文本内容（供搜索索引用）"""
        try:
            content = getattr(event, "message_str", "")
            if not content:
                message = getattr(event, "message_obj", None)
                if not message:
                    return ""

                text_parts = []
                for seg in getattr(message, "message", []):
                    seg_type = getattr(seg, "type", None)
                    if seg_type == "reply":
                        continue
                    if hasattr(seg, "text") and seg.text:
                        text = seg.text.strip()
                        if text:
                            text_parts.append(text)

                content = " ".join(text_parts).strip()

            content = self._clean_content(content)
            return content.strip()
        except AttributeError:
            return ""

    def _clean_content(self, content: str) -> str:
        """清洗文本：去掉 @ 昵称 和系统提示，保留现有 at 清洗正则与系统提示清洗正则。"""
        content = re.sub(r"@[^\(]+\(\d+\)\s*", "", content)
        content = re.sub(
            r"\[系统提示[：:][^\]]*\]\s*", "", content, flags=re.DOTALL
        )
        return content.strip()

    def _extract_message(self, event: AstrMessageEvent):
        """提取消息：返回 (纯文本 content, 完整 message_chain)。

        content 从消息链中派生成纯文本用于搜索索引；
        message_chain 为完整段列表（图片/语音/at/文件等元信息）用于非文本保真。
        """
        chain = self._extract_message_chain(event)
        content = self._derive_content_from_chain(chain) if chain else ""
        if not content:
            # 兜底：链不可用（如 message_obj 缺失但有 message_str）时用纯文本提取
            content = self._extract_text(event)
        return content, chain

    def _extract_message_chain(self, event: AstrMessageEvent) -> list:
        """从事件中提取完整消息链：list[dict]，每段形如
        {"type": "text"/"image"/"at"/"record"/"file"/"face"/"reply"/"video",
         "text": "...", "data": {...}}。
        """
        chain: list = []
        try:
            message = getattr(event, "message_obj", None)
            if not message:
                return chain
            for seg in getattr(message, "message", []):
                entry = self._build_chain_entry(
                    seg, getattr(seg, "type", None)
                )
                if entry:
                    chain.append(entry)
        except Exception as e:
            logger.error(f"提取消息链失败: {e}", exc_info=True)
        return chain

    def _build_chain_entry(self, seg, seg_type):
        """把单个消息段转换为保真 dict（对缺属性用 getattr 安全取值）。"""
        text = getattr(seg, "text", "") or ""
        data: dict = {}
        try:
            if seg_type == "text":
                return {"type": "text", "text": text}
            if seg_type == "image":
                data = {
                    "url": getattr(seg, "url", None),
                    "file": getattr(seg, "file", None),
                    "file_id": getattr(seg, "file_id", None),
                }
                return {"type": "image", "text": text, "data": data}
            if seg_type == "at":
                data = {
                    "qq": getattr(seg, "qq", None),
                    "target": getattr(seg, "target", None),
                }
                return {"type": "at", "text": text, "data": data}
            if seg_type == "record":
                data = {
                    "url": getattr(seg, "url", None),
                    "file": getattr(seg, "file", None),
                    "file_id": getattr(seg, "file_id", None),
                }
                return {"type": "record", "text": text, "data": data}
            if seg_type == "file":
                data = {
                    "url": getattr(seg, "url", None),
                    "file": getattr(seg, "file", None),
                    "file_id": getattr(seg, "file_id", None),
                    "name": getattr(seg, "name", None),
                }
                return {"type": "file", "text": text, "data": data}
            if seg_type == "face":
                data = {
                    "face_id": getattr(seg, "face_id", None),
                    "name": getattr(seg, "name", None),
                }
                return {"type": "face", "text": text, "data": data}
            if seg_type == "reply":
                data = {"id": getattr(seg, "id", None)}
                return {"type": "reply", "text": text, "data": data}
            if seg_type == "video":
                data = {
                    "url": getattr(seg, "url", None),
                    "file": getattr(seg, "file", None),
                    "file_id": getattr(seg, "file_id", None),
                }
                return {"type": "video", "text": text, "data": data}
            # 其他类型：尽力 getattr 常见属性
            for attr in ("url", "file", "file_id", "name", "qq", "target", "id", "face_id"):
                try:
                    val = getattr(seg, attr, None)
                    if val is not None:
                        data[attr] = val
                except Exception:
                    pass
            return {"type": seg_type or "unknown", "text": text, "data": data}
        except Exception as e:
            logger.error(f"构建消息链段失败: {e}", exc_info=True)
            return {"type": seg_type or "unknown", "text": text, "data": data}

    def _derive_content_from_chain(self, chain: list) -> str:
        """从消息链派生纯文本 content（join 所有 text 段 + 去掉 at 正则清理）。"""
        parts = []
        for entry in chain:
            text = (entry.get("text") or "").strip()
            if text:
                parts.append(text)
        content = " ".join(parts).strip()
        return self._clean_content(content)

    _PLACEHOLDER_BY_TYPE = {
        "image": "[图片]",
        "record": "[语音]",
        "file": "[文件]",
        "video": "[视频]",
        "face": "[表情]",
        "at": "[At]",
        "reply": "[回复]",
    }

    def _fallback_content_for_chain(self, chain: list) -> str:
        """当消息链派生不出纯文本（纯非文本消息）时，按链首段类型生成占位符 content，
        保证纯图片/语音/文件/视频/表情等消息仍可被搜索索引。"""
        if not chain:
            return ""
        for entry in chain:
            seg_type = entry.get("type") or ""
            if seg_type == "reply":
                # 回复段本身无独立文本时跳过，看后续真实内容段
                continue
            return self._PLACEHOLDER_BY_TYPE.get(seg_type, f"[{seg_type}]")
        # 链里全是 reply 段（极罕见），退回用 reply 占位符
        return "[回复]"

    def _is_group(self, event: AstrMessageEvent) -> bool:
        """判断是否为群聊消息"""
        try:
            if hasattr(event, "message_obj") and event.message_obj:
                msg_obj = event.message_obj
                if hasattr(msg_obj, "group_id") and msg_obj.group_id:
                    return True

            if hasattr(event, "is_group_message"):
                result = event.is_group_message()
                if result:
                    return True

            group_id = event.get_group_id()
            return group_id is not None and group_id != ""
        except AttributeError:
            return False

    def _should_backup(self, event: AstrMessageEvent, is_group: bool) -> bool:
        """检查是否应该备份该消息"""
        if is_group and not self.config.get("enable_group", True):
            return False
        if not is_group and not self.config.get("enable_private", True):
            return False

        if is_group:
            group_id = str(event.get_group_id() or "")
            whitelist = [str(x) for x in self.config.get("group_whitelist", [])]
            blacklist = [str(x) for x in self.config.get("group_blacklist", [])]

            if whitelist and group_id not in whitelist:
                return False
            if group_id in blacklist:
                return False

        return True

    @filter.event_message_type(EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent, *args, **kwargs):
        """监听接收到的消息"""
        try:
            is_group = self._is_group(event)

            if not self._should_backup(event, is_group):
                return

            # 提取纯文本 content 与完整 message_chain（非文本保真）
            content, message_chain = self._extract_message(event)
            if not content and not message_chain:
                # 既无文本也无消息链才跳过（纯非文本消息链有数据，不能跳过）
                return
            if not content:
                # 纯非文本消息：按链首段类型生成占位符 content，保证可搜索索引
                content = self._fallback_content_for_chain(message_chain)

            chat_id = event.get_group_id() if is_group else event.get_sender_id()
            if not chat_id:
                return

            sender_id = event.get_sender_id()
            sender_name = None
            if hasattr(event, "get_sender_name"):
                sender_name = event.get_sender_name()

            # 消息 id：AstrBot 的 message_obj 提供 message_id（getattr 安全取值）
            message_id = None
            try:
                message_obj = getattr(event, "message_obj", None)
                if message_obj is not None:
                    message_id = getattr(message_obj, "message_id", None)
            except Exception:
                message_id = None

            await self._save(
                event,
                chat_id,
                is_group,
                "user",
                content,
                sender_id,
                sender_name,
                message_id=message_id,
                message_chain=message_chain,
            )
        except Exception as e:
            logger.error(f"❌ 处理消息失败: {e}", exc_info=True)

    @filter.on_decorating_result()
    async def on_bot_response(self, event: AstrMessageEvent, *args, **kwargs):
        """监听机器人的回复"""
        try:
            result = event.get_result()
            if not result or not result.chain:
                return

            is_group = self._is_group(event)
            if not self._should_backup(event, is_group):
                return

            content_parts = []
            message_chain = []
            for seg in result.chain:
                entry = self._build_chain_entry(seg, getattr(seg, "type", None))
                if entry:
                    message_chain.append(entry)
                if hasattr(seg, "text") and seg.text:
                    content_parts.append(seg.text)

            content = " ".join(content_parts).strip()
            if not content and not message_chain:
                # 既无文本也无消息链才跳过（机器人回纯图片等也应保留）
                return
            if not content:
                # 机器人回纯非文本：按链首段类型生成占位符 content，保证可搜索索引
                content = self._fallback_content_for_chain(message_chain)

            chat_id = event.get_group_id() if is_group else event.get_sender_id()
            if not chat_id:
                return

            # 机器人回复通常无稳定 message_id，传 None（走 content+timestamp 去重）
            await self._save(
                event,
                chat_id,
                is_group,
                "assistant",
                content,
                message_id=None,
                message_chain=message_chain,
            )
        except Exception as e:
            logger.error(f"❌ 保存机器人回复失败: {e}", exc_info=True)

    async def _save(
        self,
        event,
        chat_id,
        is_group,
        role,
        content,
        sender_id=None,
        sender_name=None,
        message_id=None,
        message_chain=None,
    ):
        """统一保存入口"""
        if not self.engine:
            return
        try:
            await self.engine.save_message(
                chat_id=chat_id,
                is_group=is_group,
                role=role,
                content=content,
                sender_id=sender_id,
                sender_name=sender_name,
                message_id=message_id,
                message_chain=message_chain,
            )
        except Exception as e:
            logger.error(f"❌ 保存消息失败: {e}", exc_info=True)

    async def terminate(self):
        """插件卸载时的清理工作"""
        # 先排空批量写入队列并取消 writer task，不留后台僵尸任务
        if self.engine is not None:
            try:
                await self.engine.terminate()
            except Exception as e:
                logger.error(f"❌ 关闭备份写入队列失败: {e}", exc_info=True)
        if self.web_server:
            await self.web_server.stop()
        logger.info("📦 聊天记录备份插件 v0.4.6 已卸载")
