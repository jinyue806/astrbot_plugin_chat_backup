"""
历史回填脚本：从 AstrBot 主库 data_v4.db 导入历史消息到 chat_backup 插件。

用途：插件只从加载时刻起实时备份，历史消息在主库里没导入。
此脚本把主库 platform_message_history 全量消息按 user_id 分组，
写入插件格式的 jsonl 文件，之后在 Dashboard 重建索引即可搜索。

运行方式（在 AstrBot 容器内）：
    python3 scripts/backfill_history.py --dry-run   # 预演，只统计不写
    python3 scripts/backfill_history.py             # 实际执行

依赖：仅 stdlib（sqlite3/json/pathlib），无需装包。
"""
import sqlite3
import json
import sys
import re
from pathlib import Path
from datetime import datetime

MAIN_DB = "/AstrBot/data/data_v4.db"
BACKUP_DIR = Path("/AstrBot/data/plugin_data/astrbot_plugin_history")


def sanitize_filename(raw: str) -> str:
    if not raw:
        return "unknown"
    s = re.sub(r"[^\w.\-]", "_", str(raw))
    return s[:64] or "unknown"


def determine_role(row: sqlite3.Row) -> str:
    """platform_message_history 无显式 role 列。
    llm_checkpoint_id 非空 → assistant（LLM 回复带 checkpoint），否则 → user。
    """
    ckpt = row["llm_checkpoint_id"] if "llm_checkpoint_id" in row.keys() else None
    return "assistant" if ckpt else "user"


def main():
    dry = "--dry-run" in sys.argv
    print(f"[backfill] mode={'DRY-RUN' if dry else 'WRITE'}")
    print(f"[backfill] main_db={MAIN_DB}")
    print(f"[backfill] backup_dir={BACKUP_DIR}")

    if not Path(MAIN_DB).exists():
        print(f"[backfill] ❌ 主库不存在: {MAIN_DB}")
        sys.exit(1)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    db = sqlite3.connect(MAIN_DB)
    db.row_factory = sqlite3.Row
    cur = db.cursor()

    rows = cur.execute(
        "SELECT created_at, user_id, sender_id, sender_name, content, llm_checkpoint_id, platform_id "
        "FROM platform_message_history ORDER BY created_at ASC"
    ).fetchall()
    print(f"[backfill] 主库 platform_message_history: {len(rows)} 条")

    groups: dict[str, list] = {}
    for r in rows:
        uid = r["user_id"] or "unknown"
        groups.setdefault(uid, []).append(r)

    print(f"[backfill] 不同 user_id 会话数: {len(groups)}")

    existing = {f.stem for f in BACKUP_DIR.glob("*.jsonl")}
    print(f"[backfill] 现有 jsonl 文件: {len(existing)} 个")

    written_files = 0
    written_msgs = 0
    skipped_msgs = 0

    for uid, msgs in sorted(groups.items(), key=lambda x: -len(x[1])):
        sample = msgs[0]
        # chat_id 用 user_id（与插件 on_message 一致：私聊用 sender_id）
        fname = f"{sanitize_filename(uid)}_private.jsonl"
        fpath = BACKUP_DIR / fname

        if fpath.exists():
            skipped_msgs += len(msgs)
            continue

        if dry:
            print(f"  [DRY] {fname}: {len(msgs)} 条 (sender={sample['sender_name']}, uid={uid[:16]}...)")
            written_files += 1
            written_msgs += len(msgs)
            continue

        with open(fpath, "w", encoding="utf-8") as f:
            for m in msgs:
                ts = m["created_at"] or datetime.now().isoformat()
                if isinstance(ts, str) and "+" in ts:
                    ts = ts.split("+")[0]
                entry = {
                    "timestamp": ts,
                    "role": determine_role(m),
                    "content": m["content"] or "",
                }
                if m["sender_id"]:
                    entry["sender_id"] = m["sender_id"]
                if m["sender_name"]:
                    entry["sender_name"] = m["sender_name"]
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        written_files += 1
        written_msgs += len(msgs)
        print(f"  [WRITE] {fname}: {len(msgs)} 条")

    db.close()

    print(f"\n[backfill] 结果: 写入 {written_files} 个文件 / {written_msgs} 条, 跳过(已存在) {skipped_msgs} 条")

    if not dry and written_files > 0:
        print("\n[backfill] ✅ jsonl 写入完成")
        print("[backfill] 下一步：在 Dashboard「概览」点「重建索引」刷新 SQLite/BM25 索引")


if __name__ == "__main__":
    main()
