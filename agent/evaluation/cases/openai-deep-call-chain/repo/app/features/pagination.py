def run(items, page, size):
    return items[(page - 1) * size: page * size]
