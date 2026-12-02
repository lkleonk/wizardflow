"""Recording mistakes must be visible without any logging setup."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from wizardflow import WizardFlowError
from helpers import _new

SRC = Path(__file__).resolve().parents[1] / "src"

TYPO = """
import sys, logging, wizardflow
{setup}
t = wizardflow.init(nodes=["a"], output_dir=sys.argv[1])
for i in range(3):
    with t.workflow() as run:
        with run.node("typo") as node:
            node.log_input(i)
"""


def _stderr(tmp_path, setup=""):
    return subprocess.run(
        [sys.executable, "-c", TYPO.format(setup=setup), str(tmp_path)],
        env={**os.environ, "PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        check=True,
    ).stderr


def test_warning_reaches_stderr_once(tmp_path):
    assert _stderr(tmp_path).splitlines() == [
        "wizardflow: Unknown node 'typo'. Declared nodes: ['a']; ignored"
    ]


@pytest.mark.parametrize(
    "setup, lines",
    [
        ("logging.basicConfig()", 1),
        ("logging.getLogger('wizardflow').addHandler(logging.StreamHandler())", 1),
        ("logging.getLogger('wizardflow').addHandler(logging.NullHandler())", 0),
        ("logging.getLogger('wizardflow').setLevel(logging.ERROR)", 0),
    ],
)
def test_app_logging_takes_over(tmp_path, setup, lines):
    assert len(_stderr(tmp_path, setup).splitlines()) == lines


def test_raise_mode_covers_node_scopes(tmp_path):
    client = _new(tmp_path, nodes=["a"], on_error="raise")
    with pytest.raises(WizardFlowError, match="Unknown node 'typo'"):
        with client.node("m", "typo"):
            pass
    with pytest.raises(WizardFlowError, match="Unknown node 'typo'"):
        client.end_node("m", "typo")


def test_app_error_in_unknown_node_is_kept(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    with pytest.raises(ValueError, match="app error"):
        with client.node("m", "typo"):
            raise ValueError("app error")
