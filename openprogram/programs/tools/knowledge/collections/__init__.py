"""Knowledge collections for the agent: the ``search_knowledge`` tool, the ``/knowledge`` command and reading documents.

  reading.py           a file or a web page as passages with their places
  updating.py          the job that brings an index up to its sources
  search_knowledge.py  the tool
  command.py           ``/knowledge`` in the Web composer, the terminal interface and the channels
"""

from . import search_knowledge

__all__ = ["search_knowledge"]
