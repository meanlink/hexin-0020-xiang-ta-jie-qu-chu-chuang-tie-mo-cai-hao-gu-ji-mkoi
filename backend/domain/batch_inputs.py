from typing import Annotated

from pydantic import Field

from domain.vocabulary import Code, Input

MAX_BATCH_WINDOWS = 20


class BatchWindow(Input):
    window_code: Code
    window_revision: Annotated[int, Field(ge=1)]


class CreateBatch(Input):
    idempotency_key: Annotated[str, Field(min_length=8, max_length=80)]
    windows: Annotated[list[BatchWindow], Field(min_length=1, max_length=MAX_BATCH_WINDOWS)]


class ConfirmBatch(Input):
    idempotency_key: Annotated[str, Field(min_length=8, max_length=80)]
