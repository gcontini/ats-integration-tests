"""Client and servers, together, in one process.

The client's HTTP calls go through ASGI transports straight into two real
FastAPI apps — real routing, real multipart parsing, real envelopes, the real
pipeline — with only the model endpoint faked, under a real
``ModelSelector``. It is the one test that would catch the client, the
protocol and the pipeline disagreeing about the wire format.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from threading import BoundedSemaphore

import openpyxl
import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
#: The server repository, a submodule: its pipeline test helpers and its
#: fictional candidate are the ones the server's own tests use.
SERVER_REPO = REPO_ROOT / "ats-strike"
sys.path[:0] = [str(SERVER_REPO / "tests" / name) for name in ("common", "pipeline_v2")]

from cv_client.api import CVError, HttpApi                 # noqa: E402
from cv_client.config import Config                         # noqa: E402
from cv_client.cvjob import session_id, write_cv            # noqa: E402
from cv_client.servers import Server                        # noqa: E402
from cv_client.stages.analyzed import AnalyzedStrategy     # noqa: E402
from cv_client.stages.approved import ApprovedStrategy     # noqa: E402
from cv_client.stages.calls import Calls                    # noqa: E402
from cv_client.stages.generation import CvWriter            # noqa: E402
from cv_client.stages.incoming import IncomingStrategy     # noqa: E402
from cv_client.stages.jobfolder import APPROVED, write_approval  # noqa: E402
from cv_client.stages.terminal import Console               # noqa: E402
from cv_client.stages.watcher import entries                # noqa: E402
from cv_client.tracking import build_tracker                # noqa: E402
from cv_client.workspace import Artifacts, Workspace        # noqa: E402
from pipeline_v2 import PipelineV2                          # noqa: E402
from shared import SharedService                            # noqa: E402
from shared.service import MODEL_ROLES as SHARED_ROLES      # noqa: E402
from cv_server.api.app import create_app                    # noqa: E402
from cv_server.api.deps import AppState                     # noqa: E402
from cv_server.api.settings import Settings                 # noqa: E402

from pipeline_helpers import FakeLLM                      # noqa: E402
from test_serving import fake                               # noqa: E402

needs_latex = pytest.mark.skipif(shutil.which("pdflatex") is None, reason="pdflatex not installed")
EXAMPLE = SERVER_REPO / "examples" / "candidate"
CANDIDATE_FILES = ("candidate_profile.json", "candidate_data.json", "candidate_preferences.md",
                   "candidate_signature.png")
NAME = json.loads((EXAMPLE / "candidate_data.json").read_text())["name"]
STEM = Artifacts(NAME, "Head of IT").stem
JD_TEXT = "We are hiring a Head of IT in Milan. Responsibilities and requirements. " * 30

ANALYSIS = {
    "match_percentage": 77, "match_rationale": "Good overlap.", "job_title": "Head of IT",
    "work_location": "Milan, Italy", "work_mode": "hybrid", "jd_language": "eng", "expected_salary": None,
    "max_salary": -1, "experience": "sen", "hard_skills": ["AWS"],
    "soft_skills": ["Communication"], "company_name": "Acme Corp",
    "posting_url": None, "gaps": "No SAP.", "pers_preferences": "Hybrid is fine.",
    "pers_preference_score": 1.5,
    "should_apply": "CHECK", "should_apply_reason": "Good match, salary not stated.",
}


def model_calls(server: "Running") -> int:
    return sum(len(role.calls) for llm in (server.shared, server.models) for role in llm.roles.values())


class Running:
    """One in-process server: its fake models, its sessions, its client."""

    def __init__(self, name: str, root: Path, *, default: bool) -> None:
        self.shared = FakeLLM(roles=SHARED_ROLES)
        self.shared["analysis"].replies = [json.dumps(ANALYSIS)]
        self.models = fake()  # the pipeline's: the store, then the CV
        self.work = root / f"work-{name}"
        self.work.mkdir(parents=True)
        settings = Settings(work_root=self.work)
        state = AppState(settings=settings,
                         pipelines={"v2": PipelineV2(llm=self.models)},
                         shared=SharedService(llm=self.shared),
                         job_slots=BoundedSemaphore(settings.max_concurrent_jobs))
        url = f"http://{name}.invalid/v3"
        self.http = TestClient(create_app(state=state), base_url=url)
        folder = root / "data" / name
        folder.mkdir(parents=True)
        for filename in CANDIDATE_FILES:
            shutil.copy(EXAMPLE / filename, folder / filename)
        self.server = Server(name=name, folder=folder, url=url, pipeline="v2", default=default)
        # TestClient runs the real app in-process and is an httpx.Client, so the
        # client's own request code is what makes the calls.
        self.api = HttpApi(url, client=self.http)


@pytest.fixture
def servers(tmp_path):
    """v2, the default, and other, both up."""
    running = {name: Running(name, tmp_path, default=name == "v2") for name in ("v2", "other")}
    for server in running.values():
        server.http.__enter__()
    yield running
    for server in running.values():
        server.http.__exit__(None, None, None)


class Submit:
    """``cv watch --server_ver v2 --server_ver other`` against the in-process
    servers, one state folder after the other on this thread: a posting
    dropped into incoming/, analysed, approved as you would, and its CVs
    written, one server after the other."""

    def __init__(self, servers: dict, root: Path) -> None:
        self.workspace = Workspace(root).ensure()
        v2, other = servers["v2"], servers["other"]
        self.config = Config(targets=(v2.server, other.server), default=v2.server)
        self.console = Console()
        calls = {s.server.name: Calls(s.server, s.api) for s in servers.values()}
        self.incoming = IncomingStrategy(self.workspace, calls["v2"], self.console)
        self.analyzed = AnalyzedStrategy(self.workspace, self.console)
        self.approved = ApprovedStrategy(self.workspace, CvWriter(calls, self.config),
                                         build_tracker(self.workspace.root, True), self.console)

    def drain(self) -> Path:
        """Each state folder once, saying yes to whatever waits for you; the
        posting once it is filed: under CV/ or error/."""
        for entry in entries(self.workspace.incoming):
            self.incoming.handle(entry)
        for folder in entries(self.workspace.analyzed):
            self.analyzed.handle(folder)            # a CHECK posting: PENDING
            if folder.exists():
                write_approval(folder, APPROVED)
                self.analyzed.handle(folder)
        for folder in entries(self.workspace.approved):
            self.approved.handle(folder)
        filed = [*self.workspace.cv.glob("*/*"), *self.workspace.error.glob("*/*")]
        [posting] = [p for p in filed if p.suffix != ".log"]  # not the log beside a failed file
        return posting

    def __call__(self, text: str) -> Path:
        (self.workspace.incoming / "posting.txt").write_text(text, encoding="utf-8")
        return self.drain()


@pytest.fixture
def run(servers, tmp_path):
    return Submit(servers, tmp_path / "out")


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """The fakes answer instantly: neither side needs to wait between looks."""
    monkeypatch.setattr("cv_client.cvjob.RECONNECT_SECONDS", 0)
    monkeypatch.setattr("cv_server.api.routers.cv.FOLLOW_SECONDS", 0.01)


@needs_latex
def test_one_posting_one_analysis_two_pdfs_in_one_folder(run, servers):
    folder = run(JD_TEXT)

    assert folder.parent.parent == run.workspace.cv, (folder / "log.log").read_text()
    assert folder.name == "Acme_Corp_Head_of_IT"
    assert len(servers["v2"].shared["analysis"].calls) == 1
    assert not servers["other"].shared["analysis"].calls, "the default analyses, once"
    assert not servers["other"].shared["detect"].calls

    assert sorted(p.name for p in folder.glob("*.pdf")) == [f"{STEM}.pdf", f"{STEM}_other.pdf"]
    for pdf in folder.glob("*.pdf"):
        assert pdf.read_bytes().startswith(b"%PDF")
    for name in ("v2", "other"):
        own = folder / name
        assert r"\documentclass" in (own / "cv.tex").read_text()
        assert json.loads((own / "cv.json").read_text())["name"] == NAME
        steps = sorted(p.name for p in (own / "steps").iterdir())
        assert steps == ["allocation.json", "plan.json", "varnish.json"], "each step's result, kept"
        assert (own / "candidate_signature.png").is_file()
        cache = servers[name].server.folder / "cache"
        assert {"items.json", "tree.json", "pool.json"} <= {p.name for p in cache.iterdir()}, "the store"
    stored = json.loads((folder / "other" / "cv.json").read_text())
    assert stored["job_title"] == "Cloud Engineer", "the model's, merged with yours"

    log = (folder / "log.log").read_text()
    for step in ("Job reading", "Content choice", "Polish", "Highlight", "Page layout"):
        assert f"   {step}\n" in log, step
    assert "  v2 " in log and "[jd.analysis]" in log, "the analysis' own lines"
    for name in ("v2", "other"):
        assert f"  {name} " in log and "[Job reading]" in log
        assert any(line.startswith(f"  {name} ") and "Σ " in line and "model call(s)" in line
                   for line in log.splitlines()), f"{name}'s total"
    # The spreadsheet row names what wrote the PDF it points at: the default's.
    sheet = openpyxl.load_workbook(run.workspace.root / "applications.xlsx").active
    row = dict(zip([c.value for c in sheet[1]], [c.value for c in sheet[2]]))
    assert row["generator"] == f"v2|{servers['v2'].api.status().data.version}"
    assert row["cv_path"].endswith(f"{STEM}.pdf")

    # Filed, so acknowledged: neither server keeps anything of it.
    assert not any(servers["v2"].work.iterdir()) and not any(servers["other"].work.iterdir())


@needs_latex
def test_a_folder_dropped_back_renders_with_no_model_call(run, servers, tmp_path):
    delivered = run(JD_TEXT)
    before = {name: model_calls(s) for name, s in servers.items()}
    dropped = run.workspace.incoming / delivered.name
    shutil.move(str(delivered), str(dropped))
    (dropped / f"{STEM}.pdf").unlink()          # so the default's must come back

    again = run.drain()

    assert again.parent.parent == run.workspace.cv, (again / "log.log").read_text()
    assert {name: model_calls(s) for name, s in servers.items()} == before
    assert sorted(p.name for p in again.glob("*.pdf")) == [f"{STEM}.pdf", f"{STEM}_other.pdf"]
    assert (again / f"{STEM}.pdf").read_bytes().startswith(b"%PDF")
    sheet = openpyxl.load_workbook(run.workspace.root / "applications.xlsx").active
    assert sheet.cell(row=3, column=1).value is None, "a re-run is not a new application"


@needs_latex
def test_a_posting_the_server_already_wrote_is_replayed_not_paid_for_twice(servers, tmp_path):
    """The client died after the server had finished: the next run of the same
    posting gets the CV that is already there."""
    v2 = servers["v2"]
    job = {"job_description.txt": JD_TEXT.encode()}
    session = session_id(job["job_description.txt"], v2.server.pipeline)
    v2.api.create_cv(v2.server.pipeline, v2.server.pack(), job, {}, session)
    *_, (_, last, _) = v2.api.events(session)  # followed, never acknowledged
    assert last == "done"
    paid = model_calls(v2)

    said, stored = [], []
    write_cv(v2.api, v2.server, job, say=said.append, store=stored.append)

    assert any("replaying it" in line for line in said)
    assert model_calls(v2) == paid
    assert [i.name for i in stored if i.type == "cv"] == ["cv.pdf"]


def test_a_server_error_reaches_the_client_as_a_typed_failure(run, servers, capsys):
    servers["v2"].shared["analysis"].replies = ["not an analysis"]

    failed = run(JD_TEXT)

    assert failed.name == "posting.txt" and failed.parent.parent == run.workspace.error
    assert run.incoming.failures == 1
    assert not any(run.workspace.analyzed.iterdir()), "nothing is filed before the analysis"
    out = capsys.readouterr().out
    assert "model_output [jd.analysis]" in out
    assert "request id: " in out, "what the server's own log has it under"


def test_the_client_reports_an_unreachable_server_clearly():
    api = HttpApi("http://127.0.0.1:1")  # nothing listens here
    with pytest.raises(CVError, match="cannot reach the ats-strike server"):
        api.detect({"job_description.txt": b"x" * 1500})
