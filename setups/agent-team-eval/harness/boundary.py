"""Which login may see which task (R5, D7).

A login lists the data classes it may see. The two work classes, `work-code` and
`work-customer-data`, only count once the owner has recorded both checks for that login:
the employer's AI-use policy allows it (`ai_use_policy`) and model training on its data is
off (`training_off`). This holds on every login, so a missing check fails closed.
"""

from __future__ import annotations

from harness.config import DATA_CLASSES, Login

WORK_CLASSES = frozenset({"work-code", "work-customer-data"})


class BoundaryError(Exception):
    """A task may not run on a login. The message names the login and the missing class."""


def missing_checks(login: Login) -> list[str]:
    """The checks not yet true for `login`; both must be true before a work class counts."""
    return [name for name, done in (("ai_use_policy", login.ai_use_policy), ("training_off", login.training_off)) if not done]


def effective_classes(login: Login) -> frozenset[str]:
    """The data classes the login may see now: its listed classes, less any work class
    whose checks are not both recorded."""
    listed = frozenset(login.classes)
    if login.ai_use_policy and login.training_off:
        return listed
    return listed - WORK_CLASSES


def check(login: Login, task_class: str) -> None:
    """Return if `login` may run a task of `task_class`; raise BoundaryError otherwise."""
    if task_class not in DATA_CLASSES:
        raise BoundaryError(
            f"task has unknown data class {task_class!r}; known classes: {', '.join(DATA_CLASSES)}"
        )
    if task_class in effective_classes(login):
        return
    if task_class not in login.classes:
        raise BoundaryError(
            f"login {login.name!r} may not run a {task_class!r} task: it does not list {task_class!r}"
        )
    raise BoundaryError(
        f"login {login.name!r} may not run a {task_class!r} task: it lists {task_class!r}, "
        f"but work classes need ai_use_policy and training_off both true; still false: {', '.join(missing_checks(login))}"
    )
