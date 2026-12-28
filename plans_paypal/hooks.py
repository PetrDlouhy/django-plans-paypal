import ast
import json
import logging
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from paypal.standard.ipn.models import PayPalIPN
from paypal.standard.ipn.signals import valid_ipn_received
from paypal.standard.models import ST_PP_COMPLETED, ST_PP_PENDING
from plans import utils as plans_utils
from plans.base.models import AbstractBillingInfo, AbstractRecurringUserPlan
from plans.models import Order

from .binding import subscription_payment_is_bound
from .currency import paypal_currency
from .models import PayPalPayment

logger = logging.getLogger(__name__)


def parse_custom(custom):
    """The subscribe button's ``custom`` field.

    Buttons write JSON, except 0.4.5's, which wrote the Python repr of a
    dict; renewals of those subscriptions still carry it.
    ``ast.literal_eval`` evaluates no code, and within the field's 256
    characters it raises only ValueError, TypeError or SyntaxError.
    """
    try:
        return json.loads(custom)
    except json.JSONDecodeError:
        return ast.literal_eval(custom)


def get_custom_data(ipn_obj):
    if not ipn_obj.custom or not ipn_obj.custom.strip():
        return {"first_order_id": ipn_obj.item_number}
    try:
        custom_data = parse_custom(ipn_obj.custom)
    except (SyntaxError, TypeError, ValueError):
        logger.exception(
            "Can't parse custom data",
            extra={
                "custom_data": ipn_obj.custom,
                "ipn_obj": ipn_obj,
            },
        )
        return {"first_order_id": ipn_obj.item_number}
    if not isinstance(custom_data, dict) or "first_order_id" not in custom_data:
        logger.error(
            "Custom data has no first_order_id",
            extra={
                "custom_data": ipn_obj.custom,
                "ipn_obj": ipn_obj,
            },
        )
        return {"first_order_id": ipn_obj.item_number}
    return custom_data


def get_renewal_tax_and_amount(user, gross):
    """Current tax for the user's billing data, net derived from the fixed gross.

    PayPal charges a fixed gross per subscription, so a tax-rate change
    since the first order has to be applied top-down: the gross stays,
    the net adjusts. Returns None when the current rate cannot be
    determined (no taxation policy, no billing info, VIES failure) -
    the caller then keeps the values copied from the first order.
    """
    if getattr(settings, "PLANS_TAXATION_POLICY", None) is None:
        return None
    if not hasattr(user, "billinginfo"):
        return None
    billing_info = user.billinginfo
    if not billing_info.country:
        return None
    country = billing_info.country.code
    if billing_info.tax_number:
        tax_number = AbstractBillingInfo.get_full_tax_number(
            billing_info.tax_number, country
        )
    else:
        tax_number = None
    tax, request_successful = plans_utils.get_tax_rate(country, tax_number)
    if not request_successful:
        return None
    return tax, Order.net_from_gross(Decimal(str(gross)), tax)


def create_new_order(order, user_plan, ipn_obj):
    """
    Create order for automatic plan renewal (create new order)

    This could also happen if the original order was canceled.
    In that case we want to create new order.

    The subscription renews what its first order bought. The ``plan_id``
    and ``pricing_id`` in ``custom`` say the same for an untouched button,
    but the buyer can edit them.
    """
    # PayPal charged a fixed gross: the order stores it as its total and
    # derives the net from it. The first order's tax froze at subscription
    # start, so recalculate for the current billing data when possible.
    renewal_tax_and_amount = get_renewal_tax_and_amount(
        user_plan.user, ipn_obj.mc_gross
    )
    if renewal_tax_and_amount is not None:
        tax, amount = renewal_tax_and_amount
    else:
        tax, amount = _copied_tax_and_amount(order, user_plan, ipn_obj)

    return Order.objects.create(
        user=user_plan.user,
        plan=order.plan,
        pricing=order.pricing,
        amount=amount,
        tax=tax,
        gross_amount=ipn_obj.mc_gross,
        currency=paypal_currency(order),
    )


