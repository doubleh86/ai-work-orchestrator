from __future__ import annotations

import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from ai_orchestrator.application.production import ProductionRuns, WorkflowLibrary
from ai_orchestrator.config import AgentConfig, Config, ExecutionConfig, ProjectConfig, RoutingConfig, create_default_config
from ai_orchestrator.errors import PipelineError
from ai_orchestrator.execution.verification_sandbox import VerificationSandbox
from ai_orchestrator.models import Stage, TaskStatus
from ai_orchestrator.pipeline import Pipeline
from ai_orchestrator.production_policy import WorkflowRevision


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def check_file(name: str, value: str) -> list[str]:
    return [sys.executable, "-c", f"from pathlib import Path; assert Path({name!r}).read_text() == {value!r}"]


def draft(task_id: str, path: str, command: list[str]) -> dict[str, object]:
    return {
        "id": task_id, "title": f"Implement {task_id}", "description": "Update only the agreed file and verify the result.",
        "capabilities": ["general"], "depends_on": [], "acceptance_criteria": ["The configured check passes."],
        "expected_paths": [path], "forbidden_paths": [], "verify_commands": [command], "risk_level": "low",
    }


@pytest.fixture
def projects(tmp_path, monkeypatch):
    calls = []

    def verify(_self, args, cwd, *, timeout_seconds, **_kwargs):
        return subprocess.run(args, cwd=cwd, timeout=timeout_seconds, capture_output=True, text=True)

    monkeypatch.setattr(VerificationSandbox, "execute", verify)
    monkeypatch.setattr("ai_orchestrator.codex_model_preferences.application_config_root", lambda: tmp_path / "prefs")

    def project(name, command=None):
        repo = tmp_path / name
        repo.mkdir()
        git(repo, "init", "-b", "main")
        git(repo, "config", "user.name", "Workflow Fixture")
        git(repo, "config", "user.email", "fixture@example.invalid")
        (repo / "app.py").write_text("value = 'old'\n", encoding="utf-8")
        git(repo, "add", "app.py")
        git(repo, "commit", "-m", "Baseline")
        pipeline = Pipeline(Config(
            path=repo / "orchestrator.toml", project=ProjectConfig(repo),
            execution=ExecutionConfig(verify_commands=(tuple(command),) if command else ()),
            routing=RoutingConfig(balance_providers=False),
            agents=(
                AgentConfig("codex", ("general",), (), 5, provider_id="codex"),
                AgentConfig("claude", ("general",), ("claude",), 5, provider_id="claude"),
            ),
        ), codex_sdk=Mock())
        monkeypatch.setattr(type(pipeline._common_runtime.availability), "is_available", lambda *_: True)
        monkeypatch.setattr(
            type(pipeline._common_runtime.availability), "require",
            lambda availability, agent_id, _action: availability.read_agent(agent_id),
        )

        def agent(*, agent, cwd, task_id, action, **_kwargs):
            calls.append((name, agent.provider_id, task_id, action, cwd))
            if action == "review":
                return 'AI_REVIEW_RESULT: {"verdict":"approved","summary":"checked","findings":[]}'
            if task_id == "reproduce":
                (cwd / "repro.txt").write_text("fixture", encoding="utf-8")
            else:
                result = "fixed" if task_id == "fix" else agent.provider_id
                (cwd / "app.py").write_text(f"value = '{result}'\n", encoding="utf-8")
            return "fixture implementation"

        monkeypatch.setattr(pipeline._common_runtime.provider, "invoke", agent)
        return pipeline, ProductionRuns(pipeline), git(repo, "rev-parse", "HEAD")

    return project, calls


