"""Small retrieval comparison fixture."""


def unrelated_one():
    return "unrelated implementation evidence one"


def decorate(function):
    return function


@decorate
def target(value):
    """The implementation required by the issue."""
    return value + 1


class Service:
    async def target(self, value):
        def nested():
            return value
        return nested()


def unrelated_two():
    return "unrelated implementation evidence two"
