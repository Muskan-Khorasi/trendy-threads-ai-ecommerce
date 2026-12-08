"""
RAG service using AWS Bedrock Knowledge Base.
Knowledge Base should have S3 as data source with policy docs (refund, shipping, return, etc.).
"""
import logging
import random
import re
from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest

logger = logging.getLogger(__name__)

MAX_QUERY_LENGTH = 1000
BEDROCK_TIMEOUT_SECONDS = 30

RATE_LIMIT_REPLY = (
    "You've sent a lot of messages in a short time. "
    "Please wait a few minutes and try again."
)


def _count_message(key: str, window_seconds: int) -> int:
    # Fixed window: the first message sets the expiry, later ones only add to the count.
    if cache.add(key, 1, timeout=window_seconds):
        return 1
    try:
        return cache.incr(key)
    except ValueError:
        # The key expired between add() and incr(); start a new window.
        cache.set(key, 1, timeout=window_seconds)
        return 1


def is_rate_limited(request: HttpRequest) -> bool:
    """Count this message against the session and IP limits; True if either is over."""
    window = settings.CHATBOT_RATE_LIMIT_WINDOW_SECONDS

    if request.session.session_key is None:
        request.session.save()
    session_count = _count_message(f"chatbot:rl:session:{request.session.session_key}", window)

    # REMOTE_ADDR is the proxy's address behind a load balancer. Check this when we
    # deploy and read the client IP from the proxy's trusted header instead.
    ip = request.META.get("REMOTE_ADDR", "unknown")
    ip_count = _count_message(f"chatbot:rl:ip:{ip}", window)

    return (
        session_count > settings.CHATBOT_RATE_LIMIT_MESSAGES
        or ip_count > settings.CHATBOT_RATE_LIMIT_IP_MESSAGES
    )

# Replies about data the bot can't see (accounts, orders, personal details) are swapped
# for a pointer to the support team, which is more useful to the customer.
_NO_ACCESS_PHRASES = (
    "don't have access", "do not have access", "i don't have access", "i do not have access",
    "i'm afraid i don't", "i don't have any information about your",
    "personal details about you", "personal information about you", "i don't store",
)

# Varied, polite, professional replies when we don't have the info. Use "we" voice, sound genuine.
# Picking at random so repeat questions don't get the same sentence every time.
_NO_INFO_REPLIES = (
    "We'd love to help with that—our support team has the details. Feel free to reach out and they'll take care of you.",
    "That's outside what we can look up in this chat, but our support team would be happy to help. Just drop them a line.",
    "We don't have that on hand here, but our support team certainly does. They're the best folks to ask—we'd suggest getting in touch.",
    "Great question! For that, we'd recommend reaching out to our support team directly. They'll be able to sort that out for you.",
    "We're not able to pull that up in this chat, but our support team can definitely help. Feel free to get in touch—they're lovely to work with.",
    "That's something our support team handles. We'd suggest reaching out to them; they'll get you sorted in no time.",
    "We keep that kind of detail with our support team. They'd be glad to help—just send them a message.",
    "We don't have that information here, but our support team does. Give them a shout and they'll help you out.",
    "For questions like that, our support team are the experts. We'd recommend reaching out—they're always happy to help.",
    "We're limited to our policy docs in this chat, but our support team can assist with that. They're just an email away.",
    "That's a good question—our support team would have the answer. We'd encourage you to reach out to them.",
    "We don't have that to hand in this chat, but our support team can certainly help. Feel free to get in touch when you're ready.",
)
_ERROR_REPLIES = (
    "We apologise—something went wrong on our end. Please try again in a moment, or reach out to our support team and we'll help straight away.",
    "We've hit a small snag. Could you try again shortly? If it keeps happening, our support team would be glad to assist.",
    "We're sorry—we ran into a technical hiccup. Please give it another try, or contact our support team and they'll sort it out.",
)


def _get_no_info_reply() -> str:
    """Pick a varied reply when we don't have the answer (avoids repeating the same sentence)."""
    return random.choice(_NO_INFO_REPLIES)


def _sanitize_reply(text: str) -> str:
    """Return the reply, or a support-team pointer if it is empty or says we lack access."""
    if not text or not text.strip():
        return _get_no_info_reply()
    lower = text.lower()
    if any(phrase in lower for phrase in _NO_ACCESS_PHRASES):
        return _get_no_info_reply()
    return text.strip()

# Prompt for the automated assistant: honest about being automated, grounded in policy docs.
RAG_PROMPT_TEMPLATE = """You are the automated support assistant for Trendy Threads, an online fashion store. You answer customer questions using our store policy documents. Be friendly, warm and professional.

STRICT RULES:
- Answer in 1 to 3 short sentences only. No long paragraphs.
- Match the level of detail to what they asked. Answer directly—do not start with "According to the search results" or repeat the question.
- Use only the search results below. Do not make up information. Be polite and concise.
- Do not use bullet points unless they asked for a list. Prefer a short, natural reply.
- Always use "we" and "our" (company voice)—never "I" or "my".
- If the customer asks whether they are talking to a person, say honestly that this is an automated assistant and that our support team can help if they would prefer a person.

When the search results do NOT contain an answer (including questions about their name, account, order status, or any personal details):
- Acknowledge their question politely, then suggest our support team as the best next step.
- Use "we" and "our" only. Example phrasing: "That's outside what we can look up here, but our support team would be happy to help." / "For that, we'd recommend reaching out to our support team directly—they'll sort that out for you."
- Vary your wording every time. If the user asks the same or similar question again, use a different phrase. Be context-aware: if they asked about orders, mention support can check their order; if about account, mention they can help with account details; etc.
- Keep it to one or two short sentences.

<search_results>
$search_results$
</search_results>

Customer question: $query$

Answer (1-3 short sentences):"""


