import logging
import stripe
from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render, redirect
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST
from cart.cart import Cart
from .models import Order
from .services import create_pending_order, mark_order_paid

logger = logging.getLogger(__name__)
stripe.api_key = settings.STRIPE_SECRET_KEY


@require_http_methods(['GET'])
def checkout(request):
    """Order summary page. The pay button posts to create_checkout_session (Stripe Checkout)."""
    cart = Cart(request)
    if not cart.cart:
        return redirect('cart:cart_detail')
    # Stripe rejects charges under 50 cents.
    if int(cart.get_total_price() * 100) < 50:
        return redirect('cart:cart_detail')
    context = {
        'cart': cart,
        'payments_enabled': bool(settings.STRIPE_SECRET_KEY),
    }
    return render(request, 'orders/checkout.html', context)


@require_POST
def create_checkout_session(request):
    """
    Create a Stripe Checkout Session for the current cart and redirect to Stripe.
    User pays on Stripe's hosted page, then is redirected to success/cancel URLs.
    The pending order is marked paid by the webhook (checkout.session.completed) even if user closes tab.
    Uses form POST + redirect (no fetch needed).
    """
    cart = Cart(request)
    if not cart.cart:
        return redirect('cart:cart_detail')
    if not settings.STRIPE_SECRET_KEY:
        return redirect('orders:checkout')
    total = cart.get_total_price()
    amount_cents = int(total * 100)
    if amount_cents < 50:
        return redirect('cart:cart_detail')
    domain = getattr(settings, 'DOMAIN', 'http://localhost:8000')
    base_url = domain.rstrip('/')
    line_items = cart.get_line_items_for_stripe(base_url)
    if not line_items:
        return redirect('cart:cart_detail')
    # The webhook has no login session, so send the user id for it to read back.
    user = request.user if request.user.is_authenticated else None
    user_params = {}
    if user:
        user_params['client_reference_id'] = str(user.id)
        if user.email:
            user_params['customer_email'] = user.email
    # Stripe metadata values are capped at 500 characters, so save the cart
    # as a pending order and send only its id.
    order = create_pending_order(
        [(variant_id, item['quantity']) for variant_id, item in cart.cart.items()],
        email=user.email if user else '',
        user=user,
    )
    try:
        session = stripe.checkout.Session.create(
            mode='payment',
            line_items=line_items,
            success_url=f'{base_url}/orders/success/?session_id={{CHECKOUT_SESSION_ID}}',
            cancel_url=f'{base_url}/orders/cancel/',
            metadata={'order_id': str(order.id)},
            shipping_address_collection={'allowed_countries': settings.STRIPE_SHIPPING_COUNTRIES},
            **user_params,
        )
    except stripe.error.StripeError:
        order.delete()
        return redirect('orders:checkout')
    order.stripe_session_id = session.id
    order.save(update_fields=['stripe_session_id'])
    return redirect(session.url)


def checkout_success(request):
    """
    Success page after Stripe Checkout redirects back with ?session_id=.
    Marks the pending order paid if the webhook hasn't already (safe to run twice).
    """
    session_id = request.GET.get('session_id')
    cart = Cart(request)

    if session_id and settings.STRIPE_SECRET_KEY:
        try:
            session = stripe.checkout.Session.retrieve(session_id)
            # mark_order_paid does nothing unless payment_status is "paid".
            if mark_order_paid(session):
                cart.clear()
        except stripe.error.StripeError:
            pass
        order = Order.objects.filter(stripe_session_id=session_id).exclude(status='pending').first()
        return render(request, 'orders/success.html', {'order': order})

    return redirect('products:home')


def checkout_cancel(request):
    """Shown when user cancels payment on Stripe Checkout page."""
    return render(request, 'orders/cancel.html')


@csrf_exempt
@require_POST
def stripe_webhook(request):
    payload = request.body
    sig_header = request.META.get('HTTP_STRIPE_SIGNATURE', '')
    if not settings.STRIPE_WEBHOOK_SECRET:
        # 500 (not 200) so Stripe keeps retrying and the event isn't lost once the secret is set.
        logger.error("Stripe webhook received but STRIPE_WEBHOOK_SECRET not configured")
        return HttpResponse(status=500)
    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, settings.STRIPE_WEBHOOK_SECRET
        )
    except ValueError as e:
        logger.warning("Stripe webhook invalid payload: %s", type(e).__name__)
        return HttpResponse(status=400)
    except stripe.error.SignatureVerificationError:
        logger.warning("Stripe webhook signature verification failed")
        return HttpResponse(status=400)

    event_type = event.get('type', '')
    event_id = event.get('id', '')
    if event_type == 'checkout.session.completed':
        session = event['data']['object']
        mark_order_paid(session)
        logger.info("Stripe webhook processed checkout.session.completed event_id=%s", event_id[:20] if event_id else "")
    # Other events (e.g. payment_intent.succeeded, which Checkout also sends) are ignored:
    # checkout.session.completed is the only event that marks orders paid.
    return HttpResponse(status=200)
