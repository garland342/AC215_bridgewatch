def public(user):
    """What the API returns for a user."""
    return user.model_dump(by_alias=True, exclude_none=True)
