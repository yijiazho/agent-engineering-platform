"""Immutable side-effect classification for Tool invocations.

The classification is derived from the Tool's declared capabilities at the
moment its ``ToolInvocation`` is created and recorded on that immutable record.
Resume uses the recorded classification and ``mutationState`` to decide whether
a failed invocation may be safely redispatched without risking a duplicate
external side effect.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import Enum
from typing import Any


class SideEffectClass(str, Enum):
    """Declared side-effect boundary of a Tool invocation."""

    LOCAL_IDEMPOTENT = "LOCAL_IDEMPOTENT"
    EXTERNAL_MUTATION = "EXTERNAL_MUTATION"
    UNKNOWN = "UNKNOWN"


class MutationState(str, Enum):
    """Observed state of an invocation's external side effect."""

    NOT_ATTEMPTED = "NOT_ATTEMPTED"
    CONFIRMED = "CONFIRMED"
    UNKNOWN = "UNKNOWN"


# Capabilities whose effects stay inside the execution sandbox or host-local
# workspace and are safe to repeat. ``docker.run`` is network-disabled by the
# Tool contract; filesystem writes and Git edits are confined to the execution
# worktree; ``git.read`` and ``github.issue.read`` do not mutate anything.
_LOCAL_CAPABILITIES = frozenset({
    "filesystem.read",
    "filesystem.write",
    "git.read",
    "docker.run",
    "github.issue.read",
})

# Capabilities that may mutate state outside the execution sandbox.
_EXTERNAL_CAPABILITIES = frozenset({
    "git.push",
    "github.create_pr",
})

_MUTATION_STATES = frozenset({item.value for item in MutationState})


def classify_capabilities(capabilities: Iterable[Any] | None) -> SideEffectClass:
    """Classify a Tool invocation from its declared capabilities.

    Unknown or ambiguous capability sets fail closed.
    """

    if isinstance(capabilities, (str, bytes)) or capabilities is None:
        return SideEffectClass.UNKNOWN
    values = frozenset(str(item) for item in capabilities if isinstance(item, str) and item)
    if not values:
        return SideEffectClass.UNKNOWN
    if values & _EXTERNAL_CAPABILITIES:
        return SideEffectClass.EXTERNAL_MUTATION
    if values <= _LOCAL_CAPABILITIES:
        return SideEffectClass.LOCAL_IDEMPOTENT
    return SideEffectClass.UNKNOWN


def side_effect_class_record(capabilities: Iterable[Any] | None) -> str:
    return classify_capabilities(capabilities).value


def normalize_mutation_state(value: Any) -> MutationState | None:
    if isinstance(value, MutationState):
        return value
    if isinstance(value, str) and value in _MUTATION_STATES:
        return MutationState(value)
    return None


def derive_mutation_state(
    *,
    side_effect_class: SideEffectClass,
    succeeded: bool,
    output: Any = None,
    failure_category: str | None = None,
) -> MutationState:
    """Derive a normalized mutation state from a Tool result.

    Explicit evidence in the Tool output wins. A failed external mutation
    without explicit evidence fails closed as ``UNKNOWN`` so resume cannot
    repeat a possibly completed remote action.
    """

    if isinstance(output, Mapping):
        direct = normalize_mutation_state(output.get("remoteMutationState"))
        if direct is not None:
            return direct
        explicit = normalize_mutation_state(output.get("mutationState"))
        if explicit is not None:
            return explicit
        failure = output.get("failure")
        if isinstance(failure, Mapping):
            nested = normalize_mutation_state(failure.get("mutationState"))
            if nested is not None:
                return nested
        if isinstance(failure_category, str):
            if failure_category == "AMBIGUOUS_MUTATION":
                return MutationState.UNKNOWN
            if failure_category == "POLICY":
                return MutationState.NOT_ATTEMPTED
    if succeeded:
        if side_effect_class is SideEffectClass.EXTERNAL_MUTATION:
            return MutationState.CONFIRMED
        return MutationState.CONFIRMED if side_effect_class is SideEffectClass.LOCAL_IDEMPOTENT else MutationState.UNKNOWN
    if side_effect_class is SideEffectClass.LOCAL_IDEMPOTENT:
        return MutationState.NOT_ATTEMPTED
    if side_effect_class is SideEffectClass.EXTERNAL_MUTATION:
        return MutationState.UNKNOWN
    return MutationState.UNKNOWN


def failed_invocation_allows_resume(invocation: Mapping[str, Any]) -> bool:
    """Return whether resume may redispatch a Task with this ToolInvocation.

    A historical invocation without ``mutationState`` always refuses. An
    external mutation that was confirmed or is unknown refuses. A local,
    network-disabled, idempotent Tool may be redisplayed. Any other side-effect
    class fails closed.
    """

    state = normalize_mutation_state(invocation.get("mutationState"))
    if state is None:
        return False
    recorded = invocation.get("sideEffectClass")
    if isinstance(recorded, str) and recorded in {item.value for item in SideEffectClass}:
        classification = SideEffectClass(recorded)
    else:
        classification = classify_capabilities(invocation.get("capabilities"))
    if classification is SideEffectClass.LOCAL_IDEMPOTENT:
        return True
    if classification is not SideEffectClass.EXTERNAL_MUTATION:
        return False
    return state is MutationState.NOT_ATTEMPTED
