"""services/clients/push_endpoints.py: only a browser vendor's push service is an address for a push."""

import pytest

from services.clients.push_endpoints import is_push_endpoint

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("endpoint", [
    "https://web.push.apple.com/QGuQyavXutnMH8iP1TkDS",
    "https://fcm.googleapis.com/fcm/send/dEbLs6Ya:APA91b",
    "https://updates.push.services.mozilla.com/wpush/v2/gAAAAA",
    "https://wns2-par02p.notify.windows.com/w/?token=BQYAAA",
    "https://web.push.apple.com:443/x",
])
def test_the_vendors_push_services(endpoint):
    assert is_push_endpoint(endpoint)


@pytest.mark.parametrize("endpoint", [
    "http://web.push.apple.com/x",              # not https
    "https://web.push.apple.com:8443/x",        # another port
    "https://push.apple.com.evil.example/x",    # the name inside another host
    "https://evilpush.apple.com.example/x",
    "https://notfcm.googleapis.com.example/x",
    "https://user:pw@fcm.googleapis.com/x",     # credentials in the URL
    "https://localhost/x",
    "https://169.254.169.254/latest",
    "not a url",
    "",
])
def test_anything_else(endpoint):
    assert not is_push_endpoint(endpoint)
