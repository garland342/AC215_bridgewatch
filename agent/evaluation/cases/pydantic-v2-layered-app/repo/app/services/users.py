from app import db
from app.models.user import User


def load_user(user_id):
    return User.parse_obj(db.fetch_row(user_id))


def load_user_record(user_id):
    return User.from_orm(db.fetch_record(user_id))


def rename(user, name):
    return user.copy(update={"name": name})
