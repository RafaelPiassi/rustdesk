import pytest

from panel import fx


@pytest.fixture(autouse=True)
def no_fx_network(monkeypatch):
    """The payment page asks for exchange rates when PayPal is offered: never over the network in tests."""
    def offline(url):
        raise OSError("sem rede nos testes")

    monkeypatch.setattr(fx, "TRANSPORT", offline)
    fx.clear()
    yield
    fx.clear()
