"""Calls that open a blocking dialog on the free edition (api_truth, 'Studio-gated calls')."""

from typing import Any, Optional

FREE_PRODUCT_NAME = "DaVinci Resolve"


def studio_refusal(resolve: Any, what: str) -> Optional[str]:
    """Why `what` is not tried on the free edition, or None.

    There the call fails and opens a dialog, and every later call fails until a person
    closes it. An edition that cannot be read does not stop the call.
    """
    try:
        product = resolve.GetProductName()
    except Exception:
        return None
    if product != FREE_PRODUCT_NAME:
        return None
    return (f"{what} needs DaVinci Resolve Studio. On the free edition the call opens a dialog that "
            "blocks every later call until somebody closes it, so it was not made.")
