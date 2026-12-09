"""`EpochId`: the identity of one allowance window epoch, and its storage encoding.

Public: `EpochId` (`same_as`, `encode`, `decode`), `to_storage`, `from_storage`. A leaf module (imports nothing
from the package) so interfaces, core, codex and sim can all share the type.
Public: EpochId, to_storage, from_storage. Imports nothing from the package.
"""

from __future__ import annotations

from dataclasses import dataclass

EPOCH_RESET_TOLERANCE_S = 120  # observed live: the provider's reset time wobbles by about a second

_LEGACY = "legacy:"


@dataclass(frozen=True)
class EpochId:
    limit_id: str
    duration_mins: int
    resets_at: int  # epoch seconds

    def same_as(self, other: "EpochId | None", tolerance_s: int = EPOCH_RESET_TOLERANCE_S) -> bool:
        """Same limit and duration, with reset instants at most `tolerance_s` apart. Unknown (None) never matches."""
        if other is None:
            return False
        if self == other:
            return True
        return (self.limit_id == other.limit_id and self.duration_mins == other.duration_mins
                and abs(self.resets_at - other.resets_at) <= tolerance_s)

    def encode(self) -> str:
        """The stored form, e.g. `codex|10080|1797092109`."""
        if self.duration_mins == 0 and self.resets_at == 0 and self.limit_id.startswith(_LEGACY):
            return self.limit_id[len(_LEGACY):]
        return f"{self.limit_id}|{self.duration_mins}|{self.resets_at}"

    @classmethod
    def decode(cls, text: str) -> "EpochId":
        parts = text.split("|")
        if len(parts) != 3 or not parts[0]:
            raise ValueError(f"not an epoch id: {text!r}")
        try:
            return cls(parts[0], int(parts[1]), int(parts[2]))
        except ValueError as exc:
            raise ValueError(f"not an epoch id: {text!r}") from exc


def to_storage(epoch: EpochId | None) -> str | None:
    return None if epoch is None else epoch.encode()


def from_storage(text: str | None) -> EpochId | None:
    """Read a stored epoch string. A string in an older, non-standard form is kept verbatim (it only matches
    itself), so databases written before `EpochId` existed stay readable."""
    if text is None:
        return None
    try:
        return EpochId.decode(text)
    except ValueError:
        return EpochId(_LEGACY + text, 0, 0)
