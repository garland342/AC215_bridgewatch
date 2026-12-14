def run(tags):
    return sorted({tag.strip().lower() for tag in tags if tag.strip()})
