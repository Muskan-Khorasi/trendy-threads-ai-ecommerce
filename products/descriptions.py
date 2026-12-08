"""Draft product descriptions with Amazon Nova Micro (Bedrock Converse API) for the admin."""
import logging

from django.conf import settings

from .embeddings import get_bedrock_runtime_client
from .models import Product

logger = logging.getLogger(__name__)

DESCRIPTION_PROMPT = """You write product descriptions for Trendy Threads, an online fashion store.

Write one description for the product below.

Rules:
- 40 to 80 words, one paragraph, plain and friendly.
- Use only the facts listed. Do not invent materials, fit, features or origins.
- If a detail is not listed, do not mention it.
- Do not mention prices or discounts.
- Do not use claims such as "best", "sustainable" or "eco-friendly" unless they appear in the facts.
- Reply with the description only, no title or notes.

Product facts:
{facts}"""


class DescriptionError(Exception):
    """The draft could not be made; the message is safe to show to staff."""


def build_description_prompt(product: Product) -> str:
    # Blank fields are left out so the model has nothing to make up from.
    facts = [
        f"Name: {product.name}",
        f"Brand: {product.brand.name}",
        f"Category: {product.category.name}",
    ]
    if product.material_summary.strip():
        facts.append(f"Material: {product.material_summary.strip()}")
    if product.care_summary.strip():
        facts.append(f"Care: {product.care_summary.strip()}")
    colours = [colour for colour in product.get_available_colors() if colour]
    if colours:
        facts.append(f"Colours: {', '.join(colours)}")
    sizes = [size for size in product.get_available_sizes() if size]
    if sizes:
        facts.append(f"Sizes: {', '.join(sizes)}")
    return DESCRIPTION_PROMPT.format(facts="\n".join(f"- {fact}" for fact in facts))


def generate_description(product: Product) -> str:
    from botocore.exceptions import BotoCoreError, ClientError

    prompt = build_description_prompt(product)
    try:
        response = get_bedrock_runtime_client().converse(
            modelId=settings.BEDROCK_TEXT_MODEL_ID,
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": 300, "temperature": 0.5},
        )
        text = response["output"]["message"]["content"][0]["text"].strip()
    except (BotoCoreError, ClientError) as error:
        logger.warning("Description draft failed for product %s", product.pk, exc_info=True)
        raise DescriptionError(f"Amazon Bedrock could not write a draft ({type(error).__name__}).") from error
    except (KeyError, IndexError, TypeError) as error:
        logger.warning("Unexpected Converse response for product %s", product.pk, exc_info=True)
        raise DescriptionError("Amazon Bedrock returned a reply in an unexpected format.") from error

    if not text:
        raise DescriptionError("Amazon Bedrock returned an empty draft.")
    return text
