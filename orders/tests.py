from decimal import Decimal
from unittest.mock import patch

import stripe
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from orders.models import Order
from orders.services import cents_to_decimal, create_pending_order, mark_order_paid, reduce_stock
from products.models import Brand, Category, Product, ProductVariant


class CheckoutTests(TestCase):
    def test_checkout_redirects_empty_cart(self):
        resp = self.client.get(reverse("orders:checkout"))
        self.assertRedirects(resp, reverse("cart:cart_detail"))


class FakeStripeObject(dict):
    # Stripe objects allow both obj["key"] and obj.key.
    __getattr__ = dict.__getitem__


def make_variant(size: str, stock_qty: int) -> ProductVariant:
    brand, _ = Brand.objects.get_or_create(name="Test", country="UK")
    cat, _ = Category.objects.get_or_create(name="Test", slug="test")
    product, _ = Product.objects.get_or_create(
        slug="stock-prod", defaults={"name": "Stock Product", "brand": brand, "category": cat, "description": "Test"}
    )
    sku = f"STOCK-{size}"
    return ProductVariant.objects.create(
        product=product, size=size, color="Black", sku=sku, price=Decimal("10.00"), stock_qty=stock_qty
    )


def make_pending_order(session_id: str, *items: tuple[ProductVariant, int]) -> Order:
    # What create_checkout_session leaves behind once Stripe has returned a session.
    order = create_pending_order([(str(variant.id), qty) for variant, qty in items], email="buyer@example.com")
    order.stripe_session_id = session_id
    order.save(update_fields=["stripe_session_id"])
    return order


def checkout_session(session_id: str, order: Order, amount_total: int = 2000) -> FakeStripeObject:
    return FakeStripeObject(
        id=session_id,
        payment_intent="pi_test",
        payment_status="paid",
        metadata={"order_id": str(order.id)},
        customer_email="buyer@example.com",
        amount_total=amount_total,
    )


def webhook_event(session: FakeStripeObject, event_type: str = "checkout.session.completed") -> dict:
    return {"id": "evt_test", "type": event_type, "data": {"object": session}}


