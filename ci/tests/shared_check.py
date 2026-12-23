"""The one product authorization check that jobs read from ``plan``, spelled out again for the tests.

``plan`` computes ``product_work_authorized`` once. ``expand`` restores its three terms, so a test
about a job's gates keeps checking all of them. test_shared_check.py pins the definition.
"""
AUTHORIZED = "needs.plan.outputs.product_work_authorized == 'true'"
NOT_ACCEPTANCE_ONLY = "!inputs.fullReuseAcceptanceOnly"
EVENT = "needs.plan.outputs.event_authorized == 'true'"
REMOTE = "needs.plan.outputs.remote_build_authorized == 'true'"
EXPANDED = " && ".join((NOT_ACCEPTANCE_ONLY, EVENT, REMOTE))


def expand(text: str) -> str:
    if "!" + AUTHORIZED in text or "!(" + AUTHORIZED in text:
        raise ValueError("The shared product check must not be negated")
    return text.replace(AUTHORIZED, EXPANDED)
