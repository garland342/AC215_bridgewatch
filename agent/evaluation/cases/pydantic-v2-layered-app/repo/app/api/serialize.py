def public(user):
    """What the API returns for a user."""
    return user.dict(by_alias=True, exclude_none=True)
