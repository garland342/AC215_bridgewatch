from dataclasses import asdict, dataclass


@dataclass
class Invoice:
    number: str
    total: float

    def dict(self):
        """Our own serializer (dataclasses have no .dict())."""
        return asdict(self)

    def json(self):
        import json

        return json.dumps(self.dict())
