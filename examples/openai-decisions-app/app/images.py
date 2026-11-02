"""Generate a product thumbnail for the catalogue."""

from openai import OpenAI

client = OpenAI()


def thumbnail(product_name: str) -> str:
    result = client.images.generate(
        model="gpt-image-1",
        prompt=f"A clean product photo of {product_name} on a white background",
        size="1024x1024",
    )
    return result.data[0].url
