"""The frames of a send, a command and a question: one definition of their fields.

Holds the ``chat`` command and what answers it (``chat_ack``, the refusal,
the turn's result or error), ``execution.command.updated``, ``question.*``,
``history_fragment``, and ``my_devices`` with its view and edits. The commands themselves are in
``runtime/execution/control/command_schema.py``; transcript rows are in
``transcript/schema.py``. ``scripts/generators/wire_types.py`` generates the
TypeScript and Swift types from both command and frame definitions.

A frame that is not here is typed where it is read. It moves here when it is
next changed.
"""
# No ``from __future__ import annotations``: see ``command_schema.py``.
from typing import Any, Literal, NotRequired, TypedDict


class ClientIdentity(TypedDict):
    name: str
    version: NotRequired[str]


class Attachment(TypedDict):
    # The bytes, base64.
    data: str
    type: NotRequired[str]
    media_type: NotRequired[str]
    filename: NotRequired[str]
    source_path: NotRequired[str]
    voice: NotRequired[bool]
    duration_ms: NotRequired[int]


class CompareColumn(TypedDict):
    # ``provider/model``.
    model: str
    effort: NotRequired[str]


class CompareRequest(TypedDict):
    """Two to four models that answer the message, each on a branch of its own."""

    columns: list[CompareColumn]
    tools: NotRequired[Literal["none", "read_only"]]


class ChatCommand(TypedDict):
    """One message to an Agent. The Worker ignores a field it does not know."""

    action: Literal["chat"]
    text: str
    session_id: NotRequired[str | None]
    # Correlates gateway errors to a single delivery attempt.
    request_id: NotRequired[str]
    # Identifies the logical send (1 to 128 characters) across retries.
    client_request_id: NotRequired[str]
    # The Worker keeps the message while its branch is busy (capability
    # ``waiting_messages``). Read only with ``client_request_id``. The branch
    # it goes to is ``branch_id``, else ``expected_branch_id``.
    wait: NotRequired[bool]
    # With ``wait``: the running turn reads the message at its next step.
    now: NotRequired[bool]
    client: NotRequired[ClientIdentity]
    agent_id: NotRequired[str]
    project_id: NotRequired[str]
    # Make the conversation private. Read only with its first message.
    private: NotRequired[bool]
    branch_id: NotRequired[str]
    expected_branch_id: NotRequired[str | None]
    attachments: NotRequired[list[Attachment]]
    text_elements: NotRequired[list[dict[str, Any]]]
    # The id of a finished demonstration recording.
    recording: NotRequired[str]
    application_note: NotRequired[str]
    surface: NotRequired[dict[str, Any]]
    # Settings the message changes on its branch.
    thinking_effort: NotRequired[str | None]
    exec_thinking_effort: NotRequired[str]
    web_search: NotRequired[bool]
    permission_mode: NotRequired[str]
    sandbox_enabled: NotRequired[bool]
    service_tier: NotRequired[str]
    additional_working_dirs: NotRequired[list[Any]]
    # The knowledge collections chosen for a draft, by id. Sent with its first message.
    knowledge: NotRequired[list[str]]
    # Settings of this turn only.
    turn_model: NotRequired[str]
    turn_effort: NotRequired[str]
    turn_permission_mode: NotRequired[str]
    turn_no_web: NotRequired[bool]
    compare: NotRequired[CompareRequest]
    interaction: NotRequired[Literal["non-interactive"]]
    response_format: NotRequired[Any]
    max_iterations: NotRequired[int]
    idempotency_key: NotRequired[str]
    # A conversation with an Agent that is tried out or runs with other settings.
    agent_trial: NotRequired[bool]
    agent_config: NotRequired[dict[str, Any]]
    agent_overrides: NotRequired[dict[str, Any]]
    # The channel a new conversation belongs to.
    channel: NotRequired[str]
    account_id: NotRequired[str]
    peer: NotRequired[str]


