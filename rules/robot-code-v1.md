Investigation prompts for Robot-Code. These are starting points, not confirmed rules; turn a prompt
into a rule only after the repository owner confirms the contract it relies on.

- When a message, topic, service or other interface changes, follow it to every producer and every
  consumer and check that both sides still agree on fields, types, units and defaults.
- When locking, threading, callbacks or timers are touched, check lock ownership, blocking calls made
  while holding a lock or inside a callback, callback scheduling, and the shutdown path.
- Review YAML, launch, deployment and interface-definition files with the same care as code: a
  renamed parameter, topic or namespace can break a component that the diff does not touch.
- For streaming changes, check sender/receiver compatibility and what happens after a disconnect,
  restart or partial message.
- Verify timing or state-transition claims against the specifications and tests in this revision.
  Do not assume numeric limits or runtime behavior from memory or from old discussions.
- Report concrete regressions with evidence. Say clearly when something is uncertain or was already
  broken before this change.
