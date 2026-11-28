from app.alertmanager import AlertGroup
from app.notifier import SlackNotifier


class FakeSlack:
    def __init__(self):
        self.calls = []

    def chat_postMessage(self, **kw):
        self.calls.append(kw)
        return {"ts": f"1700000000.{len(self.calls):06d}"}


def test_resolved_is_a_thread_reply_to_the_firing_message(payload):
    fake = FakeSlack()
    n = SlackNotifier("t", "C1", client=fake)
    firing = AlertGroup.model_validate(payload)
    ts = n.post_firing(firing, None, "ev", "err", "m")

    n.post_update(firing)  # same alerts again: nothing posted
    assert len(fake.calls) == 1

    payload["status"] = "resolved"
    n.post_resolved(AlertGroup.model_validate(payload))
    assert fake.calls[1]["thread_ts"] == ts
    assert firing.group_key not in n.threads