class WaitingMessageCommand(TypedDict):
    """Change one message that waits. Answered by ``waiting_messages`` with the same ``request_id``."""

    action: Literal["waiting_message"]
    session_id: str
    # The ``client_request_id`` of the message.
    id: str
    request_id: str
    # ``edit`` without ``text``, ``files`` and ``attachments`` opens an edit: the message does not start until an
    # ``edit`` with one of them, any other change or the end of the connection. ``release`` also gives an edit up.
    do: Literal["edit", "hold", "release", "withdraw", "move", "now", "start"]
    # ``edit``: the whole new text.
    text: NotRequired[str]
    # ``edit``: the ``path`` of each file that stays; left out, all stay.
    files: NotRequired[list[str]]
    # ``edit``: files to add.
    attachments: NotRequired[list[Attachment]]
    # ``move``: the id of the message it is put before; left out, it goes to the end.
    before: NotRequired[str]


class MyDevicesCommand(TypedDict):
    """A paired device to this computer: who it is, the proof of its key, its card, the list.

    Once per connection it names itself (``me``), and with the capability ``device_keys`` also its ``key`` and a
    ``nonce``; then it proves the key (``bind``). The other fields count only after that."""

    action: Literal["my_devices"]
    request_id: NotRequired[str]
    # ``id``, ``kind``, ``name``, ``system``, ``machine`` and ``profile``, as the device says them.
    me: NotRequired[dict[str, str]]
    # The 43 characters of its public key, and 32 random bytes in base64url.
    key: NotRequired[str]
    nonce: NotRequired[str]
    # Its signature for ``bind-client`` over both keys, both nonces and the id of its entry.
    bind: NotRequired[str]
    # Signed envelopes, ``b`` and ``s``, are passed on as they came (``host/my_devices/facts.py``).
    card: NotRequired[dict[str, str]]
    # Whether the person counts the receiver among their own devices, null when never asked.
    mine: NotRequired[bool | None]
    # A ``DeviceList``.
    list: NotRequired[dict[str, Any]]


class MyDevicesViewCommand(TypedDict):
    """Asks for the list of my devices as a screen shows it."""

    action: Literal["my_devices_view"]
    request_id: NotRequired[str]


class MyDevicesEditCommand(TypedDict):
    """What the person decided about the list. The answer is the new view."""

    action: Literal["my_devices_edit"]
    do: Literal["add", "remove", "yes", "no", "connect_all", "only", "start_again", "leave"]
    request_id: NotRequired[str]
    # The device to add or remove.
    key: NotRequired[str]
    # The question or the piece of news that is answered.
    of: NotRequired[str]
    # Of the devices asked about, those that are the person's own.
    keys: NotRequired[list[str]]
    # The person lost the device that is removed.
    lost: NotRequired[bool]


class ServerHost(TypedDict):
    # Permanent: of this OpenProgram, and of the computer it and other profiles run on ("" unknown).
    id: str
    machine: str
    name: str
    system: str
    # The named profile, such as "dev", or "" for the usual one; missing from an older version.
    profile: NotRequired[str]


class ServerIdentity(TypedDict):
    name: str
    version: str
    protocol: int
    capabilities: list[str]
    host: ServerHost


class FirstRead(TypedDict):
    """The newest turns, for a socket that holds no view of the conversation."""

    turns: list[dict[str, Any]]
    window: dict[str, Any]


class ChatAck(TypedDict):
    """The Worker took the send. A slash command that starts no run is answered without an ack."""

    session_id: str
    # Missing when another computer's Worker runs the turn.
    msg_id: NotRequired[str]
    client_request_id: NotRequired[str]
    # The message as stored.
    text: NotRequired[str]
    audioAttachments: NotRequired[list[dict[str, Any]]]
    reply_id: NotRequired[str]
    execution_id: NotRequired[str]
    status_version: NotRequired[int]
    permission_mode: NotRequired[str | None]
    branch_id: NotRequired[str]
    # The branch recorded at admission, even if it was current.
    admitted_branch_id: NotRequired[str]
    starts_goal: NotRequired[bool]
    server: NotRequired[ServerIdentity]
    first_read: NotRequired[FirstRead]
    function_run: NotRequired[bool]
    retry_request_id: NotRequired[str | None]
    # The background job whose turn it is.
    job_id: NotRequired[str]
    machine_id: NotRequired[str]


