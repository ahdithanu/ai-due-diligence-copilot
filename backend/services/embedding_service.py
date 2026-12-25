"""
Live Neural Embedding Service with Deterministic Offline Fallback.

Supports:
- Google Gemini Embeddings API (`text-embedding-004` / `gemini-embedding-001`) via httpx
- OpenAI Embeddings API (`text-embedding-3-small`) via httpx
- Deterministic normalized n-gram hash fallback when LLM_PROVIDER == "mock" or offline.
"""

import hashlib
import math
import os
import re
from typing import List, Optional
import httpx

from backend.config import settings

DEFAULT_DIM = 384


def deterministic_hash_embedding(text: str, dim: int = DEFAULT_DIM) -> List[float]:
    """
    Deterministic normalized word + character-trigram hash embedding for offline/mock mode.
    """
    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    if not tokens:
        return vec

    features = list(tokens)
    for tok in tokens:
        if len(tok) >= 4:
            for i in range(len(tok) - 2):
                features.append(tok[i : i + 3])

    for feat in features:
        h = hashlib.sha256(feat.encode("utf-8")).digest()
        idx = int.from_bytes(h[:4], "big") % dim
        sign = 1.0 if (h[4] & 1) == 0 else -1.0
        vec[idx] += sign

    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class EmbeddingService:
    """
    Produces dense embeddings using Gemini or OpenAI when live keys are configured,
    falling back seamlessly to deterministic vectors in mock/test environments.
    """

    def __init__(self, timeout: float = 20.0):
        self.timeout = timeout
        self._cache: dict = {}

    def is_live_enabled(self) -> bool:
        provider = (settings.LLM_PROVIDER or "mock").lower()
        if provider == "mock":
            return False
        has_gemini = bool(settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY", "").strip())
        has_openai = bool(settings.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY", "").strip())
        return has_gemini or has_openai

    async def embed_text_async(
        self,
        text: str,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> List[float]:
        cache_key = hashlib.sha256(f"{settings.LLM_PROVIDER}:{text}".encode("utf-8")).hexdigest()
        if cache_key in self._cache:
            return self._cache[cache_key]

        provider = (settings.LLM_PROVIDER or "mock").lower()
        gemini_key = settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY", "").strip()
        openai_key = settings.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY", "").strip()

        vec: Optional[List[float]] = None

        if provider in ("gemini", "routed", "router") and gemini_key:
            try:
                vec = await self._embed_gemini(text, gemini_key, http_client=http_client)
            except Exception:
                vec = None
        elif provider == "openai" and openai_key:
            try:
                vec = await self._embed_openai(text, openai_key, http_client=http_client)
            except Exception:
                vec = None

        if vec is None:
            vec = deterministic_hash_embedding(text, dim=DEFAULT_DIM)

        self._cache[cache_key] = vec
        return vec

    async def _embed_gemini(
        self,
        text: str,
        api_key: str,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> List[float]:
        model = settings.EMBEDDING_MODEL or "text-embedding-004"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent?key={api_key}"
        payload = {
            "model": f"models/{model}",
            "content": {"parts": [{"text": text[:8000]}]},
        }
        if http_client is not None:
            resp = await http_client.post(url, json=payload)
        else:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()
        return data["embedding"]["values"]

    async def _embed_openai(
        self,
        text: str,
        api_key: str,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> List[float]:
        url = "https://api.openai.com/v1/embeddings"
        payload = {"model": "text-embedding-3-small", "input": text[:8000]}
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        if http_client is not None:
            resp = await http_client.post(url, json=payload, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        return data["data"][0]["embedding"]


embedding_service = EmbeddingService()
