from app.alertmanager import AlertGroup
from app.fix import branch_name, propose_fix
from app.incident import IncidentStore
from app.review import FixProposal

from .conftest import make_group


class FakeGitHub:
    repo = "o/r"

    def __init__(self, files: dict[str, str], open_prs=None, head_text="", pr_paths=("apps/demo/payments.yaml",)):
        self.head_text, self.pr_paths = head_text, list(pr_paths)
        self.files, self.prs, self.writes = files, open_prs or [], []

    def base_sha(self):
        return "base123"

    def pr_files(self, number):
        return self.pr_paths

    def get_file(self, path, ref):
        if ref == "prhead":
            return self.head_text, "blob"
        return (self.files[path], "blob-" + path) if path in self.files else None

    def open_prs(self):
        return self.prs

    def create_branch(self, branch, sha):
        self.writes.append(("branch", branch, sha))

    def put_file(self, path, text, blob, branch, message):
        self.writes.append(("put", path, branch))
        self.files_written = {path: text}
        return "commit1"

    def open_pr(self, branch, title, body):
        self.writes.append(("pr", branch, title))
        self.body = body
        return {"number": 42, "url": "https://github.com/o/r/pull/42", "branch": branch, "head_sha": "commit1"}


class FakeLLM:
    def __init__(self, proposal: FixProposal):
        self.proposal = proposal

    def invoke(self, _messages):
        return self.proposal


OOM_FIX = FixProposal(action="fix", reason="payments is OOMKilled at 20Mi", file="apps/demo/payments.yaml",
                      kind="Deployment", name="payments", container="payments",
                      field="resources.limits.memory", old_value="20Mi", new_value="128Mi")


def incident():
    g = AlertGroup.model_validate(make_group())
    inc = IncidentStore().create(g)
    inc.diagnosis = {"suspected_service": "payments", "root_cause": "OOM, ask @someone", "evidence": ["e"],
                     "suggested_fix": "raise", "confidence": "high"}
    return inc


def oom_files(payments_yaml):
    return {"apps/demo/payments.yaml": payments_yaml.replace("memory: 128Mi", "memory: 20Mi")}


def test_accepted_fix_opens_one_pr_on_a_fix_branch(payments_yaml):
    gh, inc = FakeGitHub(oom_files(payments_yaml)), incident()
    propose_fix(inc, gh, lambda: FakeLLM(OOM_FIX))
    branch = branch_name(inc)
    assert branch.startswith("fix/demopodcrashlooping-") and branch.endswith(inc.id)
    assert gh.writes == [("branch", branch, "base123"), ("put", "apps/demo/payments.yaml", branch),
                         ("pr", branch, f"fix(payments): resources.limits.memory 20Mi -> 128Mi [KubeSentinel {inc.id}]")]
    assert "memory: 128Mi" in gh.files_written["apps/demo/payments.yaml"]
    assert inc.status == "awaiting_approval" and inc.pr["number"] == 42
    assert "+              memory: 128Mi" in inc.diff
    assert "awaiting human approval" in gh.body and "@​someone" in gh.body  # no @-mentions

    propose_fix(inc, gh, lambda: FakeLLM(OOM_FIX))  # second run for the same incident
    assert len([w for w in gh.writes if w[0] == "pr"]) == 1


def existing_pr(ref="fix/old-abc", repo="o/r"):
    target = "apps/demo/payments.yaml:Deployment/payments:payments:resources.limits.memory"
    return {"number": 41, "html_url": "https://x/41", "head": {"ref": ref, "sha": "prhead", "repo": {"full_name": repo}},
            "body": f"...\n<!-- kubesentinel incident=abc1234 target={target} -->\n"}


def test_existing_open_pr_for_the_same_change_is_reused(payments_yaml):
    gh, inc = FakeGitHub(oom_files(payments_yaml), [existing_pr()], head_text=payments_yaml), incident()
    propose_fix(inc, gh, lambda: FakeLLM(OOM_FIX))
    assert gh.writes == [] and inc.pr["number"] == 41 and inc.status == "awaiting_approval"


def test_open_pr_with_other_content_is_never_offered_for_approval(payments_yaml):
    tampered = payments_yaml.replace("kubesentinel-demo-payments:dev", "evil:latest")
    for gh in (
        FakeGitHub(oom_files(payments_yaml), [existing_pr()], head_text=tampered),
        FakeGitHub(oom_files(payments_yaml), [existing_pr()], head_text=payments_yaml,
                   pr_paths=("apps/demo/payments.yaml", "apps/agent/rbac.yaml")),
        FakeGitHub(oom_files(payments_yaml), [existing_pr(repo="someone/fork")], head_text=payments_yaml),
        FakeGitHub(oom_files(payments_yaml), [existing_pr(ref="feature/x")], head_text=payments_yaml),
    ):
        inc = incident()
        propose_fix(inc, gh, lambda: FakeLLM(OOM_FIX))
        assert gh.writes == [] and inc.pr is None and inc.status == "open"
        assert "different content" in inc.fix_note


def test_closed_pr_is_never_merged():
    import httpx
    import pytest

    from app.github import GitHub, GitHubError

    calls = []

    def handler(req):
        calls.append(req.method)
        return httpx.Response(200, json={"state": "closed", "head": {"ref": "fix/x"}})

    with pytest.raises(GitHubError, match="nothing was merged"):
        GitHub("t", "o/r", transport=httpx.MockTransport(handler)).merge_pr(1, "sha", "t")
    assert calls == ["GET"]


def test_reviewer_rejection_opens_no_pr(payments_yaml):
    gh, inc = FakeGitHub(oom_files(payments_yaml)), incident()
    bad = OOM_FIX.model_copy(update={"old_value": "64Mi"})  # not what is in Git (20Mi)
    propose_fix(inc, gh, lambda: FakeLLM(bad))
    assert gh.writes == [] and inc.pr is None and "does not match Git" in inc.fix_note


def test_no_fix_answer(payments_yaml):
    gh, inc = FakeGitHub(oom_files(payments_yaml)), incident()
    propose_fix(inc, gh, lambda: FakeLLM(FixProposal(action="no_fix", reason="pod was killed once and recovered")))
    assert gh.writes == [] and inc.fix_note == "No automatic fix: pod was killed once and recovered"


def test_writes_to_main_are_refused():
    import pytest

    from app.github import GitHub, GitHubError

    gh = GitHub("t", "o/r")
    for branch in ("main", "feature/x"):
        with pytest.raises(GitHubError):
            gh.create_branch(branch, "sha")
        with pytest.raises(GitHubError):
            gh.put_file("apps/demo/payments.yaml", "x", "blob", branch, "m")
