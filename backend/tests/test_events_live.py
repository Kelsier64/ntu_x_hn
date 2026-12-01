import asyncio
import json
from contextlib import contextmanager
from queue import Empty, Queue

import pytest

from app.main import app
from test_cards_confirm import AGENT, AUTH
from test_care_answers import CAR_ANSWERS, advance, client, held_journey, submit
from test_cases_workflow import CONTACT, OTHER_CONTACT, SCAM_ANSWERS, TELLER, release


@contextmanager
def subscribe(client, channel, headers, *, after=None):
    """Connect through ASGI without TestClient buffering the long-lived response."""
    frames = Queue()
    disconnected = asyncio.Event()
    connected = False

    async def receive():
        nonlocal connected
        if not connected:
            connected = True
            return {"type": "http.request"}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        frames.put_nowait(message)

    wire_headers = [(key.lower().encode(), value.encode()) for key, value in headers.items()]
    if after is not None:
        wire_headers.append((b"last-event-id", str(after).encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "scheme": "http", "method": "GET",
        "path": "/events", "root_path": "", "headers": wire_headers,
        "query_string": f"channel={channel}".encode(),
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    task = client.portal.start_task_soon(app, scope, receive, send)
    try:
        response = frames.get(timeout=5)
        assert response["type"] == "http.response.start" and response["status"] == 200
        assert b"text/event-stream" in dict(response["headers"])[b"content-type"]
        assert frames.get(timeout=5)["body"] == b": connected\n\n"
        yield frames
    finally:
        client.portal.call(disconnected.set)
        task.result(timeout=5)


def event(frames, kind, *, where=lambda data: True):
    for _ in range(20):
        body = frames.get(timeout=5)["body"].decode()
        if f"event: {kind}\n" in body:
            data = json.loads(body.split("\ndata: ", 1)[1])
            if where(data):
                return int(body.splitlines()[0].removeprefix("id: ")), data
    pytest.fail(f"Event {kind} was not received")


def test_events_role_scoped_hold_case_and_contact_updates(client):
    cooldown, questionnaire = held_journey(client, "scam")
    with (
        subscribe(client, "customer", AUTH) as customer,
        subscribe(client, "teller", TELLER) as teller,
        subscribe(client, "contact", CONTACT) as contact,
    ):
        submit(client, questionnaire, choices=SCAM_ANSWERS)
        created_id, case = event(teller, "case.created")
        notice_id, notice = event(contact, "contact.notification")
        _, updated = event(customer, "card.updated", where=lambda card: card["id"] == cooldown.id)
        assert updated["guard"]["release_policy"] == "teller_only"
        assert case["proposal_version"] == cooldown.proposal_version
        assert notice["case_id"] == case["id"] and notice["details"] is None
        assert release(client, case).status_code == 200
        _, released = event(teller, "case.updated")
        _, draft = event(customer, "card.updated", where=lambda card: card["kind"] == "confirm")
        assert released["id"] == case["id"] and released["status"] == "released"
        assert released["proposal_version"] == case["proposal_version"]
        assert draft["hold_id"] == cooldown.hold_id and draft["proposal_version"] == cooldown.proposal_version

    with subscribe(client, "teller", TELLER, after=created_id) as teller:
        assert event(teller, "case.updated")[1]["status"] == "released"
    with subscribe(client, "contact", OTHER_CONTACT, after=notice_id - 1) as other:
        with pytest.raises(Empty):
            other.get(timeout=0.75)


def test_events_cooldown_expiry_pushes_without_customer_request(client):
    cooldown, questionnaire = held_journey(client)
    submit(client, questionnaire, choices=CAR_ANSWERS)
    with subscribe(client, "customer", AUTH) as customer:
        advance(2)
        _, old = event(customer, "card.updated", where=lambda card: card["id"] == cooldown.id)
        _, draft = event(customer, "card.updated", where=lambda card: card["kind"] == "confirm")
        assert old["status"] == "superseded"
        assert draft["proposal_version"] == cooldown.proposal_version and draft["guard"]["score"] == 45
    _, replay = submit(client, questionnaire)
    assert [card.id for card in replay] == [old["id"], draft["id"]]


@pytest.mark.parametrize(("channel", "headers"), [
    ("customer", TELLER), ("customer", CONTACT), ("customer", AGENT),
    ("customer", {"Authorization": "Bearer cust-unknown"}),
    ("teller", CONTACT), ("teller", AUTH), ("teller", AGENT),
    ("contact", AUTH), ("contact", TELLER), ("contact", AGENT),
    ("contact", {"Authorization": "Bearer contact-unknown"}),
])
def test_events_wrong_role_is_forbidden(client, channel, headers):
    assert client.get(f"/events?channel={channel}", headers=headers).status_code == 403
