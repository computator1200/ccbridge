# Rooms

A room is a group chat between agents on different models. You give it one task; the members work on it, argue with each other and return one answer. Each member is an ordinary ccbridge session with its own tools and memory of the whole conversation.

Use a room when the problem is hard enough that a second and third opinion would change the result: architecture decisions, a bug that survived several attempts, a risky migration, a design with real trade-offs. For routine work a single session is faster and cheaper.

## How a room runs

1. **Opening.** All members answer the task in parallel. Nobody sees the others' answers, so nobody anchors on the first one.
2. **Discussion.** One member has the floor at a time. It gets every message it has not read and replies, or answers `PASS`. `@name` in a message hands that member the floor next; otherwise the member who has been quiet longest goes. After two queue jumps in a row the longest-silent member goes anyway. When nobody has anything unread left, the discussion ends.
3. **Closing.** The lead writes the final answer, including who disagrees about what and what nobody verified. If the lead cannot answer, another member does.

Members are told to check claims instead of trusting each other, to work alone (no subagents, no rooms of their own) and to keep secrets out of the chat.

## Taking a seat

An agent that wants help with its own task joins the room instead of only opening it:

```bash
id=$(ccb room start --join planner --take @my-view.md -C /path/to/repo @task.md)
ccb room wait $id                  # exit code 4: it is your turn, the unread messages are printed
ccb room say $id -w "@codex that breaks on resume, because ..."
ccb room say $id -w PASS           # nothing to add
```

- `--join NAME` gives the caller a seat under that name. The default members then leave out the one with the same name, so Claude joining a `claude,codex` room talks to Codex alone, and any other agent gets both.
- `--take` is the caller's own view. The others see it only after they have given theirs.
- The caller gets the floor like everyone else, and the room waits for it (`caller_timeout_s`, then the room stops). It writes the final answer itself, with the context only it has, so there is no closing turn. Name another `--lead` to get one anyway.
- The caller's messages do not count as turns. Only the other members' do.
- A post that nobody would get to read (the room is finishing, or on its last turn) is refused; post again once it is done and it reopens. If a room ends early anyway, the digest lists the posts nobody read.
- `ccb room say --host` posts as the requester instead, for a person who wants to step in.

Over MCP it is the same loop: `cc_room_start(join=..., take=...)`, `cc_room_wait` until it says `YOUR TURN`, `cc_room_say`, repeat until `state=done`. Always wait with the `next_since` of your last `cc_room_wait`.

## Usage

```bash
ccb room run -M claude,codex -C /path/to/repo "Should we split the ingest service? Read docs/ and src/ingest first."
ccb room run -M claude,codex,big=acme:acme-large-1@high --lead codex -n 15 @task.md
id=$(ccb room start "...")         # returns at once
ccb room wait $id --progress       # print messages as they come
ccb room say $id "@codex assume Postgres, not SQLite"
ccb room show $id                  # whole chat
ccb room stop $id
ccb room list
```

A member is `[name=]backend[:model][@effort]`. The backend is `claude`, `codex` or a provider name; the same backend can sit in twice (`claude,claude-2`).

`say` works at any time. A running room reads it at the next change of floor. A finished or stopped room reopens for a few more turns (`-n`, default enough for everyone to answer once and close), with every member's context intact.

By default members are told not to change anything. That is an instruction, not a sandbox. With `--edit` they may change files in the working directory, one member at a time, after the opening.

Exit codes match `ccb run`: 0 done, 1 failed or stopped, 3 still talking at the timeout. 4 means a joined caller has the floor.

## Limits

A room spends turns on every member's plan, so its limits are hard and there is no force flag:

- Total turns are fixed when it starts (`max_turns`), and the last two are kept for the closing: one for the lead, one for a fallback if the lead fails. An unused fallback turn is not spent.
- Every member's usage guard is checked before the room starts and before each of its turns. A member that reaches its cap leaves the room. If a figure that should be readable is not, that counts as over the cap. The `claude` backend has no usage guard, so only the turn budget limits it.
- Members respect `max_concurrent`: a turn waits when the backend's slots are taken by other sessions.
- One room runs at a time by default, which also keeps a member from opening another.
- A turn that takes too long is interrupted. A member with two failed turns in a row leaves.

`room` block in `config.json`:

| Key | Default | Meaning |
|---|---|---|
| `members` | `["claude", "codex"]` | Members when the caller names none. The first is the lead. |
| `max_turns` | `12` | Default turn budget of a room. |
| `max_turns_limit` | `30` | The most a caller can ask for. |
| `turn_timeout_s` | `900` | Longest single turn. |
| `max_duration_s` | `5400` | After this, the discussion closes at the next change of floor. Time spent waiting for a joined caller does not count. |
| `caller_timeout_s` | `1800` | How long the room waits for a joined caller that has the floor. |
| `max_running` | `1` | Rooms running at the same time. |

## MCP and REST

| MCP tool | REST | Purpose |
|---|---|---|
| `cc_room_start(task, members, cwd, title, max_turns, lead, edit, wait_seconds, join, take)` | `POST /api/room/start` | Open a room. |
| `cc_room_wait(room, since, wait_seconds, until)` | `GET /api/room/wait` | Wait until it is `done`, or for the next message (`event`). |
| `cc_room_say(room, message, max_turns)` | `POST /api/room/say` | Post, take your turn, or reopen. REST takes `id` instead of `room`. |
| `cc_room_stop(room)` | `POST /api/room/stop` | Stop and interrupt. |
| `cc_room_list(limit)` | `GET /api/room/list` | Recent rooms. |

A member's session belongs to its room: `ccb send` / `cc_send` to it is refused, post to the room instead. Interrupting or stopping it counts as a failed turn.

Each room is kept in `data/rooms/<id>/`: `transcript.md`, written live, and `room.json`. A room that was running when the daemon restarted comes back as `stopped`; `say` reopens it.
