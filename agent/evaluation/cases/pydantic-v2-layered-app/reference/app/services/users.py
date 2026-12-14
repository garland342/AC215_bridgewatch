from app import db
from app.models.user import User


def load_user(user_id):
    return User.model_validate(db.fetch_row(user_id))


def load_user_record(user_id):
    return User.model_validate(db.fetch_record(user_id))


def rename(user, name):
    return user.model_copy(update={"name": name})
