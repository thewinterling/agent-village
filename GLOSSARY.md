# Agent Village

A live overview of the coding agents running on this machine, and the place to steer them from.

## Language

### Who is in the village

**Agent**:
Anything the village tracks as one worker: a main conversation or a subagent. Every row and every figure is one agent.
_Avoid_: Avatar (outside 3D), process, bot

**Subagent**:
An agent started by another agent, which takes its instructions from that parent and not from you.
_Avoid_: Child session, worker

**Session**:
The resumable conversation behind an agent. It outlives the agent's process and exists until the program it belongs to, such as Claude Code or opencode, deletes it.
_Avoid_: Agent, chat

**Account**:
The Claude login a Claude session runs under, shown by your own name for it, such as work or private.
_Avoid_: Subscription, organization, user

**Avatar**:
The figure that stands for an agent in the 3D view, and only there.
_Avoid_: Agent

### States

**Waiting**:
The agent cannot continue until you answer a permission prompt or a question.
_Avoid_: Blocked, stuck

**Failed**:
The agent's turn ended in an error and it has stopped. A single tool call going wrong is not a failure.
_Avoid_: Blocked, error

### Groups

**Unread**:
An agent that finished or failed and that you have not opened since, in any view.
_Avoid_: New, needs attention

**Needs you**:
Agents that want something from you: waiting, or finished or failed and still unread.
_Avoid_: Urgent, attention

**Working**:
Agents making progress without you.
_Avoid_: Busy, active

**Idle**:
Agents that finished and whose result you have already read.
_Avoid_: Done

**Sleeping**:
Agents whose session is closed. A subagent or Cursor agent, which you cannot close, counts once it finished long ago. They stay for as long as the session can be resumed.
_Avoid_: Old, archived

### Views

**agent-top**:
The terminal view and the main product: the one window for overseeing and talking to all agents.
_Avoid_: TUI, terminal list

**List**:
The browser's table of agents, the twin of agent-top.
_Avoid_: Table

**Village**:
The 3D view, where an agent's place shows its state. Ambient, not the place to work from.
_Avoid_: World, map

### Actions

**Dismiss**:
Hide an agent from every view without touching its process or session. Search still finds the session.
_Avoid_: Dismiss avatar, close, kill

**Stop**:
End what the agent is doing and close it. The session stays resumable.
_Avoid_: Kill, dismiss