@override_settings(STRIPE_SECRET_KEY="sk_test_dummy", STRIPE_SHIPPING_COUNTRIES=["US", "GB", "CA"])
class CreateCheckoutSessionTests(TestCase):
    def setUp(self):
        self.variant = make_variant("M", stock_qty=5)
        self.user = User.objects.create_user("shopper", email="shopper@example.com", password="pass12345")

    def start_checkout(self, create, quantity: int = 2):
        create.return_value = FakeStripeObject(id="cs_created_1", url="https://checkout.stripe.test/pay")
        self.client.post(reverse("cart:cart_add", args=[self.variant.id]), {"quantity": quantity})
        resp = self.client.post(reverse("orders:create_checkout_session"))
        create.assert_called_once()
        return resp, create.call_args.kwargs

    @patch("orders.views.stripe.checkout.Session.create")
    def test_creates_pending_order_and_sends_only_order_id(self, create):
        resp, kwargs = self.start_checkout(create)
        self.assertRedirects(resp, "https://checkout.stripe.test/pay", fetch_redirect_response=False)
        order = Order.objects.get()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.paid_at)
        self.assertEqual(order.total, Decimal("20.00"))
        self.assertEqual(order.items.get().quantity, 2)
        self.assertEqual(kwargs["metadata"], {"order_id": str(order.id)})
        # Stock only goes down once payment is confirmed.
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 5)

    @patch("orders.views.stripe.checkout.Session.create")
    def test_saves_session_id_on_pending_order(self, create):
        self.start_checkout(create)
        self.assertEqual(Order.objects.get().stripe_session_id, "cs_created_1")

    @patch("orders.views.stripe.checkout.Session.create")
    def test_large_cart_keeps_metadata_under_stripe_limit(self, create):
        create.return_value = FakeStripeObject(id="cs_big", url="https://checkout.stripe.test/pay")
        for n in range(60):
            variant = make_variant(f"X{n}", stock_qty=999)
            self.client.post(reverse("cart:cart_add", args=[variant.id]), {"quantity": 99})
        self.client.post(reverse("orders:create_checkout_session"))
        metadata = create.call_args.kwargs["metadata"]
        self.assertTrue(all(len(value) <= 500 for value in metadata.values()))
        self.assertEqual(Order.objects.get().items.count(), 60)

    @patch("orders.views.stripe.checkout.Session.create")
    def test_stripe_error_removes_pending_order(self, create):
        create.side_effect = stripe.error.StripeError("down")
        self.client.post(reverse("cart:cart_add", args=[self.variant.id]), {"quantity": 1})
        resp = self.client.post(reverse("orders:create_checkout_session"))
        self.assertRedirects(resp, reverse("orders:checkout"), fetch_redirect_response=False)
        self.assertEqual(Order.objects.count(), 0)

    @patch("orders.views.stripe.checkout.Session.create")
    def test_asks_for_shipping_address(self, create):
        _, kwargs = self.start_checkout(create)
        self.assertEqual(kwargs["shipping_address_collection"], {"allowed_countries": ["US", "GB", "CA"]})

    @patch("orders.views.stripe.checkout.Session.create")
    def test_logged_in_user_is_sent_and_linked(self, create):
        self.client.force_login(self.user)
        _, kwargs = self.start_checkout(create)
        self.assertEqual(kwargs["client_reference_id"], str(self.user.id))
        self.assertEqual(kwargs["customer_email"], "shopper@example.com")
        order = Order.objects.get()
        self.assertEqual(order.user, self.user)
        self.assertEqual(order.email, "shopper@example.com")

    @patch("orders.views.stripe.checkout.Session.create")
    def test_guest_sends_no_user(self, create):
        _, kwargs = self.start_checkout(create)
        self.assertNotIn("client_reference_id", kwargs)
        self.assertNotIn("customer_email", kwargs)
        self.assertIsNone(Order.objects.get().user)


class MarkOrderPaidTests(TestCase):
    def setUp(self):
        self.variant = make_variant("M", stock_qty=5)
        self.order = make_pending_order("cs_paid_1", (self.variant, 2))

    def test_marks_order_paid_and_reduces_stock(self):
        order = mark_order_paid(checkout_session("cs_paid_1", self.order, amount_total=1999))
        self.assertEqual(order.pk, self.order.pk)
        self.assertEqual(order.status, "paid")
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.stripe_payment_intent_id, "pi_test")
        self.assertEqual(order.total.as_tuple(), Decimal("19.99").as_tuple())
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 3)

    def test_unpaid_session_leaves_order_pending(self):
        session = checkout_session("cs_paid_1", self.order)
        session["payment_status"] = "unpaid"
        self.assertIsNone(mark_order_paid(session))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending")
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 5)

    def test_second_call_does_not_reduce_stock_again(self):
        session = checkout_session("cs_paid_1", self.order)
        first = mark_order_paid(session)
        second = mark_order_paid(session)
        self.assertEqual(first.pk, second.pk)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 3)

    def test_missing_or_bad_order_id_is_ignored(self):
        for metadata in [{}, {"order_id": "abc"}, {"order_id": "999999"}]:
            session = checkout_session("cs_paid_1", self.order)
            session["metadata"] = metadata
            with self.assertLogs("orders.services", level="WARNING"):
                self.assertIsNone(mark_order_paid(session))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending")

    def test_session_for_a_different_order_is_ignored(self):
        with self.assertLogs("orders.services", level="WARNING"):
            self.assertIsNone(mark_order_paid(checkout_session("cs_someone_else", self.order)))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending")

    def test_short_stock_still_marks_paid_and_logs_warning(self):
        order = make_pending_order("cs_paid_2", (self.variant, 8))
        with self.assertLogs("orders.services", level="WARNING") as logs:
            mark_order_paid(checkout_session("cs_paid_2", order))
        order.refresh_from_db()
        self.assertEqual(order.status, "paid")
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 0)
        self.assertIn("in stock", logs.output[0])

    def test_failure_rolls_back_status_and_stock(self):
        other = make_variant("L", stock_qty=5)
        order = make_pending_order("cs_paid_3", (self.variant, 1), (other, 1))
        calls = []

        def reduce_then_fail(variant, quantity, order):
            # The first item really reduces stock; the second fails, so it must be rolled back.
            calls.append(variant.id)
            if len(calls) == 1:
                return reduce_stock(variant, quantity, order)
            raise RuntimeError("boom")

        with patch("orders.services.reduce_stock", side_effect=reduce_then_fail):
            with self.assertRaises(RuntimeError):
                mark_order_paid(checkout_session("cs_paid_3", order))
        self.assertEqual(len(calls), 2)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.variant.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 5)
        self.assertEqual(other.stock_qty, 5)


