import logging
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from products.models import ProductVariant

from .models import Order, OrderItem

logger = logging.getLogger(__name__)


def lock_variants(variant_ids: Iterable[str]) -> dict[str, ProductVariant]:
    # Call inside transaction.atomic(); the rows stay locked until it ends,
    # so two orders for the same variant can't both read the old stock.
    variants = (
        ProductVariant.objects.select_for_update(of=("self",))
        .filter(id__in=list(variant_ids))
        .select_related("product")
    )
    return {str(v.id): v for v in variants}


def reduce_stock(variant: ProductVariant, quantity: int, order: Order) -> None:
    # The customer has already paid, so keep the order and flag the shortfall.
    if variant.stock_qty < quantity:
        logger.warning(
            "Order %s paid for %s of variant %s but only %s in stock",
            order.id, quantity, variant.id, variant.stock_qty,
        )
    variant.stock_qty = max(0, variant.stock_qty - quantity)
    variant.save(update_fields=["stock_qty"])


def cents_to_decimal(amount_cents: int | None) -> Decimal:
    # Divide as Decimals; amount / 100 would go through a float and lose precision.
    return Decimal(amount_cents or 0) / Decimal(100)


def create_pending_order(
    items: Iterable[tuple[str, int]],
    *,
    email: str = "",
    user: User | None = None,
) -> Order:
    """Save the cart as a pending order before sending the customer to Stripe."""
    items = [(str(variant_id), qty) for variant_id, qty in items if qty > 0]
    with transaction.atomic():
        variants = ProductVariant.objects.filter(id__in=[variant_id for variant_id, _ in items])
        variant_map = {str(v.id): v for v in variants.select_related("product")}
        order = Order.objects.create(user=user, email=email or "guest@example.com", status="pending")
        total = Decimal("0")
        for variant_id, qty in items:
            variant = variant_map.get(variant_id)
            if variant is None:
                continue
            OrderItem.objects.create(
                order=order,
                product_name=variant.product.name,
                product_id=variant.product.id,
                variant_id=variant.id,
                size=variant.size,
                color=variant.color,
                quantity=qty,
                price=variant.price,
            )
            total += variant.price * qty
        order.total = total
        order.save(update_fields=["total"])
    return order


def mark_order_paid(session: Any) -> Order | None:
    """Mark the session's pending order paid and reduce stock, once.

    Returns the order (also when it was already paid), or None if the session
    is unpaid or has no matching order.
    """
    session_id = str(_read(session, "id") or "")
    if _read(session, "payment_status") != "paid":
        return None
    order_id = str(_read(_read(session, "metadata"), "order_id") or "").strip()
    if not order_id.isdigit():
        logger.warning("Checkout session %s has no valid order_id in metadata", session_id)
        return None

    with transaction.atomic():
        # The row lock makes the success page and the webhook take turns,
        # so stock is only reduced by whichever gets here first.
        order = Order.objects.select_for_update().filter(pk=int(order_id)).first()
        if order is None:
            logger.warning("Checkout session %s points at missing order %s", session_id, order_id)
            return None
        if order.stripe_session_id and order.stripe_session_id != session_id:
            logger.warning("Checkout session %s does not match order %s", session_id, order.id)
            return None
        if order.status != "pending":
            return order

        items = list(order.items.all())
        variant_map = lock_variants(str(item.variant_id) for item in items if item.variant_id)
        for item in items:
            variant = variant_map.get(str(item.variant_id))
            if variant is not None:
                reduce_stock(variant, item.quantity, order)

        order.status = "paid"
        order.paid_at = timezone.now()
        order.stripe_session_id = session_id
        order.stripe_payment_intent_id = _payment_intent_id(session)
        if _read(session, "amount_total") is not None:
            # What Stripe actually charged is the source of truth.
            order.total = cents_to_decimal(_read(session, "amount_total"))
        email = _read(session, "customer_email") or _read(_read(session, "customer_details"), "email")
        if email:
            order.email = email
        user = user_from_session(session)
        if user and order.user_id is None:
            order.user = user
        for field, value in shipping_fields_from_session(session).items():
            setattr(order, field, value)
        order.save()
    return order


def _payment_intent_id(session: Any) -> str:
    payment_intent = _read(session, "payment_intent")
    if isinstance(payment_intent, str):
        return payment_intent
    return str(_read(payment_intent, "id") or "")


def user_from_session(session: Any) -> User | None:
    """The user whose id we sent as client_reference_id, or None for guests."""
    reference = str(_read(session, "client_reference_id") or "").strip()
    # Ignore anything that isn't a plain id rather than failing the webhook.
    if not reference.isdigit():
        return None
    return User.objects.filter(pk=int(reference)).first()


def _read(obj: Any, key: str) -> Any:
    # Stripe objects and plain dicts (in tests) both need to work here.
    if obj is None:
        return None
    if hasattr(obj, "get"):
        return obj.get(key)
    return getattr(obj, key, None)


def _trim(value: Any, field_name: str) -> str:
    max_length = Order._meta.get_field(field_name).max_length
    return str(value or "").strip()[:max_length]


def shipping_fields_from_session(session: Any) -> dict[str, str]:
    """Order name/address fields from a Checkout Session, or {} if none were collected."""
    # API 2025-03-31 moved shipping_details under collected_information;
    # older API versions still send it at the top level.
    details = _read(_read(session, "collected_information"), "shipping_details")
    if not details:
        details = _read(session, "shipping_details")
    address = _read(details, "address")
    if not address:
        return {}

    first_name, _, last_name = str(_read(details, "name") or "").strip().partition(" ")
    return {
        "first_name": _trim(first_name, "first_name"),
        "last_name": _trim(last_name, "last_name"),
        "address_line1": _trim(_read(address, "line1"), "address_line1"),
        "address_line2": _trim(_read(address, "line2"), "address_line2"),
        "city": _trim(_read(address, "city"), "city"),
        "state": _trim(_read(address, "state"), "state"),
        "postal_code": _trim(_read(address, "postal_code"), "postal_code"),
        "country": _trim(_read(address, "country"), "country"),
    }
