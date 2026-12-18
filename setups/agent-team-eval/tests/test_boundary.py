"""R5 and D7: a run only goes to a login that may see the task's data class."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.boundary import BoundaryError, check, effective_classes
from harness.config import Login

ALL = ("public", "personal", "work-code", "work-customer-data")


def login(name="personal", classes=("public", "personal", "work-code"), ai_use_policy=False, training_off=False):
    return Login(
        name=name,
        config_dir=Path("/nowhere"),
        classes=tuple(classes),
        ai_use_policy=ai_use_policy,
        training_off=training_off,
    )


def test_work_code_on_the_personal_login_without_its_checks_is_refused_with_the_class_named():
    with pytest.raises(BoundaryError) as refused:
        check(login(), "work-code")

    message = str(refused.value)
    assert "'personal'" in message
    assert "work-code" in message
    assert "ai_use_policy" in message and "training_off" in message


@pytest.mark.parametrize("ai_use_policy, training_off", [(True, False), (False, True)])
def test_one_check_is_not_enough_for_work_code(ai_use_policy, training_off):
    with pytest.raises(BoundaryError, match="work-code"):
        check(login(ai_use_policy=ai_use_policy, training_off=training_off), "work-code")


def test_work_code_is_allowed_once_both_checks_are_recorded():
    check(login(ai_use_policy=True, training_off=True), "work-code")


def test_a_login_that_does_not_list_work_code_is_refused_even_with_both_checks():
    with pytest.raises(BoundaryError, match="does not list 'work-code'"):
        check(login(classes=("public",), ai_use_policy=True, training_off=True), "work-code")


@pytest.mark.parametrize(
    "who",
    [
        login(classes=("public", "personal", "work-code"), ai_use_policy=True, training_off=True),
        login(classes=("public",)),
        login(classes=()),
    ],
)
def test_work_customer_data_is_refused_on_every_login_without_it(who):
    with pytest.raises(BoundaryError, match="work-customer-data"):
        check(who, "work-customer-data")


def test_work_customer_data_is_allowed_where_listed_and_both_checks_are_recorded():
    check(login("work", classes=ALL, ai_use_policy=True, training_off=True), "work-customer-data")


def test_work_customer_data_also_needs_both_checks():
    with pytest.raises(BoundaryError, match="work-customer-data"):
        check(login("work", classes=ALL), "work-customer-data")


@pytest.mark.parametrize("task_class", ["public", "personal"])
def test_listed_non_work_classes_need_no_checks(task_class):
    check(login(), task_class)


def test_an_unknown_task_class_is_refused():
    with pytest.raises(BoundaryError, match="unknown data class 'secret'"):
        check(login(classes=ALL, ai_use_policy=True, training_off=True), "secret")


def test_effective_classes_drop_the_work_classes_until_both_checks_are_true():
    assert effective_classes(login(classes=ALL)) == {"public", "personal"}
    assert effective_classes(login(classes=ALL, ai_use_policy=True, training_off=True)) == set(ALL)


def test_the_example_config_logins_behave_as_d7_says(tmp_path):
    from conftest import SETUP_DIR
    from harness.config import load_config

    logins = load_config(SETUP_DIR / "config.example.toml", data_dir=tmp_path).logins

    with pytest.raises(BoundaryError, match="work-code"):
        check(logins["personal"], "work-code")
    check(logins["work"], "work-code")
    check(logins["work"], "work-customer-data")
