"""Immutable workflow and comparison contracts stored with each Run."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from .errors import PipelineError

if TYPE_CHECKING:
    from .state.execution import WorkTask
    from .state.run import RunState


def contract_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class WorkflowRevision:
    name: str
    version: int
    reproduce: str
    fix: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", self.name):
            raise ValueError("워크플로 이름은 영문 소문자·숫자·하이픈으로 작성해 주세요.")
        if type(self.version) is not int or not 1 <= self.version <= 999999:
            raise ValueError("워크플로 버전은 1 이상의 정수여야 합니다.")
        for guidance in (self.reproduce, self.fix):
            if not isinstance(guidance, str) or not guidance.strip() or len(guidance) > 2000 or "\0" in guidance:
                raise ValueError("단계별 지침을 1~2,000자로 입력해 주세요.")

    @property
    def reference(self) -> str:
        return f"{self.name}@{self.version}"


BUG_FIX = WorkflowRevision(
    "bug-fix", 1,
    "기존 동작을 수정하기 전에 합의한 실패 증상을 재현하세요. 재현 확인 명령은 증상이 실제로 관측된 경우에만 성공해야 합니다.",
    "재현 증상을 수정하고 합의한 정상 동작과 유지할 동작을 검사하세요.",
)


@dataclass(frozen=True, slots=True)
class ProductionPolicy:
    verify_commands: tuple[tuple[str, ...], ...]
    workflow: WorkflowRevision | None = None
    comparison_id: str = ""
    provider: str = ""
    request_digest: str = ""
    plan_digest: str = ""
    selected_commit: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ProductionPolicy:
        return cls(
            verify_commands=tuple(tuple(command) for command in raw["verify_commands"]),
            workflow=WorkflowRevision(**raw["workflow"]) if raw.get("workflow") is not None else None,
            comparison_id=raw.get("comparison_id", ""), provider=raw.get("provider", ""), request_digest=raw.get("request_digest", ""),
            plan_digest=raw["plan_digest"], selected_commit=raw.get("selected_commit", ""),
        )

    @staticmethod
    def task_digest(tasks: list[WorkTask]) -> str:
        return contract_digest([
            [task.id, task.title, task.description, task.capabilities, task.dependencies, task.is_prerequisite, task.acceptance_criteria,
             task.expected_paths, task.forbidden_paths, task.verify_commands, task.risk_level]
            for task in tasks
        ])

    def freeze(self, tasks: list[WorkTask]) -> ProductionPolicy:
        frozen = replace(self, plan_digest=self.task_digest(tasks))
        frozen.check_tasks(tasks)
        return frozen

    def check_tasks(self, tasks: list[WorkTask]) -> None:
        if self.plan_digest != self.task_digest(tasks):
            raise PipelineError("제작 워크플로 또는 후보안의 승인된 작업 기준이 바뀌었습니다. 새 작업을 제출해 주세요.")
        for task in tasks:
            self.check_provider(task.provider_id)
        if self.workflow and any(not task.reviewer_provider_id or task.provider_id == task.reviewer_provider_id for task in tasks):
            raise PipelineError("워크플로는 구현 AI와 다른 공급자의 리뷰를 요구합니다.")

    def check_provider(self, provider: str) -> None:
        if self.provider and provider != self.provider:
            raise PipelineError("비교 후보에 고정한 구현 AI를 변경하려면 새 비교를 제출해 주세요.")


def require_production_evidence(state: RunState) -> None:
    policy = state.production_policy
    if policy is None:
        return
    policy.check_tasks(state.tasks)
    for task in state.tasks:
        require_task_evidence(task, require_review=policy.workflow is not None)


def require_task_evidence(task: WorkTask, *, require_review: bool) -> None:
    record = next((result for result in reversed(task.result_history) if result.result_commit == task.completed_commit), None)
    if not task.completed_commit or record is None or record.verification_status != "passed" or not all(
        list(command) in record.passed_commands for command in task.verify_commands
    ):
        raise PipelineError(f"{task.id}의 완료 커밋에서 필수 검사 통과 근거를 확인할 수 없습니다.")
    if require_review and task.review_status != "approved":
        raise PipelineError(f"{task.id}의 독립 리뷰 통과 기록이 필요합니다.")


def require_production_delivery(state: RunState) -> None:
    policy = state.production_policy
    if policy and policy.comparison_id:
        if (not policy.selected_commit or policy.selected_commit != state.verified_integration_head
                or state.verified_main_head != state.base_commit):
            raise PipelineError("비교에서 선택한 검증 커밋만 Push 또는 Main에 반영할 수 있습니다.")
    require_production_evidence(state)