def _subscription_expectation(user_plan, ipn_obj):
    """``(tax, amount)`` the armed ``RecurringUserPlan`` expects of this IPN.

    None unless the IPN's subscription armed it: ``set_plan_renewal()``
    stores the ``subscr_id`` as the token. Another subscription's
    expectation (an older PayPal one, a card) says nothing about what
    this subscription may charge.
    """
    recurring = getattr(user_plan, "recurring", None)
    if recurring is None or recurring.amount is None:
        return None
    if str(recurring.token) != str(ipn_obj.subscr_id):
        return None
    return recurring.tax, recurring.amount


def _copied_tax_and_amount(order, user_plan, ipn_obj):
    """Tax and net to copy when the current rate cannot be determined.

    Candidates are the subscription's armed ``RecurringUserPlan``
    expectation (the updatable counterpart of a PayPal-side amount
    change) and the first order's frozen copy, in that order; the first
    whose total equals the charged gross wins. When neither matches, the
    first candidate is returned and the ``gross_amount`` validation on
    ``Order.save()`` rejects the order: an invoice for an amount other
    than the one charged must not be issued silently.
    """
    candidates = []
    expectation = _subscription_expectation(user_plan, ipn_obj)
    if expectation is not None:
        candidates.append(expectation)
    candidates.append((order.tax, order.amount))
    for tax, amount in candidates:
        if Order(amount=amount, tax=tax).total() == ipn_obj.mc_gross:
            return tax, amount
    return candidates[0]


def _check_payment(ipn_obj, order, user_plan):
    """Refuse a subscription payment that the order's button did not ask for.

    The button is a client-side form: the buyer can edit its ``business``,
    ``a3`` and ``currency_code`` before it goes to PayPal. The postback
    only proves that PayPal sent the IPN, not what it charged or to whom.
    """
    # WARNING !
    # Check that the receiver email is the same we previously
    # set on the `business` field. (The user could tamper with
    # that fields on the payment form before it goes to PayPal)
    bussiness_email = settings.PAYPAL_BUSSINESS_EMAIL
    if ipn_obj.test_ipn:
        bussiness_email = settings.PAYPAL_TEST_BUSSINESS_EMAIL
    if ipn_obj.receiver_email != bussiness_email:
        # Not a valid payment
        raise Exception(
            f"Returned email doesn't match: '{ipn_obj.receiver_email}' != '{bussiness_email}'"
        )

    # ALSO: for the same reason, you need to check the amount
    # received, `custom` etc. are all what you expect or what
    # is allowed.
    # The first order's total is frozen at subscription start, so a
    # subscription amount legitimately updated on PayPal's side (e.g.
    # after a VAT change) is validated against the armed
    # RecurringUserPlan expectation as well - that is the updatable
    # counterpart of the PayPal-side change. Editing the historical
    # first order to pass this check is exactly what must not happen.
    expected_totals = [order.total()]
    expectation = _subscription_expectation(user_plan, ipn_obj)
    if expectation is not None:
        tax, amount = expectation
        expected_totals.append(Order(amount=amount, tax=tax).total())
    if ipn_obj.mc_gross not in expected_totals:
        logger.error(
            "Received amount doesn't match",
            extra={
                "expected_totals": expected_totals,
                "ipn_amount": ipn_obj.mc_gross,
                "ipn_obj": ipn_obj,
            },
        )
        raise Exception("Received amount doesn't match")
    # The amount alone proves nothing: the button's currency_code is
    # just as editable, so 9.90 JPY would pass for a 9.90 USD order.
    expected_currency = paypal_currency(order)
    if ipn_obj.mc_currency.upper() != expected_currency:
        logger.error(
            "Received currency doesn't match",
            extra={
                "expected_currency": expected_currency,
                "ipn_currency": ipn_obj.mc_currency,
                "ipn_obj": ipn_obj,
            },
        )
        raise Exception("Received currency doesn't match")


def _subscription_cancelled(ipn_obj):
    """PayPal confirmed a cancel of the IPN's subscription.

    A payment that arrives after it (released from review, or delivered
    late) is credited, but the subscription will not pay again.
    """
    return PayPalIPN.objects.filter(
        txn_type="subscr_cancel", subscr_id=ipn_obj.subscr_id, flag=False
    ).exists()