class CreatePendingOrderTests(TestCase):
    def test_skips_unknown_variants_and_zero_quantities(self):
        variant = make_variant("M", stock_qty=5)
        order = create_pending_order([(str(variant.id), 0), ("999999", 1), (str(variant.id), 3)])
        self.assertEqual(order.items.get().quantity, 3)
        self.assertEqual(order.total, Decimal("30.00"))
        self.assertEqual(order.email, "guest@example.com")

    def test_blank_session_ids_are_allowed_more_than_once(self):
        # Pending orders have no session id until Stripe returns one.
        create_pending_order([])
        create_pending_order([])
        self.assertEqual(Order.objects.filter(stripe_session_id="").count(), 2)


@override_settings(STRIPE_WEBHOOK_SECRET="whsec_test")
@patch("orders.views.stripe.Webhook.construct_event")
class WebhookTests(TestCase):
    def setUp(self):
        self.variant = make_variant("M", stock_qty=5)
        self.order = make_pending_order("cs_hook_1", (self.variant, 2))

    def post_webhook(self):
        return self.client.post(reverse("orders:stripe_webhook"), data=b"{}", content_type="application/json")

    def test_webhook_marks_pending_order_paid(self, construct_event):
        construct_event.return_value = webhook_event(checkout_session("cs_hook_1", self.order))
        resp = self.post_webhook()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Order.objects.count(), 1)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "paid")
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 3)

    def test_webhook_twice_reduces_stock_once(self, construct_event):
        construct_event.return_value = webhook_event(checkout_session("cs_hook_1", self.order))
        self.post_webhook()
        self.post_webhook()
        self.assertEqual(Order.objects.count(), 1)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 3)

    def test_payment_intent_succeeded_does_not_mark_paid(self, construct_event):
        intent = FakeStripeObject(id="pi_only", amount=1000, metadata={"order_id": str(self.order.id)})
        construct_event.return_value = webhook_event(intent, "payment_intent.succeeded")
        resp = self.post_webhook()
        self.assertEqual(resp.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending")

    def assert_order_untouched(self) -> None:
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending")
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 5)

    def test_bad_signature_returns_400(self, construct_event):
        construct_event.side_effect = stripe.error.SignatureVerificationError("bad sig", "t=1,v1=x")
        with self.assertLogs("orders.views", level="WARNING"):
            resp = self.post_webhook()
        self.assertEqual(resp.status_code, 400)
        self.assert_order_untouched()

    def test_invalid_payload_returns_400(self, construct_event):
        construct_event.side_effect = ValueError("not json")
        with self.assertLogs("orders.views", level="WARNING"):
            resp = self.post_webhook()
        self.assertEqual(resp.status_code, 400)
        self.assert_order_untouched()

    @override_settings(STRIPE_WEBHOOK_SECRET="")
    def test_missing_secret_returns_500_so_stripe_retries(self, construct_event):
        with self.assertLogs("orders.views", level="ERROR"):
            resp = self.post_webhook()
        self.assertEqual(resp.status_code, 500)
        construct_event.assert_not_called()
        self.assert_order_untouched()

    def test_unknown_order_id_returns_200_and_creates_nothing(self, construct_event):
        session = checkout_session("cs_hook_1", self.order)
        session["metadata"] = {"order_id": "999999"}
        construct_event.return_value = webhook_event(session)
        resp = self.post_webhook()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Order.objects.count(), 1)
        self.assert_order_untouched()


