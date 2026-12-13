"""Error shared by the workspace modules; public through the package ``__init__``."""


class InvalidTaskRecord(ValueError):
    """The stored task record is malformed."""
