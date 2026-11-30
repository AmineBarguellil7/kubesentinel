import asyncio

from app.alertmanager import AlertGroup
from app.incident import IncidentStore
from app.slack_app import Decisions

from .conftest import make_group


class FakeNotifier:
    def __init__(self):
        self.updates, self.replies = [], []

    def update_incident(self, inc):
        self.updates.append(inc.status)

    def reply(self, inc, text, blocks):
        self.replies.append(text)


class FakeGitHub:
    def __init__(self):
        self.calls = []

    def merge_pr(self, number, head_sha, title):
        self.calls.append(("merge", number, head_sha))
        return "abc1234def5678"

    def close_pr(self, number):
        self.calls.append(("close", number))

    def delete_branch(self, branch):
        self.calls.append(("delete", branch))


def setup(approvers=frozenset()):
    store = IncidentStore()
    g = AlertGroup.model_validate(make_group())
    inc, _ = store.get_or_create(g)
    inc.update_alerts(g)
    inc.status = "awaiting_approval"
    inc.pr = {"number": 7, "url": "u", "branch": "fix/x-1", "head_sha": "head1"}
    inc.proposal = {"field": "resources.limits.memory"}
    watched = []

    async def on_merged(i):
        watched.append(i.id)

    gh, n = FakeGitHub(), FakeNotifier()
    return Decisions(store, n, gh, approvers, on_merged), inc, gh, n, watched


def test_approve_merges_once_even_with_double_clicks():
    d, inc, gh, n, watched = setup()

    async def go():
        r = await asyncio.gather(d.handle("approve", inc.id, "U1"), d.handle("approve", inc.id, "U2"),
                                 d.handle("reject", inc.id, "U3"))
        await asyncio.sleep(0)
        return r

    results = asyncio.run(go())
    assert results[0] is None and all("Already handled" in r for r in results[1:])
    assert gh.calls == [("merge", 7, "head1"), ("delete", "fix/x-1")]
    assert inc.status == "merged" and inc.decision["user"] == "U1" and inc.decision["merge_sha"].startswith("abc1234")
    assert n.updates == ["merging", "merged"] and watched == [inc.id]


def test_reject_closes_pr_and_deletes_branch():
    d, inc, gh, n, _ = setup()
    assert asyncio.run(d.handle("reject", inc.id, "U1")) is None
    assert gh.calls == [("close", 7), ("delete", "fix/x-1")] and inc.status == "rejected"


def test_unknown_incident_and_unlisted_user():
    d, inc, gh, _, _ = setup(approvers=frozenset({"UBOSS"}))
    assert "not known" in asyncio.run(d.handle("approve", "nope", "UBOSS"))
    assert "not allowed" in asyncio.run(d.handle("approve", inc.id, "U1"))
    assert gh.calls == [] and inc.status == "awaiting_approval"
