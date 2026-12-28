"""Which member a subscription payment may arm, renew or complete.

The subscribe button carries a signature of its first order.
"""

import json

from django.core.signing import BadSignature, Signer
from django.db.models import Q
from paypal.standard.models import ST_PP_COMPLETED

from .models import PayPalPayment

PAYPAL_CUSTOM_MAX_LENGTH = 255


def _signer():
    return Signer(salt="plans_paypal.first_order_id")


def first_order_signature(order_id):
    return _signer().signature(str(order_id))


def subscribe_custom(order):
    """The subscribe button's ``custom``, signed for ``order``.

    PayPal keeps 255 characters. Cutting the JSON would lose the
    signature, so an e-mail that does not fit is left out instead.
    """
    custom = {
        "user_plan_id": order.user.userplan.pk,
        "plan_id": order.plan.pk,
        "pricing_id": order.pricing.pk,
        "first_order_id": order.pk,
        "sig": first_order_signature(order.pk),
    }
    with_email = json.dumps({**custom, "user_email": order.user.email})
    if len(with_email) <= PAYPAL_CUSTOM_MAX_LENGTH:
        return with_email
    return json.dumps(custom)


def _signed_for_its_order(custom_data):
    signature = custom_data.get("sig")
    if not isinstance(signature, str) or not signature.isascii():
        return False
    signer = _signer()
    try:
        signer.unsign(f"{custom_data['first_order_id']}{signer.sep}{signature}")
    except BadSignature:
        return False
    return True


def _paid_for(user_plan, ipn_obj):
    """The subscription completed a payment for the member, or recorded this one pending.

    A pending payment (an eCheck) may still be denied, so it binds only its
    own completion.
    """
    paid = Q(paypal_ipn__payment_status=ST_PP_COMPLETED)
    if ipn_obj.txn_id:
        paid |= Q(paypal_ipn__txn_id=ipn_obj.txn_id)
    return PayPalPayment.objects.filter(
        paid, user_plan=user_plan, paypal_ipn__subscr_id=ipn_obj.subscr_id
    ).exists()


def subscription_payment_is_bound(ipn_obj, custom_data, user_plan):
    """Whether the IPN's subscription may arm, renew or complete ``user_plan``.

    It may when it already paid for the member or armed their renewal
    (subscriptions from before signed buttons renew this way), when the
    first order's own button sent it, or when the member has no renewal
    (no token and no payment provider: some providers renew without a token).
    A subscription admitted by this last rule stays bound to the member.
    """
    recurring = getattr(user_plan, "recurring", None)
    subscr_id = ipn_obj.subscr_id
    if subscr_id and recurring is not None and recurring.token == subscr_id:
        return True
    if subscr_id and _paid_for(user_plan, ipn_obj):
        return True
    if _signed_for_its_order(custom_data):
        return True
    return recurring is None or not (recurring.token or recurring.payment_provider)
