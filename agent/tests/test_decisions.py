import asyncio

from app.alertmanager import AlertGroup
from app.incident import IncidentStore
from app.lifecycle import Lifecycle
from app.slack_app import Decisions

from .conftest import FakeNotifier, make_group


class FakeGitHub:
    def __init__(self, delete_error=None):
        self.calls, self.delete_error = [], delete_error

    def merge_pr(self, number, head_sha, title):
        self.calls.append(("merge", number, head_sha))
        return "abc1234def5678"

    def close_pr(self, number):
        self.calls.append(("close", number))

    def delete_branch(self, branch):
        self.calls.append(("delete", branch))
        if self.delete_error:
            raise self.delete_error


def setup(approvers=frozenset(), **kw):
    store = IncidentStore()
    inc = store.create(AlertGroup.model_validate(make_group()), "payments", "oom")
    inc.status, inc.slack_ts = "awaiting_approval", "1.1"
    inc.pr = {"number": 7, "url": "u", "branch": "fix/x-1", "head_sha": "head1"}
    inc.proposal = {"field": "resources.limits.memory"}
    gh, n = FakeGitHub(**kw), FakeNotifier()
    return Decisions(store, Lifecycle(store, n, gh), gh, approvers), inc, gh, n


def test_approve_merges_once_even_with_double_clicks():
    d, inc, gh, n = setup()

    async def go():
        return await asyncio.gather(d.handle("approve", inc.id, "U1"), d.handle("approve", inc.id, "U2"),
                                    d.handle("reject", inc.id, "U3"))

    results = asyncio.run(go())
    assert results[0] is None and all("Already handled" in r for r in results[1:])
    assert gh.calls == [("merge", 7, "head1"), ("delete", "fix/x-1")]
    assert inc.status == "merged" and inc.decision["user"] == "U1" and inc.decision["merge_sha"].startswith("abc1234")
    assert [s for _, s in n.updates] == ["merging", "merged"]
    assert inc.state == "open" and "Resolved" not in "".join(n.replies)


def test_reject_closes_pr_and_deletes_branch():
    d, inc, gh, n = setup()
    assert asyncio.run(d.handle("reject", inc.id, "U1")) is None
    assert gh.calls == [("close", 7), ("delete", "fix/x-1")] and inc.status == "rejected"


def test_failed_branch_cleanup_does_not_hide_a_successful_merge():
    d, inc, _, _ = setup(delete_error=RuntimeError("boom"))
    assert asyncio.run(d.handle("approve", inc.id, "U1")) is None
    assert inc.status == "merged" and inc.merged_at


def test_unknown_incident_and_unlisted_user_are_refused():
    d, inc, gh, _ = setup(approvers=frozenset({"UBOSS"}))
    assert "does not know this incident" in asyncio.run(d.handle("approve", "nope", "UBOSS"))
    assert "not allowed" in asyncio.run(d.handle("approve", inc.id, "U1"))
    assert "not allowed" in asyncio.run(d.handle("approve", "nope", "U1"))
    assert gh.calls == [] and inc.status == "awaiting_approval"


def test_clicks_on_closed_incidents_never_touch_github():
    for state in ("resolved", "closed", "superseded"):
        d, inc, gh, n = setup()
        inc.state, inc.superseded_by = state, "new12345" if state == "superseded" else None
        for action in ("approve", "reject"):
            msg = asyncio.run(d.handle(action, inc.id, "U1"))
            assert msg.startswith("Refused") and state in msg and "Nothing was changed" in msg
        assert gh.calls == [] and inc.status == "awaiting_approval"
        assert n.updates  # the message is rendered again, without buttons


def test_quiet_incident_can_still_be_approved_and_is_then_verified():
    d, inc, gh, _ = setup()
    inc.state, inc.cleared_at = "quiet", inc.started_at
    assert asyncio.run(d.handle("approve", inc.id, "U1")) is None
    assert inc.status == "merged" and inc.state == "open" and gh.calls[0][0] == "merge"
