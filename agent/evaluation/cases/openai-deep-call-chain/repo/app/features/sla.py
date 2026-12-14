def run(priority, hours):
    return hours <= 24 if priority == 'high' else hours <= 72
