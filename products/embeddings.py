"""Semantic product search with Amazon Titan Text Embeddings V2 on Bedrock."""
import hashlib
import json
import logging

from django.conf import settings
from django.core.cache import cache

from .models import Product, ProductEmbedding, ProductVariant

logger = logging.getLogger(__name__)

EMBEDDING_DIMENSIONS = 512
MAX_QUERY_LENGTH = 1000
QUERY_CACHE_SECONDS = 60 * 60 * 24
BEDROCK_TIMEOUT_SECONDS = 15


class SemanticSearchError(Exception):
    """Smart search can't run right now; callers fall back to keyword search."""


def get_bedrock_runtime_client():
    import boto3
    from botocore.config import Config

    config = Config(
        connect_timeout=5,
        read_timeout=BEDROCK_TIMEOUT_SECONDS,
        retries={"max_attempts": 2, "mode": "standard"},
    )
    return boto3.client(
        "bedrock-runtime",
        region_name=settings.AWS_REGION,
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID or None,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY or None,
        config=config,
    )


def _sentence(label: str, value: str) -> str:
    return f"{label}: {value.strip().rstrip('.')}."


def build_product_text(product: Product) -> str:
    variants = list(product.variants.all())
    colours = sorted({v.color for v in variants if v.color})
    size_order = [code for code, _ in ProductVariant.SIZES]
    sizes = sorted({v.size for v in variants}, key=lambda s: size_order.index(s) if s in size_order else len(size_order))

    parts = [f"{product.name} by {product.brand.name}.", _sentence("Category", product.category.name)]
    if product.description.strip():
        parts.append(product.description.strip())
    if product.material_summary.strip():
        parts.append(_sentence("Material", product.material_summary))
    if product.care_summary.strip():
        parts.append(_sentence("Care", product.care_summary))
    if colours:
        parts.append(_sentence("Colours", ", ".join(colours)))
    if sizes:
        parts.append(_sentence("Sizes", ", ".join(sizes)))
    return " ".join(parts)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def embed_text(text: str) -> list[float]:
    if not (settings.AWS_ACCESS_KEY_ID or "").strip():
        raise SemanticSearchError("AWS is not configured")

    from botocore.exceptions import BotoCoreError, ClientError

    body = {"inputText": text, "dimensions": EMBEDDING_DIMENSIONS, "normalize": True}
    try:
        response = get_bedrock_runtime_client().invoke_model(
            modelId=settings.BEDROCK_EMBEDDING_MODEL_ID,
            body=json.dumps(body),
            contentType="application/json",
            accept="application/json",
        )
        vector = json.loads(response["body"].read())["embedding"]
    except (BotoCoreError, ClientError) as exc:
        raise SemanticSearchError(f"Bedrock embedding call failed: {exc}") from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise SemanticSearchError("Unexpected embedding response from Bedrock") from exc

    if not isinstance(vector, list) or not vector:
        raise SemanticSearchError("Bedrock returned an empty embedding")
    return [float(x) for x in vector]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    # Titan returns normalized vectors, so the dot product is the cosine similarity.
    return sum(x * y for x, y in zip(a, b))


def _query_embedding(query: str) -> list[float]:
    model_id = settings.BEDROCK_EMBEDDING_MODEL_ID
    key = f"semantic-search:{model_id}:{text_hash(query.lower())}"
    vector = cache.get(key)
    if vector is None:
        vector = embed_text(query)
        cache.set(key, vector, timeout=QUERY_CACHE_SECONDS)
    return vector


def semantic_search(query: str, limit: int = 12, min_score: float | None = None) -> list[Product]:
    """Products ranked by meaning, best first. Raises SemanticSearchError if it can't run."""
    query = (query or "").strip()[:MAX_QUERY_LENGTH]
    if not query:
        return []
    if min_score is None:
        min_score = settings.SEMANTIC_SEARCH_MIN_SCORE

    # Only compare against vectors from the same model; others live in a different space.
    stored = list(
        ProductEmbedding.objects.filter(model_id=settings.BEDROCK_EMBEDDING_MODEL_ID)
        .values_list("product_id", "vector")
    )
    if not stored:
        raise SemanticSearchError("No product embeddings yet; run build_embeddings")

    query_vector = _query_embedding(query)
    scored = []
    for product_id, vector in stored:
        score = cosine_similarity(query_vector, vector)
        if score >= min_score:
            scored.append((score, product_id))
    scored.sort(reverse=True)
    top_ids = [product_id for _, product_id in scored[:limit]]

    products = Product.objects.select_related("brand", "category").in_bulk(top_ids)
    return [products[pid] for pid in top_ids if pid in products]


def similar_products(product: Product, limit: int = 4) -> list[Product]:
    """In-stock products closest to this one, best first. Uses stored vectors only, no Bedrock call."""
    model_id = settings.BEDROCK_EMBEDDING_MODEL_ID
    own_vector = (
        ProductEmbedding.objects.filter(product=product, model_id=model_id)
        .values_list("vector", flat=True)
        .first()
    )
    if not own_vector:
        return []

    in_stock_ids = ProductVariant.objects.filter(stock_qty__gt=0).values("product_id")
    others = (
        ProductEmbedding.objects.filter(model_id=model_id, product_id__in=in_stock_ids)
        .exclude(product=product)
        .values_list("product_id", "vector")
    )
    scored = [(cosine_similarity(own_vector, vector), product_id) for product_id, vector in others]
    scored.sort(reverse=True)
    top_ids = [product_id for _, product_id in scored[:limit]]

    products = Product.objects.select_related("brand", "category").in_bulk(top_ids)
    return [products[pid] for pid in top_ids if pid in products]