def _citation_labels(response: dict) -> list[str]:
    """Extract unique source names (doc detail/name) from RetrieveAndGenerate citations."""
    seen = set()
    labels = []
    for citation in response.get("citations", []):
        for ref in citation.get("retrievedReferences", []):
            name = _reference_display_name(ref)
            if name and name not in seen:
                seen.add(name)
                labels.append(name)
    return labels


def _reference_display_name(ref: dict) -> str | None:
    """Get a short display name for a retrieved reference (e.g. filename or doc title)."""
    meta = ref.get("metadata") or {}
    # Prefer metadata fields that often hold doc name (API may use camelCase)
    for key in ("fileName", "file_name", "title", "document_title", "source"):
        if meta.get(key):
            val = meta[key]
            return str(val).strip() if val else None
    # Fallback: from S3 URI use the key's last segment (filename)
    loc = ref.get("location") or {}
    s3 = loc.get("s3Location") or {}
    uri = s3.get("uri") or ""
    if isinstance(uri, str) and uri.startswith("s3://"):
        parts = uri.split("/")
        if len(parts) >= 4:
            return parts[-1]  # object key filename
        if parts:
            return parts[-1]
    return None


def get_bedrock_agent_client():
    import boto3
    from botocore.config import Config
    config = Config(
        connect_timeout=10,
        read_timeout=BEDROCK_TIMEOUT_SECONDS,
        retries={"max_attempts": 2, "mode": "standard"},
    )
    return boto3.client(
        "bedrock-agent-runtime",
        region_name=settings.AWS_REGION,
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID or None,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY or None,
        config=config,
    )


def _sanitize_query(text: str) -> str:
    """Limit length and strip control characters before sending to Bedrock."""
    if not text or not isinstance(text, str):
        return ""
    text = text.strip()[:MAX_QUERY_LENGTH]
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return text


def query_chat(question: str, request=None) -> dict:
    """
    Main chat entry: all questions go to AWS Bedrock RAG (Knowledge Base).
    Returns dict with keys: "reply" (str), "sources" (list of source names for citation).
    """
    sanitized = _sanitize_query(question)
    if not sanitized:
        return {
            "reply": "Please enter a question.",
            "sources": [],
        }
    return query_knowledge_base(sanitized)


def query_knowledge_base(question: str) -> dict:
    """
    Query Bedrock Knowledge Base (RAG).
    Returns dict with keys: "reply" (str), "sources" (list of source names for citation).
    """
    kb_id = (settings.BEDROCK_KNOWLEDGE_BASE_ID or "").strip()
    aws_key = (settings.AWS_ACCESS_KEY_ID or "").strip()
    if not kb_id or not aws_key:
        return {
            "reply": (
                "We're sorry—our chat support isn't fully set up yet. "
                "Please try again later or reach out to our support team directly."
            ),
            "sources": [],
        }

    try:
        client = get_bedrock_agent_client()
        region = settings.AWS_REGION
        # The foundation-model ARN only works where the model runs in-region
        # (Nova Micro: us-east-1); other regions set BEDROCK_MODEL_ARN to an
        # inference profile ARN.
        model_arn = (
            settings.BEDROCK_MODEL_ARN
            or f"arn:aws:bedrock:{region}::foundation-model/{settings.BEDROCK_TEXT_MODEL_ID}"
        )
        response = client.retrieve_and_generate(
            input={"text": question},
            retrieveAndGenerateConfiguration={
                "type": "KNOWLEDGE_BASE",
                "knowledgeBaseConfiguration": {
                    "knowledgeBaseId": kb_id,
                    "modelArn": model_arn,
                    "generationConfiguration": {
                        "promptTemplate": {
                            "textPromptTemplate": RAG_PROMPT_TEMPLATE,
                        },
                    },
                    "retrievalConfiguration": {
                        "vectorSearchConfiguration": {
                            "numberOfResults": settings.CHATBOT_KB_NUMBER_OF_RESULTS,
                        }
                    },
                },
            },
        )
        output = response.get("output", {})
        text = output.get("text", "").strip()
        if not text:
            return {
                "reply": _get_no_info_reply(),
                "sources": [],
            }
        text = _sanitize_reply(text)
        sources = _citation_labels(response)
        return {"reply": text, "sources": sources}
    except Exception as e:
        logger.warning("Bedrock Knowledge Base query failed: %s", type(e).__name__, exc_info=True)
        return {
            "reply": random.choice(_ERROR_REPLIES),
            "sources": [],
        }
