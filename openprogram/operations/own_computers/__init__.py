"""The person's own paired computers: one setup on all of them, and a conversation that moves between them.

Two computers belong together once one is paired with the other in Settings >
Devices (``host.machines.peer``): the first holds a device credential of the
second, with its owner's access. Everything here goes over that credential.
The computer that holds it does the work in both directions, so nothing runs
on the other one but its answers. A computer known only to the mesh has the
limited rights of a mesh node and is no own computer here.

  * ``items``        — what can be shared, read and written one item at a time.
  * ``kept``         — what is remembered: per computer what is shared and what
                       both had last, and the runs that can be undone.
  * ``computer``     — asking the other computer.
  * ``answers``      — what this computer answers to the one that compares.
  * ``sharing``      — comparing the two, carrying it out, undoing it.
  * ``project_files`` — the project of a conversation: its commits and
                       uncommitted files as one file, and their place on the
                       computer they arrive on.
  * ``conversation`` — a conversation as a file, and one made of such a file.
  * ``departures``   — handing one over.
  * ``arrivals``     — receiving one.
  * ``moves``        — moving a conversation, from here or to here.
  * ``words``        — the refusals in Chinese.

``docs/reference/design/integrations/own-computers.html``
"""
