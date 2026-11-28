from pydantic import BaseModel, ConfigDict, Field


class BreakageCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    piece_ids: list[str] = Field(min_length=1, max_length=240)


class RepairRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    request_id: str = Field(min_length=1, max_length=80)
    expected_hash: str | None = Field(default=None, min_length=16, max_length=64)


class BagInfo(BaseModel):
    run_id: int
    bag_id: str
    group_id: str
    status: str
    original_pieces: int
    pieces: list[str]
    ward_distance: float
    claimed_at: str | None
