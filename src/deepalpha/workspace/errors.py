"""Error shared by the workspace modules; public through the package ``__init__``."""


class InvalidTaskRecord(ValueError):
    """The stored task record is malformed."""


def check_cycle(cycle: object) -> int:
    """Return the cycle number when it is a positive integer (not a bool), else raise."""
    if type(cycle) is not int or cycle < 1:
        raise InvalidTaskRecord("Cycle must be a positive integer.")
    return cycle
