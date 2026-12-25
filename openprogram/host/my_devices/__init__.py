"""My devices: the one list of a person's computers and phones that all of them share.

Each computer keeps the list itself (``store``) and passes it to the
devices in it; no server holds it. It is made of two facts, "added" and
"removed", each signed by the computer that wrote it with its own key
(``key``, ``facts``). A device is known by that key: its name, address,
hardware id and account never decide anything. Which facts count is
decided by one rule (``rules``), so that computers that have heard the
same facts and answers hold the same list.

The list says who belongs together. What opens a door is still a
credential per pair of devices (``interfaces/server/device_access.py``).

Design: docs/reference/design/integrations/remote-openprogram.html
"""
