from contextlib import contextmanager
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth.models import User
from django.db import connection
from django.db.models import Sum
from django.test.utils import CaptureQueriesContext
from oscar.core.loading import get_class, get_model
from oscar.core.prices import Price
from oscar.test import factories
from rest_framework import status
from rest_framework.reverse import reverse

from sandbox.creditcards.methods import CreditCard

from ..methods import Cash
from ..serializers import OrderTokenField
from ..signals import (
    order_payment_authorized,
    order_payment_declined,
    order_placed,
    pre_calculate_total,
)
from ..states import Complete, Deferred
from ..utils import (
    CHECKOUT_PAYMENT_STEPS,
    _session_pickle,
    _session_unpickle,
    _set_order_payment_declined,
)
from .base import BaseTest

Benefit = get_model("offer", "Benefit")
Condition = get_model("offer", "Condition")
ConditionalOffer = get_model("offer", "ConditionalOffer")
Order = get_model("order", "Order")
OrderDiscount = get_model("order", "OrderDiscount")
OrderLineDiscount = get_model("order", "OrderLineDiscount")
Range = get_model("offer", "Range")
Basket = get_model("basket", "Basket")
PaymentTransaction = get_model("payment", "Transaction")
Voucher = get_model("voucher", "Voucher")
VoucherApplication = get_model("voucher", "VoucherApplication")
Applicator = get_class("offer.applicator", "Applicator")
Default = get_class("partner.strategy", "Default")
Free = get_class("shipping.methods", "Free")
OrderCreator = get_class("order.utils", "OrderCreator")
FixedPrice = get_class("shipping.methods", "FixedPrice")
ShippingRepository = get_class("shipping.repository", "Repository")


@contextmanager
def capture_signal(signal):
    received = []

    def handler(sender, **kwargs):
        received.append(kwargs)

    signal.connect(handler)
    try:
        yield received
    finally:
        signal.disconnect(handler)


def _record_review_authorization(self, order, amount, reference):
    """
    Stand-in for a processor that holds an authorization for manual review:
    the transaction is recorded but nothing is allocated on the Source.
    """
    source = self.get_source(order, reference)
    source._create_transaction(
        PaymentTransaction.AUTHORISE,
        amount,
        reference=reference,
        status="REVIEW",
    )
    return Complete(amount, source_id=source.pk)


def _record_short_authorization(self, order, amount, reference):
    """
    Stand-in for a processor that reports a successful authorization for the
    full amount while only a token amount lands on the Source.
    """
    source = self.get_source(order, reference)
    source.allocate(D("0.01"), reference=reference, status="ACCEPTED")
    return Complete(amount, source_id=source.pk)


def _sum_pending_and_approved_authorizations(order):
    total = PaymentTransaction.objects.filter(
        source__order=order,
        txn_type=PaymentTransaction.AUTHORISE,
        status__in=("ACCEPTED", "REVIEW"),
    ).aggregate(total=Sum("amount"))["total"]
    return D(total or "0.00")


