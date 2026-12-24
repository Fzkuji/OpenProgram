"""Helper processes for work that grows with the data on this computer.

Reading other apps' transcripts, measuring session folders and walking project
folders are pure Python over many files. In a Worker thread they take the
interpreter from replies and lists; here they run in child processes at low
priority. ``bulk`` runs finite jobs and is started when one needs it. ``follow``
reads what other apps write, for as long as their conversations are followed.
``docs`` and ``backup`` are started for one job that takes long: the documentation
site of a source checkout, and a backup of the profile (``service.own_process``).

  jobs.py      the fixed table of jobs: name, function, process, time limit
  service.py   the Worker's side: queue, supervision, the calls routes make
  index_refresh.py  the Worker's side of the search index: which conversations to send
  conversations.py  the Worker's side of the conversion of old conversations, and of their upkeep
  upkeep.py    those two jobs: convert, end purges, check files, compare the list
  __main__.py  a child: ``python -m openprogram.operations.utility_host bulk``

A job returns what it read, and the Worker writes from the answer. These write
themselves: ``index.refresh`` the search index and the facts, which can be made again, the
``conversations`` jobs the records, under the lock every writer of a record takes, and
``docs.build`` and ``backup.make`` the site and the archive. No job
writes what a turn says or a project.
docs/reference/design/runtime/operations/worker-processes.html
"""
