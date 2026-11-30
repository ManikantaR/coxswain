"""Issue #173: live updates must not wipe a half-typed note (cards update in place).

The board JS lives in a string in board.py, so these tests (a) assert the structure of that JS and
(b) run the extracted pure helpers (`cardKey`, `cardBusy`) under node when it is available.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-board-live-"))

import board  # noqa: E402

NODE = shutil.which("node")


def _fn(name: str) -> str:
    """Source of a top-level one-line `function name(...){...}` from the board JS."""
    m = re.search(r"^function " + name + r"\(.*$", board._HTML, re.M)
    assert m, name
    return m.group(0)


def test_static_structure():
    h = board._HTML
    assert "function cardKey" in h and "function cardBusy" in h
    assert "function bindCard" in h
    assert "planOpen" in h
    assert "Copied ✓" in h and "2000" in h
    assert "b.innerHTML=h" not in h  # no wholesale rebuild of task cards
    assert "data-id=" in h


def _run(script: str) -> dict:
    prog = _fn("cardKey") + "\n" + _fn("cardBusy") + "\n" + script
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "t.js")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(prog)
        out = subprocess.run([NODE, f], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


_STUB = """
function mkCard(noteValue, focused){
  const note={value:noteValue,tagName:'INPUT'};
  const el={contains:x=>x===note&&focused,
    querySelector:sel=>sel==='.rsnote'?note:null};
  global.document={activeElement:focused?note:null};
  return el;
}
const task=(ts)=>({id:'task-test-1',lane:'agy',state:'waiting_agy',agy_status:{ts:ts,action:'x'}});
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_status_tick_changes_key_but_card_with_note_is_busy():
    r = _run(
        _STUB
        + """
const k1=cardKey(task(100)), k2=cardKey(task(101));
console.log(JSON.stringify({keyChanged:k1!==k2, busy:cardBusy(mkCard('draft note',false))}));
"""
    )
    # a status tick re-keys the card, but the guard stops it being replaced while a note is typed
    assert r == {"keyChanged": True, "busy": True}


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_empty_note_and_no_focus_is_not_busy():
    r = _run(_STUB + "console.log(JSON.stringify({busy:cardBusy(mkCard('',false))}));")
    assert r == {"busy": False}


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_focused_input_is_busy_and_key_is_stable():
    r = _run(
        _STUB
        + """
console.log(JSON.stringify({busy:cardBusy(mkCard('',true)),stable:cardKey(task(100))===cardKey(task(100))}));
"""
    )
    assert r == {"busy": True, "stable": True}


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_whole_script_parses():
    blocks = re.findall(r"<script>(.*?)</script>", board._HTML, re.S)
    assert blocks
    with tempfile.TemporaryDirectory() as d:
        for n, js in enumerate(blocks):
            f = os.path.join(d, f"s{n}.js")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(js)
            subprocess.run([NODE, "--check", f], check=True, capture_output=True, timeout=30)


if __name__ == "__main__":
    # coxd tests are also run as plain scripts: `python coxd/test_board_live_update.py`
    for _name, _fn_ in sorted(globals().items()):
        if _name.startswith("test_") and callable(_fn_):
            if NODE is None and _name != "test_static_structure":
                continue
            _fn_()
            print("ok", _name)
