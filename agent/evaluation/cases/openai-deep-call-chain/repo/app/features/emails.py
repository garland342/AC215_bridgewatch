def run(address):
    return '@' in address and '.' in address.split('@')[-1]
