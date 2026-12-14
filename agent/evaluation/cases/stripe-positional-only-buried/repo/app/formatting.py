"""Display helpers. Plain dicts only: nothing here touches Stripe."""


def money(cents):
    return f"${cents / 100:.2f}"


def first_name(profile):
    return profile.get("name", "").split(" ")[0]
