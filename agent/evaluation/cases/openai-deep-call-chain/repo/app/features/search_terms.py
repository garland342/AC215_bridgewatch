def run(query):
    return [term for term in query.split() if len(term) > 2]