class WaitingFile(TypedDict):
    name: str
    # Where the Worker has it, as the marker in the text names it.
    path: str
    media_type: NotRequired[str]
    size: NotRequired[int]


class WaitingMessage(TypedDict):
    """A person's message that waits for its turn. Its ``id`` is the send's ``client_request_id``; the message
    in the transcript has the same one, so a client hides an entry it already shows there."""

    id: str
    # "" in a conversation without a recorded branch.
    branch_id: str
    # With a marker for each file, as a message in the transcript has it.
    text: str
    files: list[WaitingFile]
    # The models it goes to, when it goes to several.
    compare: NotRequired[CompareRequest]
    # Seconds.
    queued_at: float
    # ``into_turn``: the running turn is to read it. ``held``: it does not start until the person releases it.
    state: Literal["waiting", "into_turn", "held"]
    # What it waits for; left out when it starts now. ``answer``: a question or an approval is open.
    waits_for: NotRequired[Literal["turn", "answer", "limit", "archived", "restart"]]
    # With ``limit``: when it goes on, in seconds.
    until: NotRequired[float]
    # Why it is held: ``held`` and ``stopped`` (a person did that), ``branch_gone``, or the code its start was refused with.
    code: NotRequired[str]
    # A sentence to show: why it is held, or why it did not go into the running turn.
    note: NotRequired[str]
    # A client has it open for editing.
    editing: NotRequired[bool]


class ChatWaiting(TypedDict):
    """The Worker keeps the message until its branch is free. Instead of ``chat_ack``."""

    session_id: str
    client_request_id: str
    message: WaitingMessage


class WaitingMessages(TypedDict):
    """All messages of a person that wait in a conversation, in their order. ``session_loaded`` has ``revision``
    and ``messages`` in its field ``waiting_messages``."""

    session_id: str
    # Only grows. An older list than the one shown is ignored.
    revision: int
    messages: list[WaitingMessage]
    # In the answer to ``waiting_message`` only.
    request_id: NotRequired[str]
    # The change was not made: ``waiting_message_gone`` (it started or was withdrawn), ``waiting_message_taken`` (the
    # running turn has read it), ``forbidden``, or the refusal of the new text or files.
    code: NotRequired[str]
    error: NotRequired[str]


class ChatRefusal(TypedDict):
    """The send started no turn; ``code`` says why."""

    type: Literal["error"]
    session_id: str | None
    msg_id: str
    code: str
    content: str
    timestamp: float
    client_request_id: NotRequired[str]
    # The text to send again; left out when it must not be queued.
    retry_query: NotRequired[str]
    # The execution that holds the conversation, or the first one of a repeated send.
    execution_id: NotRequired[str]
    branch_id: NotRequired[str]
    # Repeating a known request reports its original receipt. The error's
    # own msg_id identifies this response, never the admitted message.
    original_msg_id: NotRequired[str]
    admitted_branch_id: NotRequired[str]
    status: NotRequired[str]
    status_version: NotRequired[int]
    retry_after_ms: NotRequired[int]
    op_id: NotRequired[str]
    display: NotRequired[str]
    kind: NotRequired[str]
    retryable: NotRequired[bool]
    issues: NotRequired[list[Any]]


class AccessRefusal(TypedDict):
    """The connection's access does not cover a command, so its handler never started.

    The identifiers are the command's own, each only when it carried a usable
    one. A frame of this type with ``data`` is something else: a turn's stream
    error on another paired computer. ``interfaces/send_refusal.py`` reads it."""

    type: Literal["error"]
    error: Literal["forbidden"]
    action: str
    # Names scopes and tenants: for logs, never for the user.
    detail: str
    request_id: NotRequired[str]
    session_id: NotRequired[str]
    client_request_id: NotRequired[str]


class TurnUsage(TypedDict):
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    provider_request_count: int


