import hashlib
import io
import json
import os
from pathlib import Path
from typing import Any, Optional, List
import numpy as np
from diskcache import Cache
from diskcache.core import MODE_RAW, MODE_BINARY, MODE_TEXT, MODE_PICKLE, Disk
import functools as ft
import os.path as op
import sqlite3

from config import CACHE_DIR, CACHE_TTL_DAYS, CACHE_MODEL_VERSION, FOLDER_CACHE_TTL_DAYS

MODE_JSON = 5


class SafeDisk(Disk):
    """Disk implementation that uses JSON instead of pickle for serialization.

    This prevents CVE-2025-69872 (GHSA-w8v5-vhqr-4h9v) where an attacker with
    write access to the cache directory could achieve arbitrary code execution
    via malicious pickle data.
    """

    def __init__(self, directory, min_file_size=0, **kwargs):
        super().__init__(directory, min_file_size, **kwargs)

    def store(self, value, read, key=None):
        """Convert value to fields for Cache table."""
        type_value = type(value)
        min_file_size = self.min_file_size

        if (
            (type_value is str and len(value) < min_file_size)
            or (
                type_value is int
                and -9223372036854775808 <= value <= 9223372036854775807
            )
            or (type_value is float)
        ):
            return 0, MODE_RAW, None, value
        elif type_value is bytes:
            if len(value) < min_file_size:
                return 0, MODE_RAW, None, sqlite3.Binary(value)
            else:
                filename, full_path = self.filename(key, value)
                self._write(full_path, io.BytesIO(value), 'xb')
                return len(value), MODE_BINARY, filename, None
        elif type_value is str:
            filename, full_path = self.filename(key, value)
            self._write(full_path, io.StringIO(value), 'x', 'UTF-8')
            size = op.getsize(full_path)
            return size, MODE_TEXT, filename, None
        elif read:
            reader = ft.partial(value.read, 2**22)
            filename, full_path = self.filename(key, value)
            iterator = iter(reader, b'')
            size = self._write(full_path, iterator, 'xb')
            return size, MODE_BINARY, filename, None
        else:
            # Use JSON instead of pickle (fixes GHSA-w8v5-vhqr-4h9v)
            result = json.dumps(value, separators=(',', ':')).encode('utf-8')
            if len(result) < min_file_size:
                return 0, MODE_JSON, None, sqlite3.Binary(result)
            else:
                filename, full_path = self.filename(key, value)
                self._write(full_path, io.BytesIO(result), 'xb')
                return len(result), MODE_JSON, filename, None

    def fetch(self, mode, filename, value, read):
        """Convert fields from Cache table to value."""
        if mode == MODE_RAW:
            return bytes(value) if type(value) is sqlite3.Binary else value
        elif mode == MODE_BINARY:
            if read:
                return open(op.join(self._directory, filename), 'rb')
            else:
                with open(op.join(self._directory, filename), 'rb') as reader:
                    return reader.read()
        elif mode == MODE_TEXT:
            full_path = op.join(self._directory, filename)
            with open(full_path, 'r', encoding='UTF-8') as reader:
                return reader.read()
        elif mode == MODE_JSON:
            if value is None:
                with open(op.join(self._directory, filename), 'rb') as reader:
                    return json.load(reader)
            else:
                return json.loads(value.decode('utf-8'))
        elif mode == MODE_PICKLE:
            # Backward compatibility for existing cache entries
            # Note: This mode is vulnerable but should not be used for new data
            if value is None:
                with open(op.join(self._directory, filename), 'rb') as reader:
                    return io.pickle.load(reader)
            else:
                return io.pickle.load(io.BytesIO(value))


class EmbeddingCache:
    def __init__(self):
        self.cache = Cache(str(CACHE_DIR), disk=SafeDisk)
        self.ttl_seconds = CACHE_TTL_DAYS * 24 * 60 * 60

    def _make_key(self, photo_id: str, size_label: str = "original") -> str:
        return f"emb_{CACHE_MODEL_VERSION}_{photo_id}_{size_label}"

    def get(self, photo_id: str, size_label: str = "original") -> Optional[List[np.ndarray]]:
        key = self._make_key(photo_id, size_label)
        data = self.cache.get(key)
        if data is None:
            return None
        try:
            buffer = io.BytesIO(data)
            return list(np.load(buffer, allow_pickle=False).values())
        except Exception:
            return None

    def set(self, photo_id: str, embeddings: List[np.ndarray], size_label: str = "original") -> None:
        key = self._make_key(photo_id, size_label)
        buffer = io.BytesIO()
        np.savez(buffer, *embeddings)
        self.cache.set(key, buffer.getvalue(), expire=self.ttl_seconds)

    def has(self, photo_id: str, size_label: str = "original") -> bool:
        key = self._make_key(photo_id, size_label)
        return key in self.cache

    def clear(self) -> None:
        self.cache.clear()

    def close(self) -> None:
        self.cache.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class FolderCache:
    def __init__(self):
        self.cache = Cache(str(CACHE_DIR), disk=SafeDisk)
        self.ttl_seconds = FOLDER_CACHE_TTL_DAYS * 24 * 60 * 60

    def _make_key(self, root_path: str) -> str:
        try:
            stat = os.stat(root_path)
            files = [
                f for f in os.listdir(root_path)
                if Path(f).suffix.lower() in {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tiff', '.tif'}
            ]
            path_hash = hashlib.md5(root_path.encode(), usedforsecurity=False).hexdigest()[:12]
            return f"folder_{path_hash}_{len(files)}_{int(stat.st_mtime)}"
        except Exception:
            path_hash = hashlib.md5(root_path.encode(), usedforsecurity=False).hexdigest()[:12]
            return f"folder_{path_hash}_0_0"

    def get(self, root_path: str) -> Optional[List[dict]]:
        key = self._make_key(root_path)
        data = self.cache.get(key)
        if data is None:
            return None
        try:
            return json.loads(data)
        except Exception:
            return None

    def set(self, root_path: str, photos_data: List[dict]) -> None:
        key = self._make_key(root_path)
        data = json.dumps(photos_data)
        self.cache.set(key, data, expire=self.ttl_seconds)

    def has(self, root_path: str) -> bool:
        key = self._make_key(root_path)
        return key in self.cache

    def clear(self) -> None:
        self.cache.clear()

    def close(self) -> None:
        self.cache.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


_embedding_cache: Optional[EmbeddingCache] = None
_folder_cache: Optional[FolderCache] = None


def get_cache() -> EmbeddingCache:
    global _embedding_cache
    if _embedding_cache is None:
        _embedding_cache = EmbeddingCache()
    return _embedding_cache


def get_folder_cache() -> FolderCache:
    global _folder_cache
    if _folder_cache is None:
        _folder_cache = FolderCache()
    return _folder_cache