def run(users):
    return [user for user in users if user.get('opted_in')]
