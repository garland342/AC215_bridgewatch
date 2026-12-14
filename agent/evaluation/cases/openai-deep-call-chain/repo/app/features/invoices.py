def run(lines):
    return round(sum(line['amount'] for line in lines), 2)
