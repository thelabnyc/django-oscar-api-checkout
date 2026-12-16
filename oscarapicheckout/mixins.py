from decimal import Decimal
from typing import Any, cast

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from oscar.apps.order.signals import order_placed
from oscar.core.loading import get_class, get_model
from oscar.core.prices import Price

Basket = get_model("basket", "Basket")
ConditionalOffer = get_model("offer", "ConditionalOffer")
Order = get_model("order", "Order")
ShippingAddress = get_model("order", "ShippingAddress")
BillingAddress = get_model("order", "BillingAddress")
Voucher = get_model("voucher", "Voucher")

OrderCreator = get_class("order.utils", "OrderCreator")
ShippingMethod = get_class("shipping.methods", "Base")


def validate_basket_vouchers(
    basket: Basket,
    voucher_user: AbstractBaseUser | AnonymousUser | None,
) -> None:
    """
    Lock all vouchers on ``basket`` (and any parent vouchers via ``parent_id``)
    in ascending primary-key order, then verify each basket voucher is active
    and available to ``voucher_user``.
    """
    basket_vouchers = list(basket.vouchers.order_by("pk"))
    if not basket_vouchers:
        return
    basket_voucher_ids = {voucher.pk for voucher in basket_vouchers}
    lock_ids = set(basket_voucher_ids)
    for voucher in basket_vouchers:
        parent_id = getattr(voucher, "parent_id", None)
        if parent_id is not None:
            lock_ids.add(parent_id)
    for voucher in Voucher._default_manager.filter(pk__in=lock_ids).order_by("pk").select_for_update():
        if voucher.pk not in basket_voucher_ids:
            continue
        available_to_user, msg = voucher.is_available_to_user(user=voucher_user)
        if not voucher.is_active() or not available_to_user:
            raise ValueError(msg)


def record_order_discounts(
    creator: OrderCreator,
    order: Order,
    basket: Basket,
    shipping_method: ShippingMethod,
    user: AbstractBaseUser | AnonymousUser | None,
) -> None:
    """
    Record all applied offer discounts on ``order`` and record voucher usage
    only for vouchers that actually applied.
    """
    offer_ids = {application["offer"].pk for application in basket.offer_applications if application["offer"].pk is not None}
    locked_offers = {offer.pk: offer for offer in ConditionalOffer._default_manager.filter(pk__in=offer_ids).order_by("pk").select_for_update()}
    applied_voucher_ids: set[int] = set()
    for application in basket.offer_applications:
        offer = application["offer"]
        # Trigger any deferred benefits from offers and capture the resulting message
        application["message"] = offer.apply_deferred_benefit(basket, order, application)
        # Record offer application results
        if application["result"].affects_shipping:
            # Skip zero shipping discounts
            shipping_discount = shipping_method.discount(basket)
            if shipping_discount <= Decimal("0.00"):
                continue
            # If a shipping offer, we need to grab the actual discount off
            # the shipping method instance, which should be wrapped in an
            # OfferDiscount instance.
            application["discount"] = shipping_discount
        if (locked_offer := locked_offers.get(offer.pk)) is not None:
            offer.num_applications = locked_offer.num_applications
            offer.total_discount = locked_offer.total_discount
            offer.num_orders = locked_offer.num_orders
            offer.status = locked_offer.status
        voucher = application.get("voucher")
        if voucher is not None:
            voucher.refresh_from_db(fields=["num_orders", "total_discount"])
        creator.create_discount_model(order, application)
        creator.record_discount(application)
        if voucher is not None:
            applied_voucher_ids.add(voucher.pk)

    # Record voucher usage only for vouchers that actually applied to this order
    for voucher in basket.vouchers.order_by("pk"):
        if voucher.pk in applied_voucher_ids:
            creator.record_voucher_usage(order, voucher, user)


class OrderCreatorMixin(OrderCreator):
    """
    Class mixin for oscar.apps.order.utils.OrderCreator. Handles bug that occurs when
    order ownership isn't the same as the user placing the order, but the basket contains
    a voucher which is only available to the user placing the order.
    """

    def place_order(
        self,
        basket: Basket,
        total: Price,
        shipping_method: ShippingMethod,
        shipping_charge: Price,
        user: AbstractBaseUser | AnonymousUser | None = None,
        shipping_address: ShippingAddress | None = None,
        billing_address: BillingAddress | None = None,
        order_number: str | int | None = None,
        status: str | None = None,
        request: HttpRequest | None = None,
        surcharges: list[Any] | None = None,
        **kwargs: Any,
    ) -> Order:
        """
        Placing an order involves creating all the relevant models based on the
        basket and session data.
        """
        # Make sure basket isn't empty
        if basket.is_empty:
            # Translators: User facing error message in checkout
            raise ValueError(_("Empty baskets cannot be submitted"))

        # Allocate an order number
        if not order_number:
            _OrderNumberGenerator = get_class("order.utils", "OrderNumberGenerator")
            generator = _OrderNumberGenerator()
            order_number = generator.order_number(basket)

        # Figure out what status the new order should be
        if not status and hasattr(settings, "OSCAR_INITIAL_ORDER_STATUS"):
            status = settings.OSCAR_INITIAL_ORDER_STATUS

        # Make sure there isn't already an order with this order number
        if Order._default_manager.filter(number=order_number).exists():
            # Translators: User facing error message in checkout
            raise ValueError(_("There is already an order with number %(order_number)s") % {"order_number": order_number})

        # Open a transaction so that order creation is atomic.
        with transaction.atomic():
            # Create the actual order.Order model
            order = cast(
                Order,
                self.create_order_model(
                    user,
                    basket,
                    shipping_address,
                    shipping_method,
                    shipping_charge,
                    billing_address,
                    total,
                    order_number,
                    status,
                    request=request,
                    **kwargs,
                ),
            )

            # Make sure all the vouchers in the order are active and can actually be used by the order placing user.
            voucher_user = request.user if request and request.user else user
            validate_basket_vouchers(basket, voucher_user)

            # Record any discounts and voucher usage associated with this order
            record_order_discounts(self, order, basket, shipping_method, user)

            # Create order lines last so that create_line_discount_models can
            # link each OrderLine to the OrderDiscount records created above.
            for line in basket.all_lines():
                self.create_line_models(order, line)
                self.update_stock_records(line)

        # Send signal for analytics to pick up
        order_placed.send(sender=self, order=order, user=user)

        # Done! Return the order.Order model
        return order
