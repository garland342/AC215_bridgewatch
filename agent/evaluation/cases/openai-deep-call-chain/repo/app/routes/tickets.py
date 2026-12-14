from app.services.triage import triage


def create_ticket(payload):
    """POST /tickets"""
    queue = triage(payload["subject"], payload.get("body", ""))
    return {"status": 201, "queue": queue}
