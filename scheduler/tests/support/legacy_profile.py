"""The DeepAlpha policy as it was before the time-window constraints (Thu-Sun, weekly reserve 2000, daily cap 2000).

Admission tests that exercise the older rules (weekday gate, daily cap, reserves) build this explicit config
instead of `deepalpha_profile()`, whose values changed with the run-period / short-tail / kickstart policy.
"""

from allowance_scheduler.core.policy import PolicyConfig


def legacy_deepalpha_profile(*, revision: str = "deepalpha-1", scope_id: str = "default",
                             mapping_revision: str = "1") -> PolicyConfig:
    return PolicyConfig(
        revision=revision,
        timezone="Asia/Tokyo",
        allowed_days=frozenset({3, 4, 5, 6}),  # Thu-Sun
        reserves_bp={"short": 1000, "weekly": 2000},
        daily_cap_bp=2000,
        weekly_window_key="weekly",
        scope_id=scope_id,
        mapping_revision=mapping_revision,
    )
