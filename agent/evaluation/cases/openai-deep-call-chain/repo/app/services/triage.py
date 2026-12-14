from app.repositories.classifier import TicketClassifier

QUEUES = {"billing": "finance", "general": "support"}


def triage(subject, body):
    label = TicketClassifier().label(f"{subject}\n\n{body}")
    return QUEUES.get(label, "support")
