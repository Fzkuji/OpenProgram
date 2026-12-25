"""The knowledge tool in a process that has only started."""
import subprocess
import sys


def test_the_tool_is_there_in_a_new_process_that_never_used_the_command():
    asked = "from openprogram.programs import agent_tools; print('search_knowledge' in [t.name for t in agent_tools(toolset='full')])"
    done = subprocess.run([sys.executable, "-c", asked], capture_output=True, text=True, timeout=120)
    assert done.stdout.split()[-1:] == ["True"], done.stderr