def test_saved_version_is_reused_with_each_projects_commands_and_fixed_evidence(projects, tmp_path):
    project, calls = projects
    command_a, command_b = check_file("app.py", "value = 'fixed'\n"), [sys.executable, "-c", "assert True"]
    first, first_runs, base_a = project("first", command_a)
    _, second_runs, base_b = project("second", command_b)
    library = WorkflowLibrary(tmp_path / "shared")
    workflow = WorkflowRevision("team-bugfix", 1, "Verify the observed failure.", "Preserve compatibility.")
    assert library.save(workflow) == library.save(workflow)
    with pytest.raises(PipelineError, match="새 버전"):
        library.save(replace(workflow, fix="Different guidance"))
    loaded = WorkflowLibrary(tmp_path / "shared").get("team-bugfix", 1)
    witness = check_file("app.py", "value = 'old'\n")
    repro, fix = draft("reproduce", "repro.txt", witness), draft("fix", "app.py", command_b)
    request_id = str(uuid.uuid4())
    run = first_runs.submit_workflow(loaded, request_id, base_a, "Bug", "Fix agreed behavior", repro, fix)
    second = second_runs.submit_workflow(loaded, str(uuid.uuid4()), base_b, "Bug", "Fix agreed behavior", repro, fix)
    assert first.store.load(run.id).production_policy.workflow == second.production_policy.workflow == workflow
    assert run.tasks[1].dependencies == ["reproduce"]
    assert run.tasks[1].verify_commands == [command_b, command_a]
    assert second.tasks[1].verify_commands == [command_b]
    with pytest.raises(PipelineError, match="제외"):
        first.exclude_tasks(run.id, ["reproduce"])
    first.confirm_plan(run.id, expected_revision=run.plan_revision)
    assert first.execute(run.id).stage == Stage.READY_TO_MERGE
    first.config = replace(first.config, execution=replace(first.config.execution, verify_commands=(tuple(command_b),)))
    assert first_runs.submit_workflow(loaded, request_id, base_a, "Bug", "Fix agreed behavior", repro, fix).id == run.id
    with pytest.raises(PipelineError, match="다른|different"):
        first_runs.submit_workflow(
            loaded, request_id, base_a, "Bug", "Fix agreed behavior", repro, {**fix, "verify_commands": [command_a]},
        )
    verified = first.verify(run.id)
    assert verified.stage == Stage.VERIFIED
    assert verified.verification_attempts[-1].passed_commands == [command_b, command_a]
    assert [(task, action) for _, _, task, action, _ in calls][:3] == [
        ("reproduce", "execute"), ("reproduce", "review"), ("fix", "execute"),
    ]


def test_unreproduced_bug_never_dispatches_the_fix(projects):
    project, calls = projects
    pipeline, runs, base = project("unreproduced")
    definition = WorkflowRevision("bug", 1, "Reproduce", "Fix")
    run = runs.submit_workflow(
        definition, str(uuid.uuid4()), base, "Bug", "Fix reported behavior",
        draft("reproduce", "repro.txt", check_file("app.py", "unobserved")),
        draft("fix", "app.py", check_file("app.py", "value = 'fixed'\n")),
    )
    pipeline.confirm_plan(run.id, expected_revision=run.plan_revision)
    failed = pipeline.execute(run.id)
    assert failed.stage == Stage.FAILED
    assert failed.tasks[0].status == TaskStatus.FAILED and failed.tasks[1].status == TaskStatus.PENDING
    assert not any(task == "fix" for _, _, task, _, _ in calls)


