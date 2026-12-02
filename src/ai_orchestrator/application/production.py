"""Compose ordinary Runs into reusable workflows and isolated comparisons."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from ..errors import PipelineError
from ..execution.run_verification import is_orchestrator_managed_verification_command
from ..file_lock import exclusive_file_lock
from ..git import GitError, LOCAL_GIT_TIMEOUT_SECONDS
from ..models import RunState, Stage
from ..persistence.atomic import write_json_atomic
from ..pipeline import Pipeline
from ..production_policy import (
    BUG_FIX, ProductionPolicy, WorkflowRevision, contract_digest, require_production_evidence,
)


CANDIDATE_PROVIDERS = ("codex", "claude")


def _read_record(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise PipelineError("저장된 제작 기록 형식이 올바르지 않습니다.")
    return raw


class WorkflowLibrary:
    def __init__(self, root: Path) -> None:
        self.directory = root / "workflows"

    def _stored_revisions(self, pattern: str) -> Iterator[WorkflowRevision]:
        for path in sorted(self.directory.glob(pattern)):
            raw = _read_record(path)
            if raw is None:
                continue
            item = WorkflowRevision(**raw["definition"])
            if path.stem != item.reference or item.reference == BUG_FIX.reference:
                raise PipelineError("저장된 워크플로 이름과 버전이 파일과 일치하지 않습니다.")
            yield item

    def list(self) -> list[dict[str, object]]:
        items = [BUG_FIX, *self._stored_revisions("*.json")]
        return [{"reference": item.reference, **asdict(item)} for item in items]

    def default_repair(self) -> WorkflowRevision:
        saved = self._stored_revisions(f"{BUG_FIX.name}@*.json")
        return max(saved, key=lambda revision: revision.version, default=BUG_FIX)

    def get(self, name: str, version: int) -> WorkflowRevision:
        key = WorkflowRevision(name, version, "lookup", "lookup").reference
        if key == BUG_FIX.reference:
            return BUG_FIX
        raw = _read_record(self.directory / f"{key}.json")
        if raw is None:
            raise PipelineError(f"등록되지 않은 워크플로입니다: {key}")
        item = WorkflowRevision(**raw["definition"])
        if item.reference != key:
            raise PipelineError("저장된 워크플로 이름과 버전이 일치하지 않습니다.")
        return item

    def save(self, definition: WorkflowRevision) -> dict[str, object]:
        path = self.directory / f"{definition.reference}.json"
        with exclusive_file_lock(path.with_suffix(".lock")):
            raw = _read_record(path)
            existing = BUG_FIX if definition.reference == BUG_FIX.reference else (
                WorkflowRevision(**raw["definition"]) if raw is not None else None
            )
            if existing is not None and existing != definition:
                raise PipelineError("같은 워크플로 버전의 내용을 바꿀 수 없습니다. 새 버전으로 저장해 주세요.")
            if existing is None:
                write_json_atomic(path, {"schema_version": 1, "definition": asdict(definition)})
        return {"reference": definition.reference, **asdict(definition)}


def _commands(value: object) -> tuple[tuple[str, ...], ...]:
    if not isinstance(value, (tuple, list)) or not value or any(
        not isinstance(command, (tuple, list)) or not command or any(
            not isinstance(arg, str) or not arg.strip() or "\0" in arg for arg in command
        ) or is_orchestrator_managed_verification_command(tuple(command)) for command in value
    ):
        raise PipelineError("실행할 검증 명령을 인자 배열로 지정해 주세요. git worktree는 사용할 수 없습니다.")
    return tuple(tuple(command) for command in value)


class ProductionRuns:
    def __init__(self, pipeline: Pipeline) -> None:
        self.pipeline = pipeline

    def _verification_commands(self, task: dict[str, object]) -> tuple[tuple[str, ...], ...]:
        configured = self.pipeline.config.execution.verify_commands
        focused = task.get("verify_commands")
        project_checks = _commands(configured) if configured else ()
        task_checks = _commands(focused) if focused else ()
        return _commands(tuple(dict.fromkeys((*task_checks, *project_checks))))

    def submit_workflow(
        self, revision: WorkflowRevision | Callable[[], WorkflowRevision], request_id: str, base: str, title: str, requirements: str,
        reproduce: dict[str, object], fix: dict[str, object],
    ) -> RunState:
        if (reproduce.get("id") != "reproduce" or fix.get("id") != "fix"
                or reproduce.get("depends_on") or fix.get("depends_on")):
            raise PipelineError("워크플로는 선행 작업이 없는 reproduce와 fix 입력을 요구합니다. 의존성은 자동으로 설정합니다.")
        _commands(reproduce.get("verify_commands"))
        run_id = f"mcp-plan-{uuid.UUID(request_id).hex}"
        saved = self.pipeline.store.load(run_id) if self.pipeline.store.state_path(run_id).is_file() else None
        saved_policy = saved.production_policy if saved else None
        if isinstance(revision, WorkflowRevision):
            definition = revision
        else:
            definition = saved_policy.workflow if saved_policy and saved_policy.workflow else revision()
        commands = saved_policy.verify_commands if saved_policy and saved_policy.workflow == definition else self._verification_commands(fix)
        tasks = [
            {**reproduce, "description": f"{reproduce['description']}\n\n재현 단계 지침: {definition.reproduce}"},
            {**fix, "depends_on": ["reproduce"], "verify_commands": [list(args) for args in commands],
             "description": f"{fix['description']}\n\n수정 단계 지침: {definition.fix}"},
        ]
        return self.pipeline.submit_external_plan(
            run_id, expected_base_commit=base, summary=title, requirements=requirements,
            task_drafts=tasks, production_policy=ProductionPolicy(
                commands, workflow=definition, request_digest=contract_digest([reproduce, fix]),
            ),
        )

    def submit_comparison(
        self, comparison_id: str, base: str, title: str, requirements: str, task: dict[str, object],
    ) -> dict[str, object]:
        request = uuid.UUID(comparison_id)
        if task.get("depends_on"):
            raise PipelineError("비교는 별도 선행 작업 없이 실행할 수 있는 Task 한 개를 지원합니다.")
        if any(task.get(field) for field in ("provider_id", "model", "reasoning_effort")):
            raise PipelineError("공통 Task의 AI·모델 항목을 비워 주세요. 각 후보는 해당 AI의 프로젝트 설정을 사용합니다.")
        if not title.strip() or len(title.strip()) > 160:
            raise PipelineError("비교 제목은 1~160자로 입력해 주세요.")
        path = self._comparison_path(str(request))
        signature = contract_digest([base, title, requirements, task])
        with exclusive_file_lock(path.with_suffix(".lock")):
            record = _read_record(path)
            if record is None:
                commands = self._verification_commands(task)
                record = {
                    "schema_version": 1, "comparison_id": str(request), "base_commit": base,
                    "signature": signature, "verify_commands": commands,
                    "runs": {provider: f"mcp-plan-{uuid.uuid5(request, provider).hex}" for provider in CANDIDATE_PROVIDERS},
                }
                write_json_atomic(path, record)
            elif record["signature"] != signature:
                raise PipelineError("같은 비교 ID에 다른 작업을 제출할 수 없습니다.")
            commands = _commands(record["verify_commands"])
            for provider in CANDIDATE_PROVIDERS:
                self.pipeline.submit_external_plan(
                    record["runs"][provider], expected_base_commit=base, summary=f"{title.strip()} [{provider}]",
                    requirements=requirements,
                    task_drafts=[{**task, "provider_id": provider, "verify_commands": [list(args) for args in commands]}],
                    production_policy=ProductionPolicy(commands, comparison_id=str(request), provider=provider),
                )
            return self._comparison_view(str(request), record)

    def comparison(self, comparison_id: str) -> dict[str, object]:
        key = str(uuid.UUID(comparison_id))
        record = _read_record(self._comparison_path(key))
        if record is None:
            raise PipelineError("이 프로젝트에 해당 비교 기록이 없습니다.")
        return self._comparison_view(key, record)

    def select(
        self, comparison_id: str, provider: str, review_id: str, *, approved: bool = False,
    ) -> dict[str, object]:
        key = str(uuid.UUID(comparison_id))
        if provider not in CANDIDATE_PROVIDERS:
            raise ValueError("Codex 또는 Claude 후보를 선택해 주세요.")
        path = self._comparison_path(key)
        store = self.pipeline.store
        with exclusive_file_lock(path.with_suffix(".lock")):
            record = _read_record(path)
            if record is None:
                raise PipelineError("이 프로젝트에 해당 비교 기록이 없습니다.")
            if record.get("selected_provider") and (record["selected_provider"], record["selection_review_id"]) != (provider, review_id):
                raise PipelineError("이미 선택한 후보 또는 승인 근거가 다릅니다.")
            if not approved:
                return self._selection_preview(key, record, provider, review_id)
            with store.project_git_lock("select-comparison-candidate"), store.lock(record["runs"][provider], "select-comparison-candidate"):
                state = store.load(record["runs"][provider])
                if record.get("selected_provider") and state.production_policy and (
                    state.production_policy.selected_commit == record["selected_commit"]
                ):
                    return self._comparison_view(key, record)
                if record.get("selected_provider"):
                    head = record["selected_commit"]
                    if not self._eligible(state, record, provider) or state.verified_integration_head != head:
                        raise PipelineError("중단된 선택의 검증 커밋이 바뀌어 선택을 확정할 수 없습니다.")
                else:
                    preview = self._selection_preview(key, record, provider, review_id)
                    head = preview["commit"]
                    record.update(selected_provider=provider, selected_commit=head, selection_review_id=review_id)
                    write_json_atomic(path, record)
                if state.production_policy is None:
                    raise PipelineError("선택한 작업에서 비교 계약을 찾을 수 없습니다.")
                state.production_policy = replace(state.production_policy, selected_commit=head)
                state.add_event("production", f"비교 후보 선택: {provider} {head}")
                store.save(state)
                return self._comparison_view(key, record)

    def _comparison_path(self, comparison_id: str) -> Path:
        return self.pipeline.store.root / "comparisons" / f"{comparison_id}.json"

    def _eligible(self, state: RunState, record: dict[str, Any], provider: str) -> bool:
        policy = state.production_policy
        if (not policy or policy.comparison_id != record["comparison_id"] or policy.provider != provider
                or state.stage != Stage.VERIFIED or state.active_step):
            return False
        base, head = record["base_commit"], state.verified_integration_head
        attempt = state.verification_attempts[-1] if state.verification_attempts else None
        if not head or head == base or state.base_commit != base or state.verified_main_head != base or attempt is None:
            return False
        if len(state.tasks) != 1 or state.tasks[0].started_commit != base or state.tasks[0].completed_commit != head:
            return False
        if attempt.status != "succeeded" or attempt.integration_head != head or attempt.main_head != base or (
            _commands(record["verify_commands"]) != tuple(tuple(args) for args in attempt.passed_commands)
        ):
            return False
        try:
            require_production_evidence(state)
            git = self.pipeline.git
            args = {"non_interactive": True, "timeout_seconds": LOCAL_GIT_TIMEOUT_SECONDS}
            return (git.branch_head(state.main_branch, **args), git.branch_head(state.execution_branch, **args)) == (base, head)
        except (PipelineError, GitError, OSError):
            return False

    def _comparison_view(self, key: str, record: dict[str, Any]) -> dict[str, object]:
        candidates: list[dict[str, object]] = []
        selected = record.get("selected_provider", "")
        selection_status = "pending" if selected else "unselected"
        store = self.pipeline.store
        for provider, run_id in record["runs"].items():
            if not store.state_path(run_id).is_file():
                candidates.append({"provider": provider, "run_id": run_id, "stage": "not_created", "eligible": False})
                continue
            state = store.load(run_id)
            if (provider == selected and state.production_policy
                    and state.production_policy.selected_commit == record["selected_commit"]):
                selection_status = "selected"
            head = state.verified_integration_head
            history = next((item for item in reversed(state.group_result_history) if item.result_commit == head), None)
            attempt = state.verification_attempts[-1] if state.verification_attempts else None
            candidates.append({
                "provider": provider, "run_id": run_id, "stage": state.stage.value, "revision": state.plan_revision,
                "base_commit": state.base_commit, "commit": head, "eligible": self._eligible(state, record, provider),
                "failure": state.failure_message[:2000], "files": [asdict(item) for item in history.files] if history else [],
                "verification_status": attempt.status if attempt else "",
                "passed_commands": attempt.passed_commands if attempt else [],
            })
        result = {
            "comparison_id": key, "base_commit": record["base_commit"],
            "verify_commands": [list(command) for command in record["verify_commands"]],
            "selected_provider": selected, "selected_commit": record.get("selected_commit", ""),
            "selection_status": selection_status, "candidates": candidates,
        }
        return {**result, "review_id": record.get("selection_review_id") or contract_digest(result)}

    def _selection_preview(self, key: str, record: dict[str, Any], provider: str, review_id: str) -> dict[str, Any]:
        view = self._comparison_view(key, record)
        candidates = view["candidates"]
        if record.get("selected_provider") and record.get("selection_review_id") == review_id:
            return {"provider": provider, "commit": record["selected_commit"], "base_commit": record["base_commit"]}
        if view["review_id"] != review_id or not all(item["eligible"] or item["stage"] == "failed" for item in candidates):
            raise PipelineError("두 후보의 비교 결과를 다시 조회해 주세요. 각 후보는 검증을 통과하거나 실패 상태여야 합니다.")
        selected = next(item for item in candidates if item["provider"] == provider)
        if not selected["eligible"]:
            raise PipelineError("동일 기준에서 검증을 통과한 후보만 선택할 수 있습니다.")
        return {"provider": provider, "commit": selected["commit"], "base_commit": record["base_commit"]}