class TurnResult(TypedDict):
    """The turn, or the function run, ended with a reply."""

    type: Literal["result"]
    session_id: str
    # Missing when another computer's Worker ran the turn.
    msg_id: NotRequired[str]
    assistant_msg_id: NotRequired[str]
    # The reply's transcript row.
    row_id: NotRequired[str]
    content: NotRequired[str]
    blocks: NotRequired[list[dict[str, Any]]]
    structured_output: NotRequired[Any]
    structured_output_mode: NotRequired[str]
    usage: NotRequired[TurnUsage]
    # A stop hook goes on in another turn: the run is not over.
    turn_continues: NotRequired[bool]
    wire_facts: NotRequired[list[Any]]
    branch_id: NotRequired[str]
    timestamp: NotRequired[float]
    function: NotRequired[str]
    display: NotRequired[str]
    job_id: NotRequired[str]
    machine_id: NotRequired[str]


class TurnError(TypedDict):
    """The turn, or the function run, ended without a reply."""

    type: Literal["error"]
    session_id: str
    # Missing when another computer's Worker ran the turn.
    msg_id: NotRequired[str]
    content: str
    error_detail: NotRequired[str]
    # What happened, in one sentence (``state/messages/failure_text.py``).
    error_headline: NotRequired[str]
    error_headline_zh: NotRequired[str]
    # The reply that became an error row.
    row_id: NotRequired[str]
    reason: NotRequired[str | None]
    reason_code: NotRequired[str]
    retryable: NotRequired[bool | None]
    retry_after_s: NotRequired[float | None]
    kind: NotRequired[str | None]
    # Which limit or refusal stopped the model's call (``failure_cause``).
    cause: NotRequired[dict[str, Any] | None]
    code: NotRequired[str]
    issues: NotRequired[list[Any]]
    branch_id: NotRequired[str]
    timestamp: NotRequired[float]
    function: NotRequired[str]
    display: NotRequired[str]
    execution_id: NotRequired[str]
    client_request_id: NotRequired[str]
    retry_request_id: NotRequired[str | None]
    job_id: NotRequired[str]
    machine_id: NotRequired[str]


class CommandState(TypedDict):
    """What became of one execution command, matched by its ``command_id``."""

    command_id: str
    execution_id: str
    # ``marked``: the stop is kept for a send that is not admitted yet.
    # ``already_terminal``: a stop of an execution that had ended.
    status: Literal["accepted", "applying", "applied", "rejected", "marked", "already_terminal"]
    result_version: int | None
    rejection_code: str | None
    kind: NotRequired[str]
    expected_version: NotRequired[int]
    payload: NotRequired[dict[str, Any]]
    actor: NotRequired[dict[str, Any]]
    submitted_at: NotRequired[float]
    updated_at: NotRequired[float]
    result_json: NotRequired[dict[str, Any]]
    latest_snapshot: NotRequired[dict[str, Any]]
    session_id: NotRequired[str]
    client_request_id: NotRequired[str]
    managed_action_count: NotRequired[int]


class EventCursor(TypedDict):
    execution_id: str
    next_sequence: int
    snapshot_status_version: int


class CommandUpdate(TypedDict):
    """The same fields the frame has at its root, for a client that reads ``data``."""

    command: CommandState
    execution: NotRequired[dict[str, Any]]
    event_cursor: NotRequired[EventCursor]
    # Of a steer that was taken back.
    withdrawn: NotRequired[bool]
    type: NotRequired[Literal["execution.command.updated"]]


class SecureFormField(TypedDict):
    name: str
    label: str
    # ``password``, ``pin``, ``code``, or ``text`` for one that may be read on the screen.
    kind: str
    max_length: NotRequired[int]


class SecureForm(TypedDict):
    """What a protected form is for, read from the page or the command itself."""

    target: Literal["page", "command"]
    # Page: the host that gets the values, its page's address without its
    # query, the title, whether they travel unencrypted, whether a program on
    # this computer serves it, and the page around it when it is in a frame.
    site: NotRequired[str]
    address: NotRequired[str]
    title: NotRequired[str]
    insecure: NotRequired[bool]
    local: NotRequired[bool]
    embedded_in: NotRequired[str]
    # Command: what runs, and the last line it wrote.
    command: NotRequired[str]
    asks: NotRequired[str]
    # What the agent says it is for; everything else was read by OpenProgram.
    reason: NotRequired[str]
    fields: list[SecureFormField]


