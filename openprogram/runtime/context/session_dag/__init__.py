"""What becomes of the nodes a call can see: rendering them into model
messages (``render``), keeping the tail of a branch within a size (``tail``),
and copying a conversation up to one message into a session of its own
(``branch_session``). Which nodes a call can see is the store's
``openprogram.state.store.session.reading.visibility``.
"""
