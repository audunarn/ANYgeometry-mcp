"""Providers that break the rule: they import the host."""

from fake_provider import Provider, Session


def hosted():
    import anyxmcp  # noqa: F401

    return Provider()


def late():
    """Imports the host only when a session opens."""

    class Late(Session):
        def __init__(self, context):
            import anyxmcp.host  # noqa: F401

            super().__init__(context)

    made = Provider()
    made.open = Late
    return made


def on_demand():
    """Imports it only in an operation that needs arguments."""

    class OnDemand(Session):
        def do_set_value(self, value):
            import anyxmcp.host  # noqa: F401

            return super().do_set_value(value)

    made = Provider()
    made.open = OnDemand
    return made
