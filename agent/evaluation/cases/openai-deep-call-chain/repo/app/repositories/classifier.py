from app.vendors import llm


class TicketClassifier:
    """Labels a ticket with one word: billing or general."""

    PROMPT = "Label this support ticket as billing or general.\n\n{text}\n\nLabel:"

    def label(self, text):
        return llm.one_word(self.PROMPT.format(text=text))
