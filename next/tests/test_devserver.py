"""The stubbed dev server (tools/devserver.py) answers every step.

README tells a new reader to start with it. It broke silently when
_gate_answer took the step's name: the second step answered 500, and nothing
in the suite ran the stubs.
"""
from __future__ import annotations

import os
import subprocess
import sys

NEXT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))

# In its own process: the stubs replace the app's view functions, which the
# other tests share.
CODE = """
import sys
sys.path.insert(0, 'tools')
import devserver
devserver.install_stubs()
client = devserver.A.app.test_client()
for step in ('intake', 'emap', 'baslinje', 'evidens/plan', 'evidens', 'kalkyl', 'qa', 'rapport'):
    for body in ({}, {'feedback': True}):
        print('STEP', step, client.post('/api/' + step, json=body).status_code)
"""


def test_every_stubbed_step_answers():
    env = {**os.environ, 'CAIA_DEV_OPEN': '1', 'CAIA_INSECURE_COOKIE': '1'}
    run = subprocess.run([sys.executable, '-c', CODE], cwd=NEXT, env=env,
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr[-2000:]
    answers = [line.split()[1:] for line in run.stdout.splitlines() if line.startswith('STEP ')]
    assert len(answers) == 16
    assert [a for a in answers if a[1] != '200'] == []
