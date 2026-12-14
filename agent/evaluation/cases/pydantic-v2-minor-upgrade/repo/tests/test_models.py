from app.models import Package, as_record


def test_a_package_becomes_a_record():
    assert as_record(Package(name="bridgewatch", version="1.0")) == {"name": "bridgewatch", "version": "1.0"}