class QuestionAsked(TypedDict):
    """An approval or a question that waits for the person."""

    id: str
    session_id: str | None
    kind: str
    execution_id: str
    # A wait command returns it as ``generation``.
    wait_generation: int
    expected_version: int
    prompt: str
    options: list[Any]
    multi: bool
    allow_custom: bool
    detail: str
    schema: dict[str, Any]
    questions: list[Any]
    expires_at: float
    # Of a turn on a branch that is not the selected one.
    branch_id: NotRequired[str]
    created_at: NotRequired[float]
    allowed_scopes: NotRequired[list[str] | None]
    tool: NotRequired[str | None]
    args: NotRequired[Any]
    risk_level: NotRequired[str | None]
    # Of an approval, whose words come in English and here in Chinese.
    prompt_zh: NotRequired[str]
    options_zh: NotRequired[list[str]]
    reason: NotRequired[str]
    reason_zh: NotRequired[str]
    asked_by: NotRequired[str]
    # kind "secure_input": who asks and which fields; its values go to
    # ``POST /api/execution/wait/secure-input``, never into an answer.
    secure_form: NotRequired[SecureForm]
    visual_id: NotRequired[str]
    takeover_url: NotRequired[str]
    takeover_reason: NotRequired[str]


class QuestionReplied(TypedDict):
    """The request was answered or declined, by whichever client: its card goes."""

    id: str
    session_id: str | None
    execution_id: str


class QuestionRejected(TypedDict):
    """The request ended without an answer (a Stop, its time ran out, its run ended): its card goes."""

    id: str
    session_id: str | None
    execution_id: str
    reason: str


class HistoryFragment(TypedDict):
    """A part of the text of one large frame. Joined, the parts are that frame."""

    id: str
    index: int
    text: str
    final: bool


class DeviceList(TypedDict):
    """The list of my devices as devices hand it on; a phone keeps it unread (``host/my_devices/store.py``)."""

    id: str
    # The ids of the lists it took the place of.
    was: list[str]
    facts: list[dict[str, str]]
    good: list[str]
    cards: list[dict[str, str]]
    # The day each device was seen last, counted from 1970.
    seen: dict[str, int]
    # Which computers have heard of which removal: the numbers of the facts, by the key of the computer.
    heard: NotRequired[dict[str, list[str]]]
    # The lists the sender left with "start again": whoever is still in one of them leaves it too.
    again: NotRequired[list[str]]
    # The facts the receiver, a phone, shows when it joins a computer (``/api/auth/join``).
    join: NotRequired[list[str]]
    # The receiver takes over this list in place of its own.
    adopt: NotRequired[bool]
    # Which part this is, from 1, and of how many.
    part: NotRequired[list[int]]


class MyDevicesAnswer(TypedDict):
    """This computer to a paired device: the same fields as the command, and the proof of its own key."""

    me: NotRequired[dict[str, str]]
    key: NotRequired[str]
    nonce: NotRequired[str]
    # Its signature for ``bind-server`` over both keys, both nonces and the id of the device's entry.
    sig: NotRequired[str]
    card: NotRequired[dict[str, str]]
    mine: NotRequired[bool | None]
    list: NotRequired[DeviceList]
    # The device whose credential this is, when another one uses it.
    copy_of: NotRequired[str]
    request_id: NotRequired[str]
    action: NotRequired[str]