ADDRESS = {
    "line1": "1 Test Street",
    "line2": "Flat 2",
    "city": "London",
    "state": "",
    "postal_code": "N1 1AA",
    "country": "GB",
}


class ShippingAddressTests(TestCase):
    def setUp(self):
        self.variant = make_variant("S", stock_qty=5)
        self.order = make_pending_order("cs_ship_1", (self.variant, 1))

    def assert_address_saved(self) -> None:
        order = Order.objects.get(pk=self.order.pk)
        self.assertEqual(order.first_name, "Jane")
        self.assertEqual(order.last_name, "Doe Smith")
        self.assertEqual(order.address_line1, "1 Test Street")
        self.assertEqual(order.address_line2, "Flat 2")
        self.assertEqual(order.city, "London")
        self.assertEqual(order.postal_code, "N1 1AA")
        self.assertEqual(order.country, "GB")

    @override_settings(STRIPE_WEBHOOK_SECRET="whsec_test")
    @patch("orders.views.stripe.Webhook.construct_event")
    def test_webhook_saves_shipping_address(self, construct_event):
        session = checkout_session("cs_ship_1", self.order)
        session["collected_information"] = {
            "shipping_details": {"name": "Jane Doe Smith", "address": ADDRESS},
        }
        construct_event.return_value = webhook_event(session)
        resp = self.client.post(reverse("orders:stripe_webhook"), data=b"{}", content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assert_address_saved()

    def test_reads_older_api_shipping_field(self):
        session = checkout_session("cs_ship_1", self.order)
        session["shipping_details"] = {"name": "Jane Doe Smith", "address": ADDRESS}
        mark_order_paid(session)
        self.assert_address_saved()

    def test_session_without_address_leaves_fields_blank(self):
        mark_order_paid(checkout_session("cs_ship_1", self.order))
        order = Order.objects.get(pk=self.order.pk)
        self.assertEqual(order.address_line1, "")
        self.assertEqual(order.first_name, "")


class WebhookUserLinkTests(TestCase):
    def setUp(self):
        self.variant = make_variant("L", stock_qty=5)
        self.user = User.objects.create_user("shopper", email="shopper@example.com", password="pass12345")

    def test_links_guest_order_to_referenced_user(self):
        order = make_pending_order("cs_user_1", (self.variant, 1))
        session = checkout_session("cs_user_1", order)
        session["client_reference_id"] = str(self.user.id)
        mark_order_paid(session)
        self.assertEqual(Order.objects.get(pk=order.pk).user, self.user)

    def test_guest_order_has_no_user(self):
        order = make_pending_order("cs_user_2", (self.variant, 1))
        mark_order_paid(checkout_session("cs_user_2", order))
        self.assertIsNone(Order.objects.get(pk=order.pk).user)

    def test_unknown_or_bad_reference_is_treated_as_guest(self):
        for session_id, reference in [("cs_user_3", "999999"), ("cs_user_4", "not-a-number")]:
            order = make_pending_order(session_id, (self.variant, 1))
            session = checkout_session(session_id, order)
            session["client_reference_id"] = reference
            mark_order_paid(session)
            self.assertIsNone(Order.objects.get(pk=order.pk).user)


@override_settings(STRIPE_SECRET_KEY="sk_test_dummy")
@patch("orders.views.stripe.checkout.Session.retrieve")
class SuccessPageTests(TestCase):
    def setUp(self):
        self.variant = make_variant("M", stock_qty=5)
        self.client.post(reverse("cart:cart_add", args=[self.variant.id]), {"quantity": 3})
        self.order = make_pending_order("cs_success_1", (self.variant, 3))

    def visit(self):
        return self.client.get(reverse("orders:checkout_success"), {"session_id": "cs_success_1"})

    def test_paid_session_marks_order_paid_and_clears_cart(self, retrieve):
        retrieve.return_value = checkout_session("cs_success_1", self.order)
        resp = self.visit()
        self.assertContains(resp, f"Order #{self.order.id}")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "paid")
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 2)
        self.assertEqual(self.client.session.get("cart") or {}, {})

    def test_unpaid_session_leaves_order_pending_and_keeps_cart(self, retrieve):
        session = checkout_session("cs_success_1", self.order)
        session["payment_status"] = "unpaid"
        retrieve.return_value = session
        resp = self.visit()
        self.assertNotContains(resp, f"Order #{self.order.id}")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending")
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 5)
        resp = self.client.get(reverse("orders:checkout"))
        self.assertEqual(resp.status_code, 200)

    @override_settings(STRIPE_WEBHOOK_SECRET="whsec_test")
    @patch("orders.views.stripe.Webhook.construct_event")
    def test_success_page_then_webhook_reduces_stock_once(self, construct_event, retrieve):
        session = checkout_session("cs_success_1", self.order)
        retrieve.return_value = session
        construct_event.return_value = webhook_event(session)
        self.visit()
        self.client.post(reverse("orders:stripe_webhook"), data=b"{}", content_type="application/json")
        self.assertEqual(Order.objects.count(), 1)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_qty, 2)


