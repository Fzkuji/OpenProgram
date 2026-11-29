"""The browser pages' rows in the session resource database when the Worker that held them is gone."""
from __future__ import annotations

import sqlite3
import time


def end_previous_process(db: sqlite3.Connection) -> int:
    """Pages live in an earlier Worker are no longer reachable: they become
    unavailable, to be restored, and nothing is paused on them. Returns how
    many pages it ended."""
    ended = db.execute(
        """UPDATE browser_resources SET live=0, lifecycle='unavailable',
        sequence=sequence+1, connection_generation=0, updated_at=?
        WHERE live=1 AND lifecycle NOT IN ('closed','superseded')""",
        (time.time(),),
    ).rowcount
    db.execute(
        """UPDATE browser_resource_control SET control_state='idle',
        pause_command_id=NULL, pause_execution_id=NULL
        WHERE resource_id IN (
            SELECT resource_id FROM browser_resources
            WHERE lifecycle='unavailable' AND live=0
        )"""
    )
    return ended
