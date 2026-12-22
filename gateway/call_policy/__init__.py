"""Platform-neutral conversation rules for live voice calls, shared by every call adapter.

Pure logic with no platform imports: an adapter feeds in what it observes (audio present, time)
and acts on what comes back. Modules:

- ``barge_in``: when someone talking over the bot ducks the bot's speech, stops it, or is only a
  backchannel ("mm-hmm") that leaves it playing.
- ``announcements``: results that arrive mid-call wait, in order, for a pause before they are spoken.
"""