class MoneyMathsTests(TestCase):
    def test_cents_convert_to_exact_decimal(self):
        # Compare tuples so float noise like 19.98999... cannot pass as equal.
        self.assertEqual(cents_to_decimal(1999).as_tuple(), Decimal("19.99").as_tuple())

    def test_missing_amount_is_zero(self):
        self.assertEqual(cents_to_decimal(None), Decimal("0"))


@override_settings(STRIPE_SECRET_KEY="sk_test_dummy", STRIPE_PUBLISHABLE_KEY="pk_test_dummy")
class CheckoutPaymentIntentRemovalTests(TestCase):
    def setUp(self):
        self.variant = make_variant("L", stock_qty=5)
        self.client.post(reverse("cart:cart_add", args=[self.variant.id]), {"quantity": 1})

    @patch("orders.views.stripe.PaymentIntent.create")
    def test_checkout_page_does_not_create_payment_intent(self, create):
        resp = self.client.get(reverse("orders:checkout"))
        self.assertEqual(resp.status_code, 200)
        create.assert_not_called()

    def test_checkout_page_posts_to_stripe_checkout(self):
        resp = self.client.get(reverse("orders:checkout"))
        self.assertContains(resp, f'action="{reverse("orders:create_checkout_session")}"')
        self.assertContains(resp, 'method="post"')
        self.assertNotContains(resp, "js.stripe.com")

    @override_settings(STRIPE_SECRET_KEY="")
    def test_checkout_page_without_stripe_keys_shows_message(self):
        resp = self.client.get(reverse("orders:checkout"))
        self.assertContains(resp, "Payment is temporarily unavailable")
        self.assertNotContains(resp, reverse("orders:create_checkout_session"))

    def test_update_payment_intent_url_is_gone(self):
        resp = self.client.post("/orders/update-payment-intent/", data=b"{}", content_type="application/json")
        self.assertEqual(resp.status_code, 404)

    @patch("orders.views.stripe.PaymentIntent.retrieve")
    def test_success_page_ignores_payment_intent_param(self, retrieve):
        resp = self.client.get(reverse("orders:checkout_success") + "?payment_intent=pi_123")
        self.assertRedirects(resp, reverse("products:home"), fetch_redirect_response=False)
        retrieve.assert_not_called()
        self.assertEqual(Order.objects.count(), 0)