#: One device a card is known of. ``in`` is a word of Python, so it is written this way.
MyDevice = TypedDict("MyDevice", {
    "key": str,
    "name": str,
    # ``computer`` or ``phone``.
    "kind": str,
    "system": NotRequired[str],
    "label": NotRequired[str],
    # It is this computer.
    "here": NotRequired[bool],
    # It is in the list.
    "in": bool,
    # Its pairings here (``/api/auth/devices``) and its entry in the list of machines.
    "row_ids": NotRequired[list[str]],
    "machine_id": NotRequired[str],
    # ``none`` when no address of it answers this computer, ``started_again`` when it left the list, else "".
    "reach": NotRequired[str],
    # It was in the list this computer left with "start again", and is to be paired again.
    "again": NotRequired[bool],
    # The person said here that it is theirs, and has yet to say so on it.
    "waits": NotRequired[bool],
    # The names of the computers that have not heard yet that it was removed.
    "unaware": NotRequired[list[str]],
    # ``by`` which device it was added, ``on`` which computer, and ``at`` what time.
    "added": NotRequired[dict[str, Any] | None],
    # Its addresses, each with ``way`` and ``url``.
    "ways": NotRequired[list[dict[str, str]]],
})


class MyDevicesQuestion(TypedDict):
    """Something the person decides (``my_devices_edit`` with ``of``).

    ``add`` and ``remove``: a removed device had done this with ``id`` (``by`` it, ``on`` that computer). ``connect``:
    the device ``id`` has others as well; ``names`` is everybody who would be in. ``mine``: whose the ``devices``
    are. ``moved``: whether this is still the computer ``name``. ``again``: ``id`` is on the computer ``name`` that
    ``of`` is on, and may take its place. The key of a removed device as ``of`` closes the notice about it."""

    t: Literal["add", "remove", "connect", "mine", "moved", "again"]
    of: str
    id: NotRequired[str]
    on: NotRequired[str]
    by: NotRequired[str]
    names: NotRequired[list[str]]
    # Each with ``key``, ``name``, ``kind``, ``last_used_at`` and whether it is ``ticked`` at first.
    devices: NotRequired[list[dict[str, Any]]]
    name: NotRequired[str]


class MyDevicesNews(TypedDict):
    """Something to tell once: ``id`` was ``added`` or ``kept_out`` by the fact ``of``, or this computer ``joined``
    the list ``of`` that ``on`` offered."""

    t: Literal["added", "kept_out", "joined"]
    of: str
    id: str
    on: str
    by: str


class MyDevicesView(TypedDict):
    devices: list[MyDevice]
    questions: list[MyDevicesQuestion]
    news: list[MyDevicesNews]
    # The computer that removed this one, or "".
    removed_by: str
    # A new owner token, for the page in which the owner had this computer leave its list.
    token: NotRequired[str]


class NumberedFrame(TypedDict):
    # Numbered by the replay buffer when the frame goes to every client of a conversation.
    seq: NotRequired[int]


class ChatAckFrame(NumberedFrame):
    type: Literal["chat_ack"]
    data: ChatAck


class ChatWaitingFrame(NumberedFrame):
    type: Literal["chat_waiting"]
    data: ChatWaiting


class WaitingMessagesFrame(NumberedFrame):
    type: Literal["waiting_messages"]
    data: WaitingMessages


class ChatRefusalFrame(NumberedFrame):
    type: Literal["chat_response"]
    data: ChatRefusal


class TurnResultFrame(NumberedFrame):
    type: Literal["chat_response"]
    data: TurnResult


class TurnErrorFrame(NumberedFrame):
    type: Literal["chat_response"]
    data: TurnError


class ExecutionCommandUpdatedFrame(NumberedFrame):
    type: Literal["execution.command.updated"]
    command: CommandState
    execution: NotRequired[dict[str, Any]]
    event_cursor: NotRequired[EventCursor]
    withdrawn: NotRequired[bool]
    data: CommandUpdate


class QuestionAskedFrame(NumberedFrame):
    type: Literal["question.asked"]
    data: QuestionAsked


class QuestionRepliedFrame(NumberedFrame):
    type: Literal["question.replied"]
    data: QuestionReplied


class QuestionRejectedFrame(NumberedFrame):
    type: Literal["question.rejected"]
    data: QuestionRejected


class HistoryFragmentFrame(TypedDict):
    type: Literal["history_fragment"]
    data: HistoryFragment


class MyDevicesFrame(TypedDict):
    type: Literal["my_devices"]
    data: MyDevicesAnswer


class MyDevicesViewFrame(TypedDict):
    type: Literal["my_devices_view"]
    data: MyDevicesView
