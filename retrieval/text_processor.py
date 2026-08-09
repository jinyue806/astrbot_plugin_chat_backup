"""
文本处理器 - 提供统一的分词和文本预处理功能
用于支持 BM25 稀疏检索和聊天记录内容处理

移植自 astrbot_plugin_livingmemory (core/processors/text_processor.py)
"""

import logging
import re
import string
import warnings
from collections import Counter
from pathlib import Path

from .default_stopwords import DEFAULT_STOPWORDS as FALLBACK_STOPWORDS

logger = logging.getLogger("astrbot")

try:
    import jieba

    JIEBA_AVAILABLE = True
except ImportError:
    JIEBA_AVAILABLE = False
JIEBA_RUNTIME_DISABLED = False


class TextProcessor:
    """
    文本处理器

    提供统一的文本分词、清洗、停用词过滤等功能。
    主要用于:
    1. 聊天记录存储时的内容分词
    2. 用户查询时的查询分词
    3. BM25 算法的词频统计
    """

    DEFAULT_STOPWORDS = FALLBACK_STOPWORDS

    def __init__(self, stopwords_dir: str | None = None):
        """初始化文本处理器

        Args:
            stopwords_dir: 停用词目录路径(预留), 为 None 时使用内置停用词
        """
        self.stopwords: set[str] = set()
        self.custom_words: set[str] = set()
        self.stopwords_dir = stopwords_dir

        if not JIEBA_AVAILABLE:
            warnings.warn(
                "jieba 库未安装,中文分词将受限。建议安装: pip install jieba",
                UserWarning,
            )

        self.stopwords = set(self.DEFAULT_STOPWORDS)

    async def async_init(self) -> None:
        """异步初始化，加载停用词文件(可选)"""
        if self.stopwords_dir:
            path = Path(self.stopwords_dir)
            if path.is_file():
                await self.load_stopwords(str(path))

    def tokenize(self, text: str, remove_stopwords: bool = True) -> list[str]:
        """对单个文本进行分词

        处理流程:
        1. 文本清洗 (去除URL、标点、多余空格)
        2. 分词 (使用jieba或简单空格分词)
        3. 停用词过滤 (可选)
        """
        if not text or not text.strip():
            return []

        cleaned_text = self._clean_text(text)
        if not cleaned_text:
            return []

        tokens = self._segment(cleaned_text)

        filtered_tokens = []
        for token in tokens:
            if not token or token.isspace():
                continue
            if all(not c.isalnum() for c in token):
                continue
            if len(token) == 1 and token.isascii():
                continue
            if remove_stopwords and token in self.stopwords:
                continue
            filtered_tokens.append(token)

        return filtered_tokens

    async def tokenize_async(
        self, text: str, remove_stopwords: bool = True
    ) -> list[str]:
        """异步分词：将 CPU 密集型 jieba 分词卸载到线程池，避免阻塞事件循环"""
        import asyncio

        return await asyncio.to_thread(self.tokenize, text, remove_stopwords)

    async def load_stopwords(self, stopwords_path: str) -> set[str]:
        """加载停用词表（每行一个词，支持 # 注释）"""
        import aiofiles

        path = Path(stopwords_path)
        if not path.exists():
            raise FileNotFoundError(f"停用词文件不存在: {stopwords_path}")

        stopwords = set()
        async with aiofiles.open(path, encoding="utf-8") as f:
            async for line in f:
                word = line.strip()
                if word and not word.startswith("#"):
                    stopwords.add(word)

        self.stopwords.update(stopwords)
        return stopwords

    def add_custom_words(self, words: list[str]):
        """添加自定义词汇到jieba词典"""
        if not JIEBA_AVAILABLE:
            warnings.warn("jieba 未安装,无法添加自定义词汇", UserWarning)
            return

        for word in words:
            if isinstance(word, str) and word.strip():
                try:
                    jieba.add_word(word)
                    self.custom_words.add(word)
                except Exception:
                    continue

    def add_stopwords(self, words: list[str]):
        """添加自定义停用词"""
        self.stopwords.update(words)

    def _clean_text(self, text: str) -> str:
        """清洗文本"""
        text = re.sub(r"http[s]?://\S+", "", text)
        text = re.sub(r"www\.\S+", "", text)
        text = re.sub(r"@\w+", "", text)
        text = re.sub(r"#\w+", "", text)

        text = text.translate(str.maketrans("", "", string.punctuation))

        chinese_punctuation = (
            "！？｡。＂＃＄％＆＇（）＊＋，－／：；＜＝＞＠［＼］＾＿｀｛｜｝～"
            "｟｠｢｣､、〃《》「」『』【】〔〕〖〗〘〙〚〛〜〝〞〟〰〾〿–—"
            '‛""„‟…‧﹏'
            "·・•●○◎◇◆□■△▲▽▼⊙⊕⊗⊘⊙⊚⊛⊝⊞⊟⊠⊡⊢⊣"
        )
        text = text.translate(str.maketrans("", "", chinese_punctuation))

        text = " ".join(text.split())
        return text.strip()

    def _segment(self, text: str) -> list[str]:
        """根据文本内容自动选择分词策略"""
        if not text:
            return []

        has_chinese = any("\u4e00" <= char <= "\u9fff" for char in text)

        if has_chinese and JIEBA_AVAILABLE and not JIEBA_RUNTIME_DISABLED:
            try:
                return list(jieba.cut_for_search(text))
            except Exception as e:
                warnings.warn(
                    f"jieba 分词初始化失败，已降级为内置中文分词: {e}", UserWarning
                )
                self._disable_jieba_runtime()
                return self._fallback_segment(text)

        return self._fallback_segment(text)

    @staticmethod
    def _disable_jieba_runtime() -> None:
        global JIEBA_RUNTIME_DISABLED
        JIEBA_RUNTIME_DISABLED = True

    @staticmethod
    def _fallback_segment(text: str) -> list[str]:
        tokens: list[str] = []
        buffer: list[str] = []

        def flush_buffer():
            if buffer:
                tokens.append("".join(buffer))
                buffer.clear()

        for char in text:
            if "\u4e00" <= char <= "\u9fff":
                flush_buffer()
                tokens.append(char)
                continue
            if char.isspace():
                flush_buffer()
                continue
            buffer.append(char)

        flush_buffer()
        return tokens

    def preprocess_for_bm25(self, text: str) -> str:
        """为 BM25 索引预处理文本，返回空格分隔的 token 字符串"""
        tokens = self.tokenize(text, remove_stopwords=True)
        return " ".join(tokens)

    @property
    def stopwords_count(self) -> int:
        return len(self.stopwords)