@transaction.atomic
def receive_ipn(sender, staff_reviewed=False, **kwargs):
    # ``staff_reviewed`` releases a subscription payment that is not bound
    # to its first order (see binding.py); a signal never passes it.
    # Atomic, because the completed branch arms the plan renewal and
    # records the PayPalPayment BEFORE completing the order. Without a
    # transaction, a failure inside complete_order() left those earlier
    # writes committed: an armed RecurringUserPlan, an uncompleted order,
    # and PayPal retrying the IPN forever as a duplicate txn_id.
    ipn_obj = sender

    custom_ipn_data = get_custom_data(ipn_obj)
    first_order_id = custom_ipn_data["first_order_id"]

    logger.debug(
        "PayPal IPN received: txn_type=%s payment_status=%s first_order_id=%s",
        ipn_obj.txn_type,
        ipn_obj.payment_status,
        first_order_id,
    )

    if not (
        ipn_obj.is_subscription_cancellation() or ipn_obj.is_subscription_payment()
    ):
        # Not a subscription
        return None

    # django-paypal verifies a test_ipn against PayPal's sandbox on any
    # deployment. Its own PAYPAL_TEST default (True) must not count here:
    # a live site rarely sets PAYPAL_TEST at all.
    if ipn_obj.test_ipn and not getattr(settings, "PAYPAL_TEST", False):
        logger.error(
            "Sandbox IPN refused: PAYPAL_TEST is not enabled",
            extra={"ipn_obj": ipn_obj},
        )
        raise Exception("Sandbox IPN refused: PAYPAL_TEST is not enabled")

    order = Order.objects.get(pk=first_order_id)
    user_plan = order.user.userplan

    if ipn_obj.is_subscription_cancellation():
        if user_plan and hasattr(user_plan, "recurring"):
            if str(user_plan.recurring.token) == str(ipn_obj.subscr_id):
                user_plan.recurring.delete()
            else:
                logger.error(
                    "Recurring user plan not found by ID, can't cancel subscription",
                    extra={
                        "recurring_token": user_plan.recurring.token,
                        "ipn_token": ipn_obj.subscr_id,
                        "recurring": user_plan.recurring,
                        "ipn_obj": ipn_obj,
                    },
                )
        return None
    if ipn_obj.payment_status not in (ST_PP_PENDING, ST_PP_COMPLETED):
        logger.error(
            "IPN with unknown status",
            extra={
                "ipn_obj": ipn_obj,
                "ipn_status": ipn_obj.payment_status,
            },
        )
        return None
    if not staff_reviewed and not subscription_payment_is_bound(
        ipn_obj, custom_ipn_data, user_plan
    ):
        # Nothing is written. PayPal was paid, so the IPN stays for review.
        logger.error(
            "Subscription %s is not bound to order %s; payment held for review",
            ipn_obj.subscr_id,
            order.pk,
            extra={"ipn_obj": ipn_obj},
        )
        return None
    if ipn_obj.payment_status == ST_PP_PENDING:
        # A pending subscription payment (typically an eCheck clearing) is
        # a payment in flight, not a failure. Dropping it made the attempt
        # invisible -- support would read the subscription as declined and
        # tell the customer to re-subscribe, and PayPal then billed both
        # subscriptions. Record the attempt; the follow-up COMPLETED IPN
        # for the same transaction completes the order as usual.
        _check_payment(ipn_obj, order, user_plan)
        logger.info(
            "Pending subscription payment (e.g. eCheck) recorded for order %s",
            order.pk,
            extra={"ipn_obj": ipn_obj},
        )
        return PayPalPayment.objects.create(
            paypal_ipn=ipn_obj, user_plan=user_plan, order=order
        )
    _check_payment(ipn_obj, order, user_plan)
    # Undertake some action depending upon `ipn_obj`.
    if order.status != Order.STATUS.NEW:
        order = create_new_order(order, user_plan, ipn_obj)
    if not _subscription_cancelled(ipn_obj):
        user_plan.set_plan_renewal(
            order,
            token=ipn_obj.subscr_id,
            payment_provider="paypal-recurring"
            + ("-sandbox" if ipn_obj.test_ipn else ""),
            renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.OTHER,
            token_verified=True,
        )
    paypal_payment = PayPalPayment.objects.create(
        paypal_ipn=ipn_obj, user_plan=user_plan, order=order
    )  # use the new order
    order.complete_order()
    return paypal_payment


valid_ipn_received.connect(receive_ipn)
