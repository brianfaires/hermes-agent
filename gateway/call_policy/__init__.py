"""Platform-neutral conversation rules for live voice calls, shared by every call adapter
(Discord today; a Home Assistant satellite later).

Pure logic with no platform imports: an adapter feeds in what it observes (audio present, time)
and acts on what comes back; the gateway hands these objects to the adapter when it wires a call.
Modules:

- ``barge_in``: when someone talking over the bot ducks the bot's speech, stops it, or is only a
  backchannel ("mm-hmm") that leaves it playing.
- ``endpointing``: when a speaker's utterance has ended: how its live transcript ends
  (:func:`classify`), the configured wait for each class (``discord.voice_endpoint``) and the
  :class:`ListenPolicy` a call listens with.
- ``announcements``: results that arrive mid-call wait, in order, for a pause before they are spoken;
  a request nobody has answered yet is not a pause (:class:`CallRequests`), and in an active
  conversation a result is offered in one line (:func:`offer_line`).
- ``task_check_ins``: one short spoken check-in for a background task still running a minute in
  (:class:`TaskCheckIns`).
- ``trace``: the per-call timing and spend record (one log line per spoken turn, one per call).
- ``trace_wiring``: the gateway's side of a call's trace: made at join, handed to the adapter, fed
  the gateway's own marks, closed with the session cost at leave.
- ``spoken_approvals``: how a tool approval is asked aloud and what speech answers it.
- ``split_requests``: a request said in two breaths runs as one (:class:`SplitRequests`).
- ``echo``: the bot's own voice heard back through open speakers: what it said lately
  (:class:`SpokenEcho`) and the gateway's hand-off of each line it will say (``note_spoken``).
- ``command_replies``: a spoken command's reply is heard as one short line (:func:`spoken_line`)
  unless it names its own spoken form (:class:`SpokenReply`).
"""

from gateway.call_policy.announcements import offer_line
from gateway.call_policy.command_replies import SpokenReply, spoken_line
from gateway.call_policy.endpointing import EndpointWaits, ListenPolicy, Utterance, classify
from gateway.call_policy.split_requests import SplitRequests
from gateway.call_policy.task_check_ins import TaskCheckIns, check_in_line
from gateway.call_policy.trace import TURN_MARKS, CallTrace
from gateway.call_policy.trace_wiring import (
    call_trace_for,
    mark_call,
    note_tts_chars,
    note_turn_start,
    start_call_trace,
)

__all__ = [
    "TURN_MARKS",
    "CallTrace",
    "EndpointWaits",
    "ListenPolicy",
    "SplitRequests",
    "SpokenReply",
    "TaskCheckIns",
    "Utterance",
    "call_trace_for",
    "check_in_line",
    "classify",
    "mark_call",
    "note_tts_chars",
    "note_turn_start",
    "offer_line",
    "spoken_line",
    "start_call_trace",
]
