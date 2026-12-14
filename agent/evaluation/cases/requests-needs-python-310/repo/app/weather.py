import requests


def temperature(city: str) -> float:
    response = requests.get("https://weather.example.test/now", params={"city": city}, timeout=10)
    response.raise_for_status()
    return float(response.json()["temperature"])