class CheckoutAPITest(BaseTest):
    def test_minimal_cash_order(self):
        self.login(is_staff=True)

        # Place a cash order
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"cash"})
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "10.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )

    def test_pay_later_order(self):
        self.login(is_staff=True)

        # Place a cash order
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "pay-later": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"pay-later"})
        self.assertEqual(states_resp.data["payment_method_states"]["pay-later"]["status"], "Deferred")
        self.assertEqual(states_resp.data["payment_method_states"]["pay-later"]["amount"], "0.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["pay-later"]["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Pay Later",
                    "reference": "",
                    "allocated": D("0.00"),
                    "debited": D("0.00"),
                },
            ],
        )

        # Complete payment with cash method
        order = Order.objects.get(number=order_resp.data["number"])
        order_resp = self._complete_deferred_payment(
            {
                "order": OrderTokenField.get_order_token(order),
                "payment": {
                    "cash": {
                        "enabled": True,
                        "pay_balance": True,
                    }
                },
            }
        )
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"cash"})
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "10.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Pay Later",
                    "reference": "",
                    "allocated": D("0.00"),
                    "debited": D("0.00"),
                },
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )

    def test_out_of_stock_errors(self):
        self.login(is_staff=True)

        # Create a product with 4 items in stock, but 2 already allocated to other orders.
        product = self._create_product()
        product.product_class.track_stock = True
        product.product_class.save()
        stockrecord = product.stockrecords.first()
        stockrecord.num_in_stock = 4
        stockrecord.num_allocated = 2
        stockrecord.save()

        # Create a basket
        basket_id = self._get_basket_id()

        # Try to add 3 of the product, make sure it errors
        resp = self._add_to_basket(product.id, quantity=3)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(resp.data["reason"], "a maximum of 2 can be bought")

        # Reduce the quantity from 3 to 2 and it should work
        resp = self._add_to_basket(product.id, quantity=2)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["total_excl_tax"], "20.00")

        # After the product is already in the basket, someone else bought one more of the items, meaning you can only buy 1.
        stockrecord.num_allocated += 1
        stockrecord.save()

        # Now, try and checkout. Make sure it errors (since your basket has 2 of the item, but only 1 more exists)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            order_resp.data["basket"],
            [
                "'My Product' is no longer available to buy (a maximum of 1 can be bought). Please adjust your basket to continue.",
            ],
        )

        # Next, make the product completely out of stock.
        stockrecord.num_allocated += 1
        stockrecord.save()

        # Try and checkout again without changing anything. Make sure it errors (since your basket has 2 of the item, but no more exists)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            order_resp.data["basket"],
            [
                "'My Product' is no longer available to buy (no stock available). Please adjust your basket to continue.",
            ],
        )

        # Increase the stock level so that 1 is available.
        stockrecord.num_in_stock += 1
        stockrecord.save()

        # Reduce the basket quantity from 2 to 1.
        resp = self._add_to_basket(product.id, quantity=-1)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["total_excl_tax"], "10.00")

        # Try and checkout again once more. This time it should work.
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states. Make sure the order went through.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"cash"})
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "10.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )

    def test_signal_ordering(self):
        self.login(is_staff=True)

        _test = {"last_signal_called": None}

        def handle_pre_calculate_total(*args, **kwargs):
            self.assertEqual(_test["last_signal_called"], None)
            _test["last_signal_called"] = "pre_calculate_total"

        def handle_order_placed(*args, **kwargs):
            self.assertEqual(_test["last_signal_called"], "pre_calculate_total")
            _test["last_signal_called"] = "order_placed"

        def handle_order_payment_authorized(*args, **kwargs):
            self.assertEqual(_test["last_signal_called"], "order_placed")
            _test["last_signal_called"] = "order_payment_authorized"

        pre_calculate_total.connect(handle_pre_calculate_total)
        order_placed.connect(handle_order_placed)
        order_payment_authorized.connect(handle_order_payment_authorized)

        # Make a basket
        basket_id = self._get_basket_id()
        product = self._create_product(price=D("5.00"))
        resp = self._add_to_basket(product.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Checkout
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Make sure order_payment_authorized was the last signal called, thereby asserting the entire chain's order
        self.assertEqual(_test["last_signal_called"], "order_payment_authorized")

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"cash"})
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "5.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("5.00"),
                    "debited": D("5.00"),
                },
            ],
        )

        # Cleanup signal handlers
        pre_calculate_total.disconnect(handle_pre_calculate_total)
        order_placed.disconnect(handle_order_placed)
        order_payment_authorized.disconnect(handle_order_payment_authorized)

    def test_invalid_email_anon_user(self):
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["guest_email"] = ""
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            resp.data["non_field_errors"][0],
            "Guest email is required for anonymous checkouts",
        )

    def test_invalid_email_authed_user(self):
        self.login(is_staff=True, email=None)
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["guest_email"] = ""
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(resp.data["non_field_errors"][0], "Email address is required.")

    def test_invalid_basket(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id + 1)
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(resp.data["basket"][0], "Invalid hyperlink - Object does not exist.")

    def test_no_payment_methods_provided(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data.pop("payment", None)
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(resp.data["payment"][0], "This field is required.")

    def test_no_payment_methods_selected(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {}
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(resp.data["payment"][0], "At least one payment method must be enabled.")

    def test_no_payment_methods_enabled(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {"cash": {"enabled": False}}
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(resp.data["payment"][0], "At least one payment method must be enabled.")

    def test_no_payment_amount_provided(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": False,
            }
        }
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            resp.data["payment"]["cash"]["non_field_errors"][0],
            "Amount must be greater then 0.00 or pay_balance must be enabled.",
        )

        data = self._get_checkout_data(basket_id)
        data["payment"] = {"cash": {"enabled": True, "pay_balance": False, "amount": "0.00"}}
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            resp.data["payment"]["cash"]["non_field_errors"][0],
            "Amount must be greater then 0.00 or pay_balance must be enabled.",
        )

    def test_provided_payment_method_not_permitted(self):
        basket_id = self._prepare_basket()

        # Cash payments not allowed since user isn't staff
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(resp.data["payment"][0], "At least one payment method must be enabled.")

    def test_free_product(self):
        self.login(is_staff=True)

        # Make a basket that will cost nothing
        basket_id = self._get_basket_id()
        product = self._create_product(price=D("0.00"))
        resp = self._add_to_basket(product.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Checkout
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"cash"})
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "0.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {"source_name": "Cash", "reference": ""},
            ],
        )

    def test_payment_method_requiring_form_post(self):
        basket_id = self._prepare_basket()

        # Select credit-card auth, which requires two additional form posts from the client
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "10.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "get-token",
        )

        # Perform the get-token step
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "10.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "authorize",
        )

        # Perform the authorize step
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("10.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "10.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("10.00"),
                },
            ],
        )

    def test_split_payment_methods_conflict(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # Try and pay_in_full with two methods, isn't allow because it doesn't make sense
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
            "cash": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            resp.data["payment"][0],
            "Can not set pay_balance flag on multiple payment methods.",
        )

    def test_split_payment_methods_missing_pay_balance(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # Try and pay_in_full with two methods, isn't allow because it doesn't make sense
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {"enabled": True, "pay_balance": False, "amount": "2.00"},
            "cash": {"enabled": True, "pay_balance": False, "amount": "8.00"},
        }
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            resp.data["payment"][0],
            "Must set pay_balance flag on at least one payment method.",
        )

    def test_split_payment_methods_exceeding_balance(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # Try and provide more payment than is necessary
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {"enabled": True, "pay_balance": False, "amount": "20.00"},
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        resp = self._checkout(data)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            resp.data["non_field_errors"][0],
            "Specified payment amounts exceed order total.",
        )

    def test_split_payment_methods_heterogeneous(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # Provide split payments
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {"enabled": True, "pay_balance": False, "amount": "2.00"},
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"cash", "credit-card"},
        )
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Complete")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "2.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "8.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("2.00"),
                    "debited": D("2.00"),
                },
            ],
        )

        # Perform the get-token step
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("2.00"),
                    "debited": D("2.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"cash", "credit-card"},
        )
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Complete")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "2.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "8.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "authorize",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("2.00"),
                    "debited": D("2.00"),
                },
            ],
        )

        # Perform the authorize step
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("2.00"),
                    "debited": D("2.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("8.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"cash", "credit-card"},
        )
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "2.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "8.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("2.00"),
                    "debited": D("2.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("8.00"),
                },
            ],
        )

    def test_split_payment_methods_homogeneous(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # Provide split payments
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": False,
                "amount": "3.00",
            },
            "credit-card-2": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "get-token",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )

        # Perform the get-token step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "authorize",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )

        # Perform the authorize step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
            ],
        )

        # Perform the get-token step for credit-card-2
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "authorize",
        )

        # Perform the authorize step for credit-card-2
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "2f558605-c348-401e-9bdb-976658fb739c",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2f558605-c348-401e-9bdb-976658fb739c",
                    "allocated": D("7.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"],
            None,
        )

    def test_split_payment_methods_homogeneous_partial_decline(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # Provide split payments
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": False,
                "amount": "3.00",
            },
            "credit-card-2": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "get-token",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(order_resp.data["number"], sources=[])

        # Perform the get-token step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "authorize",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(order_resp.data["number"], sources=[])

        # Perform the authorize step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
            ],
        )

        # Perform the get-token step for credit-card-2
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "authorize",
        )

        # Perform the authorize step for credit-card-2 BUT FORCE A PAYMENT DECLINE
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "deny": True,
                "uuid": "2f558605-c348-401e-9bdb-976658fb739c",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Declined")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2f558605-c348-401e-9bdb-976658fb739c",
                    "allocated": D("0.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Payment Declined")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Declined",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"],
            None,
        )

        # Checkout again to retry payment
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": False,
                "amount": "3.00",
            },
            "credit-card-2": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states again. Since payment from credit-card-1 was successful, it should already be completed. Only
        # credit-card-2 should require action.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )

        # Perform the get-token step for credit-card-2 again
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "authorize",
        )

        # Perform the authorize step for credit-card-2 and allow it to succeed this time
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "ae7736fb-9f64-48f1-9631-a91764b2d63a",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2f558605-c348-401e-9bdb-976658fb739c",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "ae7736fb-9f64-48f1-9631-a91764b2d63a",
                    "allocated": D("7.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"],
            None,
        )

        # Start to place a SECOND ORDER
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": False,
                "amount": "3.00",
            },
            "credit-card-2": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states. The completed transactions form the first order should not have rolled over since the first order was completed.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "get-token",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )

    def test_split_payment_methods_homogeneous_partial_decline_changed_amounts(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # Provide split payments
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": False,
                "amount": "3.00",
            },
            "credit-card-2": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "get-token",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(order_resp.data["number"], sources=[])

        # Perform the get-token step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "authorize",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(order_resp.data["number"], sources=[])

        # Perform the authorize step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
            ],
        )

        # Perform the get-token step for credit-card-2
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "authorize",
        )

        # Perform the authorize step for credit-card-2 BUT FORCE A PAYMENT DECLINE
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "deny": True,
                "uuid": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Declined")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Payment Declined")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Declined",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"],
            None,
        )

        # Checkout again to retry payment, BUT CHANGE AMOUNT FOR THE COMPLETED PAYMENT TYPE.
        # This will force the system to throw out the already-successful authorization
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": False,
                "amount": "4.00",  # Was $3 on the first try
            },
            "credit-card-2": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states again. Payment from credit-card-1 was previously successful, but the amount changed, so
        # it should be pending again and the Original PaymentSource's value got set back to 0.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "4.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "get-token",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "6.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
            ],
        )

        # Perform the get-token step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "4.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "authorize",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "6.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
            ],
        )

        # Perform the authorize step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "a4887268-a9ab-4a18-80c9-4ab6096c20cf",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "a4887268-a9ab-4a18-80c9-4ab6096c20cf",
                    "allocated": D("4.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "4.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "6.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "a4887268-a9ab-4a18-80c9-4ab6096c20cf",
                    "allocated": D("4.00"),
                },
            ],
        )

        # Perform the get-token step for credit-card-2 again
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "4.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "6.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "authorize",
        )

        # Perform the authorize step for credit-card-2 and allow it to succeed this time
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "43b54d03-5768-48d7-8126-947b0bce21a1",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "a4887268-a9ab-4a18-80c9-4ab6096c20cf",
                    "allocated": D("4.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "43b54d03-5768-48d7-8126-947b0bce21a1",
                    "allocated": D("6.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "4.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "6.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"],
            None,
        )

        # Start to place a SECOND ORDER
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": False,
                "amount": "3.00",
            },
            "credit-card-2": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states. The completed transactions form the first order should not have rolled over since the first order was completed.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "get-token",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )

    def test_split_payment_methods_homogeneous_partial_decline_remove_method(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # Provide split payments
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": False,
                "amount": "3.00",
            },
            "credit-card-2": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "get-token",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(order_resp.data["number"], sources=[])

        # Perform the get-token step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "authorize",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(order_resp.data["number"], sources=[])

        # Perform the authorize step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
            ],
        )

        # Perform the get-token step for credit-card-2
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]["name"],
            "authorize",
        )

        # Perform the authorize step for credit-card-2 BUT FORCE A PAYMENT DECLINE
        required_action = states_resp.data["payment_method_states"]["credit-card-2"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "deny": True,
                "uuid": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Declined")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Payment Declined")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"credit-card-1", "credit-card-2"},
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-1"]["amount"], "3.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Declined",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card-2"]["amount"], "7.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"],
            None,
        )

        # Checkout again to retry payment, BUT CHANGE FROM SPLIT PAY TO SINGLE PAY
        # This will force the system to throw out the already-successful authorization AND drop a payment method
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states again. Payment from credit-card-1 was previously successful, but the amount changed, so
        # it should be pending again and the Original PaymentSource's value got set back to 0.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card-1"})  # credit-card-2 should no longer exist
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["amount"],
            "10.00",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
            ],
        )

        # Perform the get-token step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card-1"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["amount"],
            "10.00",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "authorize",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
            ],
        )

        # Perform the authorize step for credit-card-1
        required_action = states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "a4887268-a9ab-4a18-80c9-4ab6096c20cf",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "a4887268-a9ab-4a18-80c9-4ab6096c20cf",
                    "allocated": D("10.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card-1"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Consumed",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["amount"],
            "10.00",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            None,
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "2e125bdb-1f6f-48cd-9353-bc2b8411a1f9",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "a4887268-a9ab-4a18-80c9-4ab6096c20cf",
                    "allocated": D("10.00"),
                },
            ],
        )

        # Start to place a SECOND ORDER
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states. The completed transactions form the first order should not have rolled over since the first order was completed.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card-1"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Pending",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["amount"],
            "10.00",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"]["name"],
            "get-token",
        )

    def test_retry_order_after_payment_decline(self):
        self.login(is_staff=True)

        resp = self._get_basket()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        basket_id = resp.data["id"]

        product = self._create_product()
        resp = self._add_to_basket(product.id, quantity=2)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Try and provide more payment than is necessary
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {"enabled": True, "pay_balance": False, "amount": "10.00"},
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp1 = self._checkout(data)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp1.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"cash", "credit-card"},
        )
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Complete")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "10.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "10.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp1.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )

        # Perform the get-token step, but make it decline the request
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        required_action["fields"].append({"key": "deny", "value": True})
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Declined")
        self.assertPaymentSources(
            order_resp1.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp1.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Payment Declined")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"cash", "credit-card"},
        )
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Complete")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "10.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Declined",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "10.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        self.assertPaymentSources(
            order_resp1.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )

        # Make sure we have access to the same basket
        self.assertEqual(self._get_basket_id(), basket_id)

        # Since order was declined, add another product to the basket
        resp = self._add_to_basket(product.id, quantity=1)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Check order integrity before retying
        order = Order.objects.get(number=order_resp1.data["number"])
        self.assertEqual(order.lines.count(), 1)
        self.assertEqual(order.lines.first().quantity, 2)

        # Retry the checkout with our newly modified basket
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {"enabled": True, "pay_balance": False, "amount": "12.75"},
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp2 = self._checkout(data)
        self.assertEqual(order_resp2.status_code, status.HTTP_200_OK)

        # Make sure the checkout attempt edited the existing, declined order, not made a new one.
        self.assertEqual(order_resp2.data["number"], order_resp1.data["number"])

        # Fetch payment states
        states_resp = self.client.get(order_resp2.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"cash", "credit-card"},
        )
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Complete")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "12.75")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "17.25")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "get-token",
        )
        self.assertPaymentSources(
            order_resp2.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("12.75"),
                    "debited": D("12.75"),
                },
            ],
        )

        # Perform the get-token step, but make it decline the request
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp2.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("12.75"),
                    "debited": D("12.75"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp2.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"cash", "credit-card"},
        )
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Complete")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "12.75")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "17.25")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "authorize",
        )
        self.assertPaymentSources(
            order_resp2.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("12.75"),
                    "debited": D("12.75"),
                },
            ],
        )

        # Perform the authorize step
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")
        self.assertPaymentSources(
            order_resp2.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("12.75"),
                    "debited": D("12.75"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("17.25"),
                },
            ],
        )

        # Fetch payment states again
        states_resp = self.client.get(order_resp2.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"cash", "credit-card"},
        )
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "12.75")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "17.25")
        self.assertIsNone(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        self.assertPaymentSources(
            order_resp2.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("12.75"),
                    "debited": D("12.75"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("17.25"),
                },
            ],
        )

        # Check order integrity after retry
        order = Order.objects.get(number=order_resp2.data["number"])
        self.assertEqual(order.lines.count(), 1)
        self.assertEqual(order.lines.first().quantity, 3)

    def test_switch_payment_types_and_retry_order_after_payment_decline(self):
        self.login(is_staff=True)

        resp = self._get_basket()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        basket_id = resp.data["id"]

        product = self._create_product()
        resp = self._add_to_basket(product.id, quantity=2)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Try to pay with credit card
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp1 = self._checkout(data)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp1.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "20.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "get-token",
        )

        # Perform the get-token step, but make it decline the request
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        required_action["fields"].append({"key": "deny", "value": True})
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Declined")

        # Fetch payment states again
        states_resp = self.client.get(order_resp1.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Payment Declined")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Declined",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "20.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["credit-card"]["required_action"])

        # Make sure we have access to the same basket
        self.assertEqual(self._get_basket_id(), basket_id)

        # Retry the checkout, but this time, use cash instead of a credit card.
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp2 = self._checkout(data)
        self.assertEqual(order_resp2.status_code, status.HTTP_200_OK)

        # Make sure the checkout attempt edited the existing, declined order, not made a new one.
        self.assertEqual(order_resp2.data["number"], order_resp1.data["number"])

        # Fetch payment states again. Credit card should still be declined, but cash payment should be complete and order should be authorized.
        states_resp = self.client.get(order_resp2.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"cash"})
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "20.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])
        self.assertPaymentSources(
            order_resp1.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("20.00"),
                    "debited": D("20.00"),
                },
            ],
        )

        # Check order integrity after retry
        order = Order.objects.get(number=order_resp2.data["number"])
        self.assertEqual(order.lines.count(), 1)
        self.assertEqual(order.lines.first().quantity, 2)

    def test_cannot_retry_order_unless_declined(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp1 = self._checkout(data)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)
        self.assertPaymentSources(
            order_resp1.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )

        # Check order integrity
        order = Order.objects.get(number=order_resp1.data["number"])
        self.assertEqual(order.lines.count(), 1)
        self.assertEqual(order.lines.first().quantity, 1)

        # Check payment states
        states_resp = self.client.get(order_resp1.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"cash"})
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "10.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["cash"]["required_action"])

        # Make sure the API made a new basket for us
        self.assertNotEqual(self._get_basket_id(), basket_id)

        # Try checking out again with the old basket
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp2 = self._checkout(data)
        self.assertEqual(order_resp2.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertPaymentSources(
            order_resp1.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )

    def test_cannot_retry_declined_order_after_status_change(self):
        self.login(is_staff=True)

        resp = self._get_basket()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        basket_id = resp.data["id"]

        product = self._create_product()
        resp = self._add_to_basket(product.id, quantity=2)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Place an order
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp1 = self._checkout(data)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)

        # Fetch payment states
        states_resp = self.client.get(order_resp1.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "20.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "get-token",
        )

        # Perform the get-token step, but make it decline the request
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        required_action["fields"].append({"key": "deny", "value": True})
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Declined")

        # Fetch payment states again
        states_resp = self.client.get(order_resp1.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Payment Declined")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Declined",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "20.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["credit-card"]["required_action"])

        # Make sure the Basket status is still Open
        basket = Basket.objects.get(pk=basket_id)
        self.assertEqual(basket.status, "Open")

        # Make sure we have access to the same basket
        self.assertEqual(self._get_basket_id(), basket_id)

        # Change the order status from declined to canceled.
        order = Order.objects.get(number=order_resp1.data["number"])
        order.set_status("Canceled")

        # Make sure the Basket status was updated to be submitted.
        basket = Basket.objects.get(pk=basket_id)
        self.assertEqual(basket.status, "Submitted")

        # Make sure we have no longer have access to the original basket.
        new_basket_id = self._get_basket_id()
        self.assertNotEqual(new_basket_id, basket_id)

        # Make sure the new basket is open
        new_basket = Basket.objects.get(pk=new_basket_id)
        self.assertEqual(new_basket.status, "Open")

    def test_place_consecutive_orders(self):
        self.login(is_staff=True)

        # Place an order
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp1 = self._checkout(data)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)
        self.assertPaymentSources(
            order_resp1.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )
        order = Order.objects.get(number=order_resp1.data["number"])
        self.assertEqual(order.lines.count(), 1)
        self.assertEqual(order.lines.first().quantity, 1)

        # Place another order
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp2 = self._checkout(data)
        self.assertEqual(order_resp2.status_code, status.HTTP_200_OK)
        self.assertPaymentSources(
            order_resp2.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("10.00"),
                    "debited": D("10.00"),
                },
            ],
        )
        order = Order.objects.get(number=order_resp2.data["number"])
        self.assertEqual(order.lines.count(), 1)
        self.assertEqual(order.lines.first().quantity, 1)

        # Make sure different orders were placed
        self.assertNotEqual(order_resp1.data["number"], order_resp2.data["number"])

    def test_order_ownership_transfer(self):
        # Login as one user
        self.login(is_staff=True)

        # Make a basket
        basket_id = self._get_basket_id()
        product = self._create_product(price=D("5.00"))
        resp = self._add_to_basket(product.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Configure get_order_ownership so that the order becomes property of a different user. This is
        # conceivable for situations like a salesperson placing an order for someone else.
        some_other_user = User.objects.create_user(username="jim", password="doe", email="jim@example.cpom")

        def get_order_ownership(request, given_user, guest_email):
            return some_other_user, None

        # Checkout
        with mock.patch(
            "oscarapicheckout.serializers.settings.ORDER_OWNERSHIP_CALCULATOR",
            get_order_ownership,
        ):
            data = self._get_checkout_data(basket_id)
            data["payment"] = {
                "cash": {
                    "enabled": True,
                    "pay_balance": True,
                }
            }
            order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Make sure order payment is complete
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")

        # Get the order from the DB and make sure that the order and the basket both belong to the user returned by
        # get_order_ownership, even though that wasn't the user who placed the order.
        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.user_id, some_other_user.id)
        self.assertEqual(order.basket.status, "Submitted")
        self.assertEqual(order.basket.owner_id, some_other_user.id)

    def test_order_ownership_transfer_with_multistep_payment_method(self):
        # Login as one user
        request_user = self.login(is_staff=False)

        # Make a basket
        basket_id = self._get_basket_id()
        product = self._create_product(price=D("5.00"))
        resp = self._add_to_basket(product.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Configure get_order_ownership so that the order becomes property of a different user. This is
        # conceivable for situations like a salesperson placing an order for someone else.
        some_other_user = User.objects.create_user(username="jim", password="doe", email="jim@example.cpom")

        def get_order_ownership(request, given_user, guest_email):
            return some_other_user, None

        # Checkout, using a multi-step payment method (credit card)
        with mock.patch(
            "oscarapicheckout.serializers.settings.ORDER_OWNERSHIP_CALCULATOR",
            get_order_ownership,
        ):
            data = self._get_checkout_data(basket_id)
            data["payment"] = {
                "credit-card": {
                    "enabled": True,
                    "pay_balance": True,
                }
            }
            order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states. Credit Card payment should be pending since we need to fetch a token
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "5.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "get-token",
        )

        # Order should belong to the user returned by get_order_ownership, but basket should still belong to the request user
        self.assertEqual(
            Order.objects.get(number=order_resp.data["number"]).user_id,
            some_other_user.pk,
        )
        self.assertEqual(Basket.objects.get(pk=basket_id).owner_id, request_user.pk)

        # Perform the get-token step
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again, order and payment should still be pending
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "5.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "authorize",
        )

        # Order should belong to the user returned by get_order_ownership, but basket should still belong to the request user
        self.assertEqual(
            Order.objects.get(number=order_resp.data["number"]).user_id,
            some_other_user.pk,
        )
        self.assertEqual(Basket.objects.get(pk=basket_id).owner_id, request_user.pk)

        # Perform the authorize step
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "5.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("5.00"),
                },
            ],
        )

        # Check order integrity
        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.status, "Authorized")

        # Order and Basket should now both have been transfered from the request user to the get_order_ownership user
        self.assertEqual(
            Order.objects.get(number=order_resp.data["number"]).user_id,
            some_other_user.pk,
        )
        self.assertEqual(Basket.objects.get(pk=basket_id).owner_id, some_other_user.pk)

        # API should return a new Basket
        self.assertNotEqual(self._get_basket_id(), basket_id)

    def test_order_ownership_transfer_with_multistep_payment_method_with_retry(self):
        # Login as one user
        request_user = self.login(is_staff=False)

        # Make a basket
        basket_id = self._get_basket_id()
        product = self._create_product(price=D("5.00"))
        resp = self._add_to_basket(product.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Configure get_order_ownership so that the order becomes property of a different user. This is
        # conceivable for situations like a salesperson placing an order for someone else.
        some_other_user = User.objects.create_user(username="jim", password="doe", email="jim@example.cpom")

        def get_order_ownership(request, given_user, guest_email):
            return some_other_user, None

        # Checkout, using a multi-step payment method (credit card)
        with mock.patch(
            "oscarapicheckout.serializers.settings.ORDER_OWNERSHIP_CALCULATOR",
            get_order_ownership,
        ):
            data = self._get_checkout_data(basket_id)
            data["payment"] = {
                "credit-card": {
                    "enabled": True,
                    "pay_balance": True,
                }
            }
            order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        order_number1 = order_resp.data["number"]

        # Fetch payment states. Credit Card payment should be pending since we need to fetch a token
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "5.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "get-token",
        )

        # Order should belong to the user returned by get_order_ownership, but basket should still belong to the request user
        self.assertEqual(Order.objects.get(number=order_number1).user_id, some_other_user.pk)
        self.assertEqual(Basket.objects.get(pk=basket_id).owner_id, request_user.pk)

        # Perform the get-token step
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again, order and payment should still be pending
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "5.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "authorize",
        )

        # Order should belong to the user returned by get_order_ownership, but basket should still belong to the request user
        self.assertEqual(Order.objects.get(number=order_number1).user_id, some_other_user.pk)
        self.assertEqual(Basket.objects.get(pk=basket_id).owner_id, request_user.pk)

        # Perform the authorize step, but make the payment method decline payment
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "deny": True,
                "uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Declined")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Payment Declined")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Declined",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "5.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["credit-card"]["required_action"])

        # Check order integrity
        order = Order.objects.get(number=order_number1)
        self.assertEqual(order.status, "Payment Declined")

        # Order should belong to the user returned by get_order_ownership, but basket should still belong to the request user
        self.assertEqual(Order.objects.get(number=order_number1).user_id, some_other_user.pk)
        self.assertEqual(Basket.objects.get(pk=basket_id).owner_id, request_user.pk)

        # API should return the same basket we've been working with
        self.assertEqual(self._get_basket_id(), basket_id)

        # Checkout again, using a multi-step payment method (credit card)
        with mock.patch(
            "oscarapicheckout.serializers.settings.ORDER_OWNERSHIP_CALCULATOR",
            get_order_ownership,
        ):
            data = self._get_checkout_data(basket_id)
            data["payment"] = {
                "credit-card": {
                    "enabled": True,
                    "pay_balance": True,
                }
            }
            order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Order number should get recycled
        order_number2 = order_resp.data["number"]
        self.assertEqual(order_number2, order_number1)

        # Fetch payment states. Credit Card payment should be pending since we need to fetch a token
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "5.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "get-token",
        )

        # Order should belong to the user returned by get_order_ownership, but basket should still belong to the request user
        self.assertEqual(Order.objects.get(number=order_number2).user_id, some_other_user.pk)
        self.assertEqual(Basket.objects.get(pk=basket_id).owner_id, request_user.pk)

        # Perform the get-token step
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        get_token_resp = self._do_payment_step_form_post(required_action)
        self.assertEqual(get_token_resp.data["status"], "Success")

        # Fetch payment states again, order and payment should still be pending
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Pending",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "5.00")
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"]["name"],
            "authorize",
        )

        # Order should belong to the user returned by get_order_ownership, but basket should still belong to the request user
        self.assertEqual(Order.objects.get(number=order_number2).user_id, some_other_user.pk)
        self.assertEqual(Basket.objects.get(pk=basket_id).owner_id, request_user.pk)

        # Perform the authorize step, this time make it accept the transaction
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        authorize_resp = self._do_payment_step_form_post(
            required_action,
            extra={
                "uuid": "edd1e904-0bd5-45b5-940f-36ce27fa6929",
            },
        )
        self.assertEqual(authorize_resp.data["status"], "Success")

        # Fetch payment states again
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"].keys(), {"credit-card"})
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card"]["status"],
            "Consumed",
        )
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "5.00")
        self.assertIsNone(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        self.assertPaymentSources(
            order_number2,
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("0.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "edd1e904-0bd5-45b5-940f-36ce27fa6929",
                    "allocated": D("5.00"),
                },
            ],
        )

        # Check order integrity
        order = Order.objects.get(number=order_number2)
        self.assertEqual(order.status, "Authorized")

        # Order and Basket should now both have been transfered from the request user to the get_order_ownership user
        self.assertEqual(Order.objects.get(number=order_number2).user_id, some_other_user.pk)
        self.assertEqual(Basket.objects.get(pk=basket_id).owner_id, some_other_user.pk)

        # API should return a new Basket now
        self.assertNotEqual(self._get_basket_id(), basket_id)

    def test_voucher_for_order_payment_declined(self):
        # Login as one user
        self.login(is_staff=False)

        # Make a basket
        basket_id = self._prepare_basket()
        voucher = factories.create_voucher()
        self._add_voucher(voucher)

        self.assertEqual(voucher.num_orders, 0)

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }

        url = reverse("api-checkout")
        order_resp = self.client.post(url, data, format="json")
        order_number = order_resp.data["number"]
        order = Order.objects.get(number=order_number)

        voucher.refresh_from_db()
        self.assertEqual(voucher.num_orders, 1)

        _set_order_payment_declined(order, order_resp.wsgi_request)

        voucher.refresh_from_db()
        self.assertEqual(voucher.num_orders, 0)

    def test_guest_checkout_retry_with_voucher(self):
        """
        Regression test: ensure guest checkout (anonymous user) with vouchers
        works correctly when retrying after a payment decline. The OrderUpdater
        must not convert AnonymousUser to None, since voucher.record_usage()
        calls user.is_authenticated which would crash on None.
        """
        # Don't login — this is an anonymous checkout
        basket_id = self._prepare_basket()
        voucher = factories.create_voucher()
        self._add_voucher(voucher)

        self.assertEqual(voucher.num_orders, 0)

        data = self._get_checkout_data(basket_id)
        data["guest_email"] = "guest@example.com"
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }

        # Place the order
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        order_number = order_resp.data["number"]

        voucher.refresh_from_db()
        self.assertEqual(voucher.num_orders, 1)

        # Decline the credit card payment
        states_resp = self.client.get(order_resp.data["payment_url"])
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        required_action["fields"].append({"key": "deny", "value": True})
        self._do_payment_step_form_post(required_action)

        # Verify order is declined and voucher usage was reversed
        order = Order.objects.get(number=order_number)
        self.assertEqual(order.status, "Payment Declined")
        voucher.refresh_from_db()
        self.assertEqual(voucher.num_orders, 0)

        # Retry the checkout as an anonymous user — this exercises OrderUpdater
        # with an AnonymousUser, which must not crash in record_voucher_usage
        data = self._get_checkout_data(basket_id)
        data["guest_email"] = "guest@example.com"
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp2 = self._checkout(data)
        self.assertEqual(order_resp2.status_code, status.HTTP_200_OK)
        self.assertEqual(order_resp2.data["number"], order_number)

        voucher.refresh_from_db()
        self.assertEqual(voucher.num_orders, 1)

    def test_order_line_discount_linked_with_site_offer(self):
        """
        Regression test: OrderLineDiscount rows must be linked to OrderDiscount
        for site offers. Vanilla Oscar's create_line_discount_models looks up
        OrderDiscount via order.discounts.filter(...).first(), so order lines
        must be created after the OrderDiscount rows exist.
        """
        self.login(is_staff=True)
        factories.create_offer()

        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"cash": {"enabled": True, "pay_balance": True}}

        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        order = Order.objects.get(number=order_resp.data["number"])
        self.assertLineDiscountLinked(order)

    def test_order_line_discount_linked_with_voucher_offer(self):
        """
        Regression test: line-discount linking must also work for voucher-backed
        offers, not just site offers.
        """
        self.login(is_staff=True)

        basket_id = self._prepare_basket()
        voucher = factories.create_voucher()
        self._add_voucher(voucher)

        data = self._get_checkout_data(basket_id)
        data["payment"] = {"cash": {"enabled": True, "pay_balance": True}}

        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        order = Order.objects.get(number=order_resp.data["number"])
        self.assertLineDiscountLinked(order)

    def test_order_line_discount_relinked_after_payment_decline(self):
        """
        Regression test: OrderUpdater.update_order must also create OrderLineDiscount
        rows when retrying a declined order — historically lines were created
        before discounts on the retry path too.
        """
        self.login(is_staff=False)
        factories.create_offer()

        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}

        first_resp = self._checkout(data)
        self.assertEqual(first_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=first_resp.data["number"])

        _set_order_payment_declined(order, first_resp.wsgi_request)
        order.refresh_from_db()
        self.assertEqual(order.status, "Payment Declined")
        self.assertEqual(order.discounts.count(), 0)

        retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(retry_resp.data["number"], first_resp.data["number"])

        order.refresh_from_db()
        self.assertLineDiscountLinked(order)

    def test_order_line_discount_relinked_after_payment_decline_with_voucher(self):
        """
        Regression test: OrderUpdater.update_order must also link OrderLineDiscount
        rows to voucher-backed OrderDiscount records on the retry (payment-declined)
        path, mirroring the site-offer case.
        """
        self.login(is_staff=False)

        basket_id = self._prepare_basket()
        voucher = factories.create_voucher()
        self._add_voucher(voucher)

        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}

        first_resp = self._checkout(data)
        self.assertEqual(first_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=first_resp.data["number"])

        _set_order_payment_declined(order, first_resp.wsgi_request)
        order.refresh_from_db()
        self.assertEqual(order.status, "Payment Declined")
        self.assertEqual(order.discounts.count(), 0)

        retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(retry_resp.data["number"], first_resp.data["number"])

        order.refresh_from_db()
        self.assertLineDiscountLinked(order)

    def assertLineDiscountLinked(self, order):
        """Assert the order has exactly one OrderLineDiscount linked to its sole OrderDiscount."""
        order_discount = order.discounts.get()
        line_discounts = OrderLineDiscount.objects.filter(line__order=order)
        self.assertEqual(line_discounts.count(), 1)
        line_discount = line_discounts.get()
        self.assertEqual(line_discount.order_discount, order_discount)
        self.assertEqual(line_discount.amount, D("2.00"))

    def assertPaymentSources(self, order_number, sources):
        order = Order.objects.get(number=order_number)
        # Check source names
        order_source_types_names = sorted([s.source_type.name for s in order.sources.all()])
        given_names = sorted([s["source_name"] for s in sources])
        self.assertEqual(order_source_types_names, given_names)
        # Check source reference numbers
        order_source_refs = sorted([s.reference for s in order.sources.all()])
        given_refs = sorted([s["reference"] for s in sources])
        self.assertEqual(order_source_refs, given_refs)
        # Check amounts for each source
        for source in sources:
            self.assertPaymentSource(order_number, **source)

    def assertPaymentSource(
        self,
        order_number,
        source_name,
        reference="",
        allocated=D("0.00"),
        debited=D("0.00"),
        refunded=D("0.00"),
    ):
        order = Order.objects.get(number=order_number)
        source = order.sources.get(source_type__name=source_name, reference=reference)
        self.assertEqual(source.amount_allocated, allocated)
        self.assertEqual(source.amount_debited, debited)
        self.assertEqual(source.amount_refunded, refunded)

    def _do_payment_step_form_post(self, required_action, extra=None):
        method = required_action["method"].lower()
        url = required_action["url"]

        fields = required_action["fields"]
        fields = {field["key"]: field["value"] for field in fields}
        fields.update(extra or {})

        resp = getattr(self.client, method)(url, fields)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        return resp

    def _prepare_basket(self):
        basket_id = self._get_basket_id()
        product = self._create_product()
        resp = self._add_to_basket(product.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        return basket_id

    def _get_basket_id(self):
        resp = self._get_basket()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        return resp.data["id"]

    def _create_product(self, price=D("10.00")):
        product = factories.create_product(title="My Product", product_class="My Product Class")
        record = factories.create_stockrecord(currency="USD", product=product, num_in_stock=10, price=price)
        factories.create_purchase_info(record)
        return product

    def _get_basket(self):
        url = reverse("api-basket")
        return self.client.get(url)

    def _add_to_basket(self, product_id, quantity=1):
        url = reverse("api-basket-add-product")
        data = {
            "url": reverse("product-detail", args=[product_id]),
            "quantity": quantity,
        }
        return self.client.post(url, data)

    def _get_checkout_data(self, basket_id):
        data = {
            "guest_email": "anonymous_joe@example.com",
            "basket": reverse("basket-detail", args=[basket_id]),
            "shipping_address": {
                "first_name": "Joe",
                "last_name": "Schmoe",
                "line1": "234 5th Ave",
                "line4": "Manhattan",
                "postcode": "10001",
                "state": "NY",
                "country": reverse("country-detail", args=["US"]),
                "phone_number": "+1 (717) 467-1111",
            },
            "billing_address": {
                "first_name": "Joe",
                "last_name": "Schmoe",
                "line1": "234 5th Ave",
                "line4": "Manhattan",
                "postcode": "10001",
                "state": "NY",
                "country": reverse("country-detail", args=["US"]),
                "phone_number": "+1 (717) 467-1111",
            },
            "payment": {"cash": {"enabled": False}},
        }
        return data

    def _checkout(self, data):
        url = reverse("api-checkout")
        return self.client.post(url, data, format="json")

    def _complete_deferred_payment(self, data):
        url = reverse("api-complete-deferred-payment")
        return self.client.post(url, data, format="json")

    def _do_client_side_payment_complete(self, required_action, extra=None):
        data = dict(required_action["data"])
        data.update(extra or {})
        url = reverse("clientside-complete")
        resp = self.client.post(url, data)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        return resp

    def _add_voucher(self, voucher):
        url = reverse("api-basket-add-voucher")
        self.client.post(url, data={"vouchercode": voucher.code}, format="json")

    def test_client_side_payment_happy_path(self):
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "client-side-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch payment states — should be Pending with client-side-payment action
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"client-side-card"},
        )
        cs_state = states_resp.data["payment_method_states"]["client-side-card"]
        self.assertEqual(cs_state["status"], "Pending")
        self.assertEqual(cs_state["amount"], "10.00")
        self.assertEqual(cs_state["required_action"]["type"], "client-side-payment")
        self.assertEqual(cs_state["required_action"]["payment_processor"], "sandbox-processor")

        # Complete the payment via the client-side callback endpoint
        required_action = cs_state["required_action"]
        complete_resp = self._do_client_side_payment_complete(
            required_action,
            extra={"result_token": "tok_success_abc123"},
        )
        self.assertEqual(complete_resp.data["status"], "Success")

        # Verify final state is Consumed / Authorized
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        cs_state = states_resp.data["payment_method_states"]["client-side-card"]
        self.assertEqual(cs_state["status"], "Consumed")
        self.assertEqual(cs_state["amount"], "10.00")
        self.assertIsNone(cs_state["required_action"])
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Client-Side Card",
                    "reference": "tok_success_abc123",
                    "allocated": D("10.00"),
                },
            ],
        )

    def test_client_side_payment_declined(self):
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "client-side-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Fetch the pending state
        states_resp = self.client.get(order_resp.data["payment_url"])
        cs_state = states_resp.data["payment_method_states"]["client-side-card"]
        self.assertEqual(cs_state["status"], "Pending")

        # Decline via the callback endpoint
        required_action = cs_state["required_action"]
        decline_resp = self._do_client_side_payment_complete(
            required_action,
            extra={"deny": True},
        )
        self.assertEqual(decline_resp.data["status"], "Declined")

        # Verify order is Payment Declined
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Payment Declined")
        cs_state = states_resp.data["payment_method_states"]["client-side-card"]
        self.assertEqual(cs_state["status"], "Declined")
        self.assertEqual(cs_state["amount"], "10.00")
        self.assertIsNone(cs_state["required_action"])

    def test_split_payment_client_side_plus_cash(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {"enabled": True, "pay_balance": False, "amount": "2.00"},
            "client-side-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Verify mixed states: Cash Complete, client-side-card Pending
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")
        self.assertEqual(
            states_resp.data["payment_method_states"].keys(),
            {"cash", "client-side-card"},
        )
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Complete")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["amount"], "2.00")
        cs_state = states_resp.data["payment_method_states"]["client-side-card"]
        self.assertEqual(cs_state["status"], "Pending")
        self.assertEqual(cs_state["amount"], "8.00")
        self.assertEqual(cs_state["required_action"]["type"], "client-side-payment")

        # Complete the client-side payment
        complete_resp = self._do_client_side_payment_complete(
            cs_state["required_action"],
            extra={"result_token": "tok_split_abc"},
        )
        self.assertEqual(complete_resp.data["status"], "Success")

        # Verify Authorized
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Consumed")
        self.assertEqual(
            states_resp.data["payment_method_states"]["client-side-card"]["status"],
            "Consumed",
        )
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("2.00"),
                    "debited": D("2.00"),
                },
                {
                    "source_name": "Client-Side Card",
                    "reference": "tok_split_abc",
                    "allocated": D("8.00"),
                },
            ],
        )

    def test_split_payment_client_side_plus_form_post(self):
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": False,
                "amount": "5.00",
            },
            "client-side-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Both should be Pending with different action types
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(states_resp.data["order_status"], "Pending")

        cc_state = states_resp.data["payment_method_states"]["credit-card"]
        cs_state = states_resp.data["payment_method_states"]["client-side-card"]
        self.assertEqual(cc_state["status"], "Pending")
        self.assertEqual(cc_state["required_action"]["type"], "form")
        self.assertEqual(cs_state["status"], "Pending")
        self.assertEqual(cs_state["required_action"]["type"], "client-side-payment")
        self.assertEqual(cc_state["amount"], "5.00")
        self.assertEqual(cs_state["amount"], "5.00")

        # Complete the credit-card flow (get-token then authorize)
        get_token_resp = self._do_payment_step_form_post(cc_state["required_action"])
        self.assertEqual(get_token_resp.data["status"], "Success")

        states_resp = self.client.get(order_resp.data["payment_url"])
        cc_state = states_resp.data["payment_method_states"]["credit-card"]
        authorize_resp = self._do_payment_step_form_post(
            cc_state["required_action"],
            extra={"uuid": "cc-uuid-12345"},
        )
        self.assertEqual(authorize_resp.data["status"], "Success")

        # Complete the client-side flow
        states_resp = self.client.get(order_resp.data["payment_url"])
        cs_state = states_resp.data["payment_method_states"]["client-side-card"]
        complete_resp = self._do_client_side_payment_complete(
            cs_state["required_action"],
            extra={"result_token": "tok_mixed_456"},
        )
        self.assertEqual(complete_resp.data["status"], "Success")

        # Verify Authorized
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertPaymentSources(
            order_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "cc-uuid-12345",
                    "allocated": D("5.00"),
                },
                {
                    "source_name": "Client-Side Card",
                    "reference": "tok_mixed_456",
                    "allocated": D("5.00"),
                },
            ],
        )

    def test_client_side_payment_state_not_recycled_across_orders(self):
        # First checkout — creates a Pending client-side-payment state in the session
        basket_id1 = self._prepare_basket()
        data1 = self._get_checkout_data(basket_id1)
        data1["payment"] = {
            "client-side-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp1 = self._checkout(data1)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)
        states_resp1 = self.client.get(order_resp1.data["payment_url"])
        action1 = states_resp1.data["payment_method_states"]["client-side-card"]["required_action"]

        # Second checkout with a *new* basket. The Pending state from the first
        # checkout names the first order, so it must not be recycled — the token
        # it carries would send the payment to the wrong order.
        basket_id2 = self._prepare_basket()
        data2 = self._get_checkout_data(basket_id2)
        data2["payment"] = {
            "client-side-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        with self.assertLogs("oscarapicheckout.utils", level="WARNING") as logs:
            order_resp2 = self._checkout(data2)
        self.assertEqual(order_resp2.status_code, status.HTTP_200_OK)
        self.assertNotEqual(order_resp2.data["number"], order_resp1.data["number"])
        states_resp2 = self.client.get(order_resp2.data["payment_url"])
        action2 = states_resp2.data["payment_method_states"]["client-side-card"]["required_action"]

        self.assertNotEqual(action1, action2)
        self.assertEqual(action2["data"]["reference_number"], order_resp2.data["number"])
        self.assertIn(order_resp1.data["number"], logs.output[0])
        self.assertIn(order_resp2.data["number"], logs.output[0])

    def test_legacy_unstamped_pending_state_not_recycled_across_orders(self):
        # First checkout mints a client-side action naming the first order.
        basket_id1 = self._prepare_basket()
        data1 = self._get_checkout_data(basket_id1)
        data1["payment"] = {
            "client-side-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp1 = self._checkout(data1)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)

        # Rewrite it as a pre-upgrade release would have left it: no order
        # stamp, and no Source, because nothing has been authorized yet.
        session = self.client.session
        stored = session[CHECKOUT_PAYMENT_STEPS]
        state = _session_unpickle(stored["client-side-card"])
        del state.__dict__["order_id"]
        self.assertIsNone(state.order_id)
        stored["client-side-card"] = _session_pickle(state)
        session[CHECKOUT_PAYMENT_STEPS] = stored
        session.save()

        # The un-stamped state still carries the first order's reference, so it
        # must be re-recorded rather than recycled onto the second order.
        basket_id2 = self._prepare_basket()
        data2 = self._get_checkout_data(basket_id2)
        data2["payment"] = {
            "client-side-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp2 = self._checkout(data2)
        self.assertEqual(order_resp2.status_code, status.HTTP_200_OK)
        self.assertNotEqual(order_resp2.data["number"], order_resp1.data["number"])

        states_resp2 = self.client.get(order_resp2.data["payment_url"])
        action2 = states_resp2.data["payment_method_states"]["client-side-card"]["required_action"]
        self.assertEqual(action2["data"]["reference_number"], order_resp2.data["number"])

    def test_late_processor_callback_ignores_the_other_orders_states(self):
        # Two checkouts under one session, each with its own method key, so the
        # second does not overwrite the first order's state.
        basket_id1 = self._prepare_basket()
        data1 = self._get_checkout_data(basket_id1)
        data1["payment"] = {
            "client-side-card-1": {
                "method_type": "client-side-card",
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp1 = self._checkout(data1)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)
        states_resp1 = self.client.get(order_resp1.data["payment_url"])
        action1 = states_resp1.data["payment_method_states"]["client-side-card-1"]["required_action"]

        basket_id2 = self._prepare_basket()
        data2 = self._get_checkout_data(basket_id2)
        data2["payment"] = {
            "client-side-card-2": {
                "method_type": "client-side-card",
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp2 = self._checkout(data2)
        self.assertEqual(order_resp2.status_code, status.HTTP_200_OK)

        # The first order's gateway callback finally lands. It resolves its own
        # order from the payload and never passes through the checkout views,
        # so the session still holds the second order's pending state.
        self._do_client_side_payment_complete(
            action1,
            extra={"result_token": "tok_success_abc123"},
        )

        # The second order's pending state must not hold the first one back.
        order1 = Order.objects.get(number=order_resp1.data["number"])
        self.assertEqual(order1.status, "Authorized")
        order2 = Order.objects.get(number=order_resp2.data["number"])
        self.assertEqual(order2.status, "Pending")

    def test_complete_state_not_recycled_onto_a_different_order(self):
        self.login(is_staff=True)

        # Place an order, part cash and part card, and decline the card.
        basket_id1 = self._prepare_basket()
        data = self._get_checkout_data(basket_id1)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": False,
                "amount": "4.00",
            },
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp1 = self._checkout(data)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)
        states_resp1 = self.client.get(order_resp1.data["payment_url"])
        self._do_payment_step_form_post(
            states_resp1.data["payment_method_states"]["credit-card"]["required_action"],
            extra={"deny": True},
        )
        order1 = Order.objects.get(number=order_resp1.data["number"])
        self.assertEqual(order1.status, "Payment Declined")

        # The session still carries a Complete cash state bound to order1's Source.
        session_states = {k: _session_unpickle(v) for k, v in self.client.session[CHECKOUT_PAYMENT_STEPS].items()}
        self.assertEqual(session_states["cash"].status, "Complete")
        self.assertEqual(session_states["cash"].amount, D("4.00"))

        # Submitting the first basket forces the customer onto a new basket, so
        # the next checkout builds a new order while those states persist.
        Basket.objects.get(id=basket_id1).submit()
        basket_id2 = self._prepare_basket()
        self.assertNotEqual(basket_id2, basket_id1)

        data["basket"] = reverse("basket-detail", args=[basket_id2])
        with self.assertLogs("oscarapicheckout.utils", level="WARNING") as logs:
            order_resp2 = self._checkout(data)
        self.assertEqual(order_resp2.status_code, status.HTTP_200_OK)
        self.assertNotEqual(order_resp2.data["number"], order_resp1.data["number"])

        log_output = "\n".join(logs.output)
        self.assertIn(order_resp1.data["number"], log_output)
        self.assertIn(order_resp2.data["number"], log_output)

        # The second order recorded its own cash payment rather than claiming the first order's.
        self.assertPaymentSource(
            order_resp2.data["number"],
            source_name="Cash",
            allocated=D("4.00"),
            debited=D("4.00"),
        )
        self.assertPaymentSource(
            order_resp1.data["number"],
            source_name="Cash",
            allocated=D("4.00"),
            debited=D("4.00"),
        )

        # Finish the card payment; the order covers its full total.
        states_resp2 = self.client.get(order_resp2.data["payment_url"])
        self.assertEqual(
            states_resp2.data["payment_method_states"]["credit-card"]["amount"],
            "6.00",
        )
        self._do_payment_step_form_post(states_resp2.data["payment_method_states"]["credit-card"]["required_action"])
        states_resp2 = self.client.get(order_resp2.data["payment_url"])
        self._do_payment_step_form_post(
            states_resp2.data["payment_method_states"]["credit-card"]["required_action"],
            extra={"uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f"},
        )
        states_resp2 = self.client.get(order_resp2.data["payment_url"])
        self.assertEqual(states_resp2.data["order_status"], "Authorized")
        self.assertPaymentSources(
            order_resp2.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("4.00"),
                    "debited": D("4.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("6.00"),
                },
            ],
        )

    def test_legacy_unstamped_state_recycled_on_same_order(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card-1": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": False,
                "amount": "3.00",
            },
            "credit-card-2": {
                "method_type": "credit-card",
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        # Authorize the first card, decline the second.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self._do_payment_step_form_post(states_resp.data["payment_method_states"]["credit-card-1"]["required_action"])
        states_resp = self.client.get(order_resp.data["payment_url"])
        self._do_payment_step_form_post(
            states_resp.data["payment_method_states"]["credit-card-1"]["required_action"],
            extra={"uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f"},
        )
        states_resp = self.client.get(order_resp.data["payment_url"])
        self._do_payment_step_form_post(
            states_resp.data["payment_method_states"]["credit-card-2"]["required_action"],
            extra={"deny": True},
        )
        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.status, "Payment Declined")

        # Rewrite the session as a pre-upgrade release would have left it: no
        # order id stamped on the state, only the Source it allocated.
        session = self.client.session
        stored = session[CHECKOUT_PAYMENT_STEPS]
        state = _session_unpickle(stored["credit-card-1"])
        del state.__dict__["order_id"]
        self.assertIsNone(state.order_id)
        stored["credit-card-1"] = _session_pickle(state)
        session[CHECKOUT_PAYMENT_STEPS] = stored
        session.save()

        # Retrying the same basket reuses the same order, so the un-stamped
        # state is still recycled rather than re-authorized.
        retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(retry_resp.data["number"], order_resp.data["number"])

        states_resp = self.client.get(retry_resp.data["payment_url"])
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-1"]["status"],
            "Complete",
        )
        self.assertEqual(
            states_resp.data["payment_method_states"]["credit-card-2"]["status"],
            "Pending",
        )
        self.assertPaymentSources(
            retry_resp.data["number"],
            sources=[
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("3.00"),
                },
            ],
        )

    def test_order_not_authorized_when_recorded_payments_are_short(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # Seed a Complete state, as a stale session from a previous release
        # would carry it: no order stamp and no Source behind it.
        session = self.client.session
        session[CHECKOUT_PAYMENT_STEPS] = {"cash": _session_pickle(Complete(D("10.00")))}
        session.save()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        with self.assertLogs("oscarapicheckout.utils", level="ERROR") as logs:
            order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        log_output = "\n".join(logs.output)
        self.assertIn(order_resp.data["number"], log_output)
        self.assertIn("0.00", log_output)
        self.assertIn("10.00", log_output)

        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.status, "Payment Declined")
        self.assertEqual(order.sources.count(), 0)

        # The client is told about the decline, and the Declined state stops the
        # next attempt from recycling the same phantom payment.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.data["order_status"], "Payment Declined")
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Declined")

        # Basket is thawed, so a retry re-records the payment and succeeds.
        self.assertEqual(Basket.objects.get(id=basket_id).status, "Open")
        retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(retry_resp.data["number"], order_resp.data["number"])
        states_resp = self.client.get(retry_resp.data["payment_url"])
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        self.assertPaymentSource(
            retry_resp.data["number"],
            source_name="Cash",
            allocated=D("10.00"),
            debited=D("10.00"),
        )

    def test_authorization_without_source_allocation_is_short(self):
        order_resp = self._checkout_with_review_authorization()
        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.status, "Payment Declined")

    def test_authorized_amount_calculator_can_count_pending_review(self):
        with mock.patch(
            "oscarapicheckout.utils.settings.ORDER_AUTHORIZED_AMOUNT_CALCULATOR",
            _sum_pending_and_approved_authorizations,
        ):
            order_resp = self._checkout_with_review_authorization()
        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.status, "Authorized")

    def test_only_unbacked_states_declined_when_recorded_payments_are_short(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # A phantom Complete state with no Source behind it, alongside a card
        # payment that really is recorded against this order.
        session = self.client.session
        session[CHECKOUT_PAYMENT_STEPS] = {"cash": _session_pickle(Complete(D("4.00")))}
        session.save()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": False,
                "amount": "4.00",
            },
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        states_resp = self.client.get(order_resp.data["payment_url"])
        self._do_payment_step_form_post(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        states_resp = self.client.get(order_resp.data["payment_url"])
        self._do_payment_step_form_post(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"],
            extra={"uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f"},
        )

        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.status, "Payment Declined")

        # Only the phantom payment is declined. The card kept its authorization,
        # so the retry recycles it instead of taking a second hold.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Declined")
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["status"], "Complete")

        retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(retry_resp.data["number"], order_resp.data["number"])

        states_resp = self.client.get(retry_resp.data["payment_url"])
        self.assertEqual(states_resp.data["order_status"], "Authorized")
        order.refresh_from_db()
        self.assertEqual(order.sources.filter(source_type__name="Credit Card").count(), 1)
        self.assertPaymentSources(
            retry_resp.data["number"],
            sources=[
                {
                    "source_name": "Cash",
                    "reference": "",
                    "allocated": D("4.00"),
                    "debited": D("4.00"),
                },
                {
                    "source_name": "Credit Card",
                    "reference": "5b728222-92d1-43c3-95a1-dfb5d623519f",
                    "allocated": D("6.00"),
                },
            ],
        )

    def test_state_with_unallocated_source_is_not_counted_as_backed(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": False,
                "amount": "4.00",
            },
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            },
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        states_resp = self.client.get(order_resp.data["payment_url"])
        self._do_payment_step_form_post(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        states_resp = self.client.get(order_resp.data["payment_url"])
        with mock.patch.object(
            CreditCard,
            "record_successful_authorization",
            _record_review_authorization,
        ):
            self._do_payment_step_form_post(
                states_resp.data["payment_method_states"]["credit-card"]["required_action"],
                extra={"uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f"},
            )

        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.status, "Payment Declined")

        # get_source() writes the card's Source before any money moves, so the
        # row exists while nothing is allocated against it. Attribution follows
        # the allocation, not the row: only the card is declined, and the cash
        # payment that really did allocate stays recyclable.
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.data["payment_method_states"]["cash"]["status"], "Complete")
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["status"], "Declined")

    def test_backed_states_declined_when_recorded_payments_are_short(self):
        basket_id = self._prepare_basket()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        states_resp = self.client.get(order_resp.data["payment_url"])
        self._do_payment_step_form_post(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        states_resp = self.client.get(order_resp.data["payment_url"])
        with (
            mock.patch.object(
                CreditCard,
                "record_successful_authorization",
                _record_short_authorization,
            ),
            self.assertLogs("oscarapicheckout.utils", level="ERROR") as logs,
        ):
            self._do_payment_step_form_post(
                states_resp.data["payment_method_states"]["credit-card"]["required_action"],
                extra={"uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f"},
            )

        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.status, "Payment Declined")

        # The card did allocate, so there is no unbacked method to pin the
        # shortfall on. The backed state is declined anyway rather than leaving
        # the order authorized for a penny, or stuck with nothing to retry.
        self.assertIn("Methods with nothing allocated: []", "\n".join(logs.output))
        self.assertPaymentSource(
            order_resp.data["number"],
            source_name="Credit Card",
            reference="5b728222-92d1-43c3-95a1-dfb5d623519f",
            allocated=D("0.01"),
        )
        states_resp = self.client.get(order_resp.data["payment_url"])
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["status"], "Declined")
        self.assertEqual(Basket.objects.get(id=basket_id).status, "Open")

    def test_basket_and_order_recovered_when_authorized_amount_calculator_raises(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }

        def explode(order):
            raise RuntimeError("boom")

        # The guard runs while the states are stored, after payment has been
        # taken, so a broken calculator must not strand the basket either.
        with (
            mock.patch("oscarapicheckout.utils.settings.ORDER_AUTHORIZED_AMOUNT_CALCULATOR", explode),
            self.assertRaises(RuntimeError),
        ):
            self._checkout(data)

        order = Order.objects.get()
        self.assertEqual(order.status, "Payment Declined")
        self.assertEqual(Basket.objects.get(id=basket_id).status, "Open")
        self.assertEqual(self._get_basket().data["id"], basket_id)

    def _checkout_with_review_authorization(self):
        """Run a card checkout whose authorization is held for fraud review."""
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)

        states_resp = self.client.get(order_resp.data["payment_url"])
        self._do_payment_step_form_post(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        states_resp = self.client.get(order_resp.data["payment_url"])
        with mock.patch.object(
            CreditCard,
            "record_successful_authorization",
            _record_review_authorization,
        ):
            self._do_payment_step_form_post(
                states_resp.data["payment_method_states"]["credit-card"]["required_action"],
                extra={"uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f"},
            )
        return order_resp

    def test_basket_and_order_recovered_when_recording_payment_raises(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()

        # An unrelated state, to prove the recovery leaves the session alone.
        session = self.client.session
        session[CHECKOUT_PAYMENT_STEPS] = {"pay-later": _session_pickle(Deferred(D("5.00")))}
        session.save()

        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "cash": {
                "enabled": True,
                "pay_balance": True,
            }
        }

        with (
            capture_signal(order_payment_declined) as received,
            mock.patch.object(Cash, "_record_payment", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            self._checkout(data)

        order = Order.objects.get()
        self.assertEqual(order.status, "Payment Declined")

        # Basket is usable again, both in the database and in the session.
        self.assertEqual(Basket.objects.get(id=basket_id).status, "Open")
        self.assertEqual(self._get_basket().data["id"], basket_id)

        # Session states are exactly as they were before the failed request.
        session_states = {k: _session_unpickle(v) for k, v in self.client.session[CHECKOUT_PAYMENT_STEPS].items()}
        self.assertEqual(session_states.keys(), {"pay-later"})
        self.assertEqual(session_states["pay-later"].amount, D("5.00"))

        # Receivers can tell this decline apart from a processor decline.
        self.assertEqual(len(received), 1)
        self.assertIs(received[0]["internal_error"], True)

    def test_processor_decline_is_not_flagged_as_internal_error(self):
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        states_resp = self.client.get(order_resp.data["payment_url"])

        with capture_signal(order_payment_declined) as received:
            self._do_payment_step_form_post(
                states_resp.data["payment_method_states"]["credit-card"]["required_action"],
                extra={"deny": True},
            )

        self.assertEqual(len(received), 1)
        self.assertIs(received[0]["internal_error"], False)

    def test_deferred_payment_order_recovered_when_recording_payment_raises(self):
        self.login(is_staff=True)
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "pay-later": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.status, "Pending")

        with (
            mock.patch.object(Cash, "_record_payment", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            self._complete_deferred_payment(
                {
                    "order": OrderTokenField.get_order_token(order),
                    "payment": {
                        "cash": {
                            "enabled": True,
                            "pay_balance": True,
                        }
                    },
                }
            )

        order.refresh_from_db()
        self.assertEqual(order.status, "Payment Declined")
        self.assertEqual(Basket.objects.get(id=basket_id).status, "Open")

    def test_capped_voucher_offer_reverted_on_decline_and_reapplied_on_retry(self):
        self.login(is_staff=False)
        basket_id = self._prepare_basket()
        voucher = factories.create_voucher(usage=Voucher.SINGLE_USE)
        offer = voucher.offers.first()
        offer.max_discount = D("2.00")
        offer.max_global_applications = 1
        offer.save()
        self._add_voucher(voucher)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {
            "credit-card": {
                "enabled": True,
                "pay_balance": True,
            }
        }
        # Attempt 1: discount applies ($10 - $2 = $8), offer hits caps
        order_resp1 = self._checkout(data)
        self.assertEqual(order_resp1.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=order_resp1.data["number"])
        self.assertEqual(order.total_incl_tax, D("8.00"))
        self.assertEqual(order.discounts.count(), 1)
        offer.refresh_from_db()
        voucher.refresh_from_db()
        self.assertEqual(offer.total_discount, D("2.00"))
        self.assertEqual(offer.num_applications, 1)
        self.assertEqual(offer.num_orders, 1)
        self.assertEqual(offer.status, ConditionalOffer.CONSUMED)
        self.assertEqual(voucher.total_discount, D("2.00"))
        self.assertEqual(voucher.num_orders, 1)
        # Decline payment
        states_resp = self.client.get(order_resp1.data["payment_url"])
        required_action = states_resp.data["payment_method_states"]["credit-card"]["required_action"]
        required_action["fields"].append({"key": "deny", "value": True})
        self._do_payment_step_form_post(required_action)
        # Counters and offer status must be reverted synchronously on decline
        order.refresh_from_db()
        offer.refresh_from_db()
        voucher.refresh_from_db()
        self.assertEqual(order.status, "Payment Declined")
        self.assertEqual(order.discounts.count(), 0)
        self.assertEqual(order.voucherapplication_set.count(), 0)
        self.assertEqual(offer.total_discount, D("0.00"))
        self.assertEqual(offer.num_applications, 0)
        self.assertEqual(offer.num_orders, 0)
        self.assertEqual(offer.status, ConditionalOffer.OPEN)
        self.assertEqual(voucher.total_discount, D("0.00"))
        self.assertEqual(voucher.num_orders, 0)
        # Attempt 2: immediate retry must keep the $2 discount and charge $8, not $10
        order_resp2 = self._checkout(data)
        self.assertEqual(order_resp2.status_code, status.HTTP_200_OK)
        self.assertEqual(order_resp2.data["number"], order.number)
        states_resp = self.client.get(order_resp2.data["payment_url"])
        self.assertEqual(states_resp.data["payment_method_states"]["credit-card"]["amount"], "8.00")
        self._do_payment_step_form_post(states_resp.data["payment_method_states"]["credit-card"]["required_action"])
        states_resp = self.client.get(order_resp2.data["payment_url"])
        self._do_payment_step_form_post(
            states_resp.data["payment_method_states"]["credit-card"]["required_action"],
            extra={"uuid": "5b728222-92d1-43c3-95a1-dfb5d623519f"},
        )
        order.refresh_from_db()
        offer.refresh_from_db()
        voucher.refresh_from_db()
        self.assertEqual(order.status, "Authorized")
        self.assertEqual(order.total_incl_tax, D("8.00"))
        self.assertEqual(order.discounts.count(), 1)
        self.assertEqual(order.voucherapplication_set.count(), 1)
        self.assertEqual(offer.total_discount, D("2.00"))
        self.assertEqual(offer.num_applications, 1)
        self.assertEqual(offer.num_orders, 1)
        self.assertEqual(voucher.total_discount, D("2.00"))
        self.assertEqual(voucher.num_orders, 1)

    def test_capped_site_offer_reverted_on_decline_and_reapplied_on_retry(self):
        self.login(is_staff=False)
        offer = factories.create_offer()
        offer.max_discount = D("2.00")
        offer.max_global_applications = 1
        offer.save()
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        first_resp = self._checkout(data)
        self.assertEqual(first_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=first_resp.data["number"])
        self.assertEqual(order.total_incl_tax, D("8.00"))
        offer.refresh_from_db()
        self.assertEqual(offer.status, ConditionalOffer.CONSUMED)
        self.assertEqual(offer.total_discount, D("2.00"))
        _set_order_payment_declined(order, first_resp.wsgi_request)
        offer.refresh_from_db()
        self.assertEqual(offer.status, ConditionalOffer.OPEN)
        self.assertEqual(offer.total_discount, D("0.00"))
        self.assertEqual(offer.num_applications, 0)
        self.assertEqual(offer.num_orders, 0)
        retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.total_incl_tax, D("8.00"))
        self.assertEqual(order.discounts.count(), 1)

    def test_suspended_offer_stays_suspended_after_payment_decline(self):
        self.login(is_staff=False)
        offer = factories.create_offer()
        offer.max_discount = D("2.00")
        offer.save()
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=order_resp.data["number"])
        offer.refresh_from_db()
        offer.suspend()
        _set_order_payment_declined(order, order_resp.wsgi_request)
        offer.refresh_from_db()
        self.assertEqual(offer.status, ConditionalOffer.SUSPENDED)
        self.assertEqual(offer.total_discount, D("0.00"))
        self.assertEqual(offer.num_applications, 0)
        self.assertEqual(offer.num_orders, 0)

    def test_unapplied_voucher_not_burned_on_place_order_or_retry(self):
        user = self.login(is_staff=False)
        basket_id = self._prepare_basket()
        voucher = factories.create_voucher(usage=Voucher.SINGLE_USE)
        offer = voucher.offers.first()
        # Require 5 items so the offer condition is not satisfied by our 1-item basket
        offer.condition.value = 5
        offer.condition.save()
        # Attach voucher directly to the basket (as happens when a basket is edited
        # or an offer cap is exhausted between voucher entry and checkout).
        basket = Basket.objects.get(pk=basket_id)
        basket.vouchers.add(voucher)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        # Initial checkout (OrderCreatorMixin.place_order) must not burn the voucher
        first_resp = self._checkout(data)
        self.assertEqual(first_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=first_resp.data["number"])
        self.assertEqual(order.total_incl_tax, D("10.00"))
        self.assertEqual(order.discounts.count(), 0)
        self.assertEqual(order.voucherapplication_set.count(), 0)
        voucher.refresh_from_db()
        self.assertEqual(voucher.num_orders, 0)
        self.assertEqual(voucher.total_discount, D("0.00"))
        self.assertTrue(voucher.is_available_to_user(user)[0])
        # Decline and retry (OrderUpdater.update_order) must also not burn the voucher
        _set_order_payment_declined(order, first_resp.wsgi_request)
        retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.discounts.count(), 0)
        self.assertEqual(order.voucherapplication_set.count(), 0)
        voucher.refresh_from_db()
        self.assertEqual(voucher.num_orders, 0)
        self.assertEqual(voucher.total_discount, D("0.00"))
        self.assertTrue(voucher.is_available_to_user(user)[0])

    def test_voucher_decline_reverts_totals_via_update_without_calling_save(self):
        self.login(is_staff=False)
        basket_id = self._prepare_basket()
        voucher = factories.create_voucher()
        self._add_voucher(voucher)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=order_resp.data["number"])
        voucher.refresh_from_db()
        self.assertEqual(voucher.num_orders, 1)
        self.assertEqual(voucher.total_discount, D("2.00"))
        with mock.patch.object(Voucher, "save", side_effect=AssertionError("Voucher.save() should not be called")):
            _set_order_payment_declined(order, order_resp.wsgi_request)
        voucher.refresh_from_db()
        self.assertEqual(voucher.num_orders, 0)
        self.assertEqual(voucher.total_discount, D("0.00"))

    def test_voucher_decline_reverts_parent_counters_without_double_decrement(self):
        user = self.login(is_staff=False)
        parent_voucher = factories.VoucherFactory(name="Parent", code="PARENTCODE")
        child_voucher = factories.create_voucher(name="Child", code="CHILDCODE")
        parent_voucher.num_orders = 2
        parent_voucher.total_discount = D("5.00")
        parent_voucher.save()
        basket_id = self._prepare_basket()
        self._add_voucher(child_voucher)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=order_resp.data["number"])
        # Simulate a parent/child voucher where both parent and child
        # have a VoucherApplication on the order, while only the child has an OrderDiscount.
        VoucherApplication.objects.create(voucher=parent_voucher, order=order, user=user)
        with mock.patch.object(
            Voucher,
            "parent_id",
            new=property(lambda v: parent_voucher.pk if v.pk == child_voucher.pk else None),
            create=True,
        ):
            _set_order_payment_declined(order, order_resp.wsgi_request)
        parent_voucher.refresh_from_db()
        child_voucher.refresh_from_db()
        # Parent num_orders decremented once (2 -> 1), not twice; parent total_discount is left untouched
        self.assertEqual(parent_voucher.num_orders, 1)
        self.assertEqual(parent_voucher.total_discount, D("5.00"))
        self.assertEqual(child_voucher.num_orders, 0)
        self.assertEqual(child_voucher.total_discount, D("0.00"))

    def test_voucher_decline_reverts_parent_counters_when_only_child_has_application(self):
        self.login(is_staff=False)
        parent_voucher = factories.VoucherFactory(name="Parent Only", code="PARENTONLY")
        child_voucher = factories.create_voucher(name="Child Only", code="CHILDONLY")
        parent_voucher.num_orders = 2
        parent_voucher.total_discount = D("5.00")
        parent_voucher.save()
        basket_id = self._prepare_basket()
        self._add_voucher(child_voucher)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=order_resp.data["number"])
        with mock.patch.object(
            Voucher,
            "parent_id",
            new=property(lambda v: parent_voucher.pk if v.pk == child_voucher.pk else None),
            create=True,
        ):
            _set_order_payment_declined(order, order_resp.wsgi_request)
        parent_voucher.refresh_from_db()
        child_voucher.refresh_from_db()
        # Only child had a VoucherApplication, so parent num_orders is decremented once; parent total_discount is untouched
        self.assertEqual(parent_voucher.num_orders, 1)
        self.assertEqual(parent_voucher.total_discount, D("5.00"))
        self.assertEqual(child_voucher.num_orders, 0)
        self.assertEqual(child_voucher.total_discount, D("0.00"))

    def test_duplicate_decline_with_stale_order_does_not_double_revert_or_duplicate_status_change(self):
        self.login(is_staff=False)
        voucher = factories.create_voucher(usage=Voucher.MULTI_USE)
        offer = voucher.offers.first()
        # Seed prior usage from an earlier order so a double-decrement would be detectable
        offer.num_applications = 1
        offer.num_orders = 1
        offer.total_discount = D("2.00")
        offer.save()
        voucher.num_orders = 1
        voucher.total_discount = D("2.00")
        voucher.save()
        basket_id = self._prepare_basket()
        self._add_voucher(voucher)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        # Two in-memory handles both showing Pending (as two concurrent requests would hold)
        order_handle_1 = Order.objects.get(number=order_resp.data["number"])
        order_handle_2 = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order_handle_1.status, "Pending")
        self.assertEqual(order_handle_2.status, "Pending")
        _set_order_payment_declined(order_handle_1, order_resp.wsgi_request)
        _set_order_payment_declined(order_handle_2, order_resp.wsgi_request)
        offer.refresh_from_db()
        voucher.refresh_from_db()
        self.assertEqual(order_handle_2.status, "Payment Declined")
        self.assertEqual(order_handle_1.status_changes.count(), 1)
        self.assertEqual(offer.num_applications, 1)
        self.assertEqual(offer.num_orders, 1)
        self.assertEqual(offer.total_discount, D("2.00"))
        self.assertEqual(voucher.num_orders, 1)
        self.assertEqual(voucher.total_discount, D("2.00"))

    def test_checkout_decline_and_retry_share_voucher_and_offer_pk_lock_order(self):
        self.login(is_staff=False)
        all_products = Range.objects.create(name="Lock order range", includes_all_products=True)
        # Create two site offers and two voucher offers whose priority (and voucher
        # -date_created) order is the reverse of their ascending primary-key order.
        site_offer_1 = ConditionalOffer.objects.create(
            name="Lock site offer 1",
            offer_type=ConditionalOffer.SITE,
            exclusive=False,
            priority=0,
            condition=Condition.objects.create(range=all_products, type=Condition.COUNT, value=1),
            benefit=Benefit.objects.create(range=all_products, type=Benefit.FIXED, value=D("1.00")),
        )
        site_offer_2 = ConditionalOffer.objects.create(
            name="Lock site offer 2",
            offer_type=ConditionalOffer.SITE,
            exclusive=False,
            priority=20,
            condition=Condition.objects.create(range=all_products, type=Condition.COUNT, value=1),
            benefit=Benefit.objects.create(range=all_products, type=Benefit.FIXED, value=D("1.00")),
        )
        voucher_offer_1 = ConditionalOffer.objects.create(
            name="Lock voucher offer 1",
            offer_type=ConditionalOffer.VOUCHER,
            exclusive=False,
            priority=0,
            condition=Condition.objects.create(range=all_products, type=Condition.COUNT, value=1),
            benefit=Benefit.objects.create(range=all_products, type=Benefit.FIXED, value=D("1.00")),
        )
        voucher_offer_2 = ConditionalOffer.objects.create(
            name="Lock voucher offer 2",
            offer_type=ConditionalOffer.VOUCHER,
            exclusive=False,
            priority=10,
            condition=Condition.objects.create(range=all_products, type=Condition.COUNT, value=1),
            benefit=Benefit.objects.create(range=all_products, type=Benefit.FIXED, value=D("1.00")),
        )
        voucher_1 = factories.VoucherFactory(name="Lock Voucher 1", code="LOCKV1", usage=Voucher.MULTI_USE)
        voucher_1.offers.add(voucher_offer_1)
        voucher_2 = factories.VoucherFactory(name="Lock Voucher 2", code="LOCKV2", usage=Voucher.MULTI_USE)
        voucher_2.offers.add(voucher_offer_2)
        self.assertLess(voucher_1.pk, voucher_2.pk)
        self.assertLess(site_offer_1.pk, site_offer_2.pk)
        basket_id = self._prepare_basket()
        self._add_voucher(voucher_1)
        self._add_voucher(voucher_2)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        voucher_table = f'"{Voucher._meta.db_table}"'
        offer_table = f'"{ConditionalOffer._meta.db_table}"'
        order_table = f'"{Order._meta.db_table}"'

        def _find_pk_for_update(sql_list, table):
            return [i for i, sql in enumerate(sql_list) if f"FROM {table}" in sql and f'ORDER BY {table}."id" ASC' in sql and "FOR UPDATE" in sql]

        # 1. Checkout: Voucher (pk ASC) -> ConditionalOffer (pk ASC) -> ConditionalOffer UPDATE
        with CaptureQueriesContext(connection) as checkout_queries:
            order_resp = self._checkout(data)
        self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=order_resp.data["number"])
        self.assertEqual(order.discounts.count(), 4)
        checkout_sql = [q["sql"] for q in checkout_queries]
        v_locks = _find_pk_for_update(checkout_sql, voucher_table)
        o_locks = _find_pk_for_update(checkout_sql, offer_table)
        o_updates = [i for i, sql in enumerate(checkout_sql) if f"UPDATE {offer_table}" in sql]
        self.assertTrue(v_locks, f"Expected Voucher pk-ordered FOR UPDATE on checkout: {checkout_sql}")
        self.assertTrue(o_locks, f"Expected ConditionalOffer pk-ordered FOR UPDATE on checkout: {checkout_sql}")
        self.assertTrue(o_updates)
        self.assertLess(v_locks[0], o_locks[0])
        self.assertLess(o_locks[0], o_updates[0])
        # 2. Decline: Order lock -> Voucher (pk ASC) -> ConditionalOffer UPDATEs in ascending offer_id order
        with CaptureQueriesContext(connection) as decline_queries:
            _set_order_payment_declined(order, order_resp.wsgi_request)
        decline_sql = [q["sql"] for q in decline_queries]
        d_order_locks = [i for i, sql in enumerate(decline_sql) if f"FROM {order_table}" in sql and "FOR UPDATE" in sql]
        d_v_locks = _find_pk_for_update(decline_sql, voucher_table)
        d_o_updates = [i for i, sql in enumerate(decline_sql) if f"UPDATE {offer_table}" in sql and 'SET "num_applications"' in sql]
        self.assertTrue(d_order_locks)
        self.assertTrue(d_v_locks, f"Expected Voucher pk-ordered FOR UPDATE on decline: {decline_sql}")
        self.assertEqual(len(d_o_updates), 4)
        self.assertLess(d_order_locks[0], d_v_locks[0])
        self.assertLess(d_v_locks[0], d_o_updates[0])
        expected_offer_pks = sorted([site_offer_1.pk, site_offer_2.pk, voucher_offer_1.pk, voucher_offer_2.pk])
        for update_idx, expected_pk in zip(d_o_updates, expected_offer_pks, strict=True):
            self.assertIn(f"= {expected_pk}", decline_sql[update_idx])
        # 3. Retry: Order lock -> Voucher (pk ASC) -> ConditionalOffer (pk ASC) -> ConditionalOffer UPDATE
        with CaptureQueriesContext(connection) as retry_queries:
            retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        retry_sql = [q["sql"] for q in retry_queries]
        r_order_locks = [i for i, sql in enumerate(retry_sql) if f"FROM {order_table}" in sql and "FOR UPDATE" in sql]
        r_v_locks = _find_pk_for_update(retry_sql, voucher_table)
        r_o_locks = _find_pk_for_update(retry_sql, offer_table)
        r_o_updates = [i for i, sql in enumerate(retry_sql) if f"UPDATE {offer_table}" in sql]
        self.assertTrue(r_order_locks)
        self.assertTrue(r_v_locks, f"Expected Voucher pk-ordered FOR UPDATE on retry: {retry_sql}")
        self.assertTrue(r_o_locks, f"Expected ConditionalOffer pk-ordered FOR UPDATE on retry: {retry_sql}")
        self.assertTrue(r_o_updates)
        self.assertLess(r_order_locks[0], r_v_locks[0])
        self.assertLess(r_v_locks[0], r_o_locks[0])
        self.assertLess(r_o_locks[0], r_o_updates[0])

    def test_checkout_and_decline_lock_parent_voucher_in_pk_order(self):
        self.login(is_staff=False)
        parent_voucher = factories.VoucherFactory(name="Lock Parent", code="LOCKPARENT")
        child_voucher = factories.create_voucher(name="Lock Child", code="LOCKCHILD")
        self.assertLess(parent_voucher.pk, child_voucher.pk)
        basket_id = self._prepare_basket()
        self._add_voucher(child_voucher)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        voucher_table = f'"{Voucher._meta.db_table}"'
        offer_table = f'"{ConditionalOffer._meta.db_table}"'
        with mock.patch.object(
            Voucher,
            "parent_id",
            new=property(lambda v: parent_voucher.pk if v.pk == child_voucher.pk else None),
            create=True,
        ):
            with CaptureQueriesContext(connection) as checkout_queries:
                order_resp = self._checkout(data)
            self.assertEqual(order_resp.status_code, status.HTTP_200_OK)
            order = Order.objects.get(number=order_resp.data["number"])
            with CaptureQueriesContext(connection) as decline_queries:
                _set_order_payment_declined(order, order_resp.wsgi_request)
        for label, captured in (("checkout", checkout_queries), ("decline", decline_queries)):
            sql_list = [q["sql"] for q in captured]
            v_lock_queries = [
                (i, sql)
                for i, sql in enumerate(sql_list)
                if f"FROM {voucher_table}" in sql and f'ORDER BY {voucher_table}."id" ASC' in sql and "FOR UPDATE" in sql
            ]
            o_touch_indices = [i for i, sql in enumerate(sql_list) if f"UPDATE {offer_table}" in sql or (f"FROM {offer_table}" in sql and "FOR UPDATE" in sql)]
            self.assertTrue(v_lock_queries, f"Expected Voucher pk-ordered FOR UPDATE on {label}: {sql_list}")
            lock_idx, lock_sql = v_lock_queries[0]
            self.assertIn(str(parent_voucher.pk), lock_sql)
            self.assertIn(str(child_voucher.pk), lock_sql)
            self.assertTrue(o_touch_indices)
            self.assertLess(lock_idx, o_touch_indices[0])

    def test_multi_offer_with_frequency_and_shipping_discount_reverted_on_decline(self):
        self.login(is_staff=False)
        all_products = Range.objects.create(name="All products", includes_all_products=True)
        # Offer 1: applies once per item (frequency == 2 on qty 2), hits max_global_applications=2
        multi_app_offer = ConditionalOffer.objects.create(
            name="Multi-application offer",
            offer_type=ConditionalOffer.SITE,
            exclusive=False,
            max_global_applications=2,
            condition=Condition.objects.create(range=all_products, type=Condition.COUNT, value=1),
            benefit=Benefit.objects.create(
                range=all_products,
                type=Benefit.FIXED,
                value=D("2.00"),
                max_affected_items=1,
            ),
        )
        # Offer 2: second distinct basket offer backed by a voucher
        second_offer = ConditionalOffer.objects.create(
            name="Second basket offer",
            offer_type=ConditionalOffer.VOUCHER,
            exclusive=False,
            max_discount=D("3.00"),
            condition=Condition.objects.create(range=all_products, type=Condition.COUNT, value=1),
            benefit=Benefit.objects.create(range=all_products, type=Benefit.FIXED, value=D("3.00")),
        )
        voucher = factories.VoucherFactory(name="Second offer voucher", code="SECOND3", usage=Voucher.SINGLE_USE)
        voucher.offers.add(second_offer)
        # Offer 3: shipping discount offer ($5 off $8 shipping)
        shipping_offer = ConditionalOffer.objects.create(
            name="Shipping offer",
            offer_type=ConditionalOffer.SITE,
            exclusive=False,
            max_discount=D("5.00"),
            condition=Condition.objects.create(range=all_products, type=Condition.COUNT, value=1),
            benefit=Benefit.objects.create(range=all_products, type=Benefit.SHIPPING_ABSOLUTE, value=D("5.00")),
        )
        basket_id = self._get_basket_id()
        product = self._create_product(price=D("10.00"))
        resp = self._add_to_basket(product.id, quantity=2)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self._add_voucher(voucher)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        paid_shipping = (FixedPrice(charge_excl_tax=D("8.00"), charge_incl_tax=D("8.00")),)
        with mock.patch.object(ShippingRepository, "methods", paid_shipping):
            first_resp = self._checkout(data)
            self.assertEqual(first_resp.status_code, status.HTTP_200_OK)
            order = Order.objects.get(number=first_resp.data["number"])
            # $20 subtotal - $4 (freq=2) - $3 (voucher) + ($8 shipping - $5 shipping offer) = $16.00
            self.assertEqual(order.total_incl_tax, D("16.00"))
            self.assertEqual(order.discounts.count(), 3)
            self.assertEqual(order.discounts.get(offer_id=multi_app_offer.pk).frequency, 2)
            self.assertEqual(order.discounts.get(offer_id=shipping_offer.pk).category, OrderDiscount.SHIPPING)
            multi_app_offer.refresh_from_db()
            second_offer.refresh_from_db()
            shipping_offer.refresh_from_db()
            voucher.refresh_from_db()
            self.assertEqual(multi_app_offer.num_applications, 2)
            self.assertEqual(multi_app_offer.num_orders, 1)
            self.assertEqual(multi_app_offer.total_discount, D("4.00"))
            self.assertEqual(multi_app_offer.status, ConditionalOffer.CONSUMED)
            self.assertEqual(second_offer.num_applications, 1)
            self.assertEqual(second_offer.total_discount, D("3.00"))
            self.assertEqual(second_offer.status, ConditionalOffer.CONSUMED)
            self.assertEqual(shipping_offer.num_applications, 1)
            self.assertEqual(shipping_offer.total_discount, D("5.00"))
            self.assertEqual(shipping_offer.status, ConditionalOffer.CONSUMED)
            self.assertEqual(voucher.num_orders, 1)
            self.assertEqual(voucher.total_discount, D("3.00"))
            _set_order_payment_declined(order, first_resp.wsgi_request)
            multi_app_offer.refresh_from_db()
            second_offer.refresh_from_db()
            shipping_offer.refresh_from_db()
            voucher.refresh_from_db()
            self.assertEqual(order.discounts.count(), 0)
            self.assertEqual(order.voucherapplication_set.count(), 0)
            # num_applications must revert by full frequency (2 -> 0), not just 1
            self.assertEqual(multi_app_offer.num_applications, 0)
            self.assertEqual(multi_app_offer.num_orders, 0)
            self.assertEqual(multi_app_offer.total_discount, D("0.00"))
            self.assertEqual(multi_app_offer.status, ConditionalOffer.OPEN)
            self.assertEqual(second_offer.num_applications, 0)
            self.assertEqual(second_offer.num_orders, 0)
            self.assertEqual(second_offer.total_discount, D("0.00"))
            self.assertEqual(second_offer.status, ConditionalOffer.OPEN)
            self.assertEqual(shipping_offer.num_applications, 0)
            self.assertEqual(shipping_offer.num_orders, 0)
            self.assertEqual(shipping_offer.total_discount, D("0.00"))
            self.assertEqual(shipping_offer.status, ConditionalOffer.OPEN)
            self.assertEqual(voucher.num_orders, 0)
            self.assertEqual(voucher.total_discount, D("0.00"))
            # Immediate retry must re-apply all three offers with the same totals
            retry_resp = self._checkout(data)
            self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
            order.refresh_from_db()
            self.assertEqual(order.total_incl_tax, D("16.00"))
            self.assertEqual(order.discounts.count(), 3)
            self.assertEqual(order.discounts.get(offer_id=multi_app_offer.pk).frequency, 2)
            multi_app_offer.refresh_from_db()
            second_offer.refresh_from_db()
            shipping_offer.refresh_from_db()
            voucher.refresh_from_db()
            self.assertEqual(multi_app_offer.num_applications, 2)
            self.assertEqual(multi_app_offer.total_discount, D("4.00"))
            self.assertEqual(second_offer.num_applications, 1)
            self.assertEqual(second_offer.total_discount, D("3.00"))
            self.assertEqual(shipping_offer.num_applications, 1)
            self.assertEqual(shipping_offer.total_discount, D("5.00"))
            self.assertEqual(voucher.num_orders, 1)
            self.assertEqual(voucher.total_discount, D("3.00"))

    def test_zero_shipping_discount_voucher_not_burned_on_place_order_or_retry(self):
        user = self.login(is_staff=False)
        all_products = Range.objects.create(name="All products shipping", includes_all_products=True)
        shipping_offer = ConditionalOffer.objects.create(
            name="Free shipping voucher offer",
            offer_type=ConditionalOffer.VOUCHER,
            condition=Condition.objects.create(range=all_products, type=Condition.COUNT, value=1),
            benefit=Benefit.objects.create(range=all_products, type=Benefit.SHIPPING_ABSOLUTE, value=D("5.00")),
        )
        voucher = factories.VoucherFactory(name="Zero shipping voucher", code="FREESHIP0", usage=Voucher.SINGLE_USE)
        voucher.offers.add(shipping_offer)
        # Default sandbox shipping method is Free ($0.00), so the shipping voucher yields $0 discount
        basket_id = self._prepare_basket()
        self._add_voucher(voucher)
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        # Initial checkout (OrderCreatorMixin.place_order) must not burn the voucher
        first_resp = self._checkout(data)
        self.assertEqual(first_resp.status_code, status.HTTP_200_OK)
        order = Order.objects.get(number=first_resp.data["number"])
        self.assertEqual(order.total_incl_tax, D("10.00"))
        self.assertEqual(order.discounts.count(), 0)
        self.assertEqual(order.voucherapplication_set.count(), 0)
        voucher.refresh_from_db()
        shipping_offer.refresh_from_db()
        self.assertEqual(voucher.num_orders, 0)
        self.assertEqual(voucher.total_discount, D("0.00"))
        self.assertEqual(shipping_offer.num_applications, 0)
        self.assertEqual(shipping_offer.num_orders, 0)
        self.assertTrue(voucher.is_available_to_user(user)[0])
        # Decline and retry (OrderUpdater.update_order) must also not burn the voucher
        _set_order_payment_declined(order, first_resp.wsgi_request)
        retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.total_incl_tax, D("10.00"))
        self.assertEqual(order.discounts.count(), 0)
        self.assertEqual(order.voucherapplication_set.count(), 0)
        voucher.refresh_from_db()
        shipping_offer.refresh_from_db()
        self.assertEqual(voucher.num_orders, 0)
        self.assertEqual(voucher.total_discount, D("0.00"))
        self.assertEqual(shipping_offer.num_applications, 0)
        self.assertEqual(shipping_offer.num_orders, 0)
        self.assertTrue(voucher.is_available_to_user(user)[0])

    def test_record_order_discounts_refreshes_stale_offer_and_voucher_counters(self):
        user = self.login(is_staff=False)
        voucher = factories.create_voucher(usage=Voucher.MULTI_USE)
        offer = voucher.offers.first()
        offer.max_global_applications = 2
        offer.num_applications = 1
        offer.num_orders = 1
        offer.total_discount = D("2.00")
        offer.save()
        voucher.num_orders = 1
        voucher.total_discount = D("2.00")
        voucher.save()
        basket_id = self._prepare_basket()
        self._add_voucher(voucher)
        basket = Basket.objects.get(pk=basket_id)
        basket.strategy = Default()
        Applicator().apply(basket, user)
        # Simulate a concurrent decline committing its counter reversal after
        # offers were applied to this basket, before place_order locks the rows.
        ConditionalOffer.objects.filter(pk=offer.pk).update(
            num_applications=0,
            num_orders=0,
            total_discount=D("0.00"),
            status=ConditionalOffer.OPEN,
        )
        Voucher.objects.filter(pk=voucher.pk).update(
            num_orders=0,
            total_discount=D("0.00"),
        )
        shipping_method = Free()
        shipping_charge = shipping_method.calculate(basket)
        total = Price(currency=basket.currency, excl_tax=basket.total_excl_tax, incl_tax=basket.total_incl_tax)
        OrderCreator().place_order(
            basket=basket,
            total=total,
            shipping_method=shipping_method,
            shipping_charge=shipping_charge,
            user=user,
        )
        offer.refresh_from_db()
        voucher.refresh_from_db()
        # Counters must reflect the concurrent reversal (0 + 1 = 1), not stale 1 + 1 = 2
        self.assertEqual(offer.num_applications, 1)
        self.assertEqual(offer.num_orders, 1)
        self.assertEqual(offer.total_discount, D("2.00"))
        self.assertEqual(offer.status, ConditionalOffer.OPEN)
        self.assertEqual(voucher.num_orders, 1)
        self.assertEqual(voucher.total_discount, D("2.00"))

    def test_decline_with_stale_order_handle_preserves_retry_updates(self):
        self.login(is_staff=False)
        basket_id = self._prepare_basket()
        data = self._get_checkout_data(basket_id)
        data["payment"] = {"credit-card": {"enabled": True, "pay_balance": True}}
        first_resp = self._checkout(data)
        self.assertEqual(first_resp.status_code, status.HTTP_200_OK)
        order_number = first_resp.data["number"]
        order = Order.objects.get(number=order_number)
        self.assertEqual(order.total_incl_tax, D("10.00"))
        self.assertEqual(order.shipping_address.line1, "234 5th Ave")
        _set_order_payment_declined(order, first_resp.wsgi_request)
        # Hold a stale handle loaded while the order was Payment Declined
        stale_order = Order.objects.get(number=order_number)
        self.assertEqual(stale_order.status, "Payment Declined")
        # Retry the order with a second item and a new shipping address
        product2 = self._create_product(price=D("10.00"))
        add_resp = self._add_to_basket(product2.id)
        self.assertEqual(add_resp.status_code, status.HTTP_200_OK)
        data["shipping_address"]["line1"] = "999 Broadway"
        retry_resp = self._checkout(data)
        self.assertEqual(retry_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(retry_resp.data["number"], order_number)
        # Decline using the stale pre-retry handle; retry's updated fields must survive
        _set_order_payment_declined(stale_order, retry_resp.wsgi_request)
        fresh_order = Order.objects.get(number=order_number)
        self.assertEqual(fresh_order.status, "Payment Declined")
        self.assertEqual(fresh_order.total_incl_tax, D("20.00"))
        self.assertEqual(fresh_order.shipping_address.line1, "999 Broadway")
        self.assertEqual(stale_order.status, "Payment Declined")
        self.assertEqual(stale_order.total_incl_tax, D("20.00"))
