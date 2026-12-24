"""The schema dumps ignore the order of policy roles, and nothing else."""

from __future__ import annotations

from tests.test_migrations import _sort_policy_roles


def test_dump_ignores_the_order_of_policy_roles_only() -> None:
    policy = "CREATE POLICY p ON public.t FOR SELECT TO {} USING ((b, a) = (1, 2));\n"
    ordered = _sort_policy_roles(policy.format("fa_app, fa_worker"))
    assert ordered == policy.format("fa_app, fa_worker")
    assert _sort_policy_roles(policy.format("fa_worker, fa_app")) == ordered
    assert _sort_policy_roles(policy.format("fa_app, fa_eval")) != ordered
    assert _sort_policy_roles(policy.format("fa_app")) != ordered
