"""Shared fail-closed signals for comic paid-media dispatch boundaries."""


class StoryboardAuthorizationChanged(RuntimeError):
    """The immutable paid-media token changed before provider submission."""
