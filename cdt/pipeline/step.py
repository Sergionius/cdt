from typing import Protocol

from .context import PipelineContext


class Step(Protocol):
    # Read-only protocol member: step groups expose ``name`` as a property,
    # while concrete steps use a settable attribute. Both satisfy a property
    # member; only name reassignment is disallowed, and nothing reassigns it.
    @property
    def name(self) -> str:
        ...

    def run(self, ctx: PipelineContext) -> None:
        ...