def test_comparison_uses_same_baseline_and_checks_and_only_selected_commit_can_apply(projects, monkeypatch):
    project, calls = projects
    check = [sys.executable, "-c", "exec(open('app.py').read()); assert value in {'codex','claude'}"]
    pipeline, runs, base = project("comparison", check)
    key = str(uuid.uuid4())
    task = draft("implementation", "app.py", check)
    created = runs.submit_comparison(key, base, "Compare options", "Produce one known value", task)
    assert runs.submit_comparison(key, base, "Compare options", "Produce one known value", task) == created
    with pytest.raises(PipelineError, match="다른 작업"):
        runs.submit_comparison(key, base, "Compare options", "Changed requirements", task)
    for candidate in created["candidates"]:
        run_id = candidate["run_id"]
        saved = pipeline.store.load(run_id)
        assert saved.tasks[0].provider_id == candidate["provider"]
        pipeline.confirm_plan(run_id, expected_revision=saved.plan_revision)
        assert pipeline.execute(run_id).stage == Stage.READY_TO_MERGE
        verified = pipeline.verify(run_id)
        assert verified.base_commit == verified.tasks[0].started_commit == base
        assert verified.verification_attempts[-1].passed_commands == [check]
        assert not pipeline.preview_main_apply(run_id)["can_apply"]
        with pytest.raises(PipelineError, match="선택한 검증 커밋"):
            pipeline.merge(run_id, approved=True)
        with pytest.raises(PipelineError, match="선택한 검증 커밋"):
            pipeline.push(run_id, approved=True)

    assert len({path for _, _, _, action, path in calls if action == "execute"}) == 2
    compared = runs.comparison(key)
    assert all(item["eligible"] and item["files"][0]["path"] == "app.py" for item in compared["candidates"])
    assert all(item["verification_status"] == "succeeded" and item["passed_commands"] == [check] for item in compared["candidates"])
    repo = pipeline.config.project.repo
    new_main = git(repo, "commit-tree", git(repo, "rev-parse", "HEAD^{tree}"), "-p", base, "-m", "Advance Main")
    git(repo, "update-ref", "refs/heads/main", new_main, base)
    try:
        assert not any(item["eligible"] for item in runs.comparison(key)["candidates"])
        with pytest.raises(PipelineError, match="다시 조회"):
            runs.select(key, "codex", compared["review_id"], approved=True)
    finally:
        git(repo, "update-ref", "refs/heads/main", base, new_main)
    with pytest.raises(PipelineError, match="다시 조회"):
        runs.select(key, "codex", created["review_id"], approved=True)
    assert runs.select(key, "codex", compared["review_id"])["commit"]
    assert runs.comparison(key)["selected_provider"] == ""

    save = type(pipeline.store).save

    def interrupt_selection(store, state):
        if state.production_policy and state.production_policy.selected_commit:
            raise OSError("Interrupted after recording the choice")
        return save(store, state)

    def try_select(provider):
        try:
            runs.select(key, provider, compared["review_id"], approved=True)
        except OSError:
            return provider
        except PipelineError:
            return None
        pytest.fail("The selection should have been interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(type(pipeline.store), "save", interrupt_selection)
        with ThreadPoolExecutor(max_workers=2) as workers:
            selected = [provider for provider in workers.map(try_select, ("codex", "claude")) if provider]
    assert len(selected) == 1
    pending = runs.comparison(key)
    assert pending["selection_status"] == "pending" and pending["review_id"] == compared["review_id"]
    winner = next(item for item in compared["candidates"] if item["provider"] == selected[0])
    loser = next(item for item in compared["candidates"] if item != winner)
    with pytest.raises(PipelineError, match="선택한 검증 커밋"):
        pipeline.merge(winner["run_id"], approved=True)
    selection = runs.select(key, winner["provider"], pending["review_id"], approved=True)
    assert selection["selection_status"] == "selected" and selection["selected_provider"] == winner["provider"]
    with pytest.raises(PipelineError, match="선택한 검증 커밋"):
        pipeline.merge(loser["run_id"], approved=True)
    assert pipeline.merge(winner["run_id"], approved=True).stage == Stage.MERGED
    assert git(pipeline.config.project.repo, "rev-parse", "HEAD") == winner["commit"]


def test_mcp_workflows_and_candidate_approval_are_control_tools(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from anyio import fail_after, run
    from mcp.shared.memory import create_connected_server_and_client_session
    from mcp.types import ElicitResult

    from ai_orchestrator.application.service import OrchestratorApplication
    from ai_orchestrator.mcp_operations import McpOperations
    from ai_orchestrator.mcp_server import build_server
    from ai_orchestrator.registry import ProjectRegistry

    application = OrchestratorApplication(ProjectRegistry(tmp_path / "registry.json"))
    comparison = str(uuid.uuid4())
    select = Mock(side_effect=[{"commit": "a" * 40}, {"commit": "a" * 40}, {"selection_status": "selected"}])
    monkeypatch.setattr(application, "select_comparison", select)
    answers = iter(("decline", "accept"))

    async def approve(_context, params):
        assert "a" * 40 in params.message
        action = next(answers)
        return ElicitResult(action=action, content={"approve": True} if action == "accept" else None)

    async def scenario():
        readonly = McpOperations(application, allow_planning=True)
        control = McpOperations(application, allow_control=True)
        try:
            with fail_after(30):
                async with create_connected_server_and_client_session(build_server(readonly)) as client:
                    names = {tool.name for tool in (await client.list_tools()).tools}
                    assert not {"submit_comparison", "save_workflow", "select_comparison_candidate"} & names
                server = build_server(control)
                async with create_connected_server_and_client_session(server, elicitation_callback=approve) as client:
                    names = {tool.name for tool in (await client.list_tools()).tools}
                    assert {"list_workflows", "save_workflow", "submit_workflow_plan", "submit_comparison",
                            "get_comparison", "select_comparison_candidate"} <= names
                    saved = await client.call_tool("save_workflow", {
                        "name": "test-bug", "version": 1, "reproduce": "Reproduce the symptom", "fix": "Check the fix",
                    })
                    assert not saved.isError and saved.structuredContent["reference"] == "test-bug@1"
                    listed = await client.call_tool("list_workflows", {})
                    assert not listed.isError
                    assert {item["reference"] for item in listed.structuredContent["result"]} == {"bug-fix@1", "test-bug@1"}

                    args = {"project_name": "example", "comparison_id": comparison, "provider": "codex", "review_id": "review"}
                    cancelled = await client.call_tool("select_comparison_candidate", args)
                    assert not cancelled.isError and cancelled.structuredContent["status"] == "cancelled"
                    assert select.call_count == 1 and select.call_args.kwargs == {"approved": False}
                    accepted = await client.call_tool("select_comparison_candidate", args)
                    assert not accepted.isError and accepted.structuredContent["selection_status"] == "selected"
                    select.assert_called_with("example", comparison, "codex", "review", approved=True)
        finally:
            readonly.close()
            control.close()

    try:
        run(scenario)
    finally:
        application.close()


def test_mcp_uses_saved_default_for_reported_problems_without_a_name_or_version(projects, tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from anyio import fail_after, run
    from mcp.shared.memory import create_connected_server_and_client_session

    from ai_orchestrator.application.service import OrchestratorApplication
    from ai_orchestrator.mcp_operations import McpOperations
    from ai_orchestrator.mcp_server import build_server
    from ai_orchestrator.registry import ProjectRegistry

    project, worker_calls = projects
    pipeline, _, base = project("기록 앱")
    registry = ProjectRegistry(tmp_path / "registry.json")
    config = create_default_config(tmp_path / "example.toml", pipeline.config.project.repo)
    registry.add("기록 앱", pipeline.config.project.repo, config)
    application = OrchestratorApplication(registry)
    monkeypatch.setattr(application, "_pipeline", lambda *_args, **_kwargs: pipeline)
    operations = McpOperations(application, allow_control=True)
    server = build_server(operations)
    assert "저장을 눌러도 목록에 안 나와요" in server.instructions
    assert "이 해결 방법을 저장해 두고 다음에도 사용할까요?" in server.instructions
    assert "Wait for an affirmative reply before calling save_workflow." in server.instructions

    async def scenario():
        with fail_after(30):
            async with create_connected_server_and_client_session(server) as client:
                async def call(tool, **arguments):
                    response = await client.call_tool(tool, arguments)
                    assert not response.isError, response.content
                    return response.structuredContent

                async def save(name, version):
                    return await call("save_workflow", name=name, version=version, reproduce="어떻게 문제가 생기는지 확인", fix="고친 뒤 다시 확인")

                context = await call("get_planning_context", project_name="기록 앱")
                assert context["reported_problem_workflow"]["reference"] == "bug-fix@1"
                assert (await save("bug-fix", 9))["user_message"] == "해결 방법을 저장했어요."
                await save("bug-fix", 10)
                await save("specific-repair", 100)
                context = await call("get_planning_context", project_name="기록 앱")
                assert context["reported_problem_workflow"]["reference"] == "bug-fix@10"

                repro = draft("reproduce", "repro.txt", check_file("app.py", "value = 'old'\n"))
                fix = draft("fix", "app.py", check_file("app.py", "value = 'fixed'\n"))
                args = {
                    "project_name": "기록 앱", "request_id": str(uuid.uuid4()), "expected_base_commit": base,
                    "summary": "저장을 눌러도 목록에 안 나와요", "requirements": "저장한 내용이 목록에 보여요.",
                    "reproduce": repro, "fix": fix,
                }
                submit_tool = context["reported_problem_workflow"]["submit_tool"]
                original = await call(submit_tool, **args)
                assert original["workflow"] == "bug-fix@10" and original["approval_required"]
                await save("bug-fix", 11)
                assert await call(submit_tool, **args) == original
                assert (await call(submit_tool, **{**args, "request_id": str(uuid.uuid4())}))["workflow"] == "bug-fix@11"
                explicit = await call(submit_tool, **{**args, "request_id": str(uuid.uuid4()), "name": "specific-repair", "version": 100})
                assert explicit["workflow"] == "specific-repair@100"
                assert (await client.call_tool(submit_tool, {**args, "name": "bug-fix"})).isError
                review = await call("review_plan", project_name="기록 앱", run_id=original["run_id"])
                assert [task["id"] for task in review["tasks"]] == ["reproduce", "fix"]
                assert review["production_policy"]["workflow"]["version"] == 10

                ordinary = await call(
                    "submit_plan", project_name="기록 앱", request_id=str(uuid.uuid4()), expected_base_commit=base,
                    summary="내보내기 추가", requirements="기록을 내보낼 수 있어요.", tasks=[fix],
                )
                assert pipeline.store.load(ordinary["run_id"]).production_policy is None
                assert worker_calls == []

    try:
        run(scenario)
    finally:
        operations.close()
        application.close()
