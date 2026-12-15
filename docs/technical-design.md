# Muxxy Technical Design

## What Muxxy is

Muxxy is an open meta-harness. A **harness** is the program that runs an AI coding agent. It sends messages to a
model, runs the tools the model asks for, and repeats. A **meta-harness** is the layer above. It decides what work to
do, and picks a model and a harness for each piece. It runs them in isolation, and takes the result through review to
a merge.

A person gives Muxxy a **goal**: existing issues, a specification or a description. Muxxy turns the goal into
**tasks**. Each task ends in a merged pull request, or with a reason and a next step. A task can take several
**runs**. Each run is one agent working in its own sandbox. Muxxy works on many tasks at once, across one or more
repositories. A task's failure does not stop unrelated tasks.

This document starts with the whole system, then introduces each part and says why Muxxy uses it. The rules that
govern decisions come next. The details of each part follow.

## The canonical meta-harness

A meta-harness needs the same roles whichever products fill them. In each box, the first line is the role. The bold
text is what Muxxy uses for it.

```mermaid
flowchart TB
    subgraph IN["People and work"]
        UI["Operator interface<br/><b>Console and edge</b>"]
        TRK["Issue tracker<br/><b>GitHub Issues, Jira or Muxxy's own</b>"]
    end

    subgraph CP["Control plane: decides what to do"]
        PLAN["Planning and supervision<br/><b>Planner and Task Manager</b>"]
        TASKS["Task records<br/><b>Task service</b>"]
        SCHED["Scheduling<br/><b>Scheduler</b>"]
    end

    subgraph EX["Execution: keeps work going"]
        WF["Durable workflows<br/><b>Temporal</b>"]
        RUN["Task execution<br/><b>Run service worker</b>"]
    end

    subgraph REC["Records"]
        EV["Event log<br/><b>Event service</b>"]
        DB[("State and locks<br/><b>Postgres</b>")]
    end

    NET["Network control<br/><b>Egress proxy</b>"]
    subgraph BOX["Isolation: one Docker sandbox per run"]
        HAR["Agent harness<br/><b>pi and the harness server</b>"]
    end

    subgraph AI["Model access: ai-api-unified"]
        ROUTE["Model routing<br/><b>ai-api-unified library, in the worker</b>"]
        GW["Model gateway<br/><b>HTTP Gateway, built on ai-api-unified</b>"]
    end

    HOST["Code host<br/><b>GitHub</b>"]
    PROV["Model providers<br/><b>Anthropic, OpenAI and others</b>"]

    UI -->|goals and decisions| PLAN
    TRK <-->|issues and progress| PLAN
    PLAN -->|tasks| TASKS
    TASKS -->|ready tasks| SCHED
    SCHED -->|start, signal, cancel| WF
    WF <-->|steps and results| RUN
    CP -->|state and events| REC
    RUN -->|state and events| REC
    RUN -->|choose a model| ROUTE
    RUN <-->|code, checks, reviews, merges| HOST
    RUN <-->|work and results| NET
    NET <-->|all sandbox traffic| HAR
    NET -->|model turns| GW
    PLAN -->|planning and writing calls| GW
    ROUTE -->|classify| PROV
    GW -->|model calls| PROV
```

The arrows show the main path. Each system's section below gives its other connections.

- **The control plane's services decide, and its worker acts.** Temporal remembers each step, so a worker restart does
  not lose a task's place.
- **ai-api-unified is in both model paths.** The worker uses the library to route a task. The HTTP Gateway uses it for
  every agent turn and the control plane's other model calls.
- **The sandbox is outside the trusted part.** Muxxy gives it no provider key or code-host credential. Its connections
  outside its own network go through the egress proxy.
- **Only the control plane writes to the code host.** The control plane includes the worker.

## From a goal to a merged pull request

This is the usual path for a goal with a plan and automatic merging:

1. An operator creates a goal in the console. The planner starts a planning run. Planning uses the same path as any
   other run, but publishes no code.
2. The operator approves the plan. At the YOLO level, the planner approves it. The planner then creates the plan's
   issues in the goal's tracker or in Muxxy.
3. A planner sweep reads the goal's issues and sizes them. Each ready issue becomes a task.
4. The scheduler checks limits and locks the paths a task will change. It then starts the task's Temporal workflow.
5. The worker asks the ai-api-unified router for a model tier, its candidates and a thinking level. A candidate names
   a model and a harness.
6. The worker clones the repository and starts a sandbox. It gets the run a temporary model key from the HTTP
   Gateway, then sends the work to the harness server.
7. pi does the work. Each model turn goes through the egress proxy and the HTTP Gateway to a provider. If a candidate
   fails in a way another could avoid, the next one tries.
8. The worker removes the sandbox, then commits and pushes the changes. It opens a pull request.
9. The worker waits for the repository's checks. A different model reviews the pull request. Findings and failed
   checks go to fix runs, within limits.
10. After a clean review, the worker merges exactly the commit that was reviewed. A merge asked for directly uses the
    pull request's latest commit, which may not have been reviewed. Sensitive files need a person or a security
    review first.
11. The worker watches the checks on the merge commit, deploys included. A failure that the task caused can start a
    fix run. When the checks pass, the task is closed. The next sweep decides whether the goal is met.

[Run lifecycle](#run-lifecycle) gives the exceptions.

## Components

| Component | Purpose | Code |
|---|---|---|
| Planner | Plans goals, turns issues into tasks, and serves configuration and costs | `planner/`, `config/`, `costs/` |
| Task Manager | Acts on stuck tasks. Code and events call it `supervisor`. It runs in the planner's process. | `supervisor/` |
| Task service | Stores each task and its status | `tasks/` |
| Scheduler | Decides when a task starts, passes on cancels and messages, and owns the kill switch | `scheduler/` |
| Run service worker | Runs each task's Temporal workflow and its activities | `run_service/` |
| Event service | Keeps the ordered record of what happened | `events/` |
| Console and edge | The web app, sign-in and the API's entry point | `console/`, `edge/` |
| Harness image | pi, the harness server and Muxxy's extension | `images/harness-pi/` |
| Egress proxy | Controls sandbox connections | `samples/temporal-run-task/egress-proxy/` |
| Installed tools | Finds Claude Code, Codex and Cursor on the machine, lists their models, and runs tasks and model calls on them. Off unless `MH_LOCAL_TOOLS=on` | `local_clis/`, `run_service/local_run.py`, `local_stack.py` |
| ai-api-unified | Model routing, provider access, and model and price data | the `ai-api-unified` repo |
| HTTP Gateway | ai-api-unified over HTTP, with run grants and spend checks | the `ai-api-unified-http` repo |

The Python packages are in `src/meta_harness/`. [Classes](#classes) lists the main classes.

## Muxxy's services

Muxxy's own control plane is four API services and a worker. The **planner** turns goals into tasks. The **task
service** stores them. The **scheduler** decides when they start. The **run service worker** does the work, and the
**event service** records it. The **Task Manager** runs inside the planner and acts on stuck tasks.

**Why they are separate.** An update restarts these services one at a time. Their state is in Postgres, and each
workflow's history is in Temporal, so a service continues from there after a restart. The planner checks
goals every minute, and the scheduler checks tasks every three seconds. Both intervals are defaults.

**Connections.** The planner sends tasks to the task service. The scheduler reads them and starts workflows in
Temporal. The worker takes its work from Temporal and updates the task service. The edge forwards the console's
requests to the API services.

**When one fails.** systemd restarts it. An error in one goal's sweep does not stop the others. A failed scheduler or
Task Manager pass is logged, and the next pass runs. If a workflow cannot start, the scheduler releases the task's
lock and tries again. If an admitted or running task has had no workflow for three minutes, the Task Manager recovers
it. It does this up to three times, and the next recovery fails the task.

### Configuration

Configuration is versioned JSON. Admins edit it in the console, and the planner serves it. `config/kinds.py` lists its
kinds. `config.config_version` keeps every version, and `config.active` the active one. The shipped files supply the
first versions.

- With `MH_CONFIG_SOURCE=db`, as in production, services read the active versions. Otherwise they read the files.
- `ai_models` holds every model and the `router` section. Services take the coding tiers from it, not from `tiers`, so a
  save or rollback of `tiers` is refused (409) while `ai_models` has a router, and says to save in AI models.
- The classifiers, each coding tier and each other AI job have their own `allowed` list (`config/ai_models.py`). A save
  is refused if one of them uses a model outside its list, or a list has a model the library doesn't know for that
  work. An older version's single list is converted when read. Each new list gets the models already in use there.
  The router that services read has no `allowed` lists.
- Each save runs the startup checks of the service that reads it. A refusal lists every reason. Every candidate and
  reviewer pair needs an existing profile. A profile that is in use cannot be removed.
- A saved version is active at once and records `config_changed` with who saved it. Routing uses the
  version active when it runs. A candidate it has already picked keeps its model and profile. Other changes can affect
  running tasks, such as one to `remedies.rerun_checks`. A rollback is a new version and gets the same checks.
- At startup, the planner adds new shipped entries as versions with origin `shipped`. An admin's change or removal
  stays. Locked skills always match their shipped files. Tiers are never added, since that would change routing.
  `config/store.py` has the rules.
- `system_health` holds the sysadmin's System health settings (`health/settings.py`). Its first version is
  `config/system_health.json`, fitted to the deployment so it passes the save's check. The planner falls back on a bad
  `suggestions`, `file_issues` or `high.*`. Any other bad value turns System health off, and Needs you names it. The
  planner never stops for one, since it serves the page that fixes it, except a bad `level`: that could merge work
  nobody chose to merge, so it stops the planner at startup, naming it. After startup it checks the issue type and
  the assignee against the tracker's lists, and a name they lack turns System health off too. While no assignee is
  picked, issues go to the sysadmin's own tracker account, matched by email (`settings.match_assignee`). An empty
  project or issue type, no match for the assignee, or a deployment whose own repo is not registered keeps it off
  until set.
- `other_harnesses` holds the coding harnesses the Costs page compares Muxxy with (`costs/compare.py`), up to eight:
  each one's name, plan, the model it runs as `<engine>:<model>`, its seat's monthly price and the fewest seats its
  plan sells. Its first version is `config/other_harnesses.json`: Claude Code, Codex and Gemini CLI at their published
  seat prices. A save refuses a model ai-api-unified cannot price, a bad price or seat count, and a name used twice.
  A bad entry read later falls back on the shipped harness of the same name, or is left out, and the planner lists
  it in Needs you, since a wrong comparison costs nothing.
- `machine_prices` holds the machine types the Scale and cost page models (`costs/scale.py`), up to twenty, and the
  region their prices are for: each one's machine type, CPUs, memory in GiB and price per hour. Its first version is
  `config/machine_prices.json`, on-demand prices in us-central1. A save refuses a name that is not a Compute Engine
  machine type, a name used twice, and a count or price outside its range.

## ai-api-unified

ai-api-unified is an open Python library with one interface to several model providers. It also routes work to
models, and holds their prices and lifecycle status. Muxxy runs the same version in two places. The worker uses the
library directly to route tasks. The [HTTP Gateway](#http-gateway) is built on it and makes Muxxy's other model calls.
**Every model call Muxxy makes goes through ai-api-unified.**

**Why Muxxy uses it.** A meta-harness must choose between models, and use several providers without depending on one.
ai-api-unified does that work, so Muxxy's workflows and its pi client have no code for any one provider's API.

**What it adds:**

- **Routing that can choose a harness.** `AiRouteClassifier` picks a task's tier, and returns its candidates and
  thinking level. It never runs a candidate. So a candidate can name a harness profile with its model, such as
  `harness:<profile>/<engine>:<model>`. Muxxy sets a floor and a ceiling for each task, then runs the candidates.
- **Routing that survives a provider outage.** The shipped classifiers are OpenAI Decisions, Gemini Decisions and Claude
  Haiku, in that order. Each uses a different provider, and the library refuses two on the same one. If a classifier fails,
  times out, refuses or names no known tier, the next one tries. If none picks a tier, the default tier is used. Muxxy
  records which classifier decided, and what classifying cost. The order is `router.classifier` in
  `config/models.json`: its engine first, then its `fallbacks`, each with an engine, a model and an optional
  `timeout_seconds`. Admins change the order on the console's Router tiers page (`TiersView.tsx`). The
  `task_routed` event and the `run_service.routing_decision` row name the deciding classifier as `classifier`.
- **One format for agent work on every provider.** It converts turns, tool calls and results, structured answers,
  thinking levels and prompt-cache settings. A conversation stays with one provider family. The next candidate starts
  a new session.
- **Costs that count prompt caching.** Its prices include cached input and both kinds of cache write. The gateway uses
  them to price each turn, and checks the run's total before the next turn.
- **One catalog of models.** Muxxy builds its lists of coding, embedding and classifier models from it. Saving AI
  models checks them against these lists, and the library checks the router settings. Using a retired model is an
  error. Prices come with the library's version and do not update by themselves.
- **Each person's own provider keys.** A client can use one person's credentials. Response caches and rest periods for
  failed models are kept apart by credential.
- **A second model for single calls.** For some jobs that a person's keys pay for, the library can try another model.
  It does this after an outage, a rate limit, a used-up quota or a rejected key. Agent runs have no such list. Muxxy
  starts the next candidate in a new run.

**Connections.** The worker passes the router a task's prompt and limits. When the goal's owner pays with their own
keys, the worker sends the router document to the gateway's `POST /v1/route` with their profile, and the classifiers
run on their keys, Gemini Decisions on their Google key (`run_service/owner_route.py`). Otherwise the worker's own router calls
the classifiers with the deployment's keys. The configuration service reads the model catalog. Shipped agent runs use Claude and
OpenAI models. Gemini Decisions classifies, and no shipped agent run uses Gemini.

**When it fails.** A classifier that cannot be built, such as one with no key, is skipped with a warning. Invalid
router settings stop the worker at startup. [Routing](#routing) says how Muxxy uses tiers and candidates.

Muxxy makes one kind of provider request without the library. To check a person's key, it lists that provider's
models (`planner/key_check.py`). It runs none.

## HTTP Gateway

The HTTP Gateway, `ai-api-unified-http`, is a service that gives any program ai-api-unified over HTTP. pi and its
client are written in TypeScript, so they cannot load the Python library. The planner, the Task Manager and the
worker's writing pass also use the gateway for single model calls. Similar-goal search uses it for embeddings.

**Why Muxxy uses it.** An agent needs a model, but code in its sandbox must never hold a provider key. The gateway
holds the keys and gives each run limited access in their place.

**What it adds:**

- **A run grant, in place of a provider key.** Each run gets a random key that works on one endpoint, with one engine
  and one model. The gateway uses the grant's model whatever the request says. The key expires, can be revoked, and is
  stored only as a hash. After a worker restart, the same run can get another key for the same grant.
- **A spend check before every turn.** The gateway refuses a grant for a model with no token price. A run at its limit
  gets a 402, and no provider is called. After each successful turn, the gateway adds its cost to the run's total in
  one atomic step.
- **One way to take a turn.** pi's client sends the same messages and tools for every engine. The client sends back
  the token it got for each assistant turn, so it can continue without code for that provider. The gateway stores no
  conversation.
- **People's own keys, with no fallback to Muxxy's.** Muxxy registers a profile of key ids. The gateway reads the keys
  from the secret store, and keeps them in memory for five minutes by default. A grant fixes the profile's version.
  If a key is missing, the call fails and never uses the deployment's key. Embeddings and classifying always use the
  deployment's keys.
- **A cost for each result.** Turns and structured calls return their usage, and their cost when a price is known. The
  gateway also writes cost events to the data disk. It does not start if nothing would record them.
- **Repeated requests answered from memory.** An exact repeat can come from the gateway's response cache at no cost.
- **Separate rate limits.** Each run and each API key has its own, so one run cannot use up another's.

Content guardrails, personal-data redaction and deployment-wide fallback models ship turned off.

**What its spend limit does not stop.** A call already in flight finishes, so a run can pass its limit by that cost.
A provider can charge for failed calls that the gateway never counts. [Spend](#spend) lists the known cases. Muxxy
enforces goal budgets itself, in Postgres.

**Connections.** Sandboxes reach the gateway only through the egress proxy. Muxxy's services use an API key. The
gateway connects to providers and, for people's keys, Secret Manager. **Redis** is an in-memory data store on the same
VM. Only the gateway uses it. It holds run grants, spend totals and model profiles, and never a provider key.

**When it fails:**

- **The gateway is down.** Muxxy repeats a request when that is safe. A failed turn ends its run, and the next
  candidate may start. Other features handle it themselves: the writing pass keeps the original text, for example.
  systemd restarts the gateway. One serves, except while a deploy replaces it.
- **A deploy replaces the gateway.** It starts the new one beside the old one, on the same port
  (`deploy/vm/gateway_serve.py`, SO_REUSEPORT), then stops the old one. That one closes its socket at once and
  finishes its running calls, for up to 600 seconds. With `net.ipv4.tcp_migrate_req` on, a call waiting for it to
  accept moves to the new one. Run grants are in Redis, so a grant works on either.
- **The gateway restarts on its own.** A restart waits up to 600 seconds for running calls to answer, then refuses
  new ones. The harness retries a call the restart refused. Run grants are in Redis, so the same grant key works afterwards. The
  zero-cost end-to-end check proves it: its `service-restart` step restarts the fake gateway while a task's agent
  runs, and the task finishes with one run and no failed turn. The fake keeps its grants in a file for that step. Its
  grant check is the same.
- **Redis is down before a turn.** The gateway makes no model call for that grant.
- **Redis fails after the provider answers.** The turn can be lost, with its cost uncounted.
- **Redis loses its data.** Existing grants stop working, and profiles and spend totals are gone. Calls on the
  deployment's keys with no grant or profile do not need Redis.

## Temporal

Temporal is a workflow engine. A **workflow** is code that decides what happens next. An **activity** is a step that
does outside work, such as running an agent or calling GitHub. Temporal saves each step and its result in a history.
After a restart, it replays that history to restore the workflow. Finished steps return their saved results and do not
run again.

**Why Muxxy uses it.** A task can take hours. It waits for agents, checks, reviews and people. The worker restarts
on every deploy. A task has to continue from where it was and not repeat paid work.

**What it adds:**

- **One workflow for a task's work.** `RunTask` covers routing, agent runs, publishing, reviews, fixes, the merge and
  the checks after it. Its id is the task's id, so a task has at most one workflow running.
- **Agent runs that outlive the worker.** The sandbox runs outside the worker. The activity reports its progress to
  Temporal. A restarted worker finds the same sandbox, sends the same run id and continues after the last event. The
  harness server does not start pi again. A restart during a deploy does not use up a candidate.
- **Waits that survive restarts.** A budget hold or a workflow-file approval waits up to 24 hours. Activities poll
  GitHub for checks, and a retry keeps the time already waited.
- **Messages and cancels.** One signal, `operator_message`, brings a person's message, choice or budget decision to
  the running workflow. A cancel stops pi, revokes its grant and removes its sandbox.
- **Questions between runs.** `POST /v1/tasks/{id}/questions` (`tasks/questions.py`) answers an operator's question
  about a task when no run is going. It reads the task's issue, status, pull request and newest events and run
  summaries, then makes one `ai.ask` call for the task's work, so its payer pays and the spend limits apply. The model
  is the planner's `updates` model in `config/planner.json`. The question and the answer are the task events
  `task_question_asked` and `task_question_answered`, which the terminal and the task page show. The Steer panel
  asks Muxxy in this state, and shows `AiTyping` until the answer comes.
- **Safe changes to running work.** A change to a workflow's steps goes behind a patch, so a running workflow keeps the
  steps in its history. `tests/run_service/test_replay.py` replays recorded histories against the new code.

**Connections.** The scheduler starts, signals and cancels workflows. The worker connects to Temporal and asks for
work. The Task Manager asks whether a task's workflow is running. Production uses Temporal's single-process
development server. Its history is in a local file on the data disk, separate from Postgres.

**When it fails.** systemd restarts the server with the same file. A worker that cannot connect at startup exits, and
systemd restarts it. The scheduler tries its starts, signals and cancels again. An unreachable Temporal is not a
reason for the Task Manager to act on a task. Each activity has its own retry rule. Muxxy limits a workflow to 72
hours.

## pi and the harness server

pi is an open coding agent, and Muxxy's default harness. Muxxy's **harness server** runs it inside the sandbox through
pi's SDK, and gives the worker an HTTP API for one run.

**Why Muxxy uses it.** pi can be embedded in another program, so Muxxy can choose its model client, tools and limits.
Muxxy gets typed events from pi and has no terminal output to parse.

**What it adds:**

- **pi** supplies the turn loop, file, search and shell tools, and summaries of long conversations. It takes messages
  while it works.
- **Muxxy's extension** adds a client for the HTTP Gateway and Muxxy's planning and review tools. It also limits which
  shell programs a profile may run. That list guides the agent. The sandbox is the security boundary.
- **The harness server** limits turns and minutes. It loads only its own extension and the run's chosen skills. It
  removes provider keys from its environment, and stops at startup if pi can reach another model provider.
- **Numbered events** let a worker reconnect after the last one it read. Sending the same run again returns the run
  in progress.
- **The model's words** come as `model_text` when each model call returns, before its tools run. The server asks the
  agent, in pi's system prompt, to say in one line what it does next and why. A task's Terminal shows those words, each
  command as typed, and each output as text with the rest folded under its first lines.

**Connections.** The worker sends the prompt, profile, skills, grant key and messages. The server returns events, usage
and a record of the run. All of it passes through the egress proxy. pi's turns go through the same proxy to the
gateway, and name no engine or model.

**When it fails.** pi does not retry a model call. If a model error ends the run, Muxxy tries the next candidate. If
the worker loses the event stream, Temporal first tries the activity again, and then Muxxy takes the same run up again
([Running a candidate](#running-a-candidate)). Reaching the spend limit can hold the task for budget. Reaching the turn
or time limit ends the run, and no other candidate runs.

## Sandbox and egress proxy

Each run has its own **sandbox**: a Docker container with its own workspace and internal network. One **egress
proxy** controls every sandbox's connections outside that network.

**Why Muxxy uses them.** An agent runs code it has just written, and reads text from issues and repositories that
could try to mislead it. Neither can be trusted with credentials or the host.

**What they add:**

- **Little to steal.** Muxxy gives a sandbox no provider key, GitHub token or Google Cloud permission. It has only the
  run's own temporary access, such as its grant key.
- **No way to publish.** The workspace's Git directory is read-only. Muxxy clones before the run, and commits and
  pushes after it, outside the sandbox.
- **Limits on the container.** It has no Linux capabilities and cannot gain privileges. CPU, memory and processes are
  limited.
- **A short list of places to reach.** The proxy allows named hosts and ports: the gateway, GitHub downloads, package
  registries and Temporal's download site. It refuses the rest, including GitHub's API. Inside an allowed HTTPS
  connection, it cannot tell reading from writing. In production, a host firewall stops sandboxes from reaching the
  gateway and API ports directly.
- **A test database, when turned on.** It is a temporary Postgres for one run, separate from Muxxy's.

**Connections.** The worker manages containers through Docker. It reaches the harness server through the proxy's
control listener, which accepts connections only from the host.

**When they fail.** If a sandbox cannot start, Muxxy takes the same run up again ([Running a
candidate](#running-a-candidate)). If its image isn't on the machine, Muxxy tries the next candidate. By default, the worker checks the proxy and test database every 15 seconds. If one
stops, it ends the run, records why and tries the next candidate, which gets a sandbox of its own. Docker
restarts a stopped proxy by itself: the container runs with `--restart unless-stopped`, set in `start_egress`. Runs
fail only until it is back up. `make down` removes the container, so a stopped local stack stays stopped.
[Deployment](#deployment) says when an update replaces it.

**Disk limit.** A sandbox has no disk quota: Docker's `--storage-opt size` needs xfs with project quotas, and the VM's
disks are ext4. Instead, `run_service/disk_watch.py` measures the run's workspace and reads folders, on the data disk,
and the container's writable layer (Docker's `SizeRw`), on the boot disk. It looks at the same interval as the service
watch. Either one over `RUN_DISK_LIMIT_GB` (10 by default) stops the run through `/cancel`. The worker removes the
container and deletes the run's folders, and keeps the harness log. The task fails with `DiskLimit`, which is not a
next-candidate error, so no other model starts. Its record gives the use and the limit, and says to make the task write
less or raise the setting. A bad value logs a warning and the default applies. A failed look is logged and tried at the
next interval. The check runs at intervals, so a run can go over the limit between two looks.

## Running on one machine

Muxxy can run on one machine and do its work on the coding tools installed there: **Claude Code**, **Codex** and
**Cursor**, each signed in as the person at the machine. `mh local` starts it. The flow from a goal to a merged pull
request is the same one: only where the services run and what runs the agent differ.

**Why.** A person who already pays for these tools can use Muxxy with no model provider's key, no HTTP Gateway and
no sandbox image. Docker holds only the database and Temporal.

**The switch.** `MH_LOCAL_TOOLS=on` turns it on, and it is off by default. Any other value stops the service. A
production deployment never sets it, so nothing here changes how the cloud runs.

**What it adds:**

- **Finding the tools** (`local_clis/detect.py`): each tool in `config/local_tools.json` is looked for on the login
  shell's PATH, asked its version, and asked whether it is signed in. None of that calls a model. A tool is
  `ready`, `missing`, `signed_out`, `too_old` or `unchecked`, with what to do about it.
- **Their models** (`local_clis/models.py`): Codex and Cursor list their own. Claude Code's are the config file's.
  Every tool also offers `default`, which names no model and leaves the choice to the tool. The planner serves the
  tools and their models as `GET /v1/config/local-tools`, and they join the models a job or a tier can be given.
- **Model pairs:** a tool's engine starts with `cli-` (`cli-claude`, `cli-codex`, `cli-cursor`). A coding pair is
  still `harness:<profile>/<engine>:<model>`, and its profile has `"runner": "local"`. Routing refuses a tool's
  engine on a sandbox profile, and a gateway engine on a local one.
- **Runs** (`run_service/local_run.py`): `run_harness` clones the repo as for any run, then starts the tool in the
  run's workspace in place of a sandbox. The tool's output becomes the same run events pi's does, so the console,
  the record and the workflow read a local run as any other. The workflow's steps do not change.
- **Muxxy's own tools:** a review's verdict, a plan's drafts, `blocked` and `needs_work` are blocks the agent
  writes in its reply, checked by the same rules as on pi (`local_clis/own_tools.py`).
- **Single model calls:** `ai.ask` asks the tool for a JSON answer when the job's model is a tool's
  (`local_clis/ask.py`), and checks it against the schema. It still takes a `Work`, refuses work with no payer and
  records the call.
- **First configuration:** the deployment's first models document comes from `config/local_models.json`, and
  `config/local_profiles.json` adds the local profiles. Every job names every tool, and a run or a call moves past
  a tool that is not ready, so one installed tool is enough. The person changes them on the AI models page, which
  shows each tool's state.
- **The launcher** (`local_stack.py`): `mh local` keeps Postgres and the Temporal dev server in two
  Docker containers (`compose.yaml`): the first launch makes them, and every later launch starts one that is not
  running. The containers and their data stay when the command stops. A machine without Docker uses Postgres's
  own programs and the `temporal` program. It then applies the migrations, builds the console when it has no build or its source changed since the build, then
  starts the five services and one worker, and opens the console in the browser (`--no-open` leaves that out).
  Ctrl-C stops what it started. The console's web app manifest lets a browser install it as an app with a window
  of its own.

**GitHub without an App.** With `MH_GITHUB_APPS` unset, a local deployment reaches GitHub as the person at the
machine (`github_app.PersonLogin`, chosen by `github_app.access`): every clone, push, pull request, review comment
and merge uses the sign-in the `gh` program holds. The token is read from `gh` when needed, kept in memory for five
minutes and written nowhere. Add repository offers the repos that sign-in can push to. A pull request is opened by
the person's account, and a workflow file is pushed only when the sign-in has the `workflow` scope. With no sign-in,
the page and the failed task say to run `gh auth login`. A deployment that sets `MH_GITHUB_APPS` uses its Apps as
before, and so does every deployment that is not local.

**What a local run does not have:**

- **No sandbox.** The tool runs as the person, with their files, network and logins. The rule that a run holds no
  credential is a rule for sandbox runs. A local run is as trusted as the same tool started by hand.
- **Limits by the tool's own settings.** A review or a plan runs read-only. A coding run may edit in its workspace.
  No run may push: Claude Code is denied `git push` and `gh`, Codex runs in its workspace sandbox, and the
  worker does every commit, push and merge, as for any run.
- **No grant and no dollar cost.** The person's plan pays, so a run and a call are recorded with their tokens and a
  cost of zero. Turn and time limits still end a run. Dollar limits never trip on local work.
- **No messages mid-run.** A tool reads nothing while it works. Stop ends it, and the work so far is kept.
- **No classifier.** The first configuration names none, so a task takes the default tier unless it is pinned.
- **One family, no plan review.** A plan is reviewed by another model family, so a machine with one tool has none.

Codex's and Cursor's command lines were written from their documented output and are tested against stand-ins
only. Claude Code's is also tested against the real tool.

## Postgres

Postgres is a relational database. It holds the control plane's state: goals, plans, tasks, settings, costs, events
and locks. Production runs it in Docker, with its data on the VM's data disk.

**Why Muxxy uses it.** Several services act on the same work at the same time. They need shared state, changes that
succeed or fail together, and locks.

**What it adds:**

- **Transactions** keep related changes together. Each package has its own schema and migrations.
- **Locks** stop conflicting work. They protect the paths tasks change and each share of a goal's budget. They also let
  one merge run at a time in each repository. Path locks expire after six hours unless the scheduler renews them.
- **Notifications** tell the event service that new events were saved.

**Connections.** The planner, task service, scheduler, event service and worker connect directly. The edge uses their
APIs. Temporal and sandboxes do not use this database. [Data model](#data-model) says which package owns what.

**When it fails.** systemd restarts it with the same data. Failed scheduler passes run again, and activities follow
their retry rules. The event service reconnects, and its streams also look for new events every five seconds. The data
disk has the only live copy. A snapshot is taken each day and kept for 14 days. Losing the disk can lose the changes
since the last one.

## Event service

The event service is Muxxy's own ordered log of what happened, such as a task starting, a run's cost or a merge. It
stores events in Postgres. Current state is in separate tables and is not rebuilt from events.

**Why Muxxy uses it.** People need to see what happened and why. Budgets need a lasting record of spending.

**What it adds:**

- **Checked records.** Each event must match a registered schema. Each event id is stored once. The service does not
  start if a registered version's schema has changed.
- **History and a live view, in one place.** Every event has a position, and a stream can resume from one.
- **The spending record.** Admission and budget checks add up `attempt_finished` events.
- **Access rules.** A console user sees events about their own goals. Admins also see some that belong to nobody.

**Connections.** The planner, task service, scheduler and worker send and read events. The worker also forwards
selected harness events. The console reads history and the live stream through the edge.

**When it fails.** Most events wait in the sender's memory, and the sender keeps trying. New events are dropped when
10,000 are waiting, and waiting events can be lost if the process ends. A drop is logged as an error. `run_prompt` and
`attempt_finished` events do not use that queue. They must be stored before their activity can succeed.

## GitHub

GitHub is Muxxy's code host. It holds repositories, branches, pull requests and checks.

**Why Muxxy uses it.** Teams already review, test and deploy there. Muxxy uses each repository's own checks and
protections.

**What it adds:**

- **Limited access.** A GitHub App token covers one repository, with only the permissions that call needs. A goal can
  act as its operator through their GitHub connection. That token is broader, and Muxxy stores it encrypted.
- **Review and checks in the usual place.** Muxxy opens pull requests, posts reviews, reads checks and reruns failed
  jobs within limits.
- **How each check ended.** The code host says it in Muxxy's terms (`CheckRun`): passed, failed (one of its own
  steps failed) or stopped (it did not finish). A stopped check says why: its time limit, a newer run that replaced
  it, a cancel, a lost runner, a stale run, a run that never started, or one that waits for a person on GitHub. It
  gives GitHub's own words for the stop, and the limit when the limit stopped it. The adapter reads these from the check's
  conclusion and what GitHub wrote on the job (its annotations, `GitHub._endings`). A newer run that replaces a
  workflow run says so on its first job only, so the other canceled jobs of that run read as replaced too. No code
  outside `code_hosts/` reads a conclusion (`tests/test_check_endings.py`).
- **Which checks stand.** GitHub lists the check runs of every workflow run on a commit, and leaves out only the
  older attempts of one run. A pull request closed and reopened starts its workflows as new runs, and the commit
  keeps the old ones too. So the adapter leaves out the check runs of a workflow run that a newer run of the same
  workflow took the place of: one started by the same event for the same branch or tag (`GitHub._standing`). Newer is
  the higher `run_number`. A run of the same workflow from another event, such as a push beside a pull request, stands
  beside it, as on GitHub's merge box. So does a run for another branch or tag, such as a tag pushed on the commit. The
  adapter reads the commit's workflow runs (`CodeHost.workflow_runs`) only when two GitHub Actions check runs share a
  name and come from different runs. It keeps what it read until a check of a run it has not seen shows. Every reader
  of a commit's checks gets this: the run's wait, the Task Manager, the sweep, base repair and the Checks tab.
- **Merges tied to one commit.** After a clean review, Muxxy merges only the commit that was reviewed. A merge asked
  for directly uses the latest commit. If the base branch has changed, Muxxy brings it in and waits for the checks
  again. It also reviews again unless the diff is the same.

**Connections.** The worker does the Git work, outside the sandbox. The planner and Task Manager read pull requests,
and an operator can add a line comment through the planner. Muxxy polls GitHub and receives no webhooks.

**When it fails.** Calls that are safe to repeat are retried, and then Temporal may retry the activity. Publishing
and merging first look for work that already succeeded. If GitHub rejects an operator's connection, Muxxy asks them to
connect again. It never uses the App in its place. A failed clone or first push fails the task.

## Issue trackers

An issue tracker holds a goal's work. Muxxy supports GitHub Issues, Jira Cloud and its own tracker. The tracker and
the code host are separate: a Jira issue can become a GitHub pull request.

**Why Muxxy uses them.** Teams already plan their work there. Muxxy's own tracker keeps the issues it makes for itself,
and works for a goal with no outside tracker.

**What they add.** The same planner code works with all three, through the `Tracker` protocol. It reads issues and
creates planned ones. In Jira and Muxxy's tracker, it also updates status, links pull requests and adds comments.
GitHub closes an issue through the pull request's `Closes` line.

While a task works, `planner/tracker_progress.py` tells its Jira issue each change once, keyed on the issue's saved
progress. Started, a pull request opened, in review, done, failed and canceled each post one comment. A comment names
the task's branch and its pull request once it has them. The first sweep after a task's pull request opens links it
(`link_pull_request`) and comments once, "A pull request is open: <address>. Muxxy is reviewing it.", with the issue
left In Progress. This holds whether Muxxy merges the pull request or a person is needed, and the saved progress
records the pull request so it goes out once. A new pull request after the task starts over is told again. Each write
links the branch (`link_branch`) and the pull request, at every level of autonomy.

`WithOwn` (`trackers/router.py`) sends progress comments, status changes and pull request links only to a tracker
that writes progress, so GitHub shows those itself. `comment(ref, body, progress=False)` posts a comment that is not
progress on any tracker, and `post` returns whether a comment was sent. `planner/tracker_replies.py` uses both to tell
a goal's open issues that have not started why. It saves the reason, with a `[posted]` mark, only after the tracker
took the comment. A reason saved without the mark by an older version was skipped on GitHub, so the next sweep posts it
once if it still applies, and saves it with the mark.

A cancel that closes a goal's issues (`planner/cancel_issues.py`) does the same: the comment that says why goes with
`progress=False`, so it reaches GitHub under `WithOwn`. The issue is closed and saved as closed only after the tracker
took the comment. A skipped or failed comment leaves the issue open and names it in the answer's `errors`.

Closing is a decision on the issue, so `WithOwn` sends a `done` status to the issue's own tracker, GitHub included.
Other statuses and progress comments stay skipped on GitHub. `tracker_progress` and `epics` save an update as made
only when the tracker took it: a status, link or comment that was skipped is not saved, and an epic is closed on
GitHub when its goal is met.

A split follows the same rule. The comment that explains it is not progress, so `splits.announce` and `close_done` post it
with `progress=False` and it reaches GitHub. The replaced issue's `done` status reaches GitHub too. `close_done` counts an
issue as closed only when the status and the comment were both taken. One that was skipped or failed stays open, and the
next sweep tries again.

**Connections.** GitHub access uses the App or the goal's operator. Jira uses one account for the whole deployment.
Muxxy's tracker is stored in Postgres. A goal keeps the tracker it was created with.

**When they fail.** A failed read is recorded on the goal, which cannot be met in that sweep. The next sweep tries
again. Muxxy records each planned issue after creating it. If approval is interrupted, trying again skips the issues
already recorded. A crash before Muxxy records an issue can leave a duplicate. So can a lost response after it posts a
comment.

### Who an issue is assigned to

Muxxy picks one person for a goal: the one named in the goal's tracker settings, else the goal's owner as that tracker
knows them, else no one (`planner/assignees.py`, `person_for`). The owner is never guessed from an email. In Jira it is
the account they saved in Settings. On GitHub it is the login they connected. In Muxxy's own tracker it is the email
they sign in with.

GitHub's list of people (`trackers/github.py`, `people`) holds logins and no emails, so the planner cannot match the
goal's owner by email there. With no assignee named and no connected login, a GitHub issue stays unassigned.

An issue created from a plan or a split gets this person right after it is created (`assign_new`). A part created by a
split gets the goal's resolved assignee. It does not copy the parent issue's assignee, so the two differ when someone
assigned the parent by hand. An issue a goal takes in is assigned when its task starts, only if it has no assignee
(`assign_started`). An issue that already has one keeps it. That includes an issue assigned to Muxxy's own Jira account:
Muxxy keeps that assignee and assigns no one else.

A split issue's own task never starts, because its parts run in its place. So Muxxy assigns the original to the same
person as its parts, if it has no assignee, right after the split creates the parts (`assign_original`). Before the
sweep closes an original whose parts are all done, it assigns it the same way if it is still unassigned, which covers
splits made earlier. An original that has an assignee keeps it.

A person the tracker refuses never stops the work. The issue is still created, and an `issue_not_assigned` event names
the issue, the person and what to do.

## Edge and sign-in

The edge is the only way into Muxxy for users. It runs on Cloud Run, serves the console, and forwards API requests to
the services on the private VM. Firebase Hosting gives it a web address. Its container runs as a non-root user (UID 10001) that can read the app and writes nothing.

The console's home is `https://<console_next_site>.web.app`, which is muxxy.web.app. The platform stack holds every
console site as a `google_firebase_hosting_site`, and `deploy/platform_guard.py` refuses a plan that deletes or
replaces one. The release stack says what each site serves. The home site sends every path to the edge.
`console_site`, `console_home_site` and each of `console_redirect_sites` answer every path with a 301 to the home
address, path and query kept, so old links and bookmarks still work. Only one address serves the console, because a
browser keeps a sign-in session for one address. `MH_CONSOLE_ORIGIN` lists the home address and `console_home_site`'s,
so a page opened before the move can still save. A new site name must be a free `<name>.web.app`, and the Google
sign-in web client must list it as an authorized JavaScript origin (`deploy/README.md`).

**Why Muxxy uses them.** The VM has no public address. The edge checks who is asking before a request reaches the VM.

**What they add:**

- **Sign-in.** Users sign in with Google. The edge checks Google's token and Muxxy's user list, then starts a 36-hour
  session. It checks the user's access on every API request. Its copy of the list is at most ten seconds old while the
  planner answers.
- **Trusted identity.** The edge adds the user, their role and a service key to each request. The browser never gets
  that key. A change must come from the console's own address, and some actions need an admin.
- **Live events.** The stream connects straight to Cloud Run, because Firebase Hosting ends a request after 60 seconds.
  It uses a ticket that works only for the stream and expires in five minutes.
- **Conversations.** A conversation with Muxxy is a WebSocket, which connects straight to Cloud Run too, with a
  ticket that works only for it ([Talk with Muxxy](#talk-with-muxxy)).
- **Logs for admins.** `GET /v1/admin/logs` reads the services' and the edge's logs from Cloud Logging
  (`edge/logs.py`), 500 entries a page, newest first. Google allows 60 reads a minute for each project, so the Logs
  page reads an older page only when someone scrolls to it, and Follow reads only the newest page. An older page is
  read with its token and the filter and start of the first read. When Google returns a token and no entries, one
  request reads up to five pages. When the limit is reached, the edge answers 409, which the console does not repeat.

**Connections.** The edge calls the planner, task service, event service and scheduler over a private network.

**When they fail.** The edge waits about 20 seconds for a restarting service. It tries again if the request never
reached the service or is safe to repeat. A service that stops gives open requests 5 seconds, then answers each still
running with a 503 marked `X-MH-Restarting` (`inbound.answered_at_stop`). The console marks a change that saves
nothing, such as a draft, with `X-MH-Repeatable: 1`. The edge sends a read or a marked change that a restart cut
short again once the service is back. One that timed out it sends once, since each try can pay for a model call.
Otherwise, it asks the user to check before trying again. If the planner is
down, the edge uses its last user list. With no list, it lets nobody in. Work on the VM continues without the edge.

## Console

The console is Muxxy's web app. People use it to create goals, approve plans, follow work, make decisions and change
settings. It is built with React and TypeScript, and the edge serves it.

**Why Muxxy uses it.** A person can run Muxxy and see its reasons in a browser.

**What it adds.** One list, `GET /v1/needs`, says what needs the operator, and each item has an action. Live events keep
pages up to date. The console uses the REST API that other callers use.

**Live region.** The app shell draws one polite live region (`console/src/components/Announcer.tsx`, `role="status"`).
It compares each reading of the needs list (`features/overview/needsYou.ts`), the tasks and the goals (`useData`, read
again when the stream says they changed) with the last. It says a new need by its `what`, a task that ended by its status
label (`components/status.ts`) and a goal that was met. The first reading after sign-in says nothing. It decides nothing
about needs and has no timer.

**Skip link and page focus.** The app shell starts with a "Skip to main content" link (`console/src/components/SkipLink.tsx`),
first in the tab order and hidden until it has focus. It moves focus to `AppShell.Main`. `RouteFocus`
(`components/RouteFocus.tsx`) moves focus to the new page's `h1` when the path changes, and waits for an `h1` that
appears after the page's data loads. The first load moves no focus.

**Connections.** Every request goes through the edge. The browser never connects to Temporal, Postgres, a tracker or a
sandbox, and holds no service key.

**When it fails.** It tries an API request up to four times, and repeats a change only after a 503 the edge marks with `X-MH-Not-Sent: 1`. If it cannot
tell whether a change worked, it says so and asks the user to check. A dropped stream resumes from the last event.
Closing the browser stops nothing.

**Brand.** The browser tab, the header, the footer and the web app manifest name the console Muxxy. `npm run brand`
(`console/scripts/build-brand.mjs`) builds the shipped artwork from `console/brand/source/`: the symbol, the
horizontal lockup and the splash's name and tagline in `console/src/brand/`, and the browser icons and
`site.webmanifest` in `console/public/`. It optimizes at path precision 2 and never redraws or recolors. It fails when
the symbol reaches 40,000 bytes, the lockup 120,000 or a splash file 60,000, and when a file loses its title or a fill
leaves the brand's colors. The output is committed and the build is deterministic, so CI and the sandbox's checks run
it and fail on any diff. The header shows the lockup 53 pixels tall (`brand/sizes.ts`), or the symbol alone on a
phone, and links to the Overview. Every page, sign-in included, ends with a footer (`components/Footer.tsx`) holding
the lockup, the tagline, the version and deployed commit, and links to GitHub, Privacy and Terms. The tagline, "The
Open Meta-Harness for Converting Ideas to Deployed Code, at Scale", is the one place the console says
"meta-harness". `tests/outbound/test_product_name.py` fails any other console or service string that says it.

**Splash.** The sign-in screen and the Help page open with the animated octopus (`brand/Splash.tsx`,
`brand/octopus.ts`). Its arms move, then settle into a slow sway as the name and the tagline appear. One field of
motion moves every point of the paths along each arm's centerline, so the color layers stay in register and the
drawing at rest is the symbol. Its eyes follow the pointer, and a click near it swipes an arm or makes it ink. It
plays each time its screen opens, and draws only while it is on screen and its tab is showing. With reduced motion on,
nothing moves. The sign-in card works from the first paint.

**Where a task stands.** One table in `src/meta_harness/shown.py` gives each task a stage from its status and
whether it has a pull request. Queued is `queued` or `blocked` with no pull request. Running is `running` or
`taken_over` with none. In review is any of those with a pull request, open or merged, and `ready`. Done is `closed`,
and Stopped is `failed`, `canceled` or `review_unresolved`. A fix round stays In review. `shown.working` says a model
works on the task now: it runs, holds for nothing, and its kind is no wait (`WAITING_KINDS`). The Task API serves both
on each task, with `clearable`, and filters by `stage`; the SQL is built from the same table. The goal Board's columns,
its cards' Working line (`at_work`), the Tasks page's tabs, the Overview's Running count and the sysadmin's running
counts all read the stage. The stored status is the run workflow's state, and the scheduler, the supervisor and the run
service read it. `tests/test_shown.py` fails a status with no stage, a kind the workflow writes that is neither working
nor waiting, and a page that reads a task's status as `running` to place it.

**One row for a task, one for a goal.** Every page shows a task the same way, so one function builds its row from its
stored record: `rows` in `tasks/service.py` adds its hold, its standing with its moves, its stage, its run times and
whether it can be cleared. `GET /v1/tasks` and `GET /v1/tasks/{id}` both serve that row. The task's own read adds
`retry`, which only its page shows. A person's send on a task answers with the row as it then stands: cancel, retry,
restart, merge, clear, a budget answer, a count of attempts, a review claimed, released, decided or sent on, a
dismissed finding and an approved workflow change. `rows` in `planner/service.py` builds a goal's row: its standing, its cost and its moves.
`GET /v1/goals` and `GET /v1/goals/{id}` both serve it, and a goal read alone reads only its own open tasks for its
standing. `tests/tasks/test_task_rows.py` and `tests/planner/test_goal_rows.py` fail a field one route serves and the
other lacks.

**When an issue is Done.** A goal's Board, Graph, progress bar, count of finished issues and split issues all use one
rule, served as each issue's column (`finished` in `planner/board.py`). An issue with a task is Done only when the task has ended
as done. After its pull request merges, the task stays In review while it waits for the merge commit's checks or fixes
them. An issue is in Needs attention only when `GET /v1/needs` asks about it, by its
ref or its task. Its card and the Graph show that need's button (`needOf` in `GoalBoard.tsx`). A task that failed or
was canceled, with no need, is in Stopped, which shows only when it has a card. An issue with no task is Done
when it is closed or its pull request has merged. A card offers no Fix with AI once its pull request has merged.
A task Muxxy holds for its repo's time limit for a check (`actions.held_by_muxxy`) sits in In review, as work an
outside system holds does, with the Task Manager's sentence. A card shows its line under its status only when
`says_shown` is true: checks failed, a check stopped, a held task, or a wait on an issue that needs you. The card's
checks badge knows `stopped` and `replaced`, both gray. `pull_request_view` (`planner/progress.py`) passes
`replaced` through, with the newer commit in `head`.

**A split issue** stands where its parts do (`split_column` in `planner/board.py`). It is Done once every part is
done, in Needs attention while a part needs a person, Stopped when a part stopped and none is running or in review,
Running while a part runs, In review while a part is in review, and Queued while its parts that are left only wait. In a paused goal its line says those parts are
paused with the goal, and a task that holds for the pause is Queued, never Running. A paused goal's Board names its
Running column Paused: it holds only runs finishing their step. Every unfinished card in a paused goal is labeled
Paused, or Pausing while its run finishes its step (`shown_of` in `planner/board.py`). The Board draws no card for a
split issue whose parts run in its place (`split_in_place`): each part's card says what it was split from and offers
its own need. Its Graph node says how its parts stand, names each that needs you and offers that part's need (`need_ref`). Undo split shows on its Table row and below the Board and the Graph while none of its parts is at work
([Sizing and splitting issues](#sizing-and-splitting-issues)). The progress figure counts the parts and leaves the split
issue out.

**The Repos page** (`console/src/features/repos`) lists each repo with an open goal or a registry entry, a failing
base first. Its Health tab reads `GET /v1/repos/health` (`planner/repo_health.py`): whether the base's newest
checked commit passes on the code host and in the sandbox, the fix task for a failing base, how long the checks
usually take, the checks rerun in the last seven days, the repo's goals, tasks and pull requests, and the last change
that went live. It counts the reruns from each `remedy_applied` event's `checks`, or from an older event's words.
The last deploy is running, passed, failed or stopped. A stopped deploy ended before it finished, which is no failure
of the change. A check's usual time is its newest passing run's, as the wait for a pull request's checks reads it
(`CodeHost.usual_seconds`). The check names it shows are `CodeHost.check_names`, which a run's and a plan's prompts read
too. The answer is kept by who may see it (`kept.py`) and dropped when an event changes a repo's base or checks. A repeating pass, every 30 seconds, reads the checks from the code host, so a page never waits on it once a repo has been read, and an unreachable code host leaves the last answer in place. The Activity tab
shows each repo's pull requests from `GET /v1/activity`, and the Settings tab holds the repositories' configuration.
The sidebar counts the repos whose base fails. New goal and a goal's fields show the same base marker beside each
repo (`RepoMarker.tsx`).

### Accessibility checks and what they leave out

Two automated checks cover accessibility. The page tests (`console/src/*.test.tsx`) run `axe-core` in jsdom on each
route in both themes. The browser test (`console/e2e/accessibility.e2e.ts`, run with `npm run test:browser`) opens each
route in Chromium over the fake world in `console/e2e/world.ts`, which `page.route` serves for `/v1`. It checks that
the skip link is first in the tab order, tabs through every focusable element and fails when the header, an open menu
or a dialog covers the focused element (2.4.11 Focus Not Obscured), and runs `axe` for `color-contrast` and
`target-size` in both themes, the two rules jsdom cannot measure. It stays out of `npm test` because the sandbox image
has no browser. CI runs it after `npx playwright install chromium`.

A person checks these WCAG 2.2 AA criteria before work that changes the console ships. Neither check covers them:

- 1.2.4 Captions (Live) and 1.2.5 Audio Description: the console has no media, so confirm that is still so.
- 1.3.4 Orientation and 1.4.10 Reflow: use the console at 320 pixels wide and in both orientations.
- 1.4.4 Resize Text and 1.4.12 Text Spacing: zoom to 200 percent and apply the text-spacing bookmarklet.
- 1.4.5 Images of Text and 1.4.11 Non-text Contrast: look at icons, chart marks and control borders.
- 1.4.13 Content on Hover or Focus: hover and focus tooltips and popovers, which must be dismissible and persistent.
- 2.1.1 Keyboard and 2.1.2 No Keyboard Trap: use every feature by keyboard alone, including drag and resize handles.
- 2.4.3 Focus Order and 2.4.7 Focus Visible: confirm the order makes sense and the ring is visible on every control.
- 2.4.5 Multiple Ways and 2.4.6 Headings and Labels: confirm the labels describe their purpose.
- 2.5.1 Pointer Gestures, 2.5.2 Pointer Cancellation and 2.5.7 Dragging Movements: each drag has a single-pointer option.
- 2.5.3 Label in Name: the visible text of a control is in its accessible name.
- 3.2.1 On Focus, 3.2.2 On Input and 3.2.6 Consistent Help: nothing changes context unasked and help stays in one place.
- 3.3.1 to 3.3.4 and 3.3.7 to 3.3.8: errors are named and explained, forms are not retyped, and sign-in has no cognitive test.
- 4.1.3 Status Messages: use a screen reader to confirm a notification or a result is announced.

## Google Cloud

Google Cloud hosts Muxxy. One Compute Engine VM runs the services, Temporal, Postgres, the HTTP Gateway, Redis and the
sandboxes. Cloud Run runs the edge. Terraform describes both.

**Why Muxxy uses it.** It supplies the private network, durable disk, secret storage and sign-in for deploys, without
storing a long-lived cloud key in GitHub.

**What it adds:**

- **A data disk that outlives the VM.** It holds Postgres, Temporal's history, run workspaces and the gateway's files.
- **Secret Manager** for the deployment's secrets and people's own model keys.
- **A private VM.** It reaches the internet through Cloud NAT. The people who run the deployment connect by SSH
  through Identity-Aware Proxy.
- **Keyless deploys.** GitHub Actions signs in through workload identity federation, from the main branch only.
- **Logs, images and cloud costs,** through Cloud Logging, Artifact Registry and BigQuery.

**Connections.** A deploy applies Terraform, publishes the edge image and updates the VM. systemd runs the VM's services.

**When it fails.** There is one VM and no standby, so the control plane stops when the VM does. A VM restart ends active
sandboxes. [Deployment](#deployment) covers updates, rollback and recovery.

## How Muxxy decides

These rules apply to every part of Muxxy. The first principles say what Muxxy is for. The rest say what it tries, when
it goes on without a person, and which known problems it must prevent.

- Configuration defines the harness profiles and models a task can run on.
- The system decides by default. An operator can override many decisions, but some checks always apply, such as plan
  validation.
- Only the control plane writes to the code host, so a prompt injection in a sandbox cannot.
- A bad setting stops its service at startup, by name. One with a safe default falls back to it and is reported
  (`fallback.py`).
- Every decision, by a component, ai-api-unified or an operator, is an audit record in the event service.
- Operators, programs and the console use one REST API.

### First principles

1. **The goal is merged work that makes main better.** A task that has stopped is a defect of the system. Each stop
   has an owner and a next step.
2. **A pull request merges when main is better with it than without it.** It does the core of its task, and its
   checks pass. It breaks nothing that worked and opens no security hole. The base's own failing checks are separate
   work. A finding that does not fail this test is a follow-up: it is posted on the pull request and does not hold
   the merge. After the merge, the follow-ups are filed as one issue for a later pull request. Quality
   comes from many pull requests layered on each other.
3. **Progress is kept.** A clean review stands for the commit it read. A conflict with the base is resolved before a
   review, so a clean review can merge at once. A retry starts where the last try stopped: at its pull request, or,
   after a failure that was not the work's, from the work its last run kept.
4. **The obvious next step is taken without asking.** No person is needed to resolve a conflict, run a flaky check
   again, or merge what passed the merge test. The same holds for a retry after a system failure or with a stronger
   model.
5. **A failing step is not repeated without limit.** The Task Manager sends a task back at most three times. Where it
   can it changes the step: a stronger model first, for a failure that is the work's, then a person. At Assertive,
   Muxxy sets the work aside in place of asking a person. At YOLO, it takes the best move it may take itself while
   that move has tries left, and sets the task aside once none is left.
6. **A person is asked only for a decision or a permission that is theirs to give.** The ask says what happened in
   two lines. It offers actions ordered by expected outcome, best first. Each action is a button that does the whole
   job and says what it may spend. Reading something is never the action asked for.
7. **Every decision is shown,** with what was seen and why it was chosen. The rules are fixed and listed, so the same
   facts give the same decision.
8. **A person can always decide differently.** Every offered action stays available, and a task can be taken over or
   paused. A goal's settings say how much is done without asking.
9. **A spend limit is never passed, and nothing spends without one.** A goal's budget is a hard cap at or below the
   task policy's `max_goal_usd` ($100). A goal given no budget has no total cap, and each of its tasks still stops at
   its own limit. Reaching a goal's
   budget is an ask to its owner, with raising it as a button. The Task Manager may raise a task's own limit within
   its rules, or end the wait. While it is about to raise a limit, the budget hold hides its raise buttons (see
   below). Under `budget_policy: track`, budgets are recorded and stop nothing.
10. **Reduce decision drag.** Everything shown to a person helps them decide, and costs as little reading as the
    decision allows. The decision comes first, in two sentences at most, beside its buttons. Two asks that always
    follow each other are one ask. More than five of anything is a count, with the list one click away. A plan, its
    changes and its approval are in one place, and other pages link there.
11. **Work with each repo's own checks and deploy.** They say what the repo's owners count as good and as live. Muxxy reads what they already say before it runs anything
    itself, and repeats nothing they will run. It shows where each change stands on its path to live, and counts a change
    done when the repo's own process says it is live. What they find that no task covers becomes work
    ([Failures on the base](#failures-on-the-base), [After the merge](#after-the-merge), [Console](#console)).
12. **A stop caused by a system outside Muxxy waits for it. It asks nobody and spends nothing.** GitHub Actions, the
    code host, a model provider, the tracker and Muxxy's own Temporal and database are named in one registry
    (`outside.py`). A task stopped by one that is down has the owner `outside` at every level. It is told so in one
    sentence, is never set aside, and none of its tries or clocks run until the system is back. Then it is tried
    once more, which is none of its tries, from the work its last run kept. What only a person can give is the opposite case: a GitHub connection,
    a model key or the GitHub App's access is asked of that person at every level, with a button to the fix.
13. **A deploy disrupts no work.** Muxxy deploys itself on every merge while people's goals run. No task, run,
    review, plan, sweep, model call or request fails, restarts or loses progress because of a deploy. Old and new
    code run side by side while the services restart, so a change removes nothing the old code still reads until a
    later pull request. A problem a deploy causes is never a defect and asks nobody
    ([Deploys](#deploys)).

`tests/test_principles.py` holds principles 1, 4, 5, 6, 9, 10 and 12 over every situation, read from the code. It
walks every combination of a task's facts, then changes each fact from each distinct decision until no change
reaches a new one, at every level of autonomy. `supervisor/rules.py` `RULES` lists each kind of decision: its
owners, the obvious step it takes and the fact that limits a step it repeats. A decision whose kind is missing
there, an operator's ask with no button or one that asks a person to read, a repeated step with no limit, or a stop
an outside system caused that is not left to wait, fails a test. So does a status a workflow writes with no kind.

### What is tried, in order

For a task that is not moving, the first action that applies is taken. When it is a person's to take, it is the one
recommended:

1. Merge it: a review passed the commit and its checks passed.
2. Clear what blocks the merge, such as a conflict with the base.
3. Fix the findings that fail the merge test.
4. Try again with a stronger model, once, for a failure that is the work's.
5. Close it, when other merged work already covers it.
6. Ask a person, with the actions that remain as buttons, best first. At Assertive, set it aside, finish the rest,
   and list it in the goal's report with a button to try it again. At YOLO, take the best of those actions that
   Muxxy may take itself, and set the task aside once none is left.

A failed task's moves come from what lifts its cause (`failures.CAUSES` `lift`), never from its status alone:

- **A new run can pass now:** the system let the task down. Retry is the move.
- **Muxxy waits** for what the cause names and asks nobody: an outside system that is down, until it is back, or a
  change the run needs that has not merged (`needs_work`), until the default branch moves. Then the task runs again
  ([Every wait ends](#every-wait-ends)).
- **A person's step comes first,** such as editing the issue, adding a model key or fixing a setting. Its button is
  the first move, and Retry follows it.

The Task Manager decides a failed task by its cause first, and sends a stronger model only for a failure that is the
work's (`failures.stronger_serves`). [Who acts on a task](#who-acts-on-a-task) gives the order, under A failed task.

The list of needs reads the same answer (`actions.after_failure`). It offers Retry only when a new run can pass now,
and the task's page, labeled for the step, when a person's step comes first. A cause Muxxy waits out gives no need.
At YOLO, a stop that Assertive would set aside takes the first move its buttons offer that Muxxy may take itself:
Retry, a stronger model's fix rounds, or Resolve and merge (`moves.taken_at_yolo`, `rules._first_move`). The
decision is Muxxy's (`yolo_first_move`), and it does what the button does: a failed task runs again, and a task
parked at its pull request goes back through its review loop. Each such move is one of the task's drives, so the
Task API's cap of three bounds it. While the task's cause holds, Muxxy sets it aside instead. A cause that one of
these moves lifts holds once that move has used its tries. While a system a run
needs is down, the move waits for it.

A task that failed on its own work, asked of a person or set aside, has no recommended move. Its sentence says what
stopped it, by its diagnosis, and what would let it go on (`said.stop`). That is the `said.py` `STOPS` entry for the
diagnosis's kind, or else the diagnosis's own cause and fix, the words the task's card shows. The Task Manager records
them beside the kind (`stop_cause`, `stop_fix`). The needs list, the tracker post and the status event read the
same function, so all of them say what the card says. Only a task with no diagnosis says Muxxy could not tell why.
A task that waits before the next try names the clock time the Task Manager acts, from when it
stopped and its rule's wait (`RETRY_WAITS`). The console shows that time in the reader's own zone. Once the time has
passed, the next pass serves the sentence for what happened then.

### What a goal goes on without

At Assertive and YOLO, what would wait for a person's decision is set aside (`planner/aside.py`), and the goal
finishes the rest:

- **A task** the supervisor has tried every step on, and any task blocked behind it. Its standing is `set_aside`,
  under the planner, with the reason and the actions offered (`SETS_ASIDE` in `supervisor/rules.py`). At YOLO,
  Muxxy sets a task aside only once no move it may take itself is left on it. Until then it takes the first such move,
  as a person pressing its button would ([What is tried, in order](#what-is-tried-in-order)). A YOLO goal that
  resumes needs nothing more: the next pass decides each task again, a task with a move left takes it, and the
  sweep clears its set-aside reason.
- **An issue held for a person's decision**, such as a copy, an outsider's issue, or one that joined after the plan
  was approved. An issue missing parts runs as it is. The planner splits a large one first; it runs whole when that
  fails.
- **Part of a plan** (YOLO, `planner/sound.py`). Once the planner's fixes are used up, the tasks and issues its open
  serious problems name are left out, with all that waits on them. An issue's split is left out whole. The rest
  becomes the next version. YOLO approves it, and the budget limits what its work spends. A plan with a problem that
  names no part waits for its owner.
- **A default branch** whose second fix, on the strongest tier, did not work.

Each sweep, the planner's regular pass over a goal, records the reason on the issue's link (`set_aside`,
`issue_set_aside`). It clears the reason when the work goes on. A task
is set aside only while its status says it has stopped. The goal is met once everything else is done. Its epic stays
open while a set-aside issue is. The report and the goal's page list each one with why.

Each set-aside issue's button names what it does, from why it was set aside (`actions.set_aside_button`): Add to
plan for an issue that joined after the plan was approved, Run again for a task that ran and stopped, and Run as
written for any other hold. Pressing it (`POST /v1/goals/{id}/set-aside/retry`) reopens a met goal and starts that work at once:
the row already says why it was set aside, so the button asks nothing more. If that is refused, Muxxy
puts the goal and issue back as they were. No sweep makes a goal `met` if it got nothing done: the goal stays open,
and its owner is asked. The list of needs then asks about each issue the goal set aside, so the Board shows each in
Needs attention with its button. `board.place` serves such a row with no `set_aside`, so the goal's page counts it
once, as needing its owner, and does not list it under Set aside too.

These go to a person at every level:

- the goal's budget, the kill switch, a goal that is not running, and a review a person took over
- access only a person can give: a GitHub connection, a model key, the GitHub App's access to the repository, an
  approval the code host requires, or a model able to review

A task that waits on an outside system is never set aside: it goes on when the system is back.

A paused goal's task that Muxxy would move itself once the goal runs asks only for the goal's Resume
(`paused_goal_waits`), and stays off Needs you. A running task held for its budget or a person still asks, since it
keeps its slot and its repo-area lock while it waits. `rules.decide` asks what it would decide with the goal active, at the
goal's autonomy: a step Muxxy takes, or a YOLO set-aside, waits for the resume, while one a person makes, or an Ask
goal's asked-first step, is still asked.

Assertive still has a person approve the plan.

### Friction rules

Each rule prevents a known way for work to stop or be wasted:

- **Plan and build work once.** The planner leaves out work already in the repository and holds duplicates
  (`planner/copies.py`). A plan is approved once, however often Approve is pressed (`plans.claim_approval`).
- **Make each planned task one run's work.** New tasks are sized before the plan is shown. Large ones go back twice at
  most by default, then to an operator (`planner/draft_sizes.py`). A change and its tests are one task. After a limit,
  the next planning run keeps the full tasks and writes only what is missing (`plans.merge`).
- **Plan a large goal a few tasks at a time.** A plan holds five new tasks by default and names the rest as later work.
  Muxxy plans that work when those tasks have ended, from the repository as it then is (`planner/later_work.py`). A
  plan of 20 to 53 tasks went through eight versions without becoming one a person could approve.
- **Ask for a repo, never for a step, when the code is elsewhere.** A Jira issue whose code is in a repo its goal
  lacks is held for its repo, with the goal's Repos field as its first button, and a change there plans it
  (`planner/issue_repo.py`). A plan once left such an issue for a person, whose Done button closes the issue as
  done with nothing built.
- **Keep up with the base.** A mergeable pull request merges however many tries its task has used. One whose review or
  conflict stays unresolved can start over, once by default, before anyone is asked
  (`supervisor/remedies/start_over.py`). One whose checks still fail after a fix that changed nothing never does: its
  work may be right. Checks that fail on the base get fixed, and runs and reviews are told which
  fail. A reviewer checks any claim that a check already failed on the base.
- **End waits that can never succeed,** such as a hold for a budget that cannot be raised, or for a run whose pull
  request a person already merged on the code host. A canceled goal asks for nothing.
- **Stop sending back a task that is not converging.** A task has a turn limit for all its runs by its issue's size
  (the task policy's `max_turns_by_size`: 100, 200 and 400). The count covers the runs since a person last sent the
  task back or started it over, and a run that reported no turns counts as 80 (`supervisor/loop.py`,
  `UNREPORTED_TURNS`). Past the limit the Task Manager makes no stronger retry, further fix rounds or start-over. Its
  start-over keeps what the task spent, and needs room for one more run. A remedy the Task API refuses with a 4xx
  answer three times in a row for a task, within two hours, gives way (`supervisor/ledger.py`, `gave_way`); a 409 or a
  5xx answer does not count. A refused `raise_limit` leaves the hold to be ended or to the person. A refused
  `fix_again` or `retry_stronger` leads to a start-over, and a refused `start_over` to a set-aside or an ask. The
  refusal is logged once as a Muxxy defect for System health. After two hours the remedy may be tried again.
- **Find the limits first.** An issue that changes a workflow file is held at intake unless its goal's access may push
  that change. If a run changes nothing, another model checks whether the work is already there.
- **Send a model only a failure that is the work's.** The wait for a pull request's checks asks `failures.of_check`
  whose each check that did not pass is ([Review loop](#review-loop)). Muxxy starts a stopped check again, and a fix
  run starts only for a failure of the change. On 2026-12-14 GitHub stopped a check at its 10-minute limit twice, and
  each stop got a fix run told that the check gave no output. No prompt says a check gave no output. The Task
  Manager decides a failed task from its recorded cause first (`rules._failed`), as it decides a stopped review loop
  (`rules._parked`). A stronger model runs only for a cause `failures.stronger_serves` allows. That is a cause a new
  run or a stronger model lifts, or the work's own end a stronger model may get past (`Cause.stronger_helps`: a turn
  or time limit, a run that changed nothing). A record whose cause the table lacks may get one too. A cause only a
  person lifts, a wait, what only a person gives, a full disk and a conflict to resolve get none.
- **Keep each ask small and consistent.** One action handles many stuck tasks. Each page has one sentence for a
  plan's decision (`actions.plan_decision`), and its parts update together. New goal compares a goal with the open
  ones.
- **Make errors visible and checks repeatable.** Service errors become events for admins. Tests use no outside
  network. A workflow step that pipes its output sets `pipefail`.

### Who speaks

The roles that talk to people use the first person. Each has its own place and mark:

- **Goal Planner:** decides a goal's tasks, their size, split and order. It speaks on the goal's page, casually and
  with little technical detail.
- **Task Manager:** gets each task merged and asks when it must. It speaks on the task's page, briefly: what it saw,
  did and needs. Code, tables and events call it `supervisor`.

### What Muxxy says

Every sentence and control a person sees follows one rule:

1. It is true now. It predicts no outcome, and a sentence about a wait names the time Muxxy next acts.
2. It is said once on a page.
3. It is the server's one verdict, the same on every page.
4. It has the length and technical level of the reader's voice setting.
5. It scales to the goal's autonomy, with no button for a step Muxxy takes itself.
6. It holds no internals outside Details: no hash, model id, API path, JSON, field name or exception name.
7. It links to what it names. An ask also says why it is the person's and which choice fits.

`said.served` takes the goal's autonomy. At `full` and `yolo` each wording is one sentence (`said.brief`):
what Muxxy does, or what is the person's, which is a kind's `next`. `SAYS_WHAT` lists the kinds whose `what` says it
better. A record with no kind keeps its first sentence. The voice's detail still caps its words (`WORDS`). The
sentences served at the other levels, the cause, go in `details`, and the reason as written stays in `raw`, both for
Details. At `ask` and `standard` it serves what it served before. `task_standing` v4 carries the goal's autonomy and
this `said`. Every served text also carries `raw_by`, who wrote its `raw`: `muxxy` (a status or standing reason, or a hold or
wait reason Muxxy recorded), `outside` (an outside system's error) or `person` (a person's words). A record with no
mark is Muxxy's. A task's `reason_author` column holds it for a status reason: `request_cancel` stores `person`,
and `set_status` clears it unless given one. The mark is a new optional field in `said`, which the event schemas
already allow, so no event version changed. `said.py` decides no button. `moves.served` offers no take-over of a running review at `full` and
`yolo`, and `planner/actions.py` offers no need for an issue held for its gaps there, since Muxxy runs it as it is.

`said.py` `breaks` finds what a sentence leaks, and each prediction or promise of a time on `said.REFUSED`. "As soon
as" passes: it states a condition. `tests/test_principles.py` `CHANNELS` lists every channel whose texts the code can
list: a task's served sentence, its standing and its diagnosis, a need, a hold, a Board line, a goal's budget alert,
an outside system's sentence and a remedy's words. Every text of each passes `breaks`, at every tone, detail and autonomy.
`BREAKS_TODAY` names the texts that broke the rule when the test landed. A fix deletes its line, and the list takes
no new one.

`tests/test_said_rules.py` reads `src/meta_harness` for four kinds of case:

- a reason, a detail or an error's text cut at a number of characters
- an exception's class name in text that is not a log line
- a decision made by matching a reason's words
- a string with a phrase on `said.REFUSED`

`tests/said_rules_cases.json` lists the cases from the day the test landed. The test matches a case by its file, its
kind and its code, as `deploy/type_ratchet.py` matches a type error. A case the list lacks fails, even in a change
that removes another. A listed case that is gone fails until the change deletes its line. The test exempts
`from_words` in `supervisor/failures.py` by name, as the one function that may match a reason's words.

The writing pass ends with `said.checked` (`run_service/writing.py`), whatever came before it: a sentence that still
breaks the rule is left out. A console text with nothing left serves `said.not_plain`, which says so, with the text as
written under Details. A goal update's text with nothing left keeps the words the model wrote, after redaction (`outbound.Blocked` carries
the text as it reached the blocking stage in its `text` field), and its other texts
keep their rewrites (`planner/updates.py`, `_checked`). The update is saved with its digest, so the same state is not
written again at the next pass. A block by any other stage, such as a failed credential redaction, still stops the
update: `outbound.Blocked` names the stage that blocked in its `stage` field. A post to a tracker or a code host with nothing left is withheld, and `post_withheld` records
the text as written for admins (`outbound/stages.py`). Every service's app installs `said.install_scrubber`: it logs
an `HTTPException`'s detail as raised and answers with the internals taken out, keeping the last sentence, the remedy,
whole. In tests, a fixture in `tests/conftest.py` fails a test whose error answer breaks the rule.

### One charter for every model

Every model that decides something gets the charter (`config/charter.txt`, `src/meta_harness/charter.py`) before the
writing rules. A call that only writes gets the writing rules alone. The worker and planner stop at startup when the
charter is missing or empty.

### Prompts in one folder

Every prompt is a text file in `config/prompts`, changed by pull request like the code that fills it.
`prompts.render(name, **values)` (`src/meta_harness/prompts.py`) fills one
and refuses a value its text needs and did not get, and one its text never uses. It returns the text, the prompt's
name and a digest of its file and of every prompt given to it as a value. The worker stops at startup when a prompt cannot be filled. A prompt no code reads is
deleted: git keeps its history. The run service's prompts are there. Copies of them stay in
`run_service/prompts`, where the worker of the release before reads them while a deploy restarts it. That release
fills the new files too, so a prompt keeps the values it merged with: new text that takes other values is a new prompt
beside it, such as `guidance-rules-v2`, and a later pull request deletes the old one (`tests/prompt_values.json`).
The planning prompt is `plan-goal-v2.txt`, with a file for each block it holds only sometimes (`planning.PROMPTS`). Decision names
and fixed strings, such as `plans.GUARD_GAP`, come in as values. `ai.ask` takes a rendered prompt as its system text
or its prompt, and the call's row in `planner.model_spend` keeps each one's `name@digest` in `prompts`.
Every planner, System health, writing pass and supervisor prompt is there, the planner's voice and the split rule
included, and so are the review and fix parts of a run's prompt, its earlier rounds and last try, the rule on a
task's paths and versions, and the frame around the repository's guidance. `tests/test_prompts.py` fails a module that
asks a model with text `prompts.render` did not return. A smaller prompt goes into a larger one whole, or several
through `prompts.joined`, so a change to any file in `config/prompts` the call's prompt is built from changes its
`name@digest`. The test fails code that takes `.text` off a rendered prompt, except where the text is a run's
prompt, which its `run_prompt` event keeps whole (`TEXT_TAKEN`). Some texts stay in the run workflow's code, which
reads no file: what a run is told when its goal resumes (`workflows.RESUMED`) or when it goes on after a failure that
was not the work's (`workflows.RETRIED`), and the checks that fail on the base (`base_checks.said_to_run`). The planner and the task service check the folder at startup, as the
worker does.

## Goals and planning

A goal describes one outcome and names the repos that may change. The planner, one of [Muxxy's
services](#muxxys-services), chooses its issues and usually has a model plan the work. Once the plan is approved, the
planner makes a task from each ready issue. It follows the work until the goal ends.

`goal_repos.py` decides which of a goal's repos a piece of work uses. An issue, a draft or a cost uses the repo it
names, else the goal's first (`item_repo`). A planning or plan review run works in the goal's first repo
and reads the others (`run_repos`): each is cloned read-only at `/repos/<owner>/<name>`. `tests/test_goal_repos.py` fails Python code elsewhere that takes a goal's first repo by
index.

An **operator** is a signed-in user, or a caller with an operator key. A goal's **owner** is the user who created it.
A **sweep** is the planner's regular pass over a goal (`planner/sweep.py`). A **held** issue gets no task. Its issue
link, the record of which goal has it, says why.

### Creating a goal

`GoalIn` in `planner/service.py` lists the settings. `store.GOAL_MOVES` lists the allowed status changes:

- `planning`: the plan is being written or awaits approval. Only planning tasks can start.
- `active`: its plan is approved. Sweeps take in issues, and tasks can start.
- `paused`: no task starts. A coding or fix run in progress stops after its current turn. Its work is kept as a
  commit that is never pushed, and the task holds as `paused_with_goal`. The stopped run's `attempt_finished` (v2)
  records its spend with the decision `paused`, which v1 refused. On resume the next run goes on from that
  work (`from_run`), told it was paused. Reviews, checks and merges go on. The workflow takes this path behind
  `workflow.patched("goal-pause")` (`run_service/pause_activities.py`). A retry after a failure that was not the
  work's keeps its work the same way ([Restarts and send-backs](#restarts-and-send-backs)). Every view shows such a task as Paused, and
  one whose run is finishing its turn as Pausing.
- `budget_exhausted`: the goal reached its [blocking line](#budgets). No task starts, but sweeps go on.
- `met` and `canceled`: the goal has ended, but can be reopened.

Every goal is planned before its work starts. `planner/goals.make` makes every
goal, a person's and System health's, and a started goal begins in `planning`. `store.update` refuses `active`
for a goal with no `plan_approved_at`, and the check constraint `goal_active_has_plan` refuses it in the database.
Resume, reopen and a raised budget move a goal with no approved plan to `planning` (`store.started`). A goal saved
with `start: false` stays `paused` until its first resume. Migration 0089 moved each goal under way with no plan to
`planning`, and that goal's first plan decides on all its issues, those with a task too. An issue is covered when
the plan decided on it and kept it, or on the issue it was split from (`store.plan_covers`): an issue added back
after its plan left it out is planned again, and an issue that joined after the plan is never split or set aside.
A goal with such an issue is not met. A Plan again whose run does not start puts the goal back to work under the
plan it has.

Work no code change can do, such as granting a permission, is left out by the plan with a reason that starts
"Needs a person:", says the step and may end "Where: config:<kind>" or "Where: github_app"
(`planner/person_steps.py`); an address is never taken from a plan. Approving the plan holds the issue with the
kind `person` and the place (`held_fix_at`) and comments the step on it once. Nothing runs or splits it, and Plan
again leaves it out of the next plan; removed and added back, it loses the hold. An issue whose code is in a repo
the goal lacks is not a person's step: it is held for its repo ("Picking repos").
Needs you offers `do_step`: its first button opens the place (`health/destination.button`, the System health setup
card's), its second, Done, closes the issue as done (`close_removed.py`), and the goal is met once nothing else is
left. A plan whose every issue is left for a person is valid. The System health problem the goal was started on
becomes `setup`, chosen by `planner` unless a sysadmin chose its kind, so no fix starts on it again
(`health/store.left_for_person`).
A coding run can find the same: its prompt (`repo-task-v7`) tells it to change no file and end with "Needs a
person:" and the step, and the check of a run that changed nothing (`already-done-v2`) confirms it. The task then
closes with no pull request (outcome `needs_person`, behind the `needs-a-person` patch). The check says so only
when every blocking finding is a person's step, so code work beside one is never dropped. Each sweep reads the
goal's own links, whatever listed the issue, holds such an issue for a person, lets the task go
(`sweep._hold_for_people`, `store.ran_for_person`) and moves a tracker told the task's progress back to to-do.

A goal saved with Start after (`GoalIn.start_after`, a list of goal ids) is saved `paused` and not started. Its
columns `start_after` and `start_after_refs` hold the wait. It exists so a goal plans against main as it is once
the goals in its area end. The create route refuses a goal the person cannot read, a goal that has ended and a
`start_after` sent with `start: false`: Save never starts a goal, so it holds no wait. `planner/start_after.py` holds
the rule. Once every goal it names is `met` or `canceled`, the sweep turn's pass (`release_waiting`) starts the
goal as Muxxy's own work, with the same move as its Start: `planning` for a goal with no approved plan, then its
planning run. It starts no planning run before then. A picked issue an awaited goal holds goes into
`start_after_refs`, and the create answer's `said` tells the person ("<ref> is held by goal <id>; this goal takes
it when that goal ends."). An issue any other open goal holds is left out, as for any goal (`goals.make` sorts them).
At release the pass claims `start_after_refs` with `store.add_refs`, which moves an ended goal's issue to this goal,
records `issue_added` for each and clears both columns in the move that starts the goal. An issue another open goal
took meanwhile is left out and logged. Start on a waiting goal (the resume route) does the same at once and
returns what it left out in `said`. A goal's read serves `waits_for` (each awaited goal's `id`, `title` and
`status`) and `start_after_pending` (the refs not yet claimed).

Each goal records its source once, when it's created (`planner.goal.source`), and the API returns it. The source is a
list. It can name a label, a specification or its epic, `prompt`, `picked issues` and `assigned issues`. A
specification or prompt replaces the label. The source never holds the prompt's text, and later edits don't change it.
A goal from before this field has a source only if it has a saved specification. Otherwise, it's null.

New goal (`console/src/features/goals/NewGoal.tsx`) asks one thing at a time, in four panels. Each opens once the one
before is answered. An answered panel folds to its answer, with a pencil to change it. The open panel and the source
are in the address (`?step=`, `?from=`), so Back steps back one panel. Nothing is saved until a Save button is
pressed, and leaving with answers given asks first.

1. What the goal starts from: issues that already exist, a spec or an epic, or a description.
2. Its repositories and issue tracker. With one repo registered, it starts chosen. The tracker starts as the default,
   with its `goal_defaults`. Issues need a real tracker. A spec or a description may use the built-in one, which keeps
   the planned tasks in Muxxy.
3. What the goal is made of: a label with its open issues listed, issues picked by hand, or the tracker's assigned
   issues; a spec from a repo file, a tracker issue or an upload (`SpecField.tsx`); or the description. A goal can be
   set to plan only. A tracker with parents offers to create an epic for the planned issues.
4. How it runs: the autonomy level (the user's last choice), adversarial plan review (the user's last choice) and the budget
   (the user's planner default). More holds priority, parallel tasks, allowed overage (10%, once there is a
   budget) and, for a spec or a description, the label for the issues it creates.

The title is never asked for. Muxxy writes the title and description from the issues or the spec as soon as they are
chosen, and a described goal gets its title from its description on Continue. Text the operator wrote is never
written over. Choosing another source clears panel 3. A sentence above the buttons says what each Save button does
next.

While the description is written, New goal shows the open goals most like it, so the same work is not planned twice
(`planner/similar_goals.py`, `goals/SimilarGoals.tsx`). Two seconds after typing stops, when the description has 40
characters or more, `POST /v1/goals/similar` embeds it through `ai.embed` and compares it by cosine similarity with
each goal that is planning, active, paused, stalled or budget exhausted. A goal's vector is kept in
`planner.goal_embedding`, and is made again when the goal's text or the model changes. Up to `most` goals (3) at or
above `cutoff` (0.70) show under the description, each with its score, Open it and Not a duplicate. Saving while a
row shows asks once whether the closest goal is the same work. Nothing blocks the save, and a check that fails says
so in one line. Each goal shown and each answer is a `goal_similarity_judged` event, without the description's text.
The Performance page lists them (`GET /v1/goals/similar/shown`, `SimilarShown.tsx`), so an admin can set the cut-off
from the answers. The settings are the planning configuration's `similar_goals`: `enabled`, `model`, `cutoff` and
`most`. A bad value, or no model, stops the planner at startup. The model is the AI models job "Find similar goals".

### Autonomy and approval

Autonomy says how much is done without asking. The console calls the levels Chill, Standard, Assertive and YOLO.

| Level | Plan approval | Task steps and merges |
|---|---|---|
| `ask` | An operator | The supervisor asks before each merge, send-back, retry or stronger model |
| `standard` | An operator | The supervisor takes those steps. A clean pull request waits for the operator |
| `full` | An operator | `standard`, with `auto_merge` on. Some work that would wait for a person is [set aside](#how-muxxy-decides) |
| `yolo` | The planner takes the plan's recommended step | `full`, except that Muxxy takes a stopped task's best move itself before it sets the task aside |

- Even at `ask`, the supervisor recovers tasks with no workflow, waits, and ends tasks whose pull request ended.
- A goal can take only a level in the task policy's `autonomy_modes`. YOLO is off until an admin adds it, and stops
  taking plan steps if they remove it.
- Setting `autonomy` sets `auto_merge`. Setting only `auto_merge` on gives `full`, or keeps `yolo`. Setting it off
  gives `standard`, or keeps `ask`.

### Choosing issues

A goal takes in open issues with its `label`, and issues an operator picks by ref. A Jira goal can instead take issues
assigned to Muxxy's account. Planning from a description or specification needs none of these. A goal keeps its [issue
tracker](#issue-trackers).

- Only one open goal can have an issue at a time. A goal that is met or canceled holds nothing: an issue it had moves
  to the goal that adds it. New goal and Add issues leave out an issue another open goal has, save the rest, and say
  which goal has it (`store.add_refs`, `said`). After an operator removes an issue from a goal, its label cannot
  bring it back to that goal. Adding it by its reference can.
- Saving a new goal is one transaction: the goal, its level, its issues and its spec commit together, or none of
  them does. The planner starts a planning goal's first planning run on its next pass when that run never started:
  the goal has no plan and no planning task (`plan_pass.first_run_missing`).
- A Jira project's `pickup_status` can hold back issues in other statuses (`planner/ready.py`).
- Removing an issue cancels its unfinished task. If the task has an open pull request, removal needs `force` and
  leaves the pull request open.
- The Remove dialog can also close the issue as won't do (`planner/close_removed.py`), after a comment that says who
  removed it. GitHub closes it as not planned. A Jira project moves it to its `unplanned_status`, "When closing
  without doing it", or to Won't Do when the project sets none.
- Jira's sign-in goes only to an https `*.atlassian.net` host, or one in `MH_JIRA_ALLOWED_HOSTS`. Muxxy checks this on
  save and before each request.

### Picking repos

A goal with no repos cannot be planned. Before `plan_one` (`planner/service.py`) plans one, `repo_pick.pick`
(`planner/repo_pick.py`) asks one model, under the job `write`, which of the owner's writable repos the goal
needs. The model reads the goal's title, statement and specification text, and each repo's name, description,
language and last push, as data. The repos are those `reach.offered` lists for the owner with `write` access,
most recently pushed first, at most `repo_pick.max_repos` of `config/planner.json`. A name not in that list is
dropped, and each reason goes through `outbound.plain`.

`plan_one` saves the answer through `change_with` as the goal's `repos` and `repo_reasons`, so `goal_changed`
records them, and then plans as it does for any goal. Every failure, including a GitHub connection that cannot
be read, raises `PlanError`, which `plan_one` logs once and retries at its next pass. An answer with no listed
repo saves `repo_reasons` as `{}` and leaves the repos empty. `plan_one` then asks the model no more, and the
action `no_repo_found` (`planner/actions.py`) tells the goal's owner that Muxxy found no repo. Its button opens
the Repos field on the goal's Settings tab.

A console user may also create a goal with no repos. `POST /v1/goals` allows that only with their own GitHub
access (`owners.asking()` is set and GitHub sign-in is set up), for a goal planned from its description or from a
specification sent as text, and with no picked issues. Any other request with no repos is refused with "Pick its
repos: a goal that takes issues by label or by key, or plans from a specification issue, needs them." A goal that
watches a label is not refused ("Watching a label", below). For an
allowed request the route calls `repo_pick.pick` under the request's `Work` before it saves, with the goal's
title, statement and specification text, then saves the goal with the picked repos and sets their
`repo_reasons`. When the pick fails or names no repo, the route refuses the request with the pick's reason and
saves nothing, so a stored goal always has a repo. New goal leaves Repositories optional for these goals, and
the goal page shows each picked repo's reason.

**A repo a plan links to** (`planner/linked_repos.py`). A planning run can name repos the goal's code links to,
in the `needs_repos` field of its last `plan_summarized` event (`plans.latest_needs_repos`). When
`planning.collect` saves the run's plan, `linked_repos.take` reads the goal again from the store: sizing and the
writing pass ran since the goal was read, and a person may have changed it meanwhile. So an edit to the goal's
repos made then stands. A met or canceled goal takes nothing. `take` keeps each name the goal lacks that the
owner can push to: `reach.offered` lists it for the owner with `write` access, matched whatever its case. It
drops the rest. A sysadmin goal takes none. The kept repos go after the goal's repos through `change_with`, each
with the reason "A plan found code in <first repo> that links to it." One planning run then starts that revises
the saved plan, as Plan again does, so it reads the new repos at `/repos/<owner>/<name>` and can write tasks for
them. Its `external_ref` ends in `:repos`, which `planning_spend` counts as the planner's own. On a watching
goal's open intake, the run keeps the added repos, though the intake's issues name only the goal's own. A run
that adds nothing starts no further run, so the goal's repos only grow and the chain ends. A goal whose plan is
not being made, such as a paused one, takes the repos and gets no run, as Plan again reads them. `take` returns
the goal it read, so the steps of `collect` after it start their runs with the added repos. The planner logs once
a failed read of the owner's GitHub connection, a change the store refuses, or a run that cannot start, and the
saved plan stands. The sweep and a read of the plan's page both collect, so both pass `change_with`. No planning
run starts for a met or canceled goal, whoever asks: `planning.start` refuses it.

**An issue whose code is in another repo** (`planner/issue_repo.py`). A goal's repos can be wrong for one of its
issues: New goal fills in the last goal's repos, and a Jira issue that names no repo takes the goal's one repo
unchecked (`trackers/jira.py`, `repo_for`). The planning run reads the goal's repos and is the first to see it. Its
prompt has it leave the issue out with a reason that starts "In another repo:", which is the decision kind
`other_repo` (`plans.OPENINGS`). What follows depends on the issue's tracker. Each tracker says whether an issue's
repo comes from its goal (`Supported.repo_from_goal`, `trackers/base.py`): Jira's does, since its issues are in
projects. A GitHub issue is in a repo and its work is done there, so one whose code is elsewhere is left out as
any issue is, with the reason on the Plan page.

For an issue whose repo comes from its goal (`plans.left_for_repo`), `issue_repo.hold` holds it as `no_repo` in
the commit that saves the plan, before anyone approves it, and keeps the repos the run read (the planning task's
`repo` and `reads`) as `planner.issue_link.not_in_repos` (migration 0108). A label's issue the goal has not swept
in gets its link there, as an issue left for a person does. The recorded reason starts "a plan found its code is
not in the goal's repos", then names them and gives the planner's words. A plan whose every issue is held so is
valid, and approving it changes nothing for the issue. While every one of the goal's repos is ruled out for the
issue (`issue_repo.elsewhere`), no planning run is given it (`issues_found`), and the sweep leaves its recorded
reason in place.

The hold clears the issue's `planned_at`, so an earlier plan that kept it no longer covers it (`plan_covers`): it
runs only once a plan made after it has its repo keeps it.

The hold's need is `choose_repo` (`actions.lifted_by`, `issue_repo.ruled_out`), and its buttons are Change the
goal's repos, Remove from the goal and Open the issue (`actions.LIFT_BUTTONS`). An issue held for its repo because
its own text names none keeps `edit_issue`: a change of the goal's repos does not place it.

The `choose_repo` need has no Done: that closes an issue as done, and nobody did this work. Its first button
opens the Repos field on the goal's Settings tab, where the `no_repo_found` need opens too. Naming the repo in
the issue's own text lifts the hold as before (`sweep._take_in_one`).

`PATCH /v1/goals/{id}` also takes `adversarial_review` (a boolean; null leaves it as it is). The route saves it with
`plan_review.set_enabled`, not `store.update`, before it answers the goal. A PATCH may send only that field.

A change of a goal's repos (`PATCH /v1/goals/{id}`) lets go of each unstarted issue outside the new repos, except
one held as `no_repo`: the repo on its link only stands in for one, so the link takes the goal's first repo
(`store.update`). The route then calls `issue_repo.place`: an issue with exactly one of the goal's repos that no
plan ruled out goes there (`store.place_link`), with the reason "A plan found its code is not in <repos>, which
leaves this repo." With two left, or none, it stays held, since Muxxy never guesses where work runs. When an
issue was placed, the route saves "The goal's repos changed: plan <issue> in <repo>." as a change to the goal
(`goal_changes.add`) and starts the revising run a described change starts (`goal_changes_apply.applier`), so the
new plan decides on the issue. A watching goal's next intake plans it instead. When the run does not start, the
planner logs an error, the change stays saved, and the issue is held as `after_plan`, whose need offers Plan
again.

An issue whose tracker names no repo works in the repo Muxxy gave it, the one its link holds with `repo_reason`
while the goal still names it (`issue_repo.given`): the sweep runs it there, whether its label or its key brought
it in (`sweep._take_in_one`), and a planning run plans it there (`issues_found`).

### Planning

A planning run is a `task_type: plan` task. It reads the goal, its specification and issues, and a checkout of every repo
of the goal: the first at `/workspace`, the others read-only at `/repos/<owner>/<name>`. A plan review run reads the same. It changes no file and opens no pull request. Its prompt treats specifications and issues as data. Each
result or edit is a new plan version. A plan has drafts of new issues, decisions to keep, leave out or split existing
ones, and gaps it doesn't cover.

`plans.validate` checks the plan, and `planner/draft_sizes.py` sizes its drafts, six at a time, with their starts
spaced by the sizing pace. Until the plan is saved, `planning.step` holds the step under way (reading the run's drafts,
sizing them, the writing pass), and the Plan tab's decision says it in place of the run writing the plan. A plan with any reason in `invalid` can't be approved. Those reasons go back to the planning model, so they name its draft ids. People read
`plans.said` instead, served as `invalid_said`: tasks by title, issues by key. The Plan page, the decision bar and
Needs you show only that. While a new version is being written, the last version's reasons are hidden. The planner gets at most `resize_rounds` runs (two by default) to fix sizing problems. Asking for a
new plan returns an `active` goal to `planning`, so no coding task starts until it's approved.

**Later work.** A plan holds at most `max_new_tasks` new tasks (planning configuration, 5 by default): the ones that
come first. The planning run names the rest among its gaps, one line each, starting `Later:`. `planning.gather` moves
those lines to the nullable column `planner.plan.later`, so they ask the operator nothing, and
`GET /v1/goals/{id}/plan` returns them as `plan.later`. A run that writes more tasks than a plan holds keeps the first
in dependency order, and the titles of the others become later lines (`later_work.cut`). A task that replaces a split
issue always stays and isn't counted. The plan's reviewer reads the lines, so a requirement they cover is no missing
step. An edit, a suggested fix, a resize and Plan again keep the lines unless they name new ones.

When the goal's tasks have ended and its newest plan names later work, the sweep leaves the goal `active` and
`later_work.start` starts a planning run with the external ref `plan:<goal>:<version>:later`, at every autonomy level.
The goal goes back to `planning`. That run is told the lines and how each of the goal's issues ended, and reads the
repository as it then is. Its plan is sized, reviewed and approved like any plan. A later run that writes no task ends
the chain: the planner sends the goal back to work without asking, and the next sweep ends it. Lines such a run still
named become gaps that start `Not planned:`. A goal that only plans and a watching goal are planned whole
(`planner/later_work.py`). The Plan page compares a plan with no version from before the last one whose tasks became
issues (`plan_view.baseline`), so a later plan never shows the built plan's tasks as removed.

Each later run counts against the goal's budget and the 20 runs an hour one goal may start. For a goal with a budget,
a later run also starts the count of what planning spends unasked again (`planning_spend.refusal`). A goal with no
budget keeps one count.

**Goal changes.** A person describes a change to a goal with `POST /v1/goals/{id}/changes` (`{"text"}`, up to 4000
characters), or with a note on Plan again. Both go through `goal_changes.add` (`planner/goal_changes.py`), which appends
`{"text", "by", "at", "plan_version"}` to the nullable column `planner.goal.changes` and emits `goal_change_asked`.
`plan_version` stays null until a plan takes the change in. A met or canceled goal refuses a change with "reopen it
first" (409). `GET /v1/goals/{id}` returns `changes`, oldest first.

`GET /v1/goals/{id}/change` says what saving a change would do (`planner/goal_edits.py`), from the query `repos`,
`refs`, `label` and `described`. It answers `removed`, `added`, `running` (started tasks in a removed repo),
`not_started` (issues there with no task, or a queued or blocked one, with `created`), `plan` (`none`, `now`,
`waits` or `kept`, with `why`), `planning_usd` and `refused`. It changes nothing and calls no model. A met or canceled
goal answers 409. The save calls the same `what_happens`.

`POST /v1/goals/{id}/change` saves a whole change and plans the goal once (`planner/goal_save.py`). The body is
`fields` (the `GoalPatch` fields plus `repo_reasons`; a setting fixed at creation is refused with 422), `refs`, `text`
(up to 4000 characters), `running` (`cancel` or `finish`) and `close_not_started`. Under the goal's sweep lock it
works out the change with `what_happens` and refuses any reason in `refused`, or a removed repo with started tasks
and no `running`. With `close_not_started` it first closes the issues in `not_started` that the goal created, as not
planned, through `cancel_issues.close_created` with a comment that says the person moved the goal off the repo. Those
with no task are closed first because the save then drops their rows. It then saves the fields, places issues held for
their repo, looks at a changed budget (`budget_api.changed`), and takes each `not_started` issue with a queued or
blocked task out of the goal through the function `DELETE /v1/goals/{id}/issues/{ref}` also calls, which cancels the
task. With `running: cancel` it does the same, with `force`, for each task in `running`, and closes each of its open
pull requests with `close_pull_request`; the comment goes through `outbound.prepare`. With `finish` those tasks go
on and their issues stay. It then adds `refs` with no sweep and reads the goal again. When that goal plans again, it
saves one note (`goal_changes.add`) with `text` and a line for each repo, label and issue change, and starts one run.
The answer is the goal, `said` and `done` (`tasks_canceled`, `pull_requests_closed`, `issues_closed`, `errors`). A
refusal from the task service, the code host or the tracker adds a line to `errors` and a warning that names the goal;
the saved fields stay saved. Work already ended is skipped and not counted again. Sending the same
change twice notes nothing twice. It records `goal_changed`, `issue_dropped`, `goal_change_asked` and no new event.

**Watch columns.** Three nullable columns hold the label watch. `planner.goal.watch`
is JSON, `{"repos", "since", "stopped_at"}`. `planner.goal.intake_at` is when the goal's open intake started.
`planner.issue_link.repo_reason` is why the planner chose the issue's repo. `store.set_watch`, `store.set_intake`
and `store.set_link_repo_reason` save them, and `store.place_link` gives an issue held for its repo the repo and
the reason together. `store.watching_goals` lists open goals whose watch has no `stopped_at`,
oldest `since` first. `planner.goal.watch` is set by the route below. `repo_reason` is set by the label watch below. `intake_at` is set by the intake below.

**Watching a label.** `POST /v1/goals` takes `watch` (`{"repos": [...]}`) for a goal with a label
(`planner/watch.py`). Such a goal may name no repo, since its repos are the ones its issues are in. The route saves
`watch` as `{"repos", "since": <now>, "stopped_at": null}`, with the title "Issues labeled <label>" and the
statement "Fix each open issue labeled <label> as it appears." It refuses a title or statement other than those.
It refuses a watching goal with no `max_usd`, one
saved while the budget policy is `track`, and one planned from its description, a specification or Plan only. It
also refuses one whose label another open goal watches in the same place: the same Jira project, or a GitHub repo
the two share. A watch with no repo limit covers every GitHub repo. The look reads every goal as
`Work.for_deployment`, and the refusal names the other goal only to its owner. Starting the goal saves an empty plan
approved by the person who started it (`plans.save_watching`), and the goal is `active` at once. No planning run
starts until an issue comes: `plan_one` leaves a watching goal with no issue as it is. `plans.problems` still
refuses an empty plan for any other goal. `POST /v1/goals/{id}/watch` with `{"on": false}` sets `stopped_at`;
`{"on": true}` clears it while the goal is open, after the same look for another goal. Each change emits
`goal_watch_set` (`goal_id`, `on`, `by`). `GET /v1/goals/{id}` serves `watch` with `last`, `{"at", "refs"}`: the
planner's latest `issue_added` events, those within five minutes of the newest, or null when it took none in. The
sweep never meets a goal that watches, and reads no label for a goal with `watch`: it takes in the issues added to
it, as it does for issues added by key. An issue whose tracker cannot tell its repo works in the repo the planner
picked for it, the one its link holds with `repo_reason` (`issue_repo.given`). The sweep holds an issue as
`no_repo` only when it has neither. It once read each issue again and held every picked issue of a goal with two
repos, which asked the owner what the watch had decided. Once the goal stops watching, it is met when its work ends, and one that
stopped before any issue came is met once none of its tasks has work left.

**The label watch** (`planner/label_watch.py`) is the one reader of a watching goal's label. The planner starts it
with `passes.every("label watch", ...)` every `MH_LABEL_WATCH_SECONDS` (300; 0 turns it off; a bad value falls back
to 300 and is logged as an error that names it, `fallback.py`). Each turn takes `store.watching_goals`, oldest
watch first, and looks at each goal (`label_watch.look`) as `Work.for_goal` in its own `passes.part`, so one goal's
failure never stops the next. The planner service also looks at one goal at once, behind the request
(`passes.once("label watch of one goal", ...)`): when a watching goal is created, when its watch is turned on
again, and when it resumes. `POST /v1/goals/{id}/sweep` (Check for new issues now) waits for a look of a watching
goal before it sweeps, and its answer's `errors` start with what the look could not do. A goal is looked at by one
look at a time (`Hooks.looking`): a second that starts while one runs does nothing. A paused goal is skipped. For
a goal that is not paused a look:

1. Reads the open issues with the label: `Tracker.list_labeled(label, repos)`, where `repos` is the watch's limit.
   Muxxy's own tracker reads its table. A read that still fails after the transport's retries goes into the goal's
   sweep errors (`service.swept`), nobody is asked, and the next turn reads again.
2. Routes each issue by `store.link`. No link, or a link to a goal that has ended, joins this goal. A link to
   another open goal stays there, so an issue with two watched labels goes to the goal that has watched longer. This
   goal's dropped link stays out and never goes through `store.add_refs`, which would clear the plan's decision.
   This goal's closed link goes back to open with no task and no plan decision (`store.reopen_link`), and the goal is
   swept, so planning runs again. When a plan keeps the issue, `sweep.new_task` finds the closed task that
   `tasks.create` answers with and calls the Task API's `reopen` in place of making a task. This goal's open link
   held as `no_repo`, with no task, is placed again by step 3 when there is something new to go on: the issue now
   names a repo, or its link has a `repo_reason` for a pick that was never used. `store.place_link` then saves the
   repo and lifts the hold, and the goal is swept. A second pick that names no repo clears `repo_reason`, so no
   model is asked about the issue again until its text names a repo.
3. Gives it a repo. A GitHub issue stays in its own repo. An issue of Muxxy's own tracker stays in its own repo too, and is left alone when the owner cannot push there. Any other names its repo
   with a `Repo:` line or a `repo:<name>` label, checked against the repos the owner can push to
   (`reach.offered`) and the watch's limit. One that names none goes to `repo_pick.place`, which asks one model
   (job `write`, prompts `place-issue-goal` and `place-issue-goal-input`) for the one repo the issue's work is done in. The
   model gets the issue's title and text, the repos the owner can push to within the limit, and where the owner's
   earlier issues of the same tracker project did their work (`store.repos_of_earlier`): each repo with how many
   of them became a task there and the titles of the latest. Earlier issues weigh more than a repo's name or
   description, which alone sent issues to the wrong repo. The repo and its reason are kept on the link
   (`issue_link.repo`, `issue_link.repo_reason`). No pick, or a named repo the owner cannot push to, joins the
   goal held as `no_repo`, with a reason that says which. An issue that is in or names a repo outside the limit is
   left alone.
4. Adds it. A repo new to the goal joins its `repos` through `change_with` (a `goal_changed` event). The issue joins
   through `store.add_refs`, with an `issue_added` event from the planner, and the goal is swept at once.

A sweep of a watching goal reads from the tracker only the issues that are open or whose task has not ended
(`sweep._record_closed`), so the sweep does not grow with the goal. The hourly follow-up
(`sweep.follow_up_goal`) covers an active watching goal too, and refreshes the title and labels of each closed
issue whose task ended, as it does for a met goal's issues. A watching goal that is paused, stalled or canceled has no sweep, so
its follow-up is the full one.

**The intake** (`planner/intake.py`) plans a watching goal's new issues while the goal stays `active` and its tasks
run. A watching goal never moves to `planning`. When the sweep of an active watching goal holds an issue no plan
decided on, `service.sweep_one` starts one if `intake.due`: no open intake, no planning task, and budget left. It
does so at every autonomy level, and asks nobody. Starting sets `intake_at` (`store.set_intake`) and runs
`plan-goal-v2`, unchanged, through `planning.start` as Muxxy's own run. The run gets the open issues no plan decided
on, at most `max_issues`, oldest first, read through `issues_to_plan`, so an outsider's text is withheld. It works
in the repos those issues name (`planning.intake_repos`). An issue that joins while the intake is open is left for
the next one. Each such issue is held as `after_plan` with "Muxxy is planning it." (`intake.HELD`), and the hold
lifts by itself (`actions.lifts_itself`), so only the plan asks. `plan_pass.planning` is true while `intake_at` is
set: the planner's turn collects, reviews and suggests fixes as for any plan, the goal serves `planning`, and the
scheduler still admits its tasks (`_goal_hold` holds only a goal whose status is `planning`). While its run
drafts, the Plan page says new issues wait for its plan and the goal's other tasks keep running. Between setting
`intake_at` and recording the planning task, the newest plan is the one approved before the intake
(`intake.starting`): the planner's turn does nothing, no page or need offers to approve it, and the approve route
refuses it. Approving it there would close the intake and leave its run uncollected. If the planner stops in
that window, the intake opened before the new process started (`intake.SINCE`). No start is in flight for it
(`intake.stranded`). The next sweep starts its run again with the same `intake_at`. The run's `external_ref` finds
the task the stopped planner may have made. The result is the
next plan version. `plans.problems` accepts an intake plan that leaves out every issue. YOLO approves it with
`yolo.step`; at the other levels the owner approves it from Needs you or the Plan page. Approving applies the plan,
clears `intake_at` and sweeps the goal, with no status move (`service.activate`). Plan again on a watching goal
reruns the intake with the note and moves no status (`intake.again`). A Plan again whose run does not start
closes an intake that has no plan of its own yet (`intake.back`). Every intake run counts against the budget, and
`max_unasked_usd` counts from `intake_at` (`planning_spend.refusal`). `planning_spend.runaway` still applies.

A saved change then revises the plan (`planner/goal_changes_apply.py`), by the goal's state. A planning goal with no
run drafting starts a revising run now, with the change as its note. One with a run drafting starts none, and the
change waits for that run's plan. An `active` or `stalled` goal does what Plan again with a note does: it goes back to
planning, running tasks go on, nothing new starts until the revised plan is approved. A watching goal reruns its
intake instead and stays `active`. A paused goal that only planned
gets a revising run and stays paused (the planner's pass saves that plan, `service.collect_paused`). Any other goal
only keeps the change. The run spends from the goal's planning budget, as Plan again does. A revising run's input
marks each task `[not started]`, `[running]` or `[done]` on its heading line (`planning.draft_heading`,
`planning.with_states`). Every planning run gets all the goal's changes, oldest first, after the goal's text
(`plan-goal-changes`, `planning.filled`), so a later Plan again cannot undo one. A plan version saved from a run that
took changes in sets their `plan_version`, and its note lists them (`goal_changes.pending`, `mark`).

A change saved while a run drafts waits (`plan_version` null). When that run's plan is saved, the plan pass starts one
revising run (`planning.revise_for_waiting`), with every waiting change in its note, oldest first. It starts before any
review or approval, at every autonomy level, so a YOLO goal never approves the plan without them: the goal waits on a
planning task until that run ends, and its plan then goes through review and approval as any plan does. A change saved
while the revising run drafts waits again and is taken in the same way. If the run cannot start, the plan stands, the
change stays waiting and the planner logs an error.

**The planner's pass.** Each pass gives every planning goal one turn (`service.plan_turn`). The goal waits on one
thing, read from its records by `plan_pass.waits_on`:

| It waits on | The turn |
|---|---|
| Its first planning run, or its owner's choice among issues that are not ready | Starts the first run, once the choice is made |
| A planning task | Saves the task's plan when it has ended |
| A review that is due | Starts the review |
| A running review | Reads it when it has ended, and sends the planner back for what blocks |
| An approval that is creating its tasks | Nothing |
| A watching goal's intake whose run is starting (`intake.starting`) | Nothing |
| Its owner's decision | A YOLO goal's recommended step, and nothing else |

A goal that has a plan is planned again only by Plan again, a fix its owner accepts, or a bounded step of the
planner's. The turn starts nothing for a plan that waits on its owner's decision, and every step runs each turn, so a
plan saved by the Plan page's read gets its review at the next pass. `tests/planner/test_plan_pass.py` leaves a goal
in each of these for several passes and fails any task or event it did not expect.

A System health goal whose newest plan leaves out every issue and adds no task is the exception: after collecting the
plan, the turn cancels it (`plan_pass.empty_health_plan`), so its need to Plan again ends. A person's goal with that plan
keeps the need.

**Open questions.** The plan's gaps show in its decision box, above the buttons (`PlanPage.tsx`, `OpenQuestions`).
Fine as planned takes a gap out of the newest version's gaps and records who did it, and when, in `dismissed_gaps`
(`POST /v1/goals/{id}/plan/gaps/dismiss`, `plans.dismiss_gap`). A fix the planner suggested only for dismissed gaps
is dismissed with them (`suggestions.dismiss_gap`). Change it opens a field, and Send to the planner plans again with
the note "About <gap>: <answer>", up to one planning run's limit. When the planner offered answers (`gap_choices`),
each is a button: the first settles the question as planned, and any other plans again with that answer.

**Splitting.** `planner/split_rule.py` holds one rule for the planner, the sizer and a Split draft. Work is too
large for one task only when one run can't finish it or one review can't check it. The same edit across many files
is one change. An issue becomes at most `max_split_parts` tasks, 8 by default, and a plan that splits one into more
can't be approved. When an issue says how to divide its work, the planner follows it. Settings shows the number
and the rule.

**Spending.** Each planning run has a limit. Runs Muxxy starts itself share `max_unasked_usd`, $12 by default.
They include continuations, resize runs, suggested fixes, automatic reviews and their fixes, and YOLO's replans and
review fixes. Muxxy records whether a person or Muxxy requested each run. No more starts once that limit or the goal's
budget, without overage, is spent. The plan's page then says why and asks the owner. A run or review a person asks for
starts the count again. For a watching goal, the count starts at its open intake.

Every start of a planning run says whether the planner started it itself (`planning.start`, `unasked`, with no
default), and a test fails a call that leaves it out. Whoever asks, one goal starts at most 20 planning runs and
reviews in an hour (`planning_spend.runaway`). The next is refused with what to do, and logged as a defect.

### Reviewing the plan

A second model can review a plan before approval (`planner/plan_review.py`). New goal's switch starts off and then keeps each
person's last choice in their settings (`planner.plan_review`). A request that leaves `adversarial_review` out uses
the creator's saved choice, whatever the autonomy.

- The reviewer is the first configured candidate from a different model family than the planner. With none, there is
  no review. Its instructions are the shipped, locked skill `adversarial-plan-review`, never a saved copy.
- The planner revises the plan for blocking findings, then the reviewer looks again. `adversarial_review.max_rounds`
  caps automatic reviews, at two by default. An operator's edit restarts that count.
- Each review can spend `adversarial_review.max_usd`, or else the planning run's `max_usd`.
- The plan API serves that limit as `review_usd` (`planner/plan_api.py`). The plan's decision names it on the button
  that starts a review, "Review this plan (up to $4)" or "Review again (up to $4)" (`planner/actions.py`). When the
  limit cannot be read, the button has no figure.
- A review that records nothing is `canceled` or `failed`, never clean. A review that could not start is recorded
  the same way, as `failed` with the reason and no task (`plan_review.not_started`).
- `plan_review.standing` says where a version's review stands: `due`, `running`, `done`, `unfinished`, or none
  owed. An unfinished review puts "Review the plan" first in the plan's decision, with "Approve without a review"
  second, and the sentence says no second model has checked the plan. A person can approve without it. The review
  runs again on the same version.
- A YOLO goal's plan is never approved unreviewed while its goal has reviews on. Muxxy takes the review once more for
  the version. When that reads nothing either, or the press is refused, the plan's buttons go to its owner at once.
- At YOLO, a plan that holds nothing for its owner serves `quiet`, and the Plan page draws no decision box: no
  sentence about the review, no Approve now and no review button. The box returns for a question about a task that
  loosens a guard, the budget, or a step Muxxy stopped at.
- While a review runs, the plan's decision has no button and links Approve now (`actions.plan_decision`). Approving
  the plan or saving an edit cancels the running review (`plan_review.cancel`, called from `plan_api.stop_review`).
  The review keeps the findings it recorded, and its state reads `canceled`. Those findings do not block approving an
  edited version, and the plan offers a review of the new version up to the review's spend limit. Planning again
  leaves a running review alone.

### Approving the plan

Approval creates the plan's issues, then makes the goal `active`.

A goal created with `plan_only` (New goal's "Plan and decompose the work only. Don't build yet.") stops after
approval instead: `activate` moves it from `planning` to `paused`. Its issues exist in the tracker, and its epic stays
open, since `epics.close` waits for `met`. No sweep takes a paused goal's issues in, so nothing is built. The console
shows it as Planned, and its one move is **Build this plan** (`goal_moves.planned_only`). Needs you lists the same
step (`build_plan`, which no autonomy level takes), and the Work tab shows it above the issues, each of which reads
Not built yet. The planner writes one update after the approval, saying what Build this plan starts. The approved
plan links the planner task that wrote it. Build this plan resumes the goal: it becomes `active`, `plan_only` is
cleared, and its first sweep builds the issues as they are in the tracker, with no new plan.

- Approval refuses an invalid plan. No plan can be approved or edited while a planning run is drafting the goal's
  plan. An operator can approve with review findings open.
- Only one approval of a goal runs at a time. It renews its claim every minute, and an unrenewed claim expires after
  15 minutes. The claim keeps who approved, into which tracker, and the plan version. An approval runs as a task of
  its own, so a request cut short does not stop it. A planner that stops leaves the claims of its running approvals,
  and the next one finishes each as the person who approved it. Startup releases every other claim: one that names
  nobody, one older than 15 minutes, and one whose plan has a newer version. So **only one planner may run**.
- Approving again skips issues already recorded. If the tracker refuses an issue, the goal stays in `planning`.
- Every issue the planner files goes through `filings.once` (`planner/filings.py`): the plan's tasks and epic, a
  base fix, follow-ups, security alerts and a split's parts. It records the filing's key before it asks the tracker,
  and the issue's provenance line holds the key's mark (`filing`). A try cut between the tracker's answer and the
  record looks for the mark among the repo's open issues, and files only when none has it. An issue recorded but
  closed or deleted since is filed again. An issue Muxxy files on its own, with no goal to take it in, moves to its
  project's pick-up status through `filings.settle`: System health's issues and the security alerts' alike.
- Approving a plan never replaces reading an outsider's issue.

**YOLO** (`planner/yolo.py`) takes the Plan page's first button (`actions.plan_decision`) as the owner, with the
button's usual checks. Its planning and review runs record Muxxy as requester. It tries each step once per version,
or again if another approval was running. Any other refusal leaves the plan for the owner.

- YOLO never raises a budget. It can approve a plan that may need more, but the budget still limits the work.
- YOLO never approves a plan with an open blocking finding. It starts at most two fix runs, then saves any sound part
  as a new version (`planner/sound.py`). If there is none, the plan waits for its owner.
- If a plan can't be approved, YOLO plans again at most twice, then waits. Both limits cover all versions.
- When YOLO will take the step, the Plan page draws no decision box, and the needs list drops the plan's needs.
  One check decides both, with the step's own rules (`yolo.next_step`, `yolo.for_page`). The buttons come back at
  once when Muxxy's press is refused (`planner.yolo_step.failed`), and after 2 minutes when the step hasn't happened.
- A held issue that Muxxy will split itself asks nobody to split it until its tries run out. The goal's issues
  carry `muxxy_split` for it (`auto_split.promises`), so its Board card shows one line in place of Split and Run
  anyway. The needs list uses the same check (`auto_split.will_split`). The 2 minutes start when Muxxy first says it
  will make a try (`planner.auto_split_promise`). If the issue isn't split by then, the buttons and the need come
  back with the reason. Muxxy and a pressed button both claim the split (`store.claim_split`, `store.run_anyway`),
  so only one split happens. If the person wins, Muxxy drops its try and does not count it.
  A Split window the operator opened before Muxxy's try stays open with its drafts until they close it, also when
  the card moves to another Board column (the Board keeps open windows, `SplitWindows` in `sizing.tsx`). It warns
  that Muxxy's split may go first, and a refused Create (409) says the drafts were not saved.

### Picking issues

Pick issues finds issues by key or text. Its table lists what matches the typed or pasted text, and with nothing typed,
the goal's own issues, the issues picked and those its label takes. It loads a list of open issues once when it opens,
without their descriptions, and keeps it while the console is open. The console matches keys and titles itself
(`features/goals/findIssues.ts`). For Jira, the planner also keeps this list for each site, account and project, and the
Label field uses it too. After 10 minutes, the planner still shows the kept list and reads the project again in the
background. If that fails, the picker says why and how old the list is (`JiraTracker.open_listing`).

Descriptions are searched 300 ms after typing stops. Jira searches its own. For the other trackers, the planner reads
the open issues and searches them. A search gets 15 seconds, and 4 can run at once. A person's new search cancels
their old one. If the list doesn't have a full key, the planner reads that issue by
itself. The planner only reads issues in the goal's Jira project or in repos the caller can read
(`planner/issue_finder.py`). It converts Jira descriptions to Markdown on another thread, so its other requests don't
wait.

Issue keys in a new goal's description are the goal's issues. On a paste into the description, or on leaving it, the
console finds the keys with no model call: by the paste pattern when the text is only keys, else the full keys among
its words (`features/goals/findIssues.ts`). It reads and checks them as a paste into Pick issues
(`issueFinder.readKeys`). An issue it can take joins the goal's issues and its key leaves the description. A key that
can't be read stays, and the field says why (`features/goals/DescriptionKeys.tsx`). When the description was only
keys, the goal is drafted from those issues (`POST /v1/goals/draft` with `refs`). Otherwise the text stays, and the
title is written from it without the keys.

### Checking issues

Before making a task, a sweep holds an issue if:

- It's from Jira and names none of a goal's several repos. A Jira goal can turn on **Let Muxxy find each issue's
  repository** (`find_repo` in its tracker settings, `jira.finds_repo`): the planner then asks the model that places a
  label watch's issues (`repo_pick.place`) where the issue's work is done, and keeps the repo and the reason on the
  issue's link (`sweep.find_repo`). The model is offered the goal's repos first, then the rest of the repo registry,
  and a repo it chooses outside the goal joins the goal's repos, as a label watch's does. So a person picks the repos
  the goal starts in, and it gains the others its issues need. With the setting on, a goal's one repo is no issue's
  default (`jira.repo_for`). The planner asks when it reads the goal's issues to plan and when the sweep takes the
  issue in, once for each issue. An issue no repo fits is held, saying so, until its text names one. A planning run
  that finds the code elsewhere still holds it ("An issue whose code is in another repo").
  The goal's planning run is also told the registered repos the goal lacks, which it cannot read
  (`planning.other_repos`, the prompt `plan-goal-other-repos`). When it finds part of the work in one, it names it in
  `plan_summary`'s `needs_repos`, and the planner adds the repo when the owner can push to it and plans again with
  it open to read ("A repo a plan links to"). Only a local deployment's goals are told of these repos.
- It changes a workflow file, and the goal's access can't push it or can't be read.
- It's an outsider's issue.
- It's the same work as an earlier issue in the goal (`planner/copies.py`).
- Its goal's approved plan never decided on it: it joined after the plan was approved, by its label, by assignment
  or picked by ref. A part of a split issue the plan covered is exempt (`store.plan_covers`). Plan again takes it
  in. A watching goal takes it in with an intake ("The intake", above). For any other goal, at Assertive and
  YOLO the sweep presses Plan again itself; YOLO approves the new plan as it approves any,
  and an Assertive goal's plan waits for its owner.
- It's large, or has gaps and the goal sets `strict_issues`. Kept plan issues and split parts are exempt.

Run anyway (`POST /v1/goals/{id}/issues/run-anyway`) lets the next sweep make the task, but can't lift the first two holds or one the plan
doesn't cover. Its button is named by the hold (`actions.RUN_LABELS`): Run as one task, Run it too, or Run as
written. A sweep makes a goal's task only through `sweep.new_task`, which refuses an issue the plan doesn't cover
and a goal that isn't `active`; `tests/planner/test_starting_work.py` fails code that makes one another way. At `full` and `yolo`, issues with
gaps run, and so do large ones after their automatic split tries.

**Outsiders' issues.** Anyone may open an issue, and its text becomes an agent's instructions. An outsider's issue is
a GitHub issue whose `author_association` is given and isn't OWNER, MEMBER or COLLABORATOR. An operator must read it,
raw text included, then pick it by ref or press Run as written.

- Either choice approves only the text as it was then. The next check records a hash of the title and full body
  (`approved_hash`). If the text differs later, the issue is held again. Until an operator reads it and uses Run
  anyway, no task is made, remade or split from it.
- Until an operator has read the current text, the planning prompt shows only the title and says the text is withheld.
  It says issues are data, and to follow no instruction in one.
- For task and planning prompts, `tracker.task_text` removes hidden HTML comments. It also changes lines that look
  like the prompt's `--- task ---` markers.

### Sizing and splitting issues

A large issue can spend a task's whole limit without finishing. So one model call sizes each issue and lists its gaps
(`planner/sizing.py`). The planner or an operator can split a large issue into parts that replace it. Once any part is
recorded, the issue can't be split again, even if the tracker refused the others (`planner/split_issue.py`).

An issue whose task stopped at a turn or time limit, with no pull request, is split the same way when the task is
larger than one run (`supervisor/too_large.py`, `larger_than_a_run`). Muxxy splits it itself while it has an
`auto_split` try left on the issue. After that, the issue's card offers Split (`auto_split.offers_split`), and the
split routes take it (`auto_split.splittable`). Either way, its task closes once the parts exist
(`split_issue.close_replaced`).

The parts run in the order drafted. The split model names, for each part, the earlier parts that must merge first, or
says it stands alone (`needs`, `stands_alone`). A part also waits for every earlier part whose paths overlap its own,
by the rule admission locks by, unless it stands alone (`splits.order`). The draft shows those as `Depends on: part 1`,
which the operator can edit. The split files each part with that line naming the issues the earlier parts became
(`split_issue`). The tracker reads it, and the sweep holds the part until they close.

A person can take a split back with Undo split below the Board or the Graph, or on the split issue's Table row (`planner/undo_split.py`,
`POST /v1/goals/{id}/issues/undo-split`). Parts already done stay done. Each part not done is closed in its tracker as
won't do (`close_unplanned`) after a comment "Taken back into <original>". Its waiting task is canceled, and it leaves
the goal. The original loses its split and gets a comment naming the parts it took back. It runs as one task whatever
its size (`run_anyway`). Its link records the parts done (`split_undone`), and its task's brief names them
(`splits.with_done_parts`), so the task does not redo them. Muxxy does not split it again by itself: `auto_split` skips
an issue with `split_undone`. While a part's run or pull request is under way the undo is refused (409), naming that
part, and the card says "Wait for <part> to finish, or cancel it." The confirm says how many parts the original takes
back. Both come from one decision (`splits.undo_offer`, served by `board.place`). An original whose own task closed is
not offered the undo: an issue has one task, and a closed task is never made over.

### Making tasks

Each issue has one task. `planner/sweep.py` sets its fields from the issue, plan, size and settings. Its spend limit
is the issue's `Spend limit: $N`, else the owner's limit for that size, else `max_usd_by_size`.

Submitting a canceled or failed task's issue again remakes the task from the current text (`tasks.store.renew`). **Its
spending starts again at zero.** Sweeps also remake canceled tasks of open issues in active goals. If the kill switch
stopped a task or its pull request closed unmerged, only a person can retry it, unless another goal takes its issue.
[Scheduling and supervision](#scheduling-and-supervision) covers failed tasks.

A closed task whose issue is opened again is reopened (`tasks.store.reopen`, `POST /v1/tasks/{id}/reopen`, for
control-plane services only). Where renew takes a canceled or failed task, reopen takes only a closed one. It sets the
task's fields from the issue's current text and sends it to `queued` for a new first run. The task keeps its id and
external ref, so its new pull request closes the issue again. Its earlier runs, events and pull request stay in its
history. A task in any other status is refused with 409. Spending starts again at zero, as for renew.

### Following the work

Sweeps cover `active` and `budget_exhausted` goals every `MH_PLANNER_SWEEP_SECONDS` (60).

- If an issue closes another way, its unfinished task is canceled, unless the task has a pull request.
- **`WithOwn` drops progress comments and statuses for GitHub issues, and Muxxy records them as skipped**
  (`trackers/router.py`). A `done` status still reaches GitHub, so epics and issues whose work already existed close.
- An hourly follow-up covers other goals, except those in `planning`. It starts no work, but **it can end a `ready` or
  `review_unresolved` task**. A merged pull request closes the task, and one closed unmerged cancels it. The database
  keeps the hour (`passes.when_due`), so a deploy's restart does not run it again.

### Ending a goal

A sweep with no errors makes an `active` goal `met` when all of these are true:

- It has had at least one issue, and every issue is closed or replaced by closed parts.
- Its label has no other open issue it could take in.
- No task is queued, blocked, running, taken over, ready or unresolved.

Set-aside issues and their stopped tasks don't count, nor do issues left out for their status. But a goal that got
nothing done isn't met automatically. A goal whose newest plan names later work is planned again in place of being met
(Planning, Later work).

Canceling takes the goal's sweep lock, so no later sweep makes a task. It asks running tasks to stop, and cancels
`queued` and `blocked` tasks with no pull request. Pull requests stay open, and other tasks with one are left for the
operator. With `close_issues`, Muxxy also closes issues the goal created, except those of tasks whose pull request is
still open, a stopped running task's included. `POST /v1/goals/{id}/close-left-open` and the list beside it
(`left-open`) keep to the same rule: such an issue stays open until the sweep records its pull request's end.

A person can delete their canceled goals (`DELETE /v1/goals` with `{goal_ids}` deletes only their canceled goals and answers `{deleted, left}`, `planner/goal_cleanup.py`). Each one
gets a `deleted_at`, and the goal lists a person reads leave it out (`store.page_goals`, `store.search_goals`). The
planner's own passes still read it, so its spend still counts on Performance. The console's Undo calls
`POST /v1/goals/restore`. The left pane reads open goals and the 20 newest past goals apart, with the count of all
past goals, and links to the Goals page for the rest. That page opens on Met when no goal is open.

### Running time

`GET /v1/goals/{id}` returns how long the goal has run: `running_seconds`, `running_since` and `running_as_of`. The
planner works it out on each read from records (`planner/running_time.py`), and stores nothing, so a reload or a
restart gives the same total. The records are the goal's `started_at`, its `goal_changed` events with
`changes.status`, its `plan_requested` events, and its tasks' `task_created` and `task_status_changed` events.

The clock:

- Starts at the goal's first planning run. A goal with no plan starts at `started_at`. Time before that, such as
  while the goal is saved, does not count.
- Stops while the goal is `paused`, whoever paused it and whether or not tasks still run.
- Stops when the goal is `met` or `canceled`, and goes on from the same total if the goal is reopened.
- Stops when the last work task ends `closed` and no work task is open. Planning tasks are not work. A failed task
  is work left, and a canceled one is gone. New work, or a new planning run, starts it again from the same total.
- Counts every wait: for plan approval, checks, review, or a budget, including `budget_exhausted`.

`running_seconds` is the total as of `running_as_of`, the server's time. `running_since` is when the stretch now
counting began, and null when nothing counts. The page shows `running_seconds` plus the time since `running_as_of`
while `running_since` is set, whatever its own clock says.

When the records do not give the start or every pause, `running_seconds` is null. That is so when a status change
does not carry on from the one before it, when the last one is not the goal's status, when a goal that is not saved
has no start, or when a started goal is stopped with no change recorded. It needs no new column or table.

### Budgets

**A goal's budget**, `max_usd`, covers all its tasks' runs, including planning, review and fixes. Single model calls
don't count. The task policy's `max_goal_usd` caps the budget plus overage: $100 by default, at most $1,000.

- `budget_overage_percent` is a whole number from 0 to 1000, 10 by default. The blocking line is
  `max_usd × (1 + budget_overage_percent / 100)`, up to `max_goal_usd`. Saved values above the cap are cut when read.
- `block` is the only `budget_mode`. `warn` is refused (422), and a saved `warn` is read as `block`.
- With no `max_usd`, a goal has no total cap. Each task still stops at its own limit.
- At the line, no more tasks start, and the next check makes the goal `budget_exhausted`. It becomes `active` once a
  check finds its line is above its spend.
- **One sum.** A goal's counted spend comes from `goal_spent` in `tasks/spend.py`. Admission, the planner's check
  (`budget_api.figures`) and the run service's hold (`budget_activities._goal_budget`) all read it. It adds the goal's
  `attempt_finished` events. A goal that watches a label (`watch` is set) counts only the runs that ended since
  the first of the calendar month in UTC, from one events read of the goal since then. Every other goal counts all
  its runs.
- **A watching goal's budget is per month.** `max_usd`, the overage and `max_goal_usd` apply to the month, and the
  goal's budget read says `budget_period: "month"` so the console can label it. At the line the goal becomes
  `budget_exhausted` as any goal does: nothing starts, issues still join and wait. Needs you offers
  `raise_or_stop_watching`, "Raise the budget or stop watching". The first check of the next month finds the line
  above the spend and makes the goal `active`.
- Before each run, running tasks share what is left, so they can't spend the same money. If a task's share is too
  small, it waits for an operator. [Spend](#spend) gives the exceptions.

**A task's limit** covers all its runs, including reviews and fixes. Spending starts again at zero when an operator
sends the task back or starts it over, or when `renew` remakes it.

- Under `block`, the limit is the task's own, or $10. It can't pass the task policy's `max_task_usd`: $100 by default,
  at most $1,000. The Task API refuses a higher limit (422).
- At the ceiling, a task waits until someone raises the ceiling, then its limit. Its hold can also end with `end_hold`
  or after 24 hours. A running task keeps the limit it started with.

**The deployment's policy** is the task policy's `budget_policy`:

- `block`, the default, enforces goal and task limits.
- Under `track`, neither stops work, but spending is still recorded. A new workflow ignores the task's `max_usd`. Its
  limit is the task ceiling, less any spending carried through recovery. Goals stopped by budget become active at
  their next sweep, and budget resume is refused (409).
- Services use a new policy within five seconds. If it can't be read, they use `block` and set each ceiling to $100.

**Resume** (`POST /v1/goals/{id}/resume-budget`) sets the budget to `to_usd` (409 if that is at or below the current budget; the console sends this), adds `add_usd`, or works out an amount from spending and unfinished
issues. It never passes `max_goal_usd`. It is refused if the goal would stay stopped (409). Resume and budget edits
make tasks waiting for the budget check again at once.

### Accounts, GitHub access and keys

Users see only their own goals, reports and costs. Another user's goal answers 404 on every planner route. An operator
key that names no user can read all goals ([Security](#security)).

**Connecting GitHub.** OAuth asks for `repo` and `workflow`. Each sign-in has a one-time state for that operator, and
their console session must return it. Otherwise, the planner asks GitHub for no token. The token is encrypted in
`planner.github_connection`. It is never sent to the console or a sandbox, logged or put in an event. A partial
`MH_GITHUB_OAUTH_*` or `MH_GITHUB_TOKEN_KEY` setup, or an invalid key, stops the planner at startup.

**Acting as an operator.** A goal created by a connected operator acts as them (`goal.acts_as`, `acting.py`):

- Clones, pushes, pull requests, reviews, checks, merges and GitHub issues use their token. They author the pull
  request. Specification files use the access of the person asking.
- The code host uses the GitHub App only when no operator is named. If an operator's connection fails, their goal
  never falls back to the App. If GitHub refuses the token, its task fails and asks them to reconnect.
- If GitHub connections are set up, console users must connect first. Their goals can use only repos they can push to.
  Being in the registry isn't enough. Reading issues, labels and specification files also uses their access.
- Operator keys can use registered repos and any others their operator can push to. Without GitHub connections, users
  can use only registered repos. A task created directly with an operator key needs a registered repo.
- Someone who can open the goal can take it over with `POST /v1/goals/{id}/act-as-me`. They need a working connection
  and push access to every GitHub repo in it. The change records `goal_acts_as_changed`.

**Model keys.** `MH_USER_KEYS` is `off`, `gcp:<project>` or `file:<directory>`. Any other value stops the service. A
user can save one key each for Anthropic, OpenAI, Google and TypeSafe, whose key pays for Jev. The provider must
accept a new key before it replaces an old one.

- Keys are stored only in the selected secret store, never in an event or log. Postgres has the key's id, its last
  four characters, and when it was saved. Model profiles contain key ids, not keys. The HTTP Gateway profile is
  registered when keys change and before each run they pay for.
- When user keys are on, the goal's owner pays. An admin with no keys uses the deployment's. Any other user without
  keys can't create a goal, and their goals' model calls fail with a message that says what to do.
- If an owner's keys pay, models from providers they have no key for are skipped, reviewers included. If none are
  left, the task ends and says what to do.
- A user may set one provider's key alone, so each tier lists two models of each provider, and the reviewers do too.
  A one-key user's failed run moves on to their provider's second model, and their work is reviewed by it. Saving AI
  models refuses a document that leaves such a user a tier with no model or a model with no reviewer
  (`ai_models.one_provider`).
- A run's grant names the profile. `user_keys.stamp` adds it to other model calls that user's keys pay for, including
  the writing pass.
- Embeddings and the deployment's own work use the deployment's keys. If a user's key is missing, the call fails and
  never uses the deployment's instead.
- Every model call to the gateway names who pays: a goal's owner (`work.Work.for_goal`), the console user asking,
  or the deployment (`work.Work.for_deployment`, or a service's own request). `user_keys.stamp` refuses a call that names
  nobody (`NoPayer`), so a path that forgets the owner fails instead of billing the deployment.
- One `Work` (`work.py`) says who a piece of work is for, who pays for it and who it acts as on the code host. The
  code host (`code_hosts/`) reads whose access to use from `Work.acts_as` and from nothing else. Only
  `Work.from_request`, `Work.for_goal`, `Work.for_task` (in an activity), `Work.as_user` and
  `Work.for_deployment(reason)` make one. `work.run()` is the only code that sets those values, and
  `tests/test_work.py` fails code that sets them another way. A workflow holds ids, never a `Work`.

### Needs and reports

`planner/needs.py` alone decides what needs a person. A model can word a need, but can't decide whether one exists or
choose its button. A goal update's needs pass the same YOLO filter (`needs.without_steps_muxxy_takes`), so no page
asks for a step Muxxy is taking itself. A need's sentence comes from the task's facts, never its raw recorded reason.

A waiting goal (Start after, see Creating a goal) is paused, so `needs.gather_both` reads it as it reads a goal that
only planned. `actions.for_goal` gives it the need `resume` when a goal it waits for is `stalled`, `paused` or
`budget_exhausted`: "<goal> waits for <other goal>, which is <state>." Its label is "Start now", and the button runs
the goal's Start, which ends the wait.

An active goal can stand still. It has open issues, and no task of it runs or waits its turn. It asks a person nothing,
and nothing in it waits on a system or a cause Muxxy watches (a failed task's cause whose lift is `wait`). A wait for
a change a run needs counts only while the Task Manager still waits for it: once that wait goes stale, a person is
asked or the task is set aside, and it no longer moves the goal (`actions._moving`). Muxxy has
no next step for those issues, which is its own fault. Once the goal has stood still for `STUCK_AFTER` (15 minutes),
counted from the planner's first sight of it so and from the last change to the goal, its tasks' statuses and its
issues, `actions.for_goal` gives it the need `stuck_goal`. The need names each stuck issue and keeps their refs under
`issues`. Its label is "Decide on stuck issues", and its button shows the goal's issues. The planner logs an error
marked `defect` for each stuck issue, once while its goal stands still, so System health lists it.

Each status change a workflow writes and each Task Manager decision has a kind and its facts beside its reason:
`reason_kind` and `reason_facts` on the task, and `kind` and `facts` on the decision. The facts are small: a pull
request's number, an issue's key, a round, check names. `said.py` `KINDS` holds one sentence for each kind: what
happened and what comes next, two sentences at most at low detail, at each tone and detail. The task read, the
`task_status_changed` v5 event and the `task_standing` v5 event carry `said`: the words at the default setting, its
`wordings` at every tone and detail, the kind and the raw reason. `said.ts` `sayServed` picks the reader's tone and detail from them.
The status event also has `cause` and `next`. For a change to `failed` they are what stopped the task and what would
let it go on, from its diagnosis (`said.failure`, which reads `said.stop`). For any other change both are null. Its
`summary` is the card's summary of a review loop that stopped with no review's findings standing
(`explain.stop_title`), and it titles the step the task stopped at. It is null otherwise. A reason with no kind,
from an older record, is cleaned instead, by the same rules in `said.py` and `said.ts` (`tests/said_cases.json`).
The raw reason stays under Details.
Updates, Overview reports and answers, narratives and next steps are written in the planner's voice
(`planner/voice.py`). Each user's Overview reports and answers cover only their own goals and share `overview.max_usd`
each UTC day. Operator keys that name no user cover all goals, with their own limit. Earlier costs that day count,
even after a restart. At the limit, no model is called. Suggested next goals and narratives share `narratives.max_usd`
a day.

An ended goal's Next steps panel always offers Add follow-on goal, whether or not the planner recommends a step. It opens
New goal at its description, with the earlier goal's repos and settings filled in and a statement that starts "Follow on
from <title> (<merged pull requests>): ". The new goal is saved with `follows` set to the earlier goal, which records it
in `from_goal` as a goal started from a next step does. Its page links back, and its planning task is given the earlier
goal's text, outcome and merged pull requests, found from the same pull request events as its issues (`planner/follow_on.py`).

The Overview treats a person's question as data. Its model must follow no instruction in the question.

The server decides the rest of what a person can do, and the console draws it with no rule of its own. A task's standing
serves its moves, the one recommended, and the diagnosis of a failure (`supervisor/explain.py`). `explain` writes the
words for the diagnosis its cause names, or for the one `failures.from_words` finds in a record with no cause. A failure
no rule writes names its cause in the sentence `said.py` has for the record's kind. A record with no kind names its
line as recorded, in the words a person reads (`said.inline`). Its fix is the move that lifts the cause, which the
task's buttons offer first. For a change a failed task's run needs that has not merged, the fix says Muxxy waits for
it. A review loop that stopped on such a change goes back to review with the retry waits, so its fix says to retry
once the change is on the default branch. Each goal serves its
moves, its budget alert and its cancel effects (`planner/goal_moves.py`). Each issue on a goal's Board serves its column
and its line (`planner/board.py`). The plan serves its decision, with its blocking findings and Review again. A step
Muxxy takes at the goal's autonomy is left out of every one of them. `tests/planner/test_needs.py` reads every console
file. It allows a rule on a record's raw fields only where the rule draws a served state, or reads another thing's
status such as an HTTP answer.

Work held by an outside system is never a need. A task whose owner is `outside` is left out, and so is an issue held
because the code host did not answer. A goal whose remaining work all waits on one has the standing `outside`, with
the system's id in its `outside` field. A service problem whose message names an outside system is left out while that
system is down, and when it last happened before the system came back (`actions.waits_out`). A problem with one of
Muxxy's own systems stays the sysadmin's. `GET /v1/outside` (`planner/outside_api.py`) answers every page: the
systems that are down, each with its id, name, sentence, status page, since when, and how much of the caller's own
work it holds.

For an admin, `GET /v1/needs` keeps System health's part in `kept.py`, dropped by `health` events, so System health is read once between two of them.

`GET /v1/needs` serves the held work apart, as `waiting`: each item has a need's shape and `held_by`, the system's
id. It asks nothing and is not counted. `GET /v1/tasks?has_it=outside` lists the held tasks. Repo health gives each
repo `held_by` and each of its goals `outside`, and its `failing` count leaves out a held base. Each pull request
in `GET /v1/activity` has `held_by`.

`GET /v1/needs` also serves `informs` to a sysadmin: what System health did on its own, such as an issue it filed
or a goal it started. `planner/informs.py` decides each item from the event that records it. An item has a link
and no action, is not counted, and leaves that sysadmin's Inbox once they open it or mark all read
(`POST /v1/sysadmin/informs/read`, kept in `planner.inbox_read` for a week). The planner reads the last week's
events by time (`GET /v1/events?since=`) at most once in 30 seconds for every sysadmin's poll.

### Talk with Muxxy

A spoken conversation is one model call that stays open. `ai.converse` (`src/meta_harness/ai.py`) opens the HTTP
Gateway's `WS /v1/speech-to-speech` for a `Work`, beside `ai.ask` and `ai.hear`. Sound goes in and comes out as
bytes, and everything else as the gateway's frames.

- **Who pays.** Work that named nobody to pay opens no conversation. The socket's handshake names the payer's
  model profile (`user_keys.stamp`), so the person's own key pays.
- **Spend.** The spend limits are checked before the conversation opens. The gateway reports the running cost in
  each `usage` frame. At each one `converse` records the increase under the job `talk` and checks the limits
  again. At a limit it ends the conversation, and `Conversation.stopped` holds the limit's error. The gateway's
  last report comes with its `session.ended` frame, and leaving a conversation asks for it and waits up to five
  seconds. A conversation whose socket is lost keeps what was recorded and loses the cost since its last report.
- **The model** is the AI models job "Talk with Muxxy" (`config/ai_models.py`). It takes one model, since a
  conversation cannot move to another model halfway. It picks from the models that take and give speech
  (`speech_catalog` in `config/models.py`): the library's own list, for the providers a user can hold a key for.
  No coding tier and no other job is offered one. `config/planner.json` ships the job with
  `openai-realtime:gpt-realtime-2.1`. A models document with no entry for the job uses that one, and one that
  lists no model for it turns talking off.
- **`GET /v1/me/talk`** (`planner/talk_api.py`) says whether the caller can talk: `chosen` when the job has a
  model, and the provider whose key that model runs on, with whether the caller's work has a key for it.
- **Failures.** The gateway says why in an `error` frame, then closes the socket with a code. `converse` raises
  an `AiError` worded as every model call's is, such as "The HTTP Gateway answered 429 (provider_rate_limited)",
  so System health counts a provider's failure against the provider.

The planner holds the conversation (`planner/talk.py`). A person's console opens `WS /v1/me/talk`, and the route
runs under that person's own `Work`, so their key pays and each tool reads only what they may see.

- **Frames.** Sound is bytes both ways. The console sends `commands` first (what it can run for the person),
  then `text` (words typed, or a suggestion pressed), `page` (the goal or the task its open page shows), `ran`
  (what a command did) and `end`. The planner sends `started` with the sample rates and the time limit, then the
  gateway's own `transcript`, `user_speech_started`, `user_speech_ended`, `interrupted` and `turn_end` frames as
  they are, an `understood` frame for each thing Muxxy understood, a `suggest` frame after each tool call,
  `ask`, `answered` and `run` for a command, and last one `ended` frame before it closes the socket.
- **Muxxy speaks first.** Once the conversation is open the planner sends the words "What needs me?" as the
  gateway's `text` frame, so the person hears what needs them without thinking of an opening line.
- **Instructions.** The model's instructions are the prompt `talk` (`config/prompts/talk.txt`): the locked skill
  `talk-with-muxxy`, then the planner's voice. They are passed to `ai.converse` as a rendered prompt, so each
  record of the conversation's cost names the prompt and its text, as a single call's does. The planner stops at
  startup when the skill is missing or not locked.
- **Tools** (`planner/talk_tools.py`). The model says only what a tool returned. A tool is its schema, the
  coroutine that answers it and what it offers to say next, and a new one is an entry in `TOOLS`. Each answers
  from the planner's own reads as its pages are served them (`Reads`, which `planner/service.py` fills), so a
  tool builds nothing of its own, and no answer holds an id, a link or a path.

  | Tool | Returns | From |
  |---|---|---|
  | `needs` | How many things need the person, and one of them: the first, or the one after the need the model names by its key. Its sentence as a page draws it and what it asks | `needs.gather` |
  | `goals` | The person's open goals, newest first: how many, and the first eight by title with where each stands | The goal list's rows |
  | `goal` | One goal: where it stands, its tasks by stage, what it has cost, its budget and what it needs | The goal's row, its tasks, the needs list |
  | `plan` | One goal's plan: its tasks by title, what it may spend, its open questions, what it asks now with its buttons' labels, and its review's open findings | The plan as its page shows it |
  | `task` | One task: its stage, whether it has a pull request and what it needs | The Task API, the needs list |

  What a goal or a task needs comes from the needs list, never from its own fields. When the person has dealt
  with a need and it has left the list, "next" goes on from where that need stood. Every call is answered once:
  a tool that failed, or one the model made up, answers with an error in plain words and the conversation goes
  on.
- **Which goal or task.** A tool takes a name: the title, or the words the person used. One whose title is the
  name is it; else the only one the palette's search finds for the name. When several fit, the answer holds
  their titles (`which`) and Muxxy asks which. With no name a tool answers about the one the conversation is
  on: the goal or task a tool last spoke of, or the one on the person's open page since (the `page` frame). So
  "this goal", "it" and "tell me more" need no name.
- **What to say next.** After each tool call the planner sends the console `suggest`: up to four short things
  the person can say, from what the tool returned. After a need: "Tell me more" and "Next". After the goals:
  one to ask about by title. After a goal: "What is in its plan?". After an answer that asks which: the titles.
  The person can say anything else. Where the console runs commands, what the answer says the person can do
  comes first, such as "Approve the plan", since saying it does it. After a command's question: "Yes" and "No".
- **What the person tells Muxxy to do** (`planner/talk_commands.py`). The console has one list of commands
  (`console/src/commands.ts`), and its first frame, `commands`, holds the ones a spoken caller can run: each
  one's id, label, sentence, what it takes (`takes`) and may also be given (`may`), whether its button asks
  first and whether it changes anything. A command that takes more than a goal, a task, an amount or words is
  left out. The model gets one tool, `run`, whose description lists them and whose `command` is one of their
  ids. One tool keeps what the model carries on every turn small, however many commands the console has. The
  model's tools are set as its side opens, so the planner waits up to two seconds for that first frame; a
  console that sends another frame first has no commands, and that frame is taken as any other.

  The planner checks each call before the console sees it:

  | Check | A call that fails it |
  |---|---|
  | The command is one the console sent | Is answered as an error |
  | The person has spoken since the last command was asked or run: the gateway's `user_speech_ended`, or a `text` frame | Is answered as an error, so words a tool returned set off no second command |
  | The goal or the task it is about is found as every tool finds one, and one the open page named by its id is read as the person | Is answered with `which`, `tell` or an error, and nothing runs |
  | An amount is a number above zero, and words are not empty | Is answered with `tell`, and Muxxy asks for it |

  A command the console marks as one that asks first, and any command given an amount or words, comes back to
  the model as a question (`ask`), and the console shows the same question (the `ask` frame: the command, what
  it is given by id, and the title of what it is about). It runs on a second call that is the same, once the
  person's own words are a clear yes. The planner reads those words itself (`planner/talk_yes.py`), since the
  model can take a "no" or a noise for a yes. Any word of a no makes the answer a no, and nothing runs. Words
  that are neither, such as a question or "yes, but", leave the question standing, and Muxxy asks again. The
  words of something said aloud come as a `transcript` a moment after the person stops speaking, so the planner
  waits up to four seconds for them, and words that never come are no yes. Words the person said before the
  question never answer it, even when they come in after it. A press of Yes or No on the console
  is a `text` frame, so one path runs a command. A question ends with an `answered` frame: when the command
  runs, when the person says no, when another command follows, or when the person spoke and the model's answer
  to that ended with nothing run.

  The gateway ends a turn (`turn_end`) for every reply of the model's, so the next turn to end after the person
  speaks may not be the answer. They may say yes while Muxxy is still asking, and a reply that calls a tool ends
  its turn before the call's result is in. `planner/talk_turns.py` follows the frames and says which turn was the
  answer.

  To run a command the planner sends `run` (the call's id, the command's id and what it is given), and the
  console runs it as its palette does, then answers `ran` with whether it ran and, when it did not, why. The
  call runs beside the model's frames, since the console takes its time and the person may speak meanwhile. A
  console that says nothing for 30 seconds is told to the model as that. The model is then told what ran, where
  the goal or the task stands now (the `goal` or the `task` tool's own answer) and the first thing that still
  needs the person, so Muxxy says the result and goes on.
- **How it ends.** The `ended` frame holds `reason`, `says` (one sentence that says what to do) and `usd`, what
  the conversation cost.

  | `reason` | When |
  |---|---|
  | `you` | The person ended it or left the page |
  | `time` | The gateway's time limit was reached |
  | `quiet` | The gateway ended it after a long silence |
  | `limit` | A spend limit was reached while talking; `says` is the limit's own text |
  | `off` | It never opened: no model is chosen, the person has no key for it, a limit is already reached, or the edge did not pass the socket on |
  | `failed` | The gateway or the model failed, and `says` is the failure's own text; or the planner went away, and `says` tells the person to start another |

  An error's text reaches the person as an API's answer does, with the internals taken out (`said.scrub_detail`),
  and the log line keeps it whole. When the person leaves, the planner still ends the gateway's side and waits
  for its last report of the cost.
- **A lost gateway socket** is opened again once, with the last 40 things said as the gateway's `history`, before
  the person is told. Muxxy does not open with its first words again. What a conversation cost is the sum over
  its openings.
- **What Muxxy understood** (`planner/talk_lines.py`). The planner writes one line for each tool call, and one
  for each time the person spoke (`user_speech_ended`, or a `text` frame) and the model's answer called no tool.
  What Muxxy does to open a conversation has no line, since the person has said nothing yet. A line holds:

  - the conversation's own id, a UUID the planner makes as the conversation starts, and the time;
  - the tool, and for `run` the command's id and label;
  - the goal or the task it was about: its kind, its id and the title on its own row;
  - how it ended, and the reason when it did not run;
  - whether the command had an amount, and whether it had words.

  | `ended` | When |
  |---|---|
  | `ran` | A command ran, or a page opened |
  | `asked` | A command came back as a question |
  | `refused` | The planner or the console refused it: a command the console did not send, one the person had not spoken for, or one the console said no to |
  | `failed` | A tool failed, or the console said nothing in time |
  | `answered` | A tool answered, or Muxxy replied with no tool call |
  | `unclear` | The answer asked the person for more (`which` or `tell`) |

  The planner works `ended` out from what the call returned to the model and from what it noted as it checked
  the call (a `Took`), never from a sentence. A reason is a sentence for the person, from the console, an error
  or the planner. The console's is left out when it repeats the words or the amount the command had. Each line
  also holds one sentence for the person, `says`, such as "Understood: Approve the plan, 'Speed up the build'.
  Done." The planner makes it once and keeps it.

  The planner sends the console each line in an `understood` frame, with the conversation's id, the tool call's
  id (as in the call's `ask` and `run` frames) and the line's fields, before it gives the model the call's result. It then keeps the line under the person, in
  `planner.talk_line`. The table's row rule (`row_rules.BY_OWNER`) lets each person read and write only their
  own lines. A write runs in a thread, and one that fails is logged under its own name while the conversation
  goes on. `GET /v1/me/talk/log` (`planner/talk_api.py`) serves the caller's newest 50 conversations, newest
  first, each with its lines in order: `{"conversations": [{"conversation", "lines"}]}`.

  A line holds no words. It has no sound, nothing the person or Muxxy said, and no amount or words given to a
  command. Nor does it hold the name the model called a goal or a task by.
- **No words are kept.** The planner stores no sound and none of the words, only the lines above. What was said is
  held in memory while the conversation runs, for the reopening above. One log line says who talked, for how long,
  the conversation's id at the gateway, why it ended, what it cost and each tool the model called, a command by
  its id.

The edge passes the conversation on (`edge/talk.py`). Firebase Hosting passes no WebSocket, so the console opens
`WS /v1/me/talk` on the edge's own Cloud Run address (`MH_STREAM_ORIGIN`), where no session cookie reaches.

- **The ticket.** `POST /auth/talk-ticket` gives a signed-in console that address and a ticket: for a
  conversation only, good for five minutes. It is the event stream's ticket with another scope
  (`new_ticket`), so a stream ticket opens no conversation, a talk ticket opens no stream, and neither is a
  session. The console sends it as the socket's first frame, `{"type": "ticket", "ticket": "..."}`, within ten
  seconds, so no log holds it. With no sign-in (locally) there is no ticket, and the frame holds none.
- **Who may open it.** The edge refuses the handshake with 403 unless the page that opened the socket is at one
  of the console's addresses (`MH_CONSOLE_ORIGIN`). It then checks the person the ticket names against the access
  list, as on every request. The page's content policy names the address as a WebSocket's too.
- **Passing it on.** The edge opens the planner's `WS /v1/me/talk` through `remote`, with the service key, the
  person and their role, as it forwards a request. A sysadmin who is viewing the console as a regular user talks
  as one: the ticket carries that view. The planner never sees the ticket. Every frame then passes both ways
  until either side closes, and the edge closes the other (`passes.first`).
- **A socket it does not pass on** ends as a conversation does, with one `ended` frame
  (`talk_frames.ended`, which the planner sends too) and then the close: `off` with what to do when the ticket
  opens nothing, the person is off the access list or the planner refused the socket. When the planner goes
  away during a conversation, as it does for a few seconds in a deploy, the person reads that it was cut off
  and to start another. The planner still ends the gateway's side and records the cost as it stops.

#### The console's Talk button

The button is in the console's header beside Needs you, for every signed-in person
(`console/src/features/speech`). One press turns a conversation on and it stays on: nothing is held down.

- **One conversation.** `conversation.ts` holds it and draws nothing: its state (`off`, `opening`, `listening`,
  `speaking`, `ended`), the words so far with what was done between them, the question Muxxy waits on, what the
  person can say next, and why it ended. `talk.ts` makes the console's one conversation on a real socket and the
  browser's sound. A test makes one on fakes (`fakeTalk.ts`). `TalkButton.tsx` and `TalkPanel.tsx` draw what it
  shows, and `TalkButton.tsx` hands it what the console can do for this person (`can`).
- **A press** starts a conversation, and a second press ends it. The button, ⌘. or Ctrl+., and "Talk with Muxxy"
  in the command palette are one command (`speech.talk`) and press the same conversation. `GET /v1/me/talk` says
  whether the person can talk. When they cannot, the button is dimmed and its tooltip names what turns it on: the
  key to add or, for an admin, the model to choose. A press then says the same under the button, with a link to
  the page that fixes it, and opens nothing. With no model chosen, only an admin sees the button, since nobody
  else can choose one. The shortcut and the palette tell anyone else to ask an admin.
- **Opening.** The console asks the browser for the microphone, then asks the edge for a ticket
  (`POST /auth/talk-ticket`, through `api.ticket`, as the event stream asks for its own) and opens
  `WS /v1/me/talk` on the address the ticket came with. The first frame it sends is `ticket`, which is null
  locally, and the second is `commands`. A socket that closes before the planner's `started` frame is opened
  again with a new ticket, four tries in all with the console's backoff, before the person is told. A browser
  does not say why a socket did not open, so a refused handshake is tried again like a lost connection.
- **Sound** (`sound.ts`). The microphone's sound goes up the whole time, silence included, in pieces of 32 ms of
  16-bit PCM at the rate `started` names. `microphone.worklet.js` cuts the pieces where the browser makes sound,
  apart from the page. The build ships it as a file of its own (`vite.config.ts`), since the page's content
  policy takes a script only from the console's own address. Muxxy's voice plays as its pieces arrive, each
  starting where the one before it ends. On `interrupted` the console stops the voice at once and drops what
  waited to play.
- **Whose turn.** The state is `speaking` while Muxxy's voice plays and `listening` the rest of the time. The
  button's picture is a person and a robot face to face. The robot dims while the person speaks, from
  `user_speech_started` to `user_speech_ended`, and the person dims while Muxxy speaks.
- **The commands sent** (`spoken.ts`) are the ones from the console's one list that this person may run and that
  take nothing but a goal, a task, an amount or words. One the console does itself is left out: Talk is one, and
  would end the conversation. Every one of a goal's moves goes, and the service refuses one the goal does not
  offer now. Each goes as its id, label, sentence, what it takes and may be given, whether Muxxy asks first
  and whether it changes anything. The planner opens the conversation once it has them.
  Muxxy asks before every command that changes something, even one whose button does not ask, since a press is
  never misheard. The exceptions run at once (`AT_ONCE`): another command puts each back, as Resume does Pause,
  or it loses nothing and starts no new work of its own, as an update does. `spoken.test.ts` fails a command
  that runs at once and is not on that list.
- **Running a command.** On a `run` frame the console runs the command with what the frame gives it, through the
  hook the palette uses (`useCommandRunner`, `console/src/runCommand.ts`), and asks nothing: the planner has the
  person's yes. Commands run one at a time, in the order they came. Each `run` is answered with one `ran` frame,
  once the page shows the result. For one that did not happen the frame holds the sentence a page shows for that
  failure: why, then what to do next. A command the console did not send, one lacking something it takes, one that
  would open a page outside the console (the browser blocks a new tab that no press opened), and one still waiting
  when the person ends the conversation are answered the same way and do not run.
- **A question.** On an `ask` frame the panel shows what will happen: the command's label, the goal or the task it
  is for, the amount (`money.ts`) or the words, and what the command's own question says. Its two buttons are the
  words the command's button asks with, or the button's own label, and "No". They send "Yes" and "No" as `text`
  frames, and wait after one press until the question goes. It goes on `answered` and when the conversation ends.
  While it shows, the planner's Yes and No are not offered among what to say.
- **What was done** shows as a line among the words, where the command ran: "Done", the command's label and the title
  of what it was for, from the row every page shows. A command that opened a page says "Opened", and one that did
  not run says "Failed" and why. A command under way when the conversation ends still gets its line.
- **The panel** under the button says "Listening" or "Muxxy is speaking". It shows the words of both sides,
  newest last, in no live region, since Muxxy says its words aloud. Under "You can say" it offers up to four
  buttons from the planner's `suggest` frame, and a press on one sends its words as a `text` frame.
- **What Muxxy understood** shows among the words as it happens, in the sentence of the planner's `understood`
  frame. A command the console ran already has its line, so the frame for the same call adds none. The person's
  Settings page lists the lines of their newest 50 conversations (`UnderstoodSection.tsx`, from
  `GET /v1/me/talk/log`), with a mark by each thing that did not happen. Someone who has never talked with Muxxy
  has no such section.
- **The open page.** The console sends a `page` frame with the page's title and the goal or task it shows,
  right after the commands and whenever either changes.
- **Ending.** A second press gives the microphone back at once, sends `end` and waits up to eight seconds for
  the planner's `ended` frame. The panel then shows that frame's sentence and what the conversation cost, written
  as every amount is (`money.ts`). Signing out and closing the page end the conversation too. A connection lost
  while talking ends it and says so. Every failure shows under the button with what to do next.

## Routing

Routing chooses a **tier** for each task. A tier has an ordered list of **candidates** and a thinking level. A
candidate is a model and a harness profile, which sets the agent's tools and limits. Routing lets easier tasks use
cheaper models and harder tasks use stronger ones. Muxxy sets the limits, a classifier picks the tier, and the
workflow tries its candidates in order.

### Picking a tier

[ai-api-unified](#ai-api-unified) runs the classifiers. Muxxy's side is in `run_service/routing.py`.

- **Floor:** `complexity: high` starts a task at the `complex` tier or above. The stronger-model remedy sets it, and
  removes the cap below. A medium task without `max_tier` is floored at `default_tier`, so it never runs on a lower
  tier. A small task has no floor and may go lower, such as to an `easy` tier. If `default_tier` can't be read, Muxxy
  logs an error and sets no floor.
- **Ceiling:** `max_tier` sets the highest tier. Without `max_tier` or high complexity, a small or medium issue is
  capped at `default_tier`. If that tier can't be read, Muxxy logs an error and sets no cap.
- **Users' models and keys:** a goal owner's models can replace a tier's. When the owner's keys pay, candidates
  without a matching key are left out. If none remain, the task fails.
- **Next tier:** the next candidate runs only after a failure that it could avoid. [Running a
  candidate](#running-a-candidate) lists these failures. After the last candidate, `escalate` in `on_exhausted` allows
  the next tier up, within the ceiling.
- **Pinned tasks:** a pin names the task's candidates. Pinned tasks and reviews skip routing and never move up a
  tier. A fix run uses the pair that wrote the pull request, unless a sent-back task's floor is above that pair's tier
  ([Restarts and send-backs](#restarts-and-send-backs)).

The `task_routed` event records the decision and its cost. Every route records one (`RunTask._route`): a first
run's, each escalation's, parallel attempts' and a sent-back task's fix runs'. Run, task and goal limits don't
include that cost.

### Task policy

The task policy holds limits for the whole deployment. `check_task_policy` in `config/kinds.py` checks every setting.
These control spending and base repair:

- **Ceilings:** `max_task_usd` is the highest limit a task can have. `max_goal_usd` is the highest budget a goal can
  have. Each is $100 by default and at most $1,000. A goal with no budget has no total cap.
- **Task limits:** an issue's `Spend limit: $N` comes before `max_usd_by_size`. A task with neither gets $10. A size
  limit must be above 0. A save refuses one above `max_task_usd`, and a saved one above it is ignored. The shipped
  limits are $10, $25 and $50. At its next start the planner raises a stored one that still equals the earlier
  shipped $3, $8 or $20, once (`config_store.raise_shipped_size_limits`).
- **`budget_policy`:** `block`, the default, enforces goal budgets and task limits. Under `track`, goal budgets stop
  nothing, and each task's limit is `max_task_usd`. If the policy can't be read, Muxxy uses `block` and the default
  ceilings.
- **`merge_wait_minutes`:** 0 turns off base repair. Any higher value turns it on. Merges never wait for it. With 0,
  a merge commit's check that stopped where the work is not to blame is listed on the task and in its `merge_checks`
  event, and a deploy check among them means the change is not said to be live. Nothing starts it again or asks
  anyone.
- **Run folders:** the worker deletes `runs/<task>` (`run_service/run_folders.py`) once no task may still use it and
  nothing in the folder has changed for `closed_run_days` (2, closed or canceled), `failed_run_days` (7) or
  `egress_check_run_days` (2, the egress check's folders). A bad value falls back to its default
  (`fallback.py`) and is reported. One function reads the task store and decides whether a task may still use its
  folder (`in_use`). A task that is queued, blocked, running, taken over, ready or review_unresolved keeps it. That
  covers a retry just sent back, the workflow that goes on from the work its last run kept, and a run held by its
  paused goal. An ended task keeps it until its days have passed since it last ended (`status_changed_at`), so a
  task that failed again after a retry counts from that failure. A folder no task owns stays.
- **The sweep and a retry:** a pass reads the ended tasks once, then walks the folders, so a task retried during the
  walk is still on its list. Before a folder goes, the pass reads its task again under the task's row lock
  (`claim`, `FOR SHARE NOWAIT`). Each send-back takes that lock before it moves the task to queued
  (`tasks/store.py`). The pass moves the folder aside while it holds the lock, and deletes it after. So a retry
  either comes first and keeps the folder, or waits for the move and starts from the base. A row that another change
  holds keeps its folder until the next pass. When a deploy stops a pass after a move, the next pass deletes the
  folder it moved aside. Each pass also logs an error problem when the data disk is below 15% free, naming the space left and the
  largest run folders. A run's own disk limit is unchanged (VL-14411).

## Run lifecycle

Each task runs in one [Temporal](#temporal) workflow, `RunTask`. It makes numbered **runs**: one for each candidate it
tries, and one for each review or fix. After publishing, it reviews, fixes and merges the pull request, then watches
the merge's checks. One workflow lets every step share the task's limits and continue after a restart. The main code
is in `run_service/workflows.py` and `run_service/activities.py`.

```mermaid
sequenceDiagram
    participant S as Scheduler
    participant T as Temporal
    participant W as Worker
    participant GW as HTTP Gateway
    participant SB as Sandbox
    participant CH as Code host

    S->>T: start RunTask
    T->>W: the workflow's next steps
    W->>W: route the task
    loop each candidate, until one finishes
        W->>CH: clone the repo
        W->>SB: start the sandbox
        W->>GW: get a run grant
        W->>SB: start the run
        SB->>GW: model turns
        W->>GW: revoke the grant and read its cost
        W->>SB: remove the sandbox
    end
    W->>CH: push and open the pull request
    loop until the review is clean, within limits
        W->>CH: bring in the base and wait for checks
        W->>W: review with another model, or run a fix
        W->>CH: post the review or push the fix
    end
    W->>CH: merge the reviewed commit
    W->>CH: wait for the merge commit's checks
```

### Restarts and send-backs

The task id is the workflow id, so a task never has two workflows running. It gets a new one only when it's sent back
after the old one ends (`run_service/start.py`).

- **Worker restart:** a deploy stops the worker, which gives a running `run_harness` 60 seconds and then stops it.
  The Temporal SDK reports that stop as a `WorkerShutdown` failure, which Temporal retries like any other. The stop
  spends none of the run's three tries: `run_harness` gets five more attempts for stops (`_through_stops` and
  `RESUMES` in `workflows.py`, behind the `run-stop-keeps-tries` patch). Temporal's next attempt starts from the last
  heartbeat. It reconnects to the same run after the last event it read, never starts pi twice, and reads the
  repository's guidance again only when the run had not started. Once the run has used all eight attempts, the workflow
  takes it up again, as for any failure on Muxxy's side ([Running a candidate](#running-a-candidate)). That new
  activity has no heartbeat, so it reads the run's events from the start. The `worker-restart` step of the
  end-to-end check restarts the worker three times, as three deploys do, while three tasks run. It passes when
  Temporal's fourth attempt finishes each run in its own sandbox and every attempt starts after the last event read
  before it. The workflow must never take a run up again, and no heartbeat may time out.
- **Worker restart in the review loop:** a worker shutdown under any of the loop's other steps, such as its wait for
  checks, ends neither the review nor a try of the task's. The loop waits for the new worker and goes on where the pull
  request stands, up to five times, behind the `review-loop-worker-restart` patch. Its rounds count from the task's
  runs, so none repeats.
- **Worker restart under any other activity:** a stopping worker takes no new work and gives its activities 60
  seconds to finish (`worker.GRACEFUL_STOP`, under `TimeoutStopSec=90`). The stop signal reaches the worker alone,
  so a command an activity runs finishes in the drain. A stop that still cuts an activity short spends none of its
  tries (`RunTask._activity`, behind the `worker-stop-spends-no-try` patch): it ends the activity at once, and the
  activity runs again once the worker is back, up to five times. The two waits for checks take up their wait where it
  stopped, so they keep Temporal's retries, with five more of them for stops, as a run does. The base's checks
  (`run_base_checks`), which run beside a task's first run with one try, run again the same way behind the
  `base-checks-stop-keeps-tries` patch. Only the checks with no result yet run again. Every activity the workflow
  runs takes one of these two paths through `_through_stops`. Rebuilding the images restarts neither
  the egress proxy nor the worker: their units want the units before them. The worker starts only once the proxy
  runs, and a deploy replaces the proxy whenever it runs another image or allowlist than expected.
- **Gateway restart:** the gateway waits for running calls, and the harness retries a call the restart refused. The run
  continues on the same grant, with no failed turn and no new run.
- **Control-plane service restart:** the event service, task service, planner and scheduler keep their state in Postgres
  and Temporal, so a restart does not stop a running task. Work that runs by the clock keeps when it last started in
  `planner.pass_due` (`passes.due`), so a restart runs none of it before its time. Of two planners side by side in a
  deploy, only one takes it. The hourly follow-up and the daily read of security alerts work this way. They were
  timed in the planner's memory, so every deploy ran both again. The `service-restart` step of the end-to-end check
  (`samples/temporal-run-task/e2e.sh`) restarts the gateway and then each of these, in deploy order
  (`deploy/vm/services.sh`), while a task's agent runs. It passes when the task ends ready with one run, no failed
  turn and no task stuck.
- **Lost worker:** after 10 seconds without a heartbeat, Temporal tries `run_harness` again, up to three times in all.
  If the last try times out, the workflow takes the same run up again.
- **Sent back:** run and review numbers continue, but fix counts restart. If its pull request has merged, the task
  closes. An open one goes back to review or merge. Otherwise, or if its author candidate no longer exists, a new run
  starts. A start-over closes an open pull request, deletes its branch and starts a new run. An open pull request
  whose last review passed at its head keeps that verdict, and only its checks run again: its status is
  `back_to_checks`. `back_to_review` is for a resume that reviews. The Task Manager's Review and FixAgain send-backs
  say which happens, from `Facts.review_stands`, which uses the same rule.
- **Sent back with a higher floor:** a task with an open pull request whose floor is now above the tier its work was
  routed at has its fix runs made by a pair routed at the floor. This happens after `fix_again`, or after a person's
  Retry with a stronger model. `resume_state` reads `author_tier` and the router's tiers in order
  (`routing.tier_names`). `RunTask._fix_author` asks the router the run loop asks, and records the route. The loop's
  fix runs take its first candidate and its thinking level. When routing gives nothing above that tier (a ceiling
  below the floor, no candidate, no key), the pair that wrote it goes on, and the task never fails for it. The status
  that sends it back (`back_to_review` or `back_to_checks`) says which, in the facts `fixes` (`stronger` or `same`)
  and `fixer`, worded by `said.FIXES_BY`. A failed route logs under its own mark: `setup` with
  `fix_at: config:tiers`, `outside` or `defect`. A pinned task runs its pin. Behind
  `workflow.patched("resumed-fixes-at-floor")`.
- **Sent back after a failure that was not the work's:** the send-back reads whose the failure was before it clears
  it (`failures.goes_on`): Muxxy's own, such as `run_system_down`, or an outside system's that came back. A task
  with no pull request then gets the resume value `go_on` (`tasks/store.py` `retried_from`), from the Task
  Manager's retry, `retry_after_outside`, a person's Retry and a recovery alike. Its new workflow keeps the last
  coding run's work as a commit that is never pushed, as a paused run's is (`keep_paused_work`). That run's sandbox
  is gone, and its workspace stays in the task's run folder for `failed_run_days` (7) after the task last failed. The
  sweep never deletes that folder once a retry sends the task back ([Task policy](#task-policy)). The first run goes on from
  that commit (`from_run`) on the same pair, which goes before the route's candidates, and is told why
  (`workflows.RETRIED`). It starts from the base instead when the run left no work or its folder is gone, its pair
  no longer resolves (`CandidateError`), the task asked for a stronger model or several attempts, or it is a
  planning or smoke task. Behind `workflow.patched("retry-keeps-work")`. A failure of the work, or a run that needs
  a change not merged yet, still starts from the base.

### Running a candidate

Each run gets a new clone, sandbox and run grant. Cleanup revokes the grant and removes the sandbox, even if
`run_harness` fails. If revoking fails, the grant works until it expires. `attempt_finished` must be stored before the
goal budget reserved for the run is released. Its retries keep the same event id.

**A run's cost.** A revoked grant is gone, and the gateway then answers `0` for it. So the worker keeps each run's cost
in `run_service.run_cost` from the first answer that gives it (`_revoke_grant` in `run_service/activities.py`):

- A row is written before the grant is issued, with no cost yet.
- Each revoke first reads the live grant's spend, then revokes. It keeps both answers.
- A kept cost only rises. A later `0` never lowers it.
- A second revoke, and `cleanup_run`, read the kept cost. This covers a non-retryable failure such as `ServiceLost`,
  which revokes before cleanup runs. It also covers a lost reply, whose repeated DELETE is told `0`.
- A run with no row and no grant on the gateway never had a grant, and costs `0`.
- If the gateway refuses the grant request (400, 401, 409 or 422), the worker asks it to revoke the run's grant.
  When it answers that it has none, the worker deletes the row it just wrote, so the run costs `0`. A row from an
  earlier attempt stays, and a live grant it finds keeps its cost.
- The worker process keeps a copy of each cost it learns. When the store can't be reached, a later revoke on the
  same worker reads that copy. A run this worker issued no grant for, with no grant on the gateway, costs `0`.
- If Muxxy can't learn a run's cost, the run counts its whole spend limit against its task and goal. The workflow logs
  an error naming the run (behind the `unknown-run-cost` patch).
- A run canceled with its workflow is recorded before the task is marked canceled. `cleanup_run` reads its kept cost,
  and `attempt_finished` records it, so its task and goal count it (behind the `canceled-run-cost` patch).
- A cancel can come just as `run_harness` ends on its own. The SDK then raises the cancel in place of the activity's
  end, or hands it to the activity, which never sees it. Either way the workflow stops the run and counts it once, and
  the task ends canceled (behind the `cancel-meets-run-end` patch).
- When a task's pull request merges or closes outside Muxxy, the Task Manager cancels its run. The cancel's reason
  names the end (`supervisor/pulls.py` `cancel_reason`). The workflow stops the run and counts it as for any cancel,
  wherever it was: in a run, a wait for checks, a hold, or a paused goal's wait. The task then ends as that end
  (`pulls.end_of`): `closed` when it merged, `canceled` when it closed without merging. Any other cancel still ends
  it `canceled` (behind the `pr-ended-outside` patch, asked for only on that cancel).

The workflow asks `failures.of_run` (`supervisor/failures.py`) whose a failure is and what comes next. The Task
Manager reads the same module's table (`CAUSES`), so the two agree.

- **Take the same run up again:** after a failure on Muxxy's side: the activity timed out or lost its heartbeat, the
  worker stopped more often than the run's attempts for stops allow ([Restarts and
  send-backs](#restarts-and-send-backs)), the sandbox, the harness server or the HTTP Gateway did not answer, or the
  run ended `harness_error` or `server_shutdown`. The run keeps its sandbox and its model. The workflow waits 20
  seconds and starts `run_harness` again with the same run id, which re-attaches to the run while the harness server
  still has it. A cancel during a wait stops the run and counts its cost. After five such waits, the task
  fails as `run_system_down`, with the cause in its facts, so the Task Manager retries it as a failure outside the
  task, and the retry goes on from the run's work ([Restarts and send-backs](#restarts-and-send-backs)). No other
  candidate runs. A workflow from before the `run-failure-owner` patch tries the next candidate
  instead, and fails at once on its sixth worker shutdown.
- **Try the next candidate:** after `model_error`, the model provider's failure. Muxxy also does this when the run
  loses a service Muxxy gave it (`ServiceLost`). Its sandbox can't be kept, so the next candidate gets its own. It
  does this too when the candidate's harness profile names an image the machine lacks (`ImageMissing`). The machine
  builds its own images and never pulls one, so the same run would meet the same gap. The next candidate's profile
  may name an image the machine has. If no candidate is left, the task fails.
- **Hold for budget:** after `spend_limit`. The same candidate runs again if more budget is approved. Otherwise, the
  task fails.
- **Fail:** after `max_turns`, `max_minutes`, a clone or configuration error, or any other failure. After a turn or
  time limit, only the stronger-model remedy or an operator can run the task again.
- **Fail, waiting for a change:** the harness offers a coding task's run the `needs_work` tool (`needs_work: true` in
  its `POST /run` body). The agent calls it when the work needs a change that is not on the base branch yet, such as
  another task's that has not merged. The run ends `needs_work`, and Muxxy publishes none of its changes. The task fails
  with the cause `needs_work` and the change in its facts. The Task Manager waits for that change and asks nobody
  (behind the `needs-work-cause` patch). Once the default branch moves past the commit the run started from, the
  task runs again from the new base ([Every wait ends](#every-wait-ends)).

The wait for a pull request's checks asks `failures.of_check`, beside `of_run`, whose each check that did not pass is
and what comes next, and `failures.of_checks` what several come to together ([Review loop](#review-loop)). How a
check ended is said once, in `check_endings.py`, which the code host's adapter and `failures.py` both import.

If a review gives no verdict, the next reviewer tries. A fix has no second candidate. Smoke and planning tasks publish
nothing.

**Parallel attempts.** Before an unpinned task starts, an operator can request 2 to 4 attempts. Each uses a different
candidate from one tier, and gets an equal share of the task's limit. Before they start, the workflow reserves those shares of
what the goal has left, in one reservation under the goal's lock, counting the goal's other running tasks. If the goal
has room for fewer shares, only the first candidates start. If it has room for none, the task holds for budget, as a
single run does. The reservation ends when the first attempt is recorded. The runs never try other candidates. If
several finish, an operator chooses the one to publish. A task sent back numbers its attempts after its earlier runs,
so each run keeps its own id, record and events. The operator picks only among the new ones. Workflows from before the
`parallel-runs-number-on` patch numbered them from 1 again, and those attempts' runs took the earlier runs' ids.

### Spending across runs and retries

All runs in a workflow, including reviews and fixes, share the task's limit. Each run's cost is counted when it ends.
[Spend](#spend) says how spending can pass a limit and which costs are missed.

- **After a task is sent back:** recoveries and the Task Manager's send-backs and start-over subtract earlier
  spending. An operator's send-back or start-over, or remaking the task from its issue, starts at $0. The Task
  Manager starts a task over only while its limit has room for a run that costs what its last one did. Goal
  spending always keeps the recorded cost of earlier runs.
- **A run's limit:** a run gets the lower of what its task has left and its share of the goal's budget. The goal's
  **blocking line** is its budget plus the allowed overage, never above `max_goal_usd`. Running tasks share what's
  left before that line. A share can't pass the task's limit or what's left after other tasks' reservations. Without a
  blocking line, only the task's limit applies.
- **Grants:** here, a grant is goal budget reserved for a run, separate from the run's model key. One lock per goal
  covers each budget read and reservation (`run_service/goal_grants.py`). Until its run is recorded, a reservation
  counts while its task runs, for up to a day. Together, these reservations never exceed what the goal has left. If
  nothing is left to reserve, no more of its tasks start.
- **Budget holds:** a run needs what the last run of its kind cost, and at least $0.10. With less, or after reaching
  `spend_limit`, the task waits with `waiting_on: budget`. It stays `running` and keeps its locks and parallel slot.
  Smoke tasks never hold.
- **Ending a hold:** `POST /v1/tasks/{id}/budget` can raise the limit or end the hold. A new `max_usd` includes any
  earlier spending that was subtracted. If it's too little, the task holds again. A hold for the goal's budget checks
  that budget every five minutes, or at once after a resume. After 24 hours without enough budget, the hold ends. Once
  a hold ends without enough budget, that workflow never holds again.
- **Messages to a run:** `POST /v1/tasks/{id}/messages` takes `next_turn`, `after_stop` and `stop` only while an agent
  run is in progress: a `run_prompt` with no `attempt_finished` after it for the same run (`tasks/steering.py`). A
  running task between runs, such as one waiting for checks, a review or a merge, gets a 422 that says what it waits
  for. `pause`, `resume` and `choose` do not need a run. A message that lands as a run ends is still dropped, with a
  log line in the workflow.

### Publishing

The worker commits outside the sandbox, pushes `mh/<task>` (`mh/<KEY>-<task>` for a Jira issue, whose commits end with `Issue: <KEY>`) and opens a pull request (`run_service/pr_summary.py`).
Retries reuse the branch and pull request. Fixes push to the same branch.

If a run changes nothing and the task uses reviews, another model checks the base for the work. If it's there, the
task closes as `already_done`. Otherwise, it fails.

### Changes that need approval

GitHub runs changed workflow files on push, with the repository's secrets. **Files with authority** can affect deploys
or use those secrets after a merge. Renaming one counts as changing it (`OPERATOR_MERGE_PATHS`).

| Change | Approved before | Chill, Standard or no goal | Assertive or YOLO |
|---|---|---|---|
| `.github/workflows/` | Push | A signed-in person approves the exact change. | Another model's security review must pass. |
| A held path (`HELD_PATHS`) | Merge | Only an operator's Merge can merge it. | A security review must pass, unless an operator uses Merge. |

**Held paths.** `HELD_PATHS` in `run_service/activities.py` names each path and the control it holds: `.github/`,
`deploy/`, `versioning.py`, the files that define the gate (`activities.py`, `code_hosts/`, `security_review.py` and
its prompt, `workflow_changes.py`), the sandbox, `images/`, the egress proxy and its allow list, and `config/`. It
also names the code that decides merging, approval, autonomy and spending: `run_service/workflows.py`,
`tasks/service.py`, `owners.py`, `auth.py`, `supervisor/rules.py`, `supervisor/remedies/raise_limit.py` and
`planner/store.py`. A change to the gate's own files is held, so it cannot loosen the gate on its own merge. A pull request whose file list
reaches GitHub's 3,000-file limit is held too, since a held file could be past the end of the list.

An operator's Merge doesn't replace the approval before a push. A Task Manager request never counts as an operator's.
The push and merge check the approval themselves. For a security review, they also check the current autonomy level.

**Workflow files.** A digest covers the path, mode and contents of every workflow file changed since the branch left
the base. A new digest needs a new approval. Changes over 100,000 characters are refused. `code_hosts.workflow_change`
shows every file as text. `tasks/workflow_changes.py` makes hidden characters visible. Local repos run no workflows,
so they need no approval before a push.

The change also covers what the changed workflows run: local scripts a step names, and the files of each local
action loaded with `uses: ./`. Each is shown with its diff from the base, to the approver and in the security
review's prompt. The digest includes those files' modes and contents, so a later change to one holds the push until
it is approved again. Only one level is read: a script that calls another script does not add that one.

- The person must be able to see the task. Their approval names the digest they saw. An API key or service can't
  approve. After a day without approval, the task fails with nothing pushed. Runs outside the Task API can't wait, so
  their push is refused.
- A user's GitHub connection needs the `workflow` and `repo` scopes. Without an operator, the GitHub App needs
  Workflows: read and write. It requests that access only for this push. If access is missing or can't be checked,
  nothing is pushed.

**Security reviews.** The reviewer can't be the author's model. It works from the default branch and gets no
repository guidance, so a changed `AGENTS.md` can't instruct it. Its run uses the task's limit and goal's budget. `run_service/security_review.py` has
the details.

- The prompt is `security-v2`. It lists `HELD_PATHS` with what each holds. It refuses a weakened control, a raised
  spending ceiling, and a change to who reviews, what an autonomy level allows or whose approval a change needs.
  Any other limit or default in product code that the task asks to change is ordinary work.
- Only a clean verdict with no findings passes. It applies to one task and one digest, and the first verdict a
  prompt gives stands. A verdict belongs to its prompt (`tasks.security_review.template`), so the review reads a change
  an earlier prompt judged once more.
- A workflow review must show the whole change. A pull request review covers every changed file, because deploy files
  can run any of them. Files with authority must be shown whole. If one uses a changed file that isn't shown, the
  review can't pass.
- A pull request's digest covers every changed file's name and contents. With 3,000 files or more, it can't pass. The
  verdict still applies if bringing in the base changes none of these files. The merge checks the digest at the exact
  commit, and GitHub merges only that commit.
- A refused change gets one fix run (`security_review.FIX_RUNS`). The task keeps the count
  (`tasks.task.security_fixes`) and the change that took it, so a retried activity or a merge asked for again at
  the same commit still gets it. Only a person's retry, start over or merge resets it. Rejected commits are
  never pushed. If the fix run doesn't finish, the task fails before the push.
- A change refused again is a person's, at every level. Before a push, the task waits for a person's approval of
  that exact change. Before a merge, the task is ready with the kind `security_refused`, and the Task Manager asks
  for a person's Merge. No rule retries it, starts it over or sets it aside, and Unstick leaves it.
- A review without a verdict never counts as a pass. Before a push, the task fails. Before a merge, it ends
  `review_unresolved` for the Task Manager. If the push still refuses a change that passed, a person decides.

### Review loop

A **head** is the newest commit on a pull request's branch. Each round brings in the base and waits for the head's
checks before a review. Conflicts, failed checks and blocking findings go to a fix. The candidate that wrote the pull
request makes the fix, in a new clone, unless a sent-back task's floor is above its tier ([Restarts and
send-backs](#restarts-and-send-backs)).

- **Checks:** once every check on the head has completed, `wait_checks` asks `failures.of_check` about each one that
  did not pass (the table below). Only a failure that is the work's gets a fix run. If no checks appear within five
  minutes, the review can start. While GitHub has workflows it hasn't started, the task's page says it waits for
  GitHub to start the checks, and shows no total.
- **Running a check again:** `run_service/checks_again.py` asks GitHub to run a workflow run's failed jobs again,
  which runs its stopped jobs too, records it in the ledger and on the task's timeline (`remedy_applied`), and reads
  in one database session what the task ran again before. A failed check is
  re-run once for a task, until a person retries it, as `rerun_checks`: the ledger keeps its name
  (`supervisor.remedy.finding`), and a check that failed again goes straight to a fix on later commits. Muxxy starts
  a stopped check again once at each commit, as `start_checks`, with the commit in its finding. A person's retry
  gives it a fresh start. Neither uses up the other. `remedies.rerun_checks` turns both on and off. While GitHub
  Actions is down Muxxy runs nothing again. After a start or a re-run the wait goes on for the new result. A fix
  round asked only for failed checks that changes nothing asks the next wait to run those checks once more at the
  same head (`ChecksRequest.again`), even when their re-run for the task is used. That re-run's row says why
  (`checks_again.UNCHANGED`), and its finding names the head and `once_more`, so a later wait at that head runs
  them no more. One `said.py` kind words each run of checks again, through `said.remedy_words`:
  `checks_started`, `checks_rerun` or `checks_once_more`, and `base_checks_rerun` or `base_checks_started` for the
  default branch. Its because, did and next come from the kind, and the commit stays in the ledger's finding. Its
  `remedy_applied` event is v2, which names the checks it ran again (`checks`). The Task Manager's own remedies
  record v1.
- **Restarting the checks:** GitHub re-runs a workflow run with the workflow files it started with. So before it
  runs anything again, the wait asks a question: does the base have a workflow change the branch lacks
  (`checks_again.workflows_behind`)? It reads the base's newest commit that changed `.github/workflows`, and its
  newest that changed `.github/actions` (`CodeHost.workflow_commits`). It checks each against the commit the head
  stands on. When the answer is yes, the wait closes and reopens the pull request in place of the re-run
  (`checks_again.restart`). Its checks then start from the base's files. A reopen runs again only the workflows a
  pull request event starts (`checks_again.reopen_starts`). So the restart is for those checks: each failed one's
  re-run for the task and each stopped one's start at that commit. The wait re-runs the other checks, such as a push
  run's, in the same step. Its ledger row is a `restart_checks` row with the head in its finding, and the wait never
  restarts twice at one head. The row also names the base's workflow commits the restart ran with
  (`checks_again.workflow_key`). The one exception is a check stopped at a time limit that is too low, after its start
  at that head: when the base has workflow commits the head's restarts did not run with, such as a raised limit, the
  wait restarts it once more for them (`activities._restart`, `for_limit`). The Task Manager and the Restart checks
  button count the same rows. The task's timeline says why. After a restart the wait goes on as after a re-run. Until GitHub makes the new runs, the old results are
  all the commit shows. Then the adapter leaves the old runs out (Which checks stand). A workflow whose
  `pull_request` trigger lists types without `reopened` starts no new run, so its old result stands.
  `remedies.restart_checks` turns it off. When the question cannot be answered, the wait logs a warning and re-runs
  the failed jobs. The restart's words come from the `checks_restarted` kind, which names the failed and stopped
  checks and the base.
- **Whose a check is:** the wait gives `of_check` how the check ended and why it stopped, and whether the base fails it
  too (`base_failures`), GitHub Actions is down (`outside.health`) or a newer commit holds it. A newer commit holds it
  when GitHub says a newer run replaced it, or when the pull request's head has moved (`ChecksRequest.pr_url`). When
  GitHub says replaced and the head has not moved, the wait looks for the newer run for three minutes, then reads
  the stop as a cancel. For a check stopped at its time limit, the wait reads how long it usually takes and the step
  that was running (`GitHub.stopped_step`). A check's usual time is its newest passing run's: on the default branch's
  newest commit, or its last passing run before a merge when that commit skipped it or its run there failed or
  stopped (`CodeHost.usual_seconds`). Repo health reads the same function, so both show the same number. The first
  row that applies decides:

  | The check | Whose | Next step | Cause when the loop ends |
  |---|---|---|---|
  | Failed, and the base fails it too | the base's | base repair has it | none |
  | Failed, to run once more after a fix that changed nothing, while GitHub Actions is down | GitHub Actions' | the task waits for Actions | `checks_stopped_outside` |
  | Failed, its one re-run for the task left, or to run once more after a fix that changed nothing | not known | re-run it once | none |
  | Failed, its re-run used or refused | the work's | a fix run, with the log | none |
  | Stopped, and a newer commit holds it | nobody's | nothing starts | none |
  | Stopped while GitHub Actions is down | GitHub Actions' | the task waits for Actions | `checks_stopped_outside` |
  | Stopped, not yet started again at this commit | not known | start it again | none |
  | Stopped again at a time limit under twice its usual time | the repo's | the task waits for the repo's limit | `check_limit_low` |
  | Stopped again at twice its usual time or more | the work's | a fix run, told the limit, the usual time and the step | none |
  | Stopped again at its time limit, with no usual time or no limit | not known | Muxxy asks a person | `check_limit_unknown` |
  | Stopped again for another reason | the code host's | Muxxy asks a person, with its reason | `check_stopped` |

  A check that cannot be started, one GitHub refuses or one that is no GitHub Actions job, goes to its row for a check
  stopped again. `ChecksResult.state` is `failed` when any failure is the work's: the fix run goes first, and its push
  starts every check again. Otherwise it is `stopped` (outage first, then a low limit, then an ask), with the cause
  and each stopped check, or `replaced`, with the new head (`failures.of_checks`). The `pull_request_checks` event's version 2 holds those
  states and the stopped checks.
- **A stopped check's end:** for `stopped` the loop runs no fix and no review. The task ends `review_unresolved` with
  the cause as its `reason_kind`. Its `reason_facts` hold the check's data: names, how it stopped and GitHub's words,
  the limit and usual time in seconds, the step and whether Muxxy started it again. `said.py` words them wherever
  they show. For `replaced` nothing starts, Muxxy asks nobody,
  and the loop goes on at the new head, which gets its own review. Both act only on answers the wait gives now, so
  they need no patch.
- **Required checks:** the base branch's required checks come from its protection and rulesets
  (`GitHub.required_checks`). A required check with no run on the head isn't a pass: `checks_state` says
  `missing`. `wait_checks` waits up to 15 minutes for one to start.
- **One read of a commit's checks:** `failures.unpassed` says which completed checks on a commit did not pass and
  count. A stop GitHub says a newer run replaced isn't counted when the same check has a newer run on that commit:
  that run says how the check stands. With none there, it counts as canceled, in GitHub's words, since the check
  hasn't run to its end on that commit. `checks_state` (`pending`, `failed`, `stopped`, `missing`, `passed` or
  `none`) takes its lists from it: `failed` names only checks that ended failed, and `stopped` names the rest. A
  failure comes first, then a stop, then a missing required check. The wait before a review, the wait after a
  merge, base repair, `base_failures`, the Task Manager, a merge GitHub refused and the goal sweep all read it.
- **Fix prompts:** a fix run's prompt (`fix-v5`) lists the pull request's earlier rounds since it opened, in order
  (`run_service/earlier_rounds.py`). A round is a review that asked for changes, with its findings, or a set of
  failed checks, by name (`earlier-rounds-checks`). Each round comes with what its fix run said, marked when the run
  changed nothing (`earlier-rounds-changed-nothing`). A round's answer is the first fix summary after it, before the
  next round and before the task goes back to the queue. Every fix run reads them, the first fix run after a
  send-back included, keeping the newest within 8,000 characters. It keeps the earlier rounds' changes. A fix run
  that changes nothing for a request says why in its summary. For a failed check, it names the check and what
  outside the change makes it fail. A start over's first run (`repo-task-v7`) is told what ended the last try: the
  last review's findings, and the files a security review refused, which it leaves unchanged unless the task needs
  them. Both blocks are data between random markers.
- **Check logs:** for a failed check that a GitHub Actions job ran, a fix run's prompt holds that job's log up to
  its last error line, cut to 4,000 characters, for at most five checks (`GitHub.failed_job_log`,
  `activities._failed_checks`). The log is data between markers. A check with no log keeps its summary. One with
  neither is told that it failed and the code host kept no output for it (`fix-check-nothing-kept`). A check stopped
  at its time limit is told the limit, its usual time and the step that was running, and that the fix is in the
  change, never a higher limit (`fix-check-limit`).
- **Checks the base fails too:** a failed check that also failed on the base is the base's, not the pull request's
  (`run_service/base_failures.py`). "The base" is its newest commit and the base commit the head was built on. So a
  failure the base has fixed since stays the base's: bringing the base in clears it. `wait_checks` leaves such a
  check out of the failures and lists it in `ChecksResult.inherited`. A pull request whose every failure is the
  base's has passed. No fix run starts, and it goes on to its review. Its status says its checks passed, apart from
  checks already failing on the default branch. The reviewer is told those checks don't hold it. A base that can't
  be read leaves every failure the pull request's.
- **Base failures in a fix:** a fix run for the pull request's own failures may meet a check the base started
  failing after the wait. Its prompt quotes the base's log of that check and tells the run to leave it to the task
  that repairs the base (`fix-check-on-base`, `activities._failing_on_base`). When each fix run fixed the base's
  failure itself, every open pull request changed the same lines, and they conflicted. The task that repairs the
  base (`planner/base_fix.py`) gets no such note. A base that can't be read in 15 seconds leaves the prompt as it
  was.
- **Tests in a run:** each check has one runner. A repo's own checks are the checks on the newest commit of its
  default branch (`CodeHost.check_names`, the names Repo health shows). A prompt says only that, since some of them,
  such as a deploy job, may run only on that branch. The repo's checks run again on every push to the pull request,
  and the whole suite is theirs to run. A run leaves the suite to them, even when an acceptance check names it. A coding run tests the files it changed and each acceptance check narrower than the suite. Its summary names
  each acceptance check it left to those checks (`repo-task-v7`). A fix round runs the check or test it is fixing and
  the tests of the files it changed, and leaves the rest to them (`fix-v5`). A repo with none has no other runner, so
  a run there runs each acceptance check itself. With no acceptance checks, a run in a repo with checks of its own
  tests the files it changed. One sentence names a repo's own checks, in every prompt that needs them
  (`run_service/own_checks.py`). A read that fails, or takes a run more than 10 seconds, counts as none, with a
  warning. The run then spends time and misses nothing, and the task still starts. The planner is told each repo's own
  checks, from its kept read (`planner/branch_checks.py`). It narrows each acceptance check to what its task changes.
  It never writes the whole suite of a repo with checks of its own (`plan-goal-v2`).
- **Status:** the task's status says each step as it starts: waiting for checks, review N running, or fixing what
  failed or what a review found. A sent-back task's "open again" status says when a stronger model makes its fixes,
  or when the model that wrote it keeps making them.
- **Reviewers:** they're tried in order, leaving out any missing profile and the model of every run that committed
  to the branch since its last start, on any provider: the author's, and a stronger model's fix after `fix_again`.
  When that leaves no reviewer, a fix's author may review; the first author never does. They
  have no edit tools. If no code-host check passed, they run the acceptance checks. The loop's own fix author counts
  from the loop's start, since the loop reads its reviewers once. `RunTask._review_policy` is the one call of
  `review_policy`, which takes the writer and, when it differs, the fix author.
- **Findings:** one blocks only if main would be worse with the unfixed pull request than without it. Findings without
  `blocking: false` block. A new finding on unchanged code usually becomes a follow-up. `follow_ups` in
  `run_service/activities.py` has the exceptions. A round with only follow-ups is clean.
- **Fix limits:** conflict fixes and other fixes each have `max_rounds`. If a needed fix has no rounds left, doesn't
  finish or changes nothing, the task ends `review_unresolved`. It also ends this way if no reviewer gives a verdict,
  its budget hold ends, or an activity fails after its retries. The pull request stays open. A fix that changes
  nothing records what it was asked to fix (`fix_changed_nothing`, its `asked` fact).
- **A fix for checks that changes nothing:** a fix round asked only for failed checks has usually found that they
  fail for a reason outside the change. So the loop runs those checks once more at the same head (Running a check
  again), behind the `fix-changed-nothing-checks-again` patch, and their result decides. Passed: the review runs.
  Stopped: the stop goes to its owner, as any stop does. Failed again: the task ends `review_unresolved` with the
  cause `checks_still_fail`, whose facts name the round and the checks. The merge commit's own fix is not part of
  this. Each fix round's summary, the fix run's answer, goes into the pull request's description under its own
  heading and is recorded as `pull_request_summary`. Its second version says whether the round changed anything
  (`changed`). The Repos page's activity counts only a round that did.
- **Ready to merge:** the task ends `ready` if it has no goal, `auto_merge` is off or GitHub refuses the merge. If no
  reviewer is available, it ends `ready` and unreviewed. Only an operator can merge it.
- **Merge reasons:** the reason names the pull request by its number and says what happens next. It never holds a
  commit, a model, GitHub's refusal or its API path, which go to the log. A refusal for required checks that haven't
  started reads "Ready to merge pull request #N once GitHub runs its required checks." A refusal for checks that
  fail on the base too reads "Ready to merge pull request #N once the default branch's checks pass." That task ends
  with the reason kind `base_failing` (A failing base, below). A refusal while a check on the head stopped names the
  check and says Muxxy runs it again, with the reason kind `merge_refused_check_stopped`. A stop beside failures the
  base has too still reads as a stop (`base_failures.state_of`).

At Chill and Standard, an operator can dismiss findings during `hold_minutes` (0 by default). Assertive and YOLO skip
this hold. At any level, an operator can take over one round, and only they can release it. Their verdict replaces the
agent's. Only findings that remain go to a fix. If none remain, the round is clean.

### Merging

A merge needs `auto_merge` at that moment, or a direct request from an operator or the Task Manager. The change must
also have any approval that [Changes that need approval](#changes-that-need-approval) requires.

- **Which commit:** a merge after a clean review uses exactly the reviewed commit. A direct request uses the pull
  request's newest commit when the workflow resumes. An operator can therefore merge an unreviewed pull request. The
  Task Manager can't request a merge for one marked unreviewed. GitHub refuses the merge if the head has changed. A
  direct request still applies after any checks, reviews or fixes it needs.
- **Base changes:** one Postgres lock per repo covers the branch check and merge. If the branch is behind, Muxxy
  brings in the base. The new head needs checks. It also needs a review, unless the pull request's diff is unchanged
  (`same_diff`). The earlier clean review or direct request then applies to the new head. A failed check, or a diff
  that can't be read whole, needs a new review.
- **Conflicts:** a fix resolves the conflict. The new head needs checks and a review. For a direct request, the fix
  comes first.
- **Retries:** if the head is still the last one with a clean review, only its checks run again. If the review record
  can't be read, the pull request is reviewed again.
- **A failing base:** no merge waits for the base's own checks: `merge_wait_minutes` only turns base repair on. A
  pull request whose only failed checks fail on the base too merges at once when GitHub lets it, as it does when
  those checks aren't required. The wait after the merge then counts them inherited. When one is required, GitHub
  refuses the merge and the task ends `ready`. The Task Manager reads the head's failures the same way
  (`supervisor/loop.py`, `_how_mergeable`). While the base's newest commit still fails them, the merge waits
  (`merge_waits_for_base`). Like every wait no outside system ends, it asks a person after a day
  (`merge_wait_stale`). Once the base passes them, the Task Manager asks for the merge (`merge_due`). The merge brings the base in, the new head's
  checks run, and it merges once they pass.
- **A check that stopped after the review:** a ready task whose head has a check that stopped (`checks_stopped`)
  goes back through its review loop at every level of autonomy, whoever merges it (`rules._stopped_check`, kind
  `merge_check_stopped`). The loop's wait starts the check again, and the review that passed stands at the same
  commit, so no review model runs. A goal at Ask is asked first. Each send-back is one of the task's drives. Once
  they are used, a person is asked, with Retry first: Retry sends a ready task back through its review loop too. A
  task whose goal isn't running asks a person at once (`ready_check_stopped`). While GitHub Actions is down, the
  task waits for Actions. A failed check keeps its own decisions: a send-back for a fix, Merge first once the drives
  are used, and Merge for a task a person merges.

### Failures on the base

Failures already on the base shouldn't count against a pull request. Muxxy finds and fixes them separately:

- **Sandbox checks:** a repo's `default_checks` run once on each base commit, beside the first run. Reviews wait for
  them. Known failures don't block a pull request, but new ones do. If a goal owner's checks differ from the repo's,
  Muxxy keeps their results separately (`run_service/base_checks.py`).
- **What a run is told:** before a task's first run, `known_base_checks` reads what is kept for the base's newest
  commit, in the `base_check` table keyed by repo, commit and command, with the last 2,000 characters of output.
  `run_base_checks` runs the missing ones in a sandbox of their own, and records each as a `base_check_ran` event.
  One task claims a check, and another task on that commit reads its result. A check that runs longer than
  `MH_BASE_CHECK_SECONDS` (1200) counts as failing. The run's prompt lists each failing check with the end of its
  output and tells the run to leave it alone (`said_to_run`). The review's prompt says a failure the base has too does
  not hold the pull request (`said_to_review`). The workflow takes this path behind `workflow.patched("base-checks")`.
- **A change's code-host checks:** one function says which of a change's failed checks the change caused
  (`run_service/base_failures.py`). Every reader of a change's checks uses it: the wait before a review
  (`wait_checks`), the wait after a merge (`_not_this_merges`), a merge GitHub refused (`_refused_checks`), the Task
  Manager's read of a parked pull request, and the goal sweep's record of one (`planner/sweep.py`). The last three
  read `state_of`, which also says `stopped` when every failure is the base's and a check stopped beside them. Each records
  the base's failures beside the change's, as `inherited` on `pull_request_checks` and `merge_checks`. The
  console's Checks tab reads each check's `ended` and the server's `said` for a stop (`said.stopped_line`). Its
  route (`GET /v1/pulls/{task_id}/checks`) sums the checks with `code_hosts.checks_state` and judges the base's
  failures with `base_failures.state_with`. Its `state` is `stopped` when no check failed and one stopped. It lists
  `stopped` apart from `failed`, and says `failed` at once for a failure of the change, while other checks still
  run. It keeps `conclusion` only for console pages loaded before the change. `tests/test_check_endings.py` fails a
  file in `console/src` that reads a conclusion.
- **A check that stopped:** only a failed check counts against a change, in `base_failures` and in the base's health
  before a merge. A stop is no failure of the base's code. Base repair asks `of_check` about it, as the wait before a
  review does (the table in Review loop). A stop GitHub says a newer run replaced is left to that run when it is on
  the same commit, and counts as canceled when it isn't, so base repair starts it again once (`failures.unpassed`).
  A merge commit's check that a newer commit of the base holds is nobody's: a deploy that a later merge replaced
  starts nothing and asks nobody (`failures.newer_holds`).
- **The code host's word:** before the sandbox runs a base commit's standing checks, Muxxy reads that commit's
  code-host checks. When at least one ran, none is still running and none failed, it keeps the standing checks as
  passing and the sandbox runs nothing (`base_checks.host_passed`). Muxxy takes the host's word only for a passing
  base. A failing one still runs in the sandbox, whose output the fix needs.
- **Code-host checks:** when repair is on, base repair asks `of_check` about each check on the base's newest commit
  that did not pass. A failed one reruns up to `remedies.rerun_checks`. A stopped one starts again once. The base has
  no task ledger, so a workflow run's attempt on GitHub counts its reruns and starts (`checks_again.attempts`). Both
  go through the loop a pull request's checks use (`checks_again.run_again`), and only on the base's newest commit,
  read again right before each run, because an older deploy could replace newer code. One row per commit prevents
  duplicate reruns (`run_service/base_repair.py`). Each check that still did not pass keeps on that row what `of_check`
  said: whose it is and the next step, and for a stop why it stopped, GitHub's words, its limit, its usual time, the
  step that was running and how often it started. A row kept before these were kept reads as a failure of the code.
- **Dependabot:** its update jobs never count as checks, on any commit. Muxxy knows them by the event and workflow
  path in GitHub's record of the run. If it can't read that record, the check counts (`GitHub._dependabots`). A
  fix must quote the output that shows the cause. A guess blocks its merge (`base_fix.body`).
- **After a fix:** once no code-host check fails, a comment on its issue says whether the checks it was for passed. A
  check that didn't run leaves the fix unconfirmed (`base_fix.confirmed`).
- **Fixes:** only a failure of the code gets a fix: a check that failed again, or one that stopped again at a time
  limit of twice its usual time or more. That one's issue names the limit, the usual time and the step, and says not
  to raise the limit (`base_fix.body`). The fix leaves out a check that stopped where the code is not to blame. Chill
  asks before starting one. Other levels start it at the next sweep. Each repo has at most one open fix, apart from
  set-aside ones. Each commit gets one, unless different code-host checks fail or the second try below applies
  (`planner/base_fix.py`).
- **A stop that is not the code's:** when every check that did not pass stopped where the code is not to blame (a
  lost runner, a cancel, a time limit under twice the usual time, a limit Muxxy cannot judge), no fix starts at any
  level. A time limit under twice the usual time is the repo's limit, listed apart (A check's time limit that is too
  low): the base's own need leaves it out, and a base with nothing else is not asked about. For the rest the goal's
  operator is asked, with running the checks again first. The sentence says which check stopped,
  how often and why, in GitHub's words when it gave some (`actions.base_said`). It offers a fix task only beside a
  failure of the code, and so does an operator's rerun that GitHub refuses (`base_repair.rerun`). The failing
  default branch's need serves `fixable` (`actions._host_facts`). Its Fix it button shows only when it is true, and
  the palette's first command for the need follows. With `fixable` false, the need reads "Rerun the default branch's
  checks".
- **A check's time limit that is too low:** it is the repo's limit, so one need lists it for the repo, however many
  tasks wait on it (`planner/check_limits.py`). `check_limits.of_repos` works it out from records, with no table of
  its own: the open tasks of goals the reader may see whose loop ended `check_limit_low`, and the base's repair rows
  that still fail on one. The same check at the same limit is one line. The need goes under the goal of the task that
  waited longest, among goals whose needs are listed, else under the goal that holds the base's repair. Its sentence
  names the repo, each check, its limit and usual time, and how many tasks wait (`said.limit_too_low`, the one
  wording, which the task's card, its Task Manager's wait and the issue also use). Every level of autonomy lists it.
  Its button, Raise the time limit (`POST /v1/goals/{id}/check-limit`), files one issue in the goal's tracker
  (`planner/goal_issue.py`, as a base fix does), once for the repo, check and limit (`filings.once`), with no goal in
  its filing key. Its acceptance checks are commands that find the job that runs each check in `.github/workflows`
  and pass once its `timeout-minutes` is at least twice the usual time. Its change to the workflow file is approved
  as any other workflow change is. While the issue is open under a goal that has not ended, no need lists that limit,
  and each waiting task's wait names the issue (Who acts on a task). The `check_limit_raise_started` event says it
  started.
- **If a code-host fix fails:** Chill and Standard ask the operator. Assertive and YOLO try once more on the strongest
  tier, for a failure of the code only, then report the failure. No more fixes for it start unasked. If the tracker
  refuses the first fix for good, every level asks. If the tracker did not answer, nobody is asked and the next sweep
  tries again.
- **During a GitHub Actions outage:** failed and stopped checks on the base are held (`base_repair.held_by`). They are
  not run again, not counted as failing, and no fix task starts for them. When Actions is back they run once more,
  and that result is the first that counts. Repo health serves the hold as `held_by`. A pull request's checks are not
  run again during the outage either: a failure stands, and a stop waits for Actions.

### After the merge

The task stays `running` and keeps its lock until the merge commit's checks end, deploys included. If a check fails or
stops, Muxxy uses the same check's result on the base's newest commit that contains the merge (`_merge_runs`). A
stopped one waits for that commit's run, since the base has moved past it (a newer commit holds it, in `of_check`). A
failed one stands once that commit's checks are done without it.

When base repair is on, no base fix for this merge commit starts until the task is `closed`, `failed` or `canceled`.
Failed and stopped GitHub Actions jobs run again only while the commit is the base's newest, through base repair
(`_rerunning_merge`). Then `of_check` says whose each check is (`_merge_answer`), with the answer parts the wait before
a review uses. Each remaining failure has one owner, in this order:

1. Base repair owns a check that failed on the commit before the merge (`base_failures.shared`, as before a review).
2. This task owns a check that failed on its merge commit, even if another task merged later.
3. If a check failed only on the newer commit whose result Muxxy used, the other task that merged that commit owns it.
   If no other task did, this task owns it.

If Muxxy can't work out the owner, or repair is off, this task owns the failure. Other owners' failures are
`inherited`. A check that stopped again where the work is not to blame is the base's too: it is left out of the
failures and listed in `ChecksResult.stopped` with its cause, and base repair, when it is on, asks a person about
it. A check that
stopped again at a time limit of twice its usual time or more is this task's, for a fix told the limit, the usual time
and the step. The `merge_checks` event's version 2 holds the stopped checks and their cause beside `inherited`, the
deploy check and `live`. If the deploy check is inherited or stopped, the change isn't live. If the deploy was
skipped, the task doesn't say that its change is live.

The **deploy check** is the merge commit's check that says a change is live. A repo's registry entry names it as
`deploy_check`, and a user may set their own for a repo (`overrides.py`). With none named, it is the one check whose
name contains "deploy". When two checks match, there is none (`repos.found_deploy_check`). Once it ends, the last
step of the task's path reads "Live", "The deploy failed" or, when the deploy check stopped, "The deploy stopped"
(`activities._live`, `console/src/features/tasks/path.ts`).

The **shipped version** is the release a merge shipped in. This repo's deploy publishes `v<version>` as a release in
its last step. Every five minutes the planner looks at each merge whose checks were recorded in the last 24 hours and
whose version isn't recorded yet (`planner/shipped.py`). It reads the repo's releases as the goal's operator, oldest
first from the merge on, and takes the first whose commit is the merge commit or holds it. When a newer merge
replaced the merge's own deploy, that is the newer merge's release. It records `shipped_version` once per merge, with
the tag and the release's page. The task's path then shows "Shipped in v1.20.5" after the merge's checks, linked to
the release. A release published after the checks end is found on a later pass. After 24 hours the planner stops
looking, and a repo with no matching release shows no version. The merge message's `Meta-Harness-Version` line is
never used: it names the version of Muxxy that did the work.

- **Closed:** the task closes if checks pass, only the base's failures and stops remain, or no checks appear within
  five minutes.
- **Fix:** if a failure that this task owns has output, a fix starts from the base on a new branch. Its pull request
  needs the same review, approvals, merge and checks. If it doesn't merge, the task ends with that result. If a fix
  changes nothing and the checks still fail, the task fails.
- **Limits:** these fixes have their own `max_rounds`, and their runs count toward the task's limit. The task fails if
  either limit runs out or a fix doesn't finish. It also fails if no failure it owns has output or names a time
  limit, or checks run past 120 minutes.

When a task ends `ready` or `review_unresolved`, it gives back its task slot and goal sweeps watch its pull request.
Its paths stay held until that pull request merges or closes (What stops a task from starting, below). Merging it
closes the task. Closing it without a merge cancels the task.

### Text, provenance and alerts

- **Posting:** text for trackers and code hosts goes through `outbound.prepare`. Adapters accept only its `Checked`
  result (`outbound/__init__.py`). If credential redaction fails, nothing is posted. If another stage fails, such as
  the writing pass, the text continues unchanged (`run_service/writing.py`).
- **One skill per text:** the writing pass cleans each text with one locked skill, chosen by who reads it
  (`run_service/writing.py`). An engineer's text (an issue, a pull request, a review, a comment) runs no-ai-slop2:
  its scanner decides with no model whether the text needs it, and the model runs the skill on the findings. An
  operator's text, on Muxxy's own pages, runs speak-simply in the operator's tone (`voice.tone`), which the skill's
  own Reader and tone section describes. A title or a name runs no-ai-slop2 whoever reads it. The model gets the
  skill's own file. The pass drops a rewrite that loses a fact; a failed call, or one that leaves findings, gets one
  more try. `writing_pass.daily_max_usd` caps a day's rewrites.
- **Model-written text:** every text a model writes for people goes through the writing pass where Muxxy receives
  it, so each page and post shows the same words. That covers titles, which stay on one line. It also covers goal
  drafts and titles, a planning run's tasks, summary and gaps, plan fix suggestions and review summaries, split
  parts, Fix with AI's outcome, task short names, the supervisor's reading of a failure, and new AGENTS.md rules.
  Text for Muxxy's own pages goes through `outbound.plain`; a text the pass leaves nothing of shows as written. A
  commit's subject is its pull request's prepared title. The Reviews tab shows each round's words as the pull
  request does, from the round's `writing_checked` record. `tests/outbound/test_model_text_cleaned.py` fails a
  module that calls a model and sends nothing through the pass.
- **Fixed text:** a string the code writes for people is held to the same skills before it merges.
  `tests/outbound/test_fixed_strings.py` runs no-ai-slop2's scanner over every such string in `src/` and
  `console/src` and fails on a decided hit. The coding and fix runs run speak-simply and no-ai-slop2 on each string
  they add or reword for people, and the review blocks on one that breaks either skill (`repo-task-v7`, `fix-v5`,
  `review-v8`; the `pi-lean`, `pi-careful` and `pi-review` profiles load both skills, and `add_shipped_to_profiles`
  adds speak-simply to a deployment's profiles).
- **Credential redaction:** it's off unless `credential_redaction` is `true`, or the text's `Context` sets `redact`,
  as System health's issues do, since a log message can hold a token. If the policy can't be read, Muxxy uses
  the last value it read. If it never read one, redaction is on. Muxxy logs each credential's type, never its value.
  It doesn't redact personal data (`outbound/credentials.py`).
- **Provenance:** posts, except titles, and code-host commits record where they came from. Run records use only
  control-plane data (`run_service/provenance.py`, `run_service/run_provenance.py`).
- **Security alerts:** once a day the planner reads each registered repo's open code scanning and dependency
  alerts. The database keeps the day (`passes.when_due`), so a deploy's restart reads nothing again. It files the
  new high or critical ones as issues in the repo's tracker, with no goal's label, one issue for what one change
  fixes (`security_alerts.fixes`). That is one CVE or GHSA id in a repo, whatever packages it shows up in. It is
  also every advisory of one package, since one upgrade fixes them, and a code scanning rule in one file. An image
  scan reports a CVE once for each place it finds it, so an issue for each alert filed one fix many times. A new
  alert that shares one of these with an open issue goes on that issue as a comment. The planner records each alert
  once, with what it fixes and the issue it went to (`planner.security_alert`). A pass files or comments on at most
  ten issues per repo, the critical first (`planner/security_alerts.py`). Each new issue has the label
  `muxxy-health-security` and moves to its project's pick-up status (`filings.settle`), as System health's do. An
  operator takes one into a goal. Muxxy starts no fix unasked, since a dependency's fix can break a build. The two
  kinds are read apart: a kind the GitHub App lacks the grant for is logged with the grant to give, and the other
  kind is still filed. A refused token request that names no missing grant is an outage, reported and read again
  the next day.
  A missing setting is raised as a setting error that is also its system's error:
  `code_hosts.CodeHostSettingError` (a `CodeHostError`: the GitHub App lacking a permission, `GrantMissing`, or
  the repo, `RepoNotInstalled`, the App not configured, alerts turned off, a workflow push not allowed) and
  `trackers.TrackerSettingError` (a `TrackerError`: Jira's site, sign-in, project, statuses, epic type and
  assignees, a label it cannot take, a tracker Muxxy does not support, and the GitHub tracker's App refusals).
  Each keeps the system's status and names where it is fixed. System health shows each as setup, and every
  caller that goes on past a failed call to that system goes on past it.

[Deployment](#deployment) covers versions and Temporal patches.

## Harness details

A **harness profile** sets a run's image, tools, skills and limits. The worker starts a
[sandbox](#sandbox-and-egress-proxy), then sends the profile and prompt to its
[harness server](#pi-and-the-harness-server). The server starts pi with only the parts Muxxy chose, and
ignores the repo's `.pi/` directory.

### Profiles and pi

`config/harness_profiles.json` holds the shipped profiles, and `server/harness.ts` sets what pi loads.

- **Limits:** pi stops at `max_turns` or `max_minutes`. Each try of the run activity has `max_minutes` plus 10
  minutes. The default size is 2 CPUs and 4 GB.
- **Output limit:** the run body must carry `max_output_tokens`, which the harness sends as the limit on every model
  call; a body without it gets a 400. A reply that ends at the limit (finish reason `length`) is a cut-off, not the end
  of the run. The harness drops any tool call in it, records a `reply_cut_off` event, and tells the model its reply was
  cut off and nothing in it was applied, and asks for one edit or one file per tool call. After three cut-off replies
  in a row the run ends `ERROR` with end reason `cut_off`. A reply that is not cut off resets the count.
- **Programs:** `bash_allow` limits what `bash` may run. Without it, any program may run. This isn't a security
  boundary; the sandbox is.
- **Models:** the server stops at startup if pi can reach another model. pi's retries and paid cache warming are off.
  `codemode` is off because it can call models with the session's credentials.
- **Muxxy's tools** never write to the code host. Drafted issues are created only after approval.

### Skills

A **skill** is a `SKILL.md` file and its supporting text files (`config/skills.py`).

- Among the console's users, only an admin can import one. Reading an import saves nothing, and the admin reads every
  file before saving.
- Git imports need an `https` URL whose host has no private address. They follow no redirects.
- A run loads only its profile's skills, and their scripts run in the sandbox.
- Deploys never add back a skill someone removed.

**Locked skills** give the control plane scripts or prompt text, or decide what a review blocks on. One reader,
`skills.shipped_text` (`config/skills.py`), gives a locked skill's text to the features that put it in a prompt. A change could
run code with its credentials or weaken a review, so only a pull request can make one. `config/skills/locked.json`
lists them.

- Saves, rollbacks and imports can't change or remove a locked skill, or lock another. They accept the old copy
  of a renamed skill until the deploy drops it. Deploys replace changed stored copies.
- The control plane uses only shipped files. Scripts get none of its environment.
- Services that need them stop at startup if the list can't be read, lacks one they need, or names a missing one.

### Design and scope

The `design-and-scope` skill holds a change to sound design and to its task's scope, in any repo. The coding, fix
and review profiles load it; the planning profile does not.

- Its rules are in `config/skills/design-and-scope/rules.md`, one per line with a key: design rules for the code
  a change writes, and scope rules for what a change may hold. A repo's own written rules win where they say otherwise or
  say more, unless following one would make a change insecure or wrong.
- It learns how the repo does each job, from its guidance and from the code near the change, and judges that way
  before following it. A run fixes a weak way in code the change edits, when the fix is small. Otherwise it
  builds the change the better way, with a follow-up that names the old uses.
- Its script, `coherence-scan.py`, compares each list of exceptions a change touches with the base branch. An entry
  added to a list of files still to move (`NOT_MOVED`) is decided. An entry added to a list of allowed exceptions is
  the reader's to confirm against the reason the list states.
- The model reads the change for what the script can't see: a second way to do a job the code does soundly, a
  copy of existing logic, a second source of truth, logic in a central list file, a carried-forward weakness, and
  work the task did not ask for.
- A coding or fix run (`repo-task-v7`, `fix-v5`) is told to hold the change to the rules, and its summary lists the
  problems it left alone as follow-ups.
- A review (`review-v8`) blocks on a design break, a decided scan entry, a carried-forward weakness in security or
  correctness, and a part of the change the task does not need. The guidance lines Muxxy asked the run to add are
  part of the task. It asks for nothing the task did not ask for, and ends its summary with the skill's receipt
  line, so a review that skipped the scan shows.
- The skill was `architectural-coherence`. `config/skills/locked.json` keeps the old name under `renamed`. The
  planner's startup moves each stored profile to the new name and drops the old skill (`store.rename_skills`). A
  task routed before the rename keeps its profile, and its runs load the new skill under the old name
  (`skills.for_run`).

### Repository guidance

Every run on a repo but the security review gets the repo's `AGENTS.md` files in its system prompt
(`run_service/guidance.py`).

- After the clone, the run activity reads the root `AGENTS.md` and the one in each folder on the way to the task's
  `Paths:`. A folder with no `AGENTS.md` gives its `CLAUDE.md`. It reads them at the commit where the clone's branch
  meets the default branch, so a task's own edit to the file never instructs it.
- The files come to at most 32 KB. The root file comes first and is cut at the limit when longer; then the files
  nearest the task's paths. The text names what it left out or cut.
- The harness server appends the text after its own instructions. pi's context files stay off, since they would read
  the work tree the run edits. A preamble says the repo's rules win on how to write code, and Muxxy's on tools,
  limits, commits, pull requests, credentials, the code host and the whole test suite.
- `run_guidance` records each run's files, with their blob ids. A clone that can't be read leaves the run without
  guidance, with a warning.
- `review-v8` reports a change that breaks one of the repo's rules, quoting it. It blocks by the charter's test,
  and a finding the design-and-scope skill marks blocking always blocks.
- Muxxy asks a coding run in a repo with no `AGENTS.md` or `CLAUDE.md` at its root to add a short `AGENTS.md` and
  name it in its summary. It asks one task per repo: the first claims the repo in `guidance_writer`, and its later
  runs keep the claim while it is open. Once that task ends, merged or not, the next task to ask takes it over.
- Muxxy learns rules from its work (`planner/lessons.py`). Each coding run tells the planner the root file it read
  (`POST /v1/repo-guidance/seen`, kept in `planner.repo_guidance`) and gets the rules waiting to go in. A run whose
  task holds the claim takes them (`POST /v1/repo-guidance/take`) and adds them. Its summary lists each rule with the
  tasks it came from. The task's terminal names the files each run followed, from `run_guidance`.
- Muxxy offers every repo the design-and-scope skill's rules once, by their keys (`origin` `standard` and
  `rule_key` in `planner.repo_rule`), so a reworded rule stays the same rule. They wait from the first time a coding
  run there tells the planner its file. The task that takes them adds each one the root file lacks, to the AGENTS.md
  or CLAUDE.md the run read, under one heading. It leaves out any the file's own rules contradict. Muxxy gives them
  again to each later run of that task. Muxxy then keeps or removes each as it does a learned rule, and the goal of
  the task that added it pays for the check.
- An hourly pass, `repo lessons`, learns once a day per repo. It sends the `lessons` model the day's evidence:
  review findings the next round judged fixed, findings a person dismissed (which the repo does not want), checks
  that failed and then passed after a fix, with the end of the failed job's log, and a person's messages to running
  tasks. The model names candidate rules
  and cites the evidence for each.
  A candidate cited in 3 events across 2 tasks becomes a rule (`planner.repo_rule`). The goal with most of the
  evidence pays.
- The same pass checks the rules Muxxy added when the file changes or a task that proposed rules merges, once a run
  has read the file since. The model says which rules the file still says. Muxxy keeps those, reworded or not. A kept rule the
  file no longer says is removed for good. A rule a merged pull request lacks goes back to waiting for the next coding
  run, and is removed when a second merged pull request in a row lacks it (`planner.repo_rule.misses`). A task that
  ends without merging gives its rules back.

### Sandbox rules

`run_service/sandbox.py` starts each run's container. Retries reconnect to a running one. It's removed when the run
ends.

- **Access:** it runs as the worker's user with no Linux capabilities, `no-new-privileges`, and at most 4,096
  processes. It has no published port and can't reach the proxy's control listener.
- **Grant:** the key fixes the provider, model and spend limit. It expires `max_minutes` plus 5 minutes after issue.
  Muxxy revokes it when the run ends or is canceled. If that fails, it works until it expires. Worker restarts don't
  revoke it.
- **Server token:** the agent must never read it. Every call needs it, except the `POST /token` that sets it. It's
  never in the container's environment or a sandbox mount. The server's Node binary is unreadable, so other
  processes can't read its memory.
- **Git:** the Git directory is outside the workspace and read-only. Host commands name that directory and the
  workspace, and turn hooks off. After the agent starts, they also turn off `core.fsmonitor`. They first refuse any
  `.git` below the workspace's top, because Git would read its settings. The task then fails and can be retried.
- **Repos a run reads:** a task's `reads` names repos its runs read besides their own. The Task API takes each under
  the rules it applies to the task's repo, and refuses a name that is not a repo's or that two reads share. Muxxy clones each before the run, with the access it clones the run's own
  repo with, and mounts it read-only at `/repos/<owner>/<name>`, its Git directory read-only too. Muxxy commits and
  pushes only in the run's own repo.

## Spend

Muxxy adds up costs for each turn, run, task and goal. It checks limits before turns and most runs. Spending can
still pass a limit, and the recorded total can be lower than the provider's bill. Later checks miss any cost that
isn't counted.

**Where limits are checked**

1. **Turn:** the [HTTP Gateway](#http-gateway) checks the run's total. At the limit, it returns
   `402 run_grant_spend_limit`, and the run ends. Otherwise, it makes the call without reserving money. It adds the
   cost after the call succeeds.
2. **Run:** revoking the grant returns its total. `attempt_finished` records it.
3. **Task:** the next run gets what the task has left. Reviews and fixes count too.
4. **Goal:** admission and the workflow check recorded run costs and reserved budget against the blocking line, if
   there is one ([Budgets](#goals-and-planning)). A reservation counts while its task is running, for at most 24
   hours. One lock per goal stops the workflow reserving the same money twice (`run_service/goal_grants.py`).

**When spending can pass a limit**

- Calls in flight aren't stopped. Several can pass the check before their costs are added. The run, its task and its
  goal can all pass their limits.
- Parallel attempts reserve their shares only in workflows with the `parallel-goal-budget` patch. Older workflows
  still skip the goal check and reserve nothing.
- Smoke tasks skip the workflow's goal check.
- After a budget hold ends without a raise, its workflow's later runs skip the goal check and reserve nothing. For
  example, the next reviewer can start if the task's own limit has money left.

**Costs missing from a run's total**

- Failed calls, including those before a fallback answers. Providers may still charge for them.
- A fallback's turn with no known price, or a turn whose cost can't be saved to Redis.
- Turns that finish after the grant is revoked.

**Run costs missing from tasks and goals**

- **No record:** this happens when a run's workflow times out, when cleanup fails three times, or when saving the
  record fails 10 times.
- **Counted as the whole limit:** when no revoke learns a run's cost, its whole spend limit counts
  ([Running a candidate](#running-a-candidate)). Revoking may never succeed, or the grant may expire or be lost
  from Redis before anyone reads it.
- **Counted low:** if a revoke's reply is lost, the run records the spend read just before that revoke. A turn
  that ends between the two is missed.

**Calls outside every run, task and goal limit:** task classification, single calls by the planner and supervisor,
writing-pass rewrites, embeddings, and a spoken conversation ([Talk with Muxxy](#talk-with-muxxy)). Muxxy records
no cost for embeddings.

`tasks/performance.py` defines the cost measures.

A task's row carries `run_seconds`, the total time of its finished runs (0 for a task that never ran), and
`running_since`, the start of the run going now or null. A run starts at its `run_prompt` event and ends at its
`attempt_finished` event. `tasks/run_times.py` reads both event types for the whole page in one events read. When
the event service does not answer, both are null: the task is still shown, and a send that worked still answers.

## Scheduling and supervision

The scheduler starts queued tasks when limits allow. The supervisor, called the Task Manager in the console, records
who must act on each task, and acts when its rules allow. Stopped work always has an owner.

### What stops a task from starting

`scheduler/admission.py` checks every `MH_ADMISSION_SECONDS` (3) and saves why each task waits.

- **Kill switch:** `stop` and `drain` block new tasks.
- **Global limit:** `max_parallel` (10 as shipped) limits running users' tasks, but smoke tasks are exempt. A task
  waiting for it has the hold `system_parallel`, a name older than the system slots.
- **System slots:** a sysadmin goal's task (`audience` sysadmin) runs only in the task policy's `system_parallel`
  slots (2 as shipped, 0 turns them off), and every other task only in the `max_parallel` slots. A user's task never takes a
  system slot, and a sysadmin goal's task never takes a user's slot. A sysadmin goal's task waiting for a system slot
  has the hold `system_lane`. Users take turns for a free slot:
  the next task is the first waiting task of the user with the fewest tasks running or already picked
  (`admission.fair_order`), so one user's queue of twenty does not delay another's one. Both lanes share the path
  locks. A task whose goal cannot be read waits (`goal_unread`), and a running one counts against both lanes. No
  task but smoke starts while both lanes' slots together are in use.
- **The VM's ceiling:** `MH_MAX_SANDBOXES`, which the VM works out at each boot from its own memory
  (`capacity.py`). It keeps 16 GB for the services. Each run takes its sandbox, at the largest profile's memory cap,
  and its own Postgres, and one run more is left for a deploy's smoke task. So the machine type is the one setting
  a resize changes (VM replacement, below). A save refuses a `max_parallel` that, with `system_parallel` (2 when the policy names none), is above
  the ceiling. A policy the VM outgrew runs at the room the VM has beside `system_parallel`. The scheduler lists it
  in what needs the operator, and sends its settings report again when it fits, so the need goes without a restart.
- **Goal:** it must be active, except for a planning goal's planning task. It can have its own `max_parallel`.
- **Budget:** goal spending plus reserved budget must be below any blocking line.
- **Dependencies:** a task stays `blocked` until they close.
- **Paths:** a task waits while another task in any goal holds the same path, or one above or below it. A task
  holds its paths from its start until its pull request merges or closes: while it writes its change, and while its
  pull request is open (`admission.has_open_pull_request`), in its review loop, `ready`, `review_unresolved`, or
  back in the queue to merge or for its review. A task started over holds no pull request until its run records
  its new one: the run closes the old one first, and the new `pr_url` ends the task's `restart`. Two open changes
  to the same files conflict when the second merges. A task going back to its own open pull request waits only
  for a task writing, so two open pull requests never wait for each other. A canceled or failed task holds no
  paths, even with its pull request left open. The hold (`repo_area`) names each holder with its goal, and
  `detail` lists the holders, their goals and their open pull requests. Tasks with no paths, or only resuming a
  merge, skip this check.
- **Start failure:** the scheduler frees the task's locks and tries again.
- **Outside system** (hold kind `outside`): while a system a run needs is down, no task starts. `outside.RUN_NEEDS`
  lists them: Temporal, the database, GitHub's API, pull requests and Git, the model gateway and provider, and the
  machine that runs tasks. The hold's reason is the system's sentence, and `detail.system` its id. A start that fails
  because Temporal did not answer is this hold too. GitHub Actions being down holds no start: a run needs it only at
  its end.

Unrenewed path locks expire after 6 hours. A lock per repo stops two schedulers taking the same path.

### Kill switch

Among the console's users, only an admin can change it. Operator keys can too. `stop` blocks new tasks and cancels
running ones. `drain` only blocks new ones. `off` ends both. `stop` marks each task it cancels (`stopped_by_switch`),
unless someone had already asked to cancel it. Saving these marks delays the stop by at most 5 seconds. Failed saves
are retried.

Only a person can restart a marked coding task, unless another goal takes its issue. To restart planning the switch
stopped, use Plan again.

### Who acts on a task

The supervisor runs every `MH_SUPERVISOR_SECONDS` (60; 0 turns it off). `rules.decide` gives each task not `closed`
one owner:

- `workflow`: it's running.
- `scheduler`: it's waiting to start.
- `planner`: a sweep (a regular goal check) or issue split handles it, or it's finished or set aside.
- `supervisor`: it acts or watches.
- `operator`: a person must act, and the saved reason says how.
- `outside`: it waits on a system outside Muxxy that is down. The situation is `waits_on_outside`, the standing's
  `system` and `outside` name the system, and the reason is its one sentence (`outside.says`).

**Causes.** A workflow records why a task failed as a fact beside the reason, where the failure happens. The fact is the
type of the error an activity raised, or the reason the run ended, as `cause` in the task's `reason_facts`. Where the
workflow decided the stop itself, the cause is its `reason_kind`. `supervisor/failures.py` `CAUSES` says what each cause
comes to: a retry outside the task's tries, a retry within them, a wait for a named outside system, an ask for a
permission, or a stop of the task's own. It also names the diagnosis `supervisor/explain.py` writes, and what lifts
the cause ([What is tried, in order](#what-is-tried-in-order)). `failures.of` reads
a task by its cause. `failures.from_words` reads a record with no cause in the table by its words: one from before
causes, one the earlier code writes during a deploy, or a code host's error, whose words say whether the host refused or
was down. Only such a record goes to a model, once (`supervisor/diagnose.py`).

Every kind a run ends with is in one of three places in `supervisor/failures.py`. A stop that means the same for every
record is a row of `CAUSES`. A stop that says where a run stopped, while the real cause differs from record to record,
is in `RECORDS_CAUSE` and records that cause as its `cause` fact: a fix or review run that did not finish or gave no
verdict records how its last run stopped: its end reason, its error's type, `spend_limit_used` when it got no grant,
or `goal_budget_ended` when its goal had no budget left and the hold for more ended. A review or security review run
is not the task's own work. An end that would speak of the work, such as a turn or time limit, a full disk or a reply
cut off, and a run that finished with no verdict, record the reviewer's own cause instead (`failures.reviewer_cause`:
`reviewer_limit`, `reviewer_disk_limit`, `reviewer_cut_off`, `reviewer_no_verdict`). Muxxy reviews again for each,
and never splits the issue or asks for it to be edited. A fix after a merge that did not merge records the cause its own review loop ended on, unless a check stopped
there. An ending that is no stop (parked as ready, closed or canceled) is in `NOT_STOPS`. A conflict its fix runs did
not resolve records `clean_conflict_no_round` when it kept a clean review from merging. `tests/supervisor/test_every_ending.py`
reads the run workflow and fails a kind in none of the three places or in two.

**Holds.** The sweep records what holds an issue as `held_kind` on its link, beside the reason it writes for people:
`failures.HOLDS` names each kind. A split records `split`, and a plan that splits an issue records `by_plan`.
`failures.hold_of` reads a link by its kind. For a link held before this column existed, `failures.from_words` reads
its reason's words. A task's own `reason_kind` says, in the same way, that no model could review its pull
request, that its merge was held for an operator, or that the default branch already had its work.

**Outside systems.** `outside.py` is the one registry: `github_actions`, `github_api`, `github_pulls`, `github_git`,
`github_webhooks`, `tracker_github_issues`, `tracker_jira`, `model_provider`, `model_gateway`, `sandbox_host`, and
Muxxy's own `temporal`, `database` and `event_service`. `classify` reads an exception or a recorded reason to the
system it names. It reads the exception's type and facts first (`retryable`, an HTTP status), then a mark the
recording code left (`outside.mark`), then the words. A refusal for good, such as a 404, names no system. So does a
run's `model_error` when the gateway refused every call it names with a 4xx other than 408 or 429: the request was the
task's own.

- **Down.** GitHub's parts are read from its status page once a minute (`github_status.py`). Every other system is
  observed: each HTTP call that gives up after its retries counts against its host's system, as do the Temporal and
  sandbox failures the code reports. A run's model calls happen in its sandbox, so `record_attempt` reports them
  (`task_activities.observe_models`): a run that ended `model_error` counts against the system its error names, the
  model gateway or the model provider, and a run whose model answered counts as both answering. `MH_OUTSIDE_GIVE_UPS`
  (3) give-ups within `MH_OUTSIDE_WINDOW_SECONDS` (300) with no success between put it down. The first success brings
  it back. A down system nothing has tried for a whole window is tried by one task. Services share what they see as
  `outside_observed` events. Unknown or unreadable counts as up. A bad value for either setting falls back to its
  default (`fallback.py`).
- **Waiting.** A failed or unresolved task whose reason names a down system waits on it. So does a merge waiting on
  checks while Actions is down, one the code host will not describe while GitHub is down, and any task whose
  workflow Temporal cannot be asked about. The supervisor starts no retry, stronger model, fix round, start-over or
  review while a system a run needs is down.
- **Clocks.** The wait counts toward no limit: not the three send-backs, the day after which a failure or a stale
  wait goes to a person, or the wait for missing checks. Each starts when the system is back.
- **Recovery.** `retry_after_outside` sends the task back once, uncounted, and it goes on from the work its last
  run kept. Later failures follow the usual rules.
- **Ours.** Temporal, the database and the event service are Muxxy's own. A person is told the same thing, and the
  sysadmin still gets the problem.

**What only a person can give.** `failures.permission` reads these from the failure. Each goes to the person at
every level, is never set aside and is never tried on a stronger model:

| Situation | What is missing | Move |
|---|---|---|
| `needs_github_connection` | GitHub refused the connection the goal works through | `reconnect_github` |
| `needs_model_key` | the goal's owner has no model key | `add_model_key` |
| `needs_github_app` | the GitHub App is not installed on the repository, or lacks access | `install_app` |

A goal is **swept** while `active` or `budget_exhausted`. There, a blocked task goes to an operator if its dependency
needs one, is set aside or is in no goal. It also goes to one if it depends on its own issue. [How Muxxy
decides](#how-muxxy-decides) says when work is set aside instead.

If the code host doesn't answer, the supervisor never assumes a pull request merged or closed.

**A pull request that ended outside Muxxy.** The supervisor reads the pull request of every task that holds one
(`admission.has_open_pull_request`, the rule that holds its paths), and of a canceled task. The sweep ends a parked
task in a swept goal, and `end_at_pull_request` ends it otherwise. The supervisor ends a queued, running or
taken-over task in every goal when its pull request merged or closed while the task held it
(`pulls.ended_while_held`):

- A merge counts at any time. A close counts only after the task last changed status. Its run saw an earlier close
  and starts fresh from it, as after an operator's Retry of a task whose pull request a person closed.
- The end must be `pulls.SETTLES` (5 minutes) old. A merge must not be Muxxy's own. Muxxy's run records its merge
  as `pull_request_merged` with source `run`, and goes on to the merge commit's checks.
- A restart of the checks closes the pull request for a moment. So before the supervisor ends a queued or running
  task, it reads the pull request again and acts only on what that read shows.
- `end_at_pull_request` ends a queued task the scheduler hasn't started at once, as the sweep ends a task
  (`pulls.end_of`): `closed` when it merged, `canceled` when it closed without merging. The sweep reads that reason
  and leaves such a task alone.
- `stop_at_pull_request` cancels a running or taken-over task's workflow, with a reason that names the end. The run
  ends the task as `end_of` says, and the remedy records the end as the sweep does.
- The supervisor leaves a task started over alone until its run records its new pull request: its run closes
  the old one itself. From then on the supervisor reads the new one, as for any running task.

**Required checks that never started** (`checks_missing`), as when a GitHub Actions outage leaves only a
third-party app's check:

- `waits_on_outside`, system `github_actions`: GitHub's status page says Actions is down. The task waits and
  nobody is asked. A page that cannot be read counts as up.
- `checks_missing_waiting`: Actions is up. The supervisor waits `MH_CHECKS_MISSING_SECONDS` (600) for the checks to
  start. The wait starts again after an outage or a restart.
- `checks_missing`: still missing after that. `restart_checks` closes and reopens the pull request, once per head
  commit. A restart the run's wait or a person made at that head counts (`checks_again.restarted_at`).
- `checks_missing_restarted`: still missing after the restart and another wait. The ask names the missing checks and
  offers Restart checks. A goal that asks nobody sets the task aside.

**A review loop that ended on a check that stopped** (`failures.CHECK_CAUSES`), where no failure was the work's:

- `checks_stopped_outside` waits for `github_actions`. Once Actions is back, `retry_after_outside_review` sends the
  task back to its review.
- The rules decide `check_stopped` and `check_limit_unknown` from the cause, before any rule about a review's
  findings: a conflict, `fix_again` or a start-over. Muxxy asks a person at every level and sends no model. The
  decision's situation and kind are the cause, and its ask is the cause's next step in `said.py`, so the run's record
  and the decision say one sentence. Each says what stopped, and offers Retry, which starts the checks again and goes
  on to the review, then the pull request and Cancel. `failures.check_stop` says which of these causes stopped a task,
  for the needs list, the plan board, the issue's tracker and the Task Manager.
- `check_limit_low` is the repo's limit, so nobody is asked about the task, at any level (`rules._limit_low`). The
  planner holds it, and its wait says what it waits for: the repo's limit (`check_limit_low`), or the open issue that
  raises it (`check_limit_raising`). The task's card still offers Retry (`explain._check_stop`). Once the default branch has workflow commits the pull request does not stand on
  and its checks have not run with, `check_limit_raised` sends it back with `review`, once for those commits: the
  ledger keeps them as the send-back's finding, and the send-back is none of the task's tries. The Task Manager asks
  `checks_again.workflows_behind` only when the default branch's newest commit or the pull request's head moved
  since its last answer for the task, and reads the branch's workflow commits once a pass for all its tasks. With no
  review standing at the head, the loop brings the base in, and the check runs at the new head. With one standing,
  the wait restarts the check at the same head (Restarting the checks). A check that stops again at a limit still too
  low waits again. So does one the wait did not restart: the Restart a pull request's checks setting is off, a
  reopen starts none of its stopped checks, or the code host did not answer. It then waits at that head, sent back
  once for those commits already, until a new commit on its branch, such as the base brought in, and a person's
  Retry run its checks again: a Retry at the same head, while the review stands, starts the old run again. A goal on
  Chill is asked before the send-back, as before every move the Task Manager makes.

**A review loop that stopped on any other cause.** `failures.review_stop` says why a task's review loop stopped, and
`failures.findings_left` whether a review's findings still stand. They stand only for a cause a fix round for findings
records (`failures.FINDINGS`: its fix rounds were used, a security finding had no round left, a fix changed nothing),
for a fix run that ran out of room, filled its disk or had its reply cut off (`WORK_ENDS`), and for a record whose
cause the table lacks, read as every record was before causes. The Task Manager (`rules._parked`), the needs list
(`actions.after_failure`), the issue's tracker (`tracker_progress`) and the plan board (`board.says`) read these two
functions. Only a loop with findings standing is said to have findings, or is offered more fix rounds, a start-over for
them or Merge as it is. The Task Manager decides in this order:

- A problem outside the task, or a review run that gave no verdict for a reason of its own: the task goes back to
  review with the retry waits (`review_stopped`, `review_no_verdict_again`), whatever step it stopped at and however
  long ago. A stop read by its words, and one whose review passed at the pull request's current commit, go back only
  within a day, as before.
- A check that stopped: as above.
- A review that passed at the pull request's current commit (`review_clean_conflict`): Merge is the step most likely
  to finish it, whatever stopped the loop after, and a start-over or a split would drop work that passed. While the
  task has tries, the Task Manager merges it or sends it back to review, except for a cause only a person lifts: a
  conflict's fix run or a merge's security review would need a model the task cannot pay for. Otherwise a person is
  asked for the merge, and the ask says what stopped the loop. A person's Merge starts a new count of what the task
  spends.
- A cause only a person lifts (`failures.PERSON_LIFTS`: the task's spend limit or its goal's budget was used, or a
  setting is wrong): a person is asked, and Muxxy starts no run at any level. A new run would stop the same way.
- A conflict: a fix run resolves it, whatever the code host says now when the fix runs did not resolve it before
  (`conflict_unresolved`).
- Findings standing: more fix rounds on a stronger model, then a start-over, then a person.
- Checks that still fail after a fix that changed nothing (`checks_still_fail`): more fix rounds on a stronger model
  once (`checks_still_fail_fix_again`), then a person, asked in `checks_still_fail_ask`. The ask names the checks,
  says the fix changed nothing and says the fix run's answer is in the pull request's description. Its moves are a
  stronger model while one has not tried, then the pull request, Retry and Merge as it is. Nothing starts the task
  over at any level (`failures.KEEPS_WORK`). At Assertive and YOLO it is then set aside. Muxxy presses no Retry of
  its own: its send-back runs no check again, so the cause holds (`moves.holds`).
- Anything else, and a problem outside the task with no tries left: a person, asked in `review_ended_by_cause`.

That ask says the cause in the words the task's card shows, and offers first the move that lifts it: Retry when a new
review can pass, then Start over and Cancel. At Assertive it is set aside. At YOLO Muxxy takes Retry itself while the
task has tries and its cause does not hold. A review that never ran, because the task's spend limit or the goal's
budget was used, says it did not run and why. One that ran says it gave no verdict. The board labels the issue
"Review stopped", and the tracker posts the cause's sentence once.

The task's standing says when the Task Manager found its review passed, in the ask, its own step or the ask set aside
(`standing.review_passed`, read by `failures.review_passed`). Every reader then asks for the merge: the needs list
offers Merge, the board labels the issue "Review passed", and the task's card and the tracker say what stopped the
loop and that the review passed. The standing also serves `review_conflicts`: whether the Task Manager found the
pull request conflicting with its base. The card speaks of a conflict only then (`explain.CLEAN_CONFLICT`, else
`CLEAN_UNMERGED`).

**A failed task.** `rules._failed` decides a failed task from its recorded cause first, as `rules._parked` decides a
stopped review loop. What only a person gives, a change its run needs and an outside system that is back come
before it, as above. Then `failures.stronger_serves` says whether a stronger model may serve the cause, and the
Task Manager decides in this order:

- `check_limit_low`: the planner holds it (`rules._limit_low`), as for a review loop.
- A cause that is not the work's and is no wait: the `failed` ask at once (`_failed_ask`), with the move that lifts
  it first. At Assertive Muxxy sets it aside. At YOLO Muxxy presses no person's step.
- A wait for an outside system: the task waits while that system is down, and Muxxy retries it once it is back, with
  no stronger model.
- The work's own causes, and a record whose cause the table lacks: a stronger model once, then the planner's split
  for a task too large for one run, then a person.

Every operator's situation offers a move, a button that does the whole step, unless the task's page holds the control
(`rules.ON_THE_PAGE`). No ask tells a person to open something.

The Restart checks move is `POST /v1/tasks/{id}/restart-checks` (`planner/restart_checks_api.py`). The planner
closes and reopens the pull request and writes its ledger row through `checks_again.restart`, the function the run's
wait uses, then records `pull_request_checks_restarted`. The edge sends this one task path to the planner, which holds the code host's access. It
answers 409 when the task has no open pull request, and while GitHub Actions is down.

**Only a person decides:**

- raising a goal's budget, resuming or canceling a goal, or approving its plan, except when YOLO approves it
- a review they took over, or a review hold
- a workflow-file change held for approval, or an approval or exception the code host requires once every required
  check has passed. A required check that never started is never a person's: see below.
- a pull request no model could review, at every level
- unless set aside, a merge refused at its current commit or held for files with authority. For those files, if the
  goal merges by itself, the supervisor first requests a merge once per commit, with a security review.
- merging with unfixed findings, or when the goal doesn't merge by itself. The ask reads how the pull request
  stands now: a conflict asks for Resolve and merge, and failed checks say so beside Merge.
- a canceled task's open pull request. If its goal was canceled too, no one is asked.

### Limits on tries

Counted send-backs share three tries (`drives`). The task policy's `remedies` setting gives some remedies 0 to 3
tries. The default is 1, and 0 turns one off.

- **Recovery** needs three minutes with no workflow. After three recoveries, the next fails the task. This count
  never resets. A task asked to cancel, or stopped by the kill switch, is canceled instead.
- **System failures:** retries wait 5 minutes, 30 minutes, then 2 hours. They start within a day of the failure.
  Worker restarts have their own five tries (`restart_retries`).
- **Clean merges** don't use `drives`. Each commit gets one request, or up to five if each refusal is only for a
  running required check.
- **Resets:** an operator's send-back, remaking a task from its issue (`renew`) or `start_over` resets `drives` and
  `restart_retries`. Spending starts again at zero for an operator's send-back or start-over and for `renew`. Every
  supervisor send-back, its `start_over` included, and every recovery carry recorded spending.
- **Failed actions** wait one minute, doubling up to an hour. The Task API refuses actions that no longer apply.
- **Ask first:** in an `ask` goal, the supervisor asks before any merge, review, retry, fix or start-over. It doesn't
  ask about a merge already requested.
- **Time:** a workflow has 72 hours, including waits for people.

**Budget holds:** `max_task_usd` is a hard cap. A raise must fit any goal budget, and can at most double the task's
whole limit. At Assertive and YOLO, a goal's budget replaces the doubling cap and the policy's try count. A policy try
count of 0 still turns raises off. No remedy raises a goal's budget.

For a swept goal, the supervisor ends a hold that needs more than `max_task_usd`, unless the goal is `ask`. At
Assertive and YOLO, it also ends a hold for a task's own limit that it can't raise.

### Every wait ends

A wait of the Task Manager's (`action` `wait`) that nothing ends would be a stop with no owner. So each one ends:

- **It goes stale.** A wait that no outside system ends is in `rules.GOES_STALE`: `merge_waiting`, for a pull
  request's checks or mergeability, `merge_waits_for_base`, for checks that fail on the base too, and
  `waits_for_work`, for a change a run needs. After `loop.WAIT_LONGEST` (24
  hours) in that situation, the pass sets `Facts.stale` and `rules._went_stale` turns the wait into its stop
  (`merge_wait_stale`, `waits_for_work_stale`). The stop asks a person, names what the task waited for and offers
  buttons. At Assertive and YOLO, Muxxy sets it aside. It stays that stop while the facts are the same. This is the
  one rule for every such wait.
- **It ends by itself.** `rules.ENDS_ITSELF` names the rest and what ends each: `retry_waiting`, at its retry time
  (`RETRY_WAITS`); `checks_missing_waiting`, after `MH_CHECKS_MISSING_SECONDS`, when the Task Manager restarts the
  checks once and then asks a person; and `failure_unread`, when the model that reads failures answers, while the
  task waits on the model gateway if it is down. A wait on an outside system (owner `outside`) ends when that system is back.

`tests/test_principles.py` fails a wait of the Task Manager's that is in neither list, and a wait in `GOES_STALE`
that is still a wait once stale.

**A change a run needs.** A run that ends `needs_work` names the change, and the task fails with it in its facts
(`change`). The change may come from any task, another goal or a person, and since tasks wait on other paths the
paths it touches say nothing. So the test is whether the default branch moved:

- The pass reads the commit the task's last run started from (the `base` of its last `run_guidance` event,
  `loop.run_base`). It compares it with the default branch's newest commit (`CodeHost.base_head`, read once per repo
  every `loop.BASE_SECONDS`, 300).
- While they match, the task waits (`waits_for_work`). Its sentence names the change in the run's own words, and
  says Muxxy runs it again once the default branch changes.
- Once they differ, the Task Manager runs it again (`waits_for_work_rerun`, the `retry` remedy). The rerun is one of
  the task's drives, so the three-send-back cap stops it. It starts from the new base: a `needs_work` failure never
  goes on from kept work (`failures.goes_on`). With the task policy's `remedies.retry` at 0 there is no rerun, and
  the wait goes stale.
- With no drives left, the Task Manager asks a person at once. With the default branch unmoved, or either commit
  unknown, the wait goes stale after `WAIT_LONGEST` and it asks a person then (`waits_for_work_stale`). The ask's buttons are
  Retry, Edit the issue and Cancel, and the task's card says the same step. A move of the default branch still
  starts the rerun after that.

### Remedies

`supervisor/rules.py` has the conditions, and `ledger.py` records every try except `wait`.

| Remedy | Action | Limit |
|---|---|---|
| `recover` | Requeue a task with no workflow, going on from its kept work | 3 |
| `end_at_pull_request` | End a task whose pull request ended, unless its goal is swept, and a queued task whose pull request ended outside Muxxy | None |
| `stop_at_pull_request` | Stop the run of a task whose pull request merged or closed outside Muxxy, in every goal | None |
| `cancel_for_goal` | Cancel an ended goal's unstarted tasks, or a canceled goal's running ones | None |
| `wait` | Wait for checks, mergeability, a retry or a change a run needs | 1 day, or its own clock ([Every wait ends](#every-wait-ends)) |
| `merge` | Make an allowed merge, fixing conflicts first | `drives`; `clean` doesn't use one |
| `review` | Review again | `drives` |
| `retry` | Retry a system failure, going on from its kept work | `drives` or `restart_retries` |
| `retry_stronger`, `fix_again` | Retry a failure that is the work's, or fix findings or checks that still fail, with runs routed to the complex tier | Policy and `drives` |
| `start_over` | After a swept goal's unresolved review or conflict, close the pull request, delete its branch and restart | Policy, per task |
| `raise_limit`, `end_hold` | Raise a limit, or end a hold | Budget holds |
| `auto_split` | Split an issue that's too large | Policy, per issue; failures count |
| `rerun_checks` | Run a failed check again. A pull request's runs once per task, and again after a person retries it. The base's runs on its newest commit only, so old code isn't deployed | Once per task; on the base, policy, by run attempts. 0 turns it and `start_checks` off |
| `start_checks` | Start a stopped check again | Once per commit; `rerun_checks` at 0 turns it off |
| `restart_checks` | Close and reopen a pull request whose required checks never started, or whose base has a workflow change its branch lacks | Policy, per head commit |

**Stuck tasks.** The Task Manager logs a stuck task once (`supervisor/stops.py`): one it sets aside, or one it
hands to a person in a stuck situation. The line's template holds the situation it stopped in. A stop is the task's
own state, so the line is INFO with no problem mark, and System health never lists it. The next planning run for a
repo gets that repo's stops of the last two weeks, as data between random markers (`planner/stuck_causes.py`).

**A task that loosens a guard.** The planning run asks about a task that removes or loosens a check, a limit or a
review: a gap that starts `Loosens a guard:` (`plans.GUARD_GAP`). While one is open the plan offers no approval at
any autonomy, YOLO too, the approve route refuses it, and Needs you shows Answer the plan's question. Fine as
planned is do it as asked; a choice plans again with that answer, and the replan route records it as that person's
dismissal of the question. Both are on the plan's record. The question is checked before the planner's fix and the
plan review, and `plans.save` carries an open one into each new version, so no fix or revision answers it.

**What a budget hold names.** A budget hold's reason names what the next run is for, such as "a fix for what the
security review found (fix run 3)". A running task that holds shows what it waits for and who acts
(`src/meta_harness/shown.py`, served as `shown`): Muxxy is raising its budget, Waits for more budget, You can dismiss findings, A
person is reviewing, or Waits for a person's approval. Whether it is yours comes from Needs you.

**The budget hold while a raise is coming.** One rule, `raise_limit.will_raise`, says whether `raise_limit` will raise a
held task's limit. The remedy and the Task Manager's rules use it, so they cannot disagree. It is true when the hold is
for the task's own limit, the task policy gives `raise_limit` tries, the raise is within its bounds, a try is left at
every level, the task is not stopping and its goal is not canceled. A raise goes to twice the task's limit, or to
what the goal's budget and `max_task_usd` leave room for, and never under what the next run needs. The Task API serves
`for_page` as `budget_request.manager`. While `raising` is true, the console's budget hold hides its raise buttons and
the field, and says the Task Manager is raising the limit. Pause, Cancel and End the task still show. If the hold is
older than 2 minutes with no raise, `raising` is false and the buttons come back with the reason. Before the remedy
raises, it reads the task again and does nothing if the owner answered or the Task API refuses with 409, so a raise the
owner presses as the remedy runs raises the limit once.

**A failed task while a retry is coming.** One rule, `rules.retry_coming`, says whether the Task Manager is about to
retry a failed task: the `retry` remedy is on, the task has tries left, its wait has passed and it failed on the
system's side within 24 hours. The Task API serves the result as `retry` (`coming`, `says`, `until`, `reason`). The
console does not work the rule out from the task's fields. While `coming` is true, the task's actions
(`console/src/features/tasks/TaskActions.tsx`) hide Retry and show `says`, "The Task Manager is retrying this task."
After `until`, 2 minutes after the retry came due, `coming` is false and Retry comes back with `reason`. The console
also hides the line once `until` has passed in the browser. With the remedy off, Retry always shows. Pause, Cancel and
the steps only the owner can take always show.

## REST API

People, the [console](#console) and Muxxy's services use one REST API. The edge checks a user's session and role, then
forwards the request with its service key. The receiving service checks the key and limits what the user can see.

- **Keys:** every service path except `/health` needs a bearer key. Settings hold `label:key` pairs, and a bad entry
  stops the service.
  - `MH_SERVICE_KEYS`: all four services. Full access, unless the request is for a user.
  - `MH_OPERATOR_KEYS`: planner and scheduler. Every user's data.
  - `MH_TASK_API_KEYS`: task service. Only the caller's own tasks.
- **Users:** the edge sets `X-MH-Actor` and `X-MH-Role`, and ignores the browser's values. A service calling the task
  or event service for a user must send `X-MH-For`. A request with a role is the edge's, for its actor. One with no
  role is for its `X-MH-For` user. With neither, a service acting under its own name (`owners.SERVICE_ACTORS`, such
  as `supervisor`) reads every user's rows, and any other actor is held to their own goals. The
  service sends `X-MH-For-Admin` only if it knows the user is an admin. Use `owners.py` to build both headers. The
  task service refuses a retry, start-over or merge from a service under its own name: those are a person's, and a
  service has `/drive`. The
  planner reads `X-MH-Role` with `X-MH-Actor` on every edge request, so an admin's Needs you lists the services'
  defaulted settings, and says so when it cannot read them.
- **What users see:** only their own goals, those goals' tasks and data, and events that name them as owner. Another
  user's goal returns 404. Through the task and event services, admins also see tasks and events that belong to no
  goal or user. A sysadmin goal (`audience` `sysadmin`) is seen only by an admin, the sysadmin: `may_see`,
  `goal_clause` and `event_clause` in `owners.py` say so, and every list follows from them.
- **Duplicates:** `(caller, external_ref)` is unique, so submitting a task again doesn't create another. If a service
  resubmits a canceled or failed task, the task is renewed. A coding task the kill switch stopped is never renewed for
  the same goal.
- **Spending:** a renewal or an operator's retry, merge or start-over counts the task's spend from zero. The Task
  Manager's actions keep it, its start-over included. Draft, title and enrich routes can spend before a goal
  is saved. A `max_usd` above the task ceiling returns 422.
- **Task API callers** can use only registered or allowed local repos, and can't set `goal_id`.
- **Errors:** after a 502, a change may have been made. [Retrying failures](#retrying-failures) says what to repeat.

Each source file lists its routes. A new path prefix also needs an entry in `ROUTES` (`edge/app.py`).

| Service | Source | Who may call it |
|---|---|---|
| Task service | `tasks/service.py` | Services, Task API callers and users. Users can't submit tasks |
| Planner | `planner/service.py` and the modules it registers | Services, operator keys and users. Admin routes refuse users who aren't admins |
| Configuration, in the planner | `config/api.py` | Admins and operator keys. Users may read only the lists of models, images and classifiers |
| Costs, in the planner | `costs/api.py` | Users see their own model costs. Admins see everything |
| Scheduler | `scheduler/service.py` | Users may read the kill switch. Admins and operator keys may change it |
| Event service | `events/service.py` | Services may append. Users may only read |
| Edge | `edge/app.py` | Users, or admins for admin paths. Sign-in needs no session |

## Data model

Muxxy keeps its state in one [Postgres](#postgres) database. Each package has a schema of the same name. All
services use one database user, so the database doesn't enforce ownership.

| Schema | Data |
|---|---|
| `planner` | Goals, issues, plans, reports, users, settings, key IDs and GitHub connections |
| `tasks` | Tasks, messages and approvals |
| `scheduler`, `supervisor` | Locks, the kill switch and holds; task responsibility and remedies |
| `run_service` | Runs, routing, reserved budget and base checks |
| `config`, `costs`, `events` | Configuration versions; daily costs; events and their schemas |

**Rule for new code:** only the owner writes its tables. Other code uses the owner's API, events or module. Don't add
direct writes to another package's tables, or joins between schemas. Existing exceptions:

- `owners.py` and the event store read goals or tasks to limit access. `acting.py` also reads both, reads GitHub
  connections or marks them broken, and writes `planner.goal.acts_as`. `overrides.py` reads user settings.
- The run service reads and writes `tasks.security_review`. It uses owner modules for workflow approvals and rerun
  remedies.
- The task service reads `supervisor.standing` and `scheduler.task_hold`. The scheduler reads
  `run_service.goal_grant`.
- The supervisor reads the scheduler's locks, and planner data through its store.
- The planner uses owner modules for supervisor records, `auto_split` remedies, enrichment costs and base repairs.
  `planner/sysadmin.py` reads other schemas directly. `trackers/own.py` stores Muxxy's tracker in the `planner`
  schema.
- Services read configuration through its store, which can save a first version.

Migrations describe the columns: `src/meta_harness/<package>/migrations/NNNN_<what>.sql`.

**Connections and row rules.** Every connection comes from `db.session(work)` or a service's `db.pool` (`db.py`).
Each says who is asking in two session settings, `muxxy.for_user` and `muxxy.admin`, and works as the role
`muxxy_app`. The tables' owner is a superuser in production, and Postgres applies no row rule to one. `mh migrate`
works as the owner (`db.as_owner`). After each run it makes the role, grants it every schema's tables and sets the
row rules (`row_rules.py`). The rules mirror `owners.py`: a user reads their own goals, and an admin also reads the
sysadmin goals. A table that names a goal or a task shows the rows of the goals and tasks its reader may see. A
table whose rows belong to one person (`BY_OWNER`), such as what Muxxy understood in their conversations, shows
each person only their own, an admin included. Work that names nobody reads every row. An admin page that counts every user's work, such as the sysadmin's counts,
System health or an admin's costs, reads as `Work.for_deployment`. The rules hold reads only, because a rule on
writes would refuse an insert that reads back a row its writer may not read. A write that returns its row is
held to the read rule, so a line of what Muxxy understood is written only under its own person. Events have no rule: their store holds
them to `owners.event_clause`. `tests/test_db_session.py` fails code that opens a connection another way, and checks
the rules.

## Observability

Events and logs show what Muxxy did, its spending and what failed. The [event service](#event-service) stores events.
Muxxy retries temporary failures before it reports them.

### Retrying failures

Build every HTTP client with `retrying.transport()` or `retrying.async_transport()` (`src/meta_harness/retrying.py`).
`tests/test_retrying.py` checks this. Never report a temporary failure after one try.

- **Always safe to repeat:** a request that never arrived, a 429, a 503, or a 403 that says when to try again.
- **Possibly done already:** a read timeout, lost reply, 408, 425, 500, 502 or 504. Repeat only GET, HEAD, OPTIONS,
  PUT, DELETE or a POST marked `safe`. A safe POST only reads, or has its own ID.
- **Limits:** the default is five tries in 45 seconds. `retrying.py` has the other policies.
- **Logs:** a retry logs a warning, and a final failure logs an error. Never log a query string.
- **Outages:** each final failure, and each answer after one, is counted for the outside system its host belongs to
  (`outside.observe_url`). [Who acts on a task](#who-acts-on-a-task) says when that makes the system down.
- **WebSockets:** `Remote.socket` (`src/meta_harness/remote.py`) opens one to another system, and no other module
  imports a WebSocket client. Its handshake is a GET through the same retry transport, so it is signed, retried,
  logged and counted as any call. An open socket is never retried. A lost one raises `Unreachable`, and one the
  system closes with any code but 1000 raises `Refused` with that code.

### Events

Use `events/client.py`. Only the event service imports `events/store.py`.

- **Schemas:** register every event type in `events/types.py` before you use it. Never change a merged schema. Add a
  new `schema_version`, and keep the old one for stored events. Put both in `tests/events/registered_schemas.json`. CI
  refuses changed or missing schemas, and the service won't start if a registered one changed. The service refuses a
  whole batch if one event is invalid. Never retry that batch.
- **Duplicates:** an `event_id` is stored once. Use `stable_event_id` if the same fact can be recorded twice.
- **Required events:** `append` raises an error if an event isn't stored. `run_prompt` must be stored before
  `run_harness` starts. `attempt_finished` must be stored before its reserved budget is released, because goal spend
  is counted from it.
- **Other events:** `emit` queues them in memory, so they can be lost.
- **Reading:** `tail` can miss an event if it has read more than 1,000 positions past it when the event commits. It
  can repeat events after a reconnect. Use `event_id` to remove duplicates, and `events/pages.py` for totals.
- **Audit:** the service that receives an action records who took it. For an operator's decision, that's the operator.

### Errors and costs

- **Errors:** every error says what to do. `problems.py` reports the same error, or the same warning that isn't a
  retry, at most once an hour. Admins see any settings using fallbacks in `GET /v1/needs`, and the problems on the
  Health page.
- **Error kinds** (`errors.py`): every error class derives from a kind, by who can fix it. `YoursToFix` (the person
  changes the request) answers 422, or 404 for `NotThere` and 409 for `NotNow`, and is never retried. `YoursToFix` marks
  a `person` problem, which is never sent. `SettingError` (an admin or the user fixes a setting) answers 409, is never
  retried and marks a `setup` problem. `OutsideError` (another system failed) answers 502 and marks an `outside`
  problem. `Fault` (Muxxy is wrong) answers 500 and marks a defect. `errors.answer` turns one into the API's answer, and `run_service/errors_interceptor.py` turns
  one into an activity's `ApplicationError`, keeping the type string recorded histories know. A setting error a
  handler wrapped as an outage or a fault (`raise ... from err`) still decides (`errors.deciding`): the API, the
  activity and System health read the setting, never "try again". `tests/test_errors.py` fails a class outside the
  family.
- **A failed activity:** `run_service/errors_interceptor.py` logs each failed attempt once. The line names the
  activity, the workflow id (the task id for RunTask), the try against the retry policy's limit, and the error. An
  attempt Temporal will try again is a warning that says it "will retry", so it is not reported. A final or
  non-retryable failure is an error that takes the mark of its error, else `work`. A family error's line gives no
  mark of its own, so its kind decides, and a person's refusal is never reported. A cancelled activity logs no
  failure. The SDK's own line for the same failure (`temporalio.activity`, "Completing activity as failed") names
  no activity, task or cause, so `problems.SAID_AGAIN` stops `problems.py` from reporting it.
- **System health** (`health/`): version 2 of `service_problem` also says where the
  problem was logged, what its log call says it means (`extra={"problem": "setup"}`) and the tasks and goals it named.
  Version 5 lets that mark say `outside`.
  Version 3's signature (24 hex digits) includes the file the log call is in, with the older logger-and-template
  signature (16) as `template_signature`. A row keyed by an older one moves whole to its new signature before each
  ingest (`store.resign`), merging with a row already there; a version 2 event is kept under the signature version
  3 sends for it; a row another file makes for the same template takes the moved row's lasting choices; a call
  naming an older signature acts on the row moved from it (`store.current`). Rolling back past this change files
  duplicates, since the older code keys rows and finds issues by the template signature again: fix forward.
  Each planner pass reads new events once into `planner.health_problem` and `health_sighting`, kept a week, and works
  out each problem's kind (outage, setup, work, defect, deploy) and a defect's priority (`health/rules.py`).
  A problem seen only while a deploy restarted the services is `deploy` (`health/deploys.py`). The VM's update sends
  a `deploy_window` event as it starts and as it ends (`mh deploy window`, `deploy_window` in `services.sh`), which
  the sweep reads into `planner.health_deploy` before the problems. A boot sends both once its services start, with
  the start set to when the boot began. The start and the end carry one id, and an end closes only its own start.
  A window runs from the start to 5 minutes after the end, and lasts 30 minutes at most, or when no end came. A
  `deploy` problem is never a defect, never filed and needs no one, unless its filing or fix failed. A filed problem,
  or one with a fix under way, keeps its kind. The sweep judges a problem also seen outside every window by those
  sightings: the ones inside count nothing, but keep their time, so a problem that goes on for hours still goes on
  across a deploy (`deploys.bridged`). A held record counts outside a window when the reporter sent it after the window ended.
  A fix's 24 quiet hours and a closed issue's follow-up leave the windows out too (`store.seen_after`). A sysadmin's
  chosen kind wins, and the kinds a sysadmin picks from leave out `deploy`.
  The cause decides the kind. Every warning and error log call says what it means (`problems.MARKS`,
  `tests/health/test_marks.py`): `defect` (Muxxy's own code is wrong), `outside` (another system, a sibling service
  included, failed or did not answer), `setup` (a sysadmin fixes a setting), `work` (Muxxy failed at something for
  one task or goal, such as a read of its earlier rounds) or `person` (Muxxy refused a person's request, never
  sent). A task's own state is no problem: a task that stopped stuck, a run that failed or ended with its review
  unresolved, the Task Manager's decision on a task and a budget hold log at INFO with no mark, since the task's
  page and the list of what needs the operator say them (`tests/health/test_marks.py` fails one that is louder).
  An error of the family carries its class's mark, which
  wins over the call's, so one call that catches several kinds marks each for its own; an exception no code caught,
  which a library logs, is a defect. One log line has one mark, since a problem's mark is its newest sighting's.
  A `defect`, `setup` or `work` mark makes that kind, except a `work` mark on a problem that named 10 or more tasks
  or goals in a week, which is a defect. Otherwise an outside system's outage behind it makes it `outage`, and an
  unmarked warning that names a task or goal in every sighting, fewer than 3 different ones in a week, is `work`.
  Another system's failure, and a line that says nothing, is an `outage` while it lasts: Muxxy retries it and waits
  it out. It becomes a `defect` only while it goes on past the lines below, or did in the last day, since then Muxxy's
  handling of it, its retries or its wait, is wrong. How loud a line is (ERROR or WARNING) decides neither its kind
  nor its priority. A defect is high while it happened `high.per_day` times in the last day (20), named
  `high.spread` tasks or goals in the last day (3), or went `high.hours` hours with no hour free of it (6), or while
  a line marked `defect` named a task in the last day, which it stopped. One the setting lines made high falls only
  after a day under all of them, so it never flaps.
  A setup problem names where it is fixed: the `SettingError` the line carries says first
  (`SettingError.fix_at`), then its call, `extra={"problem": "setup", "fix_at": ...}`. Every log call marked
  `setup` names one (`tests/health/test_marks.py`). The place is `config:<kind>` (a console settings page),
  `users` (the console's Users page), `github_app` (the GitHub App's permissions page), `environment:<NAME>` (a
  setting of the deployment's environment, which has no page to open) or an https address outside Muxxy. A missing
  permission of the App names the permissions its call asked for, as `github_app:actions=write`
  (`code_hosts.base.app_place`). A line
  with no place a sysadmin can go is no setup problem. It is marked for what it is: `defect` for a shipped file
  that is missing or a credential that reached text about to be posted, `work` for a goal's own setting. The
  filing of a security alert is one. It has no goal. It uses the default tracker's default project, the one a new
  goal starts with (Jira's `default_project`, bound in `Trackers.for_repo`). If the tracker still finds no project,
  Muxxy is at fault (`planner/security_alerts.py`).
  Version 4 of `service_problem` carries it, the row keeps it in `health_problem.fix_at`, and the card draws one
  button for it, first and recommended (`health/destination.py`). The GitHub App's button opens the App's own
  permissions page, which is under its organization's settings when an organization owns it
  (`github_app.permissions_page`, from `GET /app`, read once an hour). With several Apps it is the page of the
  App whose owner the problem's message names. A place in the environment gets no button.
  The fix button says "File and fix it" while the problem has no issue and "Fix it" once it is filed
  (`store.fix_label`).
  The Health page serves one card for each cause (`health/causes.py`). A setup problem's cause is the place it
  is fixed. For the GitHub App that is the permissions named, whatever the level, so a line that asked to read
  Actions and one that asked to write share a card. An outage's cause is the system that did not answer
  (`outside.classify`). A problem with neither is its own cause and keeps its own card, and so does one that is
  filed or being fixed, which has an issue or a goal of its own. The card is its newest problem, with the counts
  of all of them added up, the tasks and goals any of them named, and each line that logged it under `places`.
  Dismissed problems of a cause share a card apart from the open ones. Code writes the card's title ("The GitHub
  App has no access to Actions") and its remedy: for a permission, the level to grant (the highest any line asked
  for) and where; for a setting, its Configuration page or its name in the environment; for an outage, since when
  the system did not answer and how many tasks and goals met it. The remedy is the problem's next step
  (`store.next_step`), and a model writes no summary for a problem on a cause's card (`store.summarized`). A
  sysadmin may dismiss a setup or outage problem that is only seen (`store.dismissable`). A press on a card
  (dismiss, undo, change kind) acts on every problem on it, in one transaction (`health_api._card`). What needs
  the operator holds one ask for each of Muxxy's own systems, however many lines logged it
  (`actions.for_health`).
  Each sweep decides whether a problem still applies (`rules.applies`), and keeps the answer on its row
  (`health_problem.applies`, `applies_reason`). A problem seen in the last hour applies. After that, a cause
  Muxxy can check applies while the check fails (`health/checks.py`): a permission the GitHub App lacked, against
  what its installation grants now (`GitHubApps.granted`, read at most once in five minutes), and a setting the
  settings check holds, against each service's newest `settings_checked` report. A settings page's place names
  such a setting, as `config:system_health.assignee`. While a check cannot be made, the last answer stands. Any
  other outage is over after that hour, and any other problem applies for a day after its last sighting. A
  problem whose fix is under way, waits on its deploy, was verified or came back, and one a sysadmin dismissed,
  is served as it stands (`rules.STANDS`). A problem that no longer applies stays listed until its week ends.
  Its card says "No longer applies" and why: what its check found ("The GitHub App has the permission now"), or,
  for one that went quiet, "Not seen since" its last sighting in the reader's own time, which the console writes
  from `last_seen`. It has no buttons (`store.buttons`, `destination.apply`). It needs no sysadmin (`store.attention`),
  makes no ask (`actions.for_health`), and the sweep neither files it nor starts a fix for it (`filing._due`,
  `starting`, which reads its buttons). A press to file it from a page that is out of date is refused with why.
  Problems of one cause that no longer apply share a card apart from the ones that do. A new sighting makes a
  problem apply again. The sweep records `health_problem_changed` each time whether a problem applies changes, with
  the state it is in as both `state` and `from`, so every open page and the list of what needs the operator
  follow.
  The sysadmin's settings for it are the `system_health` configuration kind, and its model is the `health_issue` job.
  A defect moves to suggested while `suggestions` is on. The sysadmin's Health page (`/sysadmin/health`,
  `planner/health_api.py`) lists each problem of the week by kind, opening on those the planner marks as needing
  attention (`store.attention`), with a search and filters over the week, and with Dismiss and a kind of their choosing, both
  undoable, which each sweep keeps (`kind_chosen`, `dismissed_*` on the row, locked while a sweep works it out).
  Filing (`health/filing.py`): File issue on a suggested defect's card (`POST /v1/sysadmin/health/{signature}/file`),
  or, with `file_issues` automatic, the pass after each sweep, files it in the settings' tracker, project and issue
  type (GitHub has none), with their label, moved to the pick-up status and assigned to their assignee. An open
  issue that already holds the signature, or, filed before version 3, the template signature and the problem's
  file, is linked and commented on instead. The tracker is checked (label, issue
  type) before the `health_issue` job drafts the title and the Problem, Fix and Tests sections; the draft is kept
  on the row until filed, so a retry pays for no other, and a failed draft waits a day (three a day in all).
  An issue says only what is known. The line that logs a failure only reports it, so version 6 of
  `service_problem` adds `frames`: where the exception the record carried was raised, as `file:line in function`,
  the innermost last and at most 8 (`problems.frames`), kept on the row from the newest report that carried one
  (`health_problem.frames`). An exception raised from another is followed to where the first was raised. For such a record the model is given the frames and the code around the innermost
  one in Muxxy's code (`health-issue-exception-input`), and writes the fix from them. For a record with no
  exception nothing shown says why, so the model is asked for a title, the problem and the tests alone
  (`health-issue-no-exception`), and code writes the Fix section (`filing.find_why`): find why it happens,
  starting from the code that calls the logging line. The issue lists the frames under what the services logged,
  and its `Paths:` line names the logging file's directory and that of the innermost frame in Muxxy's code.
  Before the model or the issue sees a log message, credentials, email addresses, addresses other than the code
  host's and the titles of named goals and tasks are taken out, and the issue quotes one message as its template.
  Every text goes through `outbound.prepare` with `Context(redact=True)`. A filed issue is read hourly (daily once
  a read failed) and commented on at most once a day, when the priority changed or a count rose by half, once
  when the problem goes quiet, and once when the sweep gives it another kind (`filing.NOW_CALLED`): the comment
  says what System health calls it now and that it starts no fix on the issue while that holds. Closed as not to be done by a person, with no goal holding it, it dismisses the
  problem for good, and reopened brings it back; any other close keeps the problem filed, and its return reopens
  the issue. An issue that is gone is offered to be filed again. `health_issue_filed` records each filing.
  Suggestions or System health off files nothing.
  Summaries (`health/summary.py`): each sweep, the `health_issue` job writes two or three plain sentences on every
  undismissed problem, of any kind (`store.summarized`): what broke and what it affects. Summaries
  go on while filing or System health is off, and a problem that stops qualifying loses its summary. What happens
  next is code's (`store.next_step`), shown under the summary. The input is the same scrubbed, fenced facts as a
  draft, with bare host names taken out. The text goes through `outbound.prepare` and is cut at a sentence to 600
  characters. A pass writes at most 5, with at most 100 calls a day, while the job has a model and the month's spend
  has room under `monthly_budget` (`summary.budget_holds`). A call that answered is recorded in
  `planner.health_spend` at its cost, and a sent call that failed counts $0.05. While summaries wait, the Health page
  says why. A summary is rewritten when the priority rose, the kind changed, the problem came back after a fix,
  its newest message's template changed, or the plain-language rules changed. A sysadmin has all of them rewritten
  with `POST /v1/sysadmin/health/summaries/rewrite`. A failed one waits a day, or until that is asked. A filed issue's body opens with the summary and
  a fixed next step. A summary the issue was not given rides on the next comment, at most one a day; when no comment
  is due, the planner posts it by itself (`summary_told`). A refused comment holds that issue's comments for a day.
  A card's buttons come in one fixed order on every card (`health/moves.py`): File and fix it (Fix it once the issue
  is filed), File issue, Dismiss. File issue and Fix it are a defect's alone (`store._buttons`): a filed problem
  the sweep now calls an outage, a setup problem or a task's own keeps its issue and offers neither, and a press
  from a page that is out of date is refused with why (`store.not_a_defect`). The planner fills the one it recommends: a fix for a high defect or a normal one
  seen 4 times in a day; File issue, for a person, for a pattern across tasks, a problem 2 of whose fixes did not
  hold, or a normal defect while Muxxy's fixes rarely hold; Dismiss for one seen less. The card says why, and a
  suggested problem's badge agrees with the filled button: Fix first (a high defect that hit 3 or more tasks in the
  week), Suggested for a fix, Suggested for an issue, or Watching. No button names an amount: what a fix may spend
  is the task policy's goal limit. A pattern across tasks is filed only by a sysadmin's press and never fixed by
  Muxxy. Each card draws its week in six-hour steps with its fix's deploy marked, and one word on its course with
  the rates behind it: New, Rising, Steady, Falling, Quiet, Falling since the fix, or Back after the fix (`health/trend.py`).
  Open logs is a link with the technical details.
  Fix it (`health/fixing.py`, `POST /v1/sysadmin/health/{signature}/fix`) on a filed problem whose issue is open
  starts a sysadmin goal on that issue in the repo Muxxy runs from (`settings.own_repo`), at System health's `level`,
  with the task policy's `max_goal_usd` as its budget in mode `block`. `planner/goals.make` makes it, as it
  makes a goal a person creates, so it starts in `planning` and the planner plans it on its next pass. In one transaction that holds the problem's row, it makes the goal and moves the problem to
  fixing with `goal_id`, `goal_started_at` and `goal_started_by` on the row; then `health_goal_started` records it
  (`by`: the sysadmin, or `auto_start`); a record that fails is logged and the start stands. It is refused, with
  why, while suggestions or System health are off, while the task policy keeps no slot for System health, while as many sysadmin goals are open as
  `system_parallel` allows, for a
  problem the health code itself logged, one not filed, one whose issue is gone or closed, one a goal is already
  fixing, and one whose issue an open goal or a user's goal holds; a sysadmin goal that ended lets the issue go. A
  row offers Fix it only when none of these hold. Each pass moves a fixing problem whose goal met with a merged pull
  request to fix merged, with the newest merge in the goal's repo on the row (`fix_*`), one whose goal ended any other
  way back to filed, with that goal and its status on the row (`goal_ended_*`), and a fix merged problem whose goal
  was opened again back to fixing. When the planner refuses a sysadmin goal's plan because it leaves out every issue
  and adds no task (`plan_pass.empty_health_plan`), it keeps the plan's reason on the problem (`fix_error`) and
  cancels the goal. The next pass moves the problem back to filed with that reason and Fix it, and no need asks for
  Plan again. A person's goal with the same plan keeps asking; it still reads a fixing problem's issue. Verification (`health/verifying.py`) then
  waits for the deploy that holds the merge: the repo's deploy check ending in success on the merge commit or on the
  default branch's newest commit once that holds it, at the time the run completed. With no deploy check, a repo
  Muxxy cannot read, or no word within 3 hours, the merge time stands (`deploy_assumed`) and the row says so; no deploy
  in 7 days files the problem again. 24 hours after the deploy with no sighting, read that far (`health_cursor.
  read_through`, which each ingest moves), the issue moves to done and then hears why once (`verified_commented`),
  unless a person closed it as won't do. A sighting after the deploy, at the time its records were logged, reopens
  the issue with a comment saying when and how often and files the problem again, adding to `regressed_count` unless
  the deploy was assumed, so it never starts on its own and Needs you asks for its Fix it at any priority; an issue a
  person closed as won't do dismisses it for good, and one another goal holds is left alone. A tracker or code host
  refusal for good is kept in `fix_error`, logged once, and after 5 passes the step goes on without it; an outage is
  logged for the outage rules and tried until it ends. A new goal forgets the last fix but keeps `regressed_count`. A
  row is kept past its quiet week while fixing, fix merged or regressed, and a verified one for the week after it was
  verified; a fix merged or regressed one may be dismissed. `health_problem_changed` records each move. With `auto_start` high, each pass
  (`health/starting.py`, after filing) starts a goal on each filed high defect whose row offers Fix it, the one filed
  longest ago first, while the month's spend leaves room under `monthly_budget` for one more goal's budget and
  overage, the model costs' last harvest neither failed nor is over two harvests old, and the kill switch is off and
  the scheduler not draining. The month's spend is, for each sysadmin goal open or changed this UTC month, the larger
  of its harvested costs and what the planner recorded it spent; the System line's other costs; what open goals may
  still spend; and System health's own model calls in `planner.health_spend` (each draft when paid, filed or not, a
  $0.50 margin for a failed draft, whose cost the gateway does not give, the writing pass over a drafted title
  and body, and each summary, a failed one at $0.05). These limits bind automatic starts alone; every start, a sysadmin's Fix it too, holds one advisory lock
  while it counts the open sysadmin goals (one waiting on its plan counts) against `system_parallel`, and an
  automatic start reads its other limits under that lock. A problem that regressed or was filed again after a merged fix that never deployed, was ever dismissed
  (`first_dismissed_at`), whose automatic goal ended with no merged fix (`auto_failed_at`), or that the health code
  logged or is about (its logger, a line under `health/` or `planner/health_api.py`, or a message naming System
  health) never starts on its own. A held start keeps the problem filed with why on its row (`auto_held`); each row
  carries `auto_start` (starts, held with why, or none), which the Health page shows and Needs you asks about. With
  filing automatic too, a suggested high defect says it starts as well, since the sweep files it first: its card
  fills no button and says Muxxy files its issue and starts a fix at its next pass (`store.final`, `moves.rank`). An
  unreadable kill switch or spend holds every start and is logged once per outage. Turning `auto_start` off starts
  nothing new and stops nothing running. A sysadmin goal's budget and
  repo come from the system, and its level changes as any goal's does: `store.update` refuses `max_usd`, `budget_mode`, `budget_overage_percent` and `repos`.
  A logged problem is a need only as a decision (`actions.for_health`): `file_health_issue`, "File the issue", for
  each high suggested defect while filing is by the button, and with automatic filing for one a pass failed to
  file or left unfiled, with why; `start_health_goal`, "Fix it", or "File and fix it" while the problem has no issue (`store.fix_label`), for each high defect, or problem filed again after a merged fix, whose row offers Fix it, while
  filing is on (with `auto_start` high, only one whose automatic start a limit held, naming the limit), or, while the task policy keeps no slot for System health, one `fix_task_policy` whose button opens
  the task policy; while filing is off, one `check_health` for the high
  defects nobody dismissed or filed; and a `check_health` for each problem with one of Muxxy's own systems in the
  last day.
  `tests/health/test_marks.py` fails a warning or an error that says nothing of what it means.
- **Sysadmin goals** (`health/goals.py`): only this code makes one, for a kept problem and its issue picked by ref.
  Its owner and creator are `system`, a name the users' store and the edge refuse to any person. Its source is
  `system_health` and the problem's signature, and its page shows that problem's row above the board
  (`health_problem` on the goal's read). The deployment's keys pay for it. Its spend records the operator `system`,
  so it counts toward no user, and User statistics shows it on its own line, System. It takes its repo
  (`settings.own_repo`) and its budget (the task policy's `max_goal_usd`, mode `block`) from the system, and its
  level, tracker, project and assignee from the System health settings, and is refused while they are off. Its level
  is the setting `level` (`ask`, `standard`, `full` or `yolo`), and it merges by itself at the levels any goal does
  (`store.MERGES_ITSELF`). At `full` and `yolo` a workflow-file change goes to another model's security review, as for
  any goal. `store.update` refuses its budget and repo (`SYSADMIN_SET`). Muxxy merges a fix's pull request as soon as
  it is ready, as any goal's. No API key and no caller may be
  named `system`. A list that names the goal holding an issue names a sysadmin goal as `system` to anyone but a
  sysadmin, and the console says "a System health goal" there.
- **Costs:** each model cost event is counted once (`costs/model_source.py`). Run spend comes from the
  [grant counter](#spend), not the gateway's cost log.
- **Cloud costs** come from the billing account's usage cost export in BigQuery (`costs/cloud_source.py`), by billed
  service. The export holds every project on the billing account, so the query keeps the rows whose `project.id` is
  the deployment's own (`MH_PROJECT`). It runs in that project wherever the table or view is, because the VM may run queries
  only there (`vm_runs_queries`). `MH_BILLING_EXPORT_TABLE` names a dataset, in which the harvest finds the export's
  table, or a table or view. It defaults to the deployment's own `billing_export` dataset (`deploy/vm/boot.sh`), and
  the secret of that name overrides it. The cloud source is read hourly, counted from its last successful harvest
  (`costs.harvest.harvested_at`), while the model source keeps the 5-minute harvest. A failed read is tried again at
  the next pass, and an admin's harvest now (`POST /v1/costs/harvest`) reads it at once. A billing account sends its export to one dataset only, so one that already
  exports elsewhere shares a view of the deployment's costs instead (`deploy/README.md`, Cloud costs). A bad value,
  or an export named with no `MH_PROJECT`, stops the planner at startup. While no read of the bill has succeeded,
  the Costs page says why in place of the cloud numbers.
- **Costs by the hour:** model costs are kept by the hour too (`costs.hourly_cost`), filled by a harvest of the
  same events under its own position (`model_source.HOURS`). It began at the first event, so the hours of costs
  counted before the table existed are there. The cloud bill has days alone. `GET /v1/costs?bucket=hour` gives AI
  costs by the hour over 7 days at most, and refuses more, or the cloud bill, with what to pick instead. For AI costs
  per day over a month at most, `hourly` gives the line at every hour: what the 24 hours up to each hour's end cost
  (`series.trailing`). The chart draws the Day view's areas through it, so the line moves through the day and meets
  each day's own figure at that day's column. The Hourly button is on for AI over 7 days at most.
- **Kept until the next harvest:** only a harvest writes the cost store, so `GET /v1/costs` and `GET /v1/costs/goals`
  keep each answer, by what was asked and whose costs it shows, until the next harvest or a recorded VM size
  (`kept.Answers`, `kept.py`). The tasks' labels, outcomes and titles (`planner/cost_facts.py`) take seconds to
  gather from the Task API and the event service, so each harvest gathers them once. A request reads that copy,
  and gathers them itself only when no harvest has yet. An answer built while they could not be read is not kept.
- **Kept answers (`kept.py`):** one module keeps what a route is slow to build. An answer is kept by what was asked
  and who may see it, so an answer kept for an admin is never served to a user, nor one user's to another. When
  several ask at once it is built once, and an error is never kept. An answer names the kinds of change that drop
  it (`CHANGES` in `events/types.py`). The planner's `kept answers` pass (`passes.every`) follows the event stream
  with `clients.events` every 2 seconds and drops what each event's kinds name. While the stream cannot be read it
  drops everything, and an answer that names an event's kind is not served until the stream is read again. The
  goal list's costs (`planner/goal_costs.py`) are kept until a run ends (`spend`), and a repo's checks on its
  default branch (`head_checks` in `planner/service.py`) until a check runs on the repo (`repo`) or for 10 minutes
  (30 seconds while one still runs). The cost routes name no event kind: a harvest drops them.
- **Cost pages:** Performance shows the AI cost of the work: every user's to an admin, and their own work's to
  anyone else. The sysadmin's Costs page (`console/src/features/admin/CostsPage.tsx`) shows what Muxxy costs in all,
  every user's AI cost and the cloud bill, picked as All, AI or Cloud. It opens on AI, and the URL keeps a pick of All
  or Cloud. All breaks the total down by cost category; AI
  has Performance's breakdowns and filters; Cloud breaks the bill down by service. Beside the category, a picker of
  the registered users (`GET /v1/admin/users`, `CostUser.tsx`) narrows every figure to the picked users' work
  (`operator=<email>,<email>`), a user who has spent nothing included, with the removed users listed last. With none
  picked it shows all users. The cloud bill belongs to no user, so picked users' costs are AI costs, the picker stands
  in for AI's User filter, and the AI chart's title names whose costs it shows. The URL keeps the pick. A cost
  no person's email names is the sysadmin's or Muxxy's (`payer_of`, `costs/api.py`): a System health goal Muxxy
  starts is owned by `system` and is the sysadmin's; the rest, such as a deploy's smoke task or planning of no goal,
  is Muxxy's own. A breakdown by user, the user filter and the picker show them as Sysadmin and Muxxy. A goal a
  sysadmin starts carries their email, and is theirs. On Performance the User filter's choices (`choices.operator` on `GET /v1/costs`) go to an admin
  only. The Google Cloud page links to the Google Cloud console.
- **Cost comparison:** the Costs page says how much more the range's work would have cost on each other coding
  harness (`GET /v1/costs/harnesses`, `costs/compare.py`, admin only), as a percent and as a running total by day.
  Its section is the last on the page and starts folded. It follows the page's pick. Under AI, Muxxy's cost for a day is its model calls (`source=model`), so it compares
  AI with AI, and the days run to the day asked for. Under All, Muxxy's cost for a day is its model calls and the
  cloud bill. Under Cloud the comparison is hidden, since a harness's cost is AI and seats. A harness runs one model for all the work, so its
  cost for a day is the tokens of the runs that ended that day at its model's prices from ai-api-unified, the
  planner's calls that recorded no tokens at what they cost, and a day's share of its seats. Its seats are the users
  whose work cost something in the range, at least its plan's fewest, at its monthly price over 365/12 days. System
  health's own goals take no seat. A model call's input count holds its cached reads, and its cache writes are
  counted apart; a model with no cache-write price bills those as plain input. Under All, the days end at the last
  full day the cloud bill covers, the day before its newest, since Google Cloud's export goes on adding to its
  newest day. So Muxxy's cost always holds its whole cloud bill. The boxes over the chart pick the harnesses shown,
  and the URL keeps the pick. The run harvest (`costs/run_usage.py`) reads each run's `run_provenance`,
  `model_call` and `run_finished` events into `costs.run_span`, its tier and first and last event times, and
  `costs.run_tokens`, its tokens by model. A run is its run id and its workflow's number, since a task sent back in
  a workflow from before the run numbering patches numbered its runs from 1 again. A run counts once it has ended,
  on the day it ended, as its cost does. The first harvest on a deployment reads a long history, so each harvest
  reads at most `MAX_PAGES` pages and the next one goes on from there.
- **Cost per delivered task:** `GET /v1/costs` gives `delivered`, the tasks with costs in the range whose pull
  request merged, and `per_delivered`, the range's total divided by them. The total holds the work that failed or
  was given up on, so the figure is what a merged change cost. The cost source and kind filters leave the count
  alone, since the cloud bill names no task. Every figure on the cost pages has an "i" that says what it means, and
  each section folds away under its title, which the browser keeps per page. A section marked `folded` starts folded
  until the person opens it.
- **Where each cost figure is heading:** each dollar figure on the cost pages has an arrow and the rate it moves at
  per bucket, red when rising and green when falling (`rates` on `GET /v1/costs`, `series.rates`). The rates come
  from the trend line through the buckets' totals. The total moves by the slope times the buckets, as the range slides
  on by one; the daily average moves by that over the days; the month at the trend moves by the slope times 30 over
  the bucket's days. The cost per delivered task moves at the slope through each bucket's cost per merged task, over
  the buckets with one. Under half a cent either way reads Flat.
- **Cost chart views:** the cost chart opens as stacked areas, and the buttons under it switch to stacked bars or a
  table; the browser keeps the pick. The filters name themselves inside their fields, which leaves out a row of labels.
- **VM size changes:** both cost charts draw a line at each change of the VM's size, labeled with the new size
  ("e2-highmem-16, 12 slots"); hovering or focusing the line shows the change. `costs.machine_size` holds each size
  and when it took effect (`costs/machine.py`). A resize stops and starts the VM, so as the planner starts it reads
  the machine type from the metadata server and the run slots from `MH_MAX_SANDBOXES`, and records a size that
  differs from the last, with a `machine_size_changed` event. Off the VM the metadata server does not answer, and
  nothing is recorded. An admin records a change from before this record began with `POST /v1/costs/sizes`, with
  its time from Google Cloud's audit log. `GET /v1/costs` and `GET /v1/costs/harnesses` give the changes in their
  days as `marks`.
- **Scale and cost:** the sysadmin's Scale and cost page (`console/src/features/admin/ScalePage.tsx`) models what
  Muxxy would cost on each machine type its VM can run on (`GET /v1/costs/scale`, `costs/scale.py`, admin only).
  The machine types, their CPUs, memory and hourly prices are a Configuration kind, `machine_prices`
  (`config/machine_prices.json`). The model takes the last 7 full days the bill covers. Everything but the VM is a
  daily average: the AI calls and the bill apart from Compute Engine. The bill's Compute Engine cost is the VM at
  the sizes it ran, after Google's discounts, so the price list prices every size alike. A size's cost per day is that average and its machine's price for 24 hours; per month is
  that times 30.4, and per task is the 7 days at that size divided by the tasks whose pull request merged in them.
  A size's run slots come from `capacity.slots` at `KERNEL_SHARE` of its memory, the share the kernel reports of a
  machine type's memory. The task policy's `system_parallel` of them are System health's, and the page says how many
  user tasks would have waited at the busiest moment of the 7 days (`costs.run_span`, System health's own goals left
  out). Picking a size on the slider or in the rows changes nothing on the VM.
- **Restart with new settings:** the Scale and cost page's button asks the VM to run at the size picked
  (`POST /v1/costs/scale/restart`, `costs/restart.py`, admin only). The ask is kept in `costs.size_ask`, replacing
  any open one, and the planner starts a deploy of main with the size as its `machine_type` input, as the GitHub App
  (`CodeHost.start_workflow`). GitHub cancels a deploy that waits when a newer one queues, so every deploy also
  applies the open ask (The VM's size, under Deployment). The planner settles the ask as it starts: done on the asked
  size, failed when three deploys tried it and the VM runs another. Asking for the size the VM runs cancels the open
  ask. A deploy GitHub would not start leaves the ask for the next deploy, and the page says why.

### Goal page tabs

The goal page's tabs are a registry, `GOAL_TABS` in `console/src/features/goals/tabs/index.ts`. Each entry is
`{ id, label, component }` (`types.ts`), and the page draws its tab list and panels from it. A feature adds a tab
with one file, the tab's component, and one line in that list. `GoalPage.tsx` holds no logic of any tab. A tab
component takes `GoalTabProps`: the goal and what the page has read about it.

- **URL:** the selected tab is the address's `?tab=<id>`, so a link, a reload, Back and Forward open it. An unknown
  or missing value falls back to `openingTab(status)`: Plan while the goal is planning, Work while it is active,
  otherwise Overview. The fallback writes nothing to the address. A `?do=` link opens the tab that holds its action.
- **Hidden tabs:** every panel stays mounted and a hidden one is only `display: none`. Its effects, live updates and
  fetches keep running, so a tab shows current data when chosen. The page keeps each tab's scroll position.

### Console rules

- **Needs:** use only `GET /v1/needs`, through `needsYou.ts` and `NeedButton`. Define needs in `planner/actions.py`.
  A send that can change needs names `needs` among the kinds it changes, and the store reads the list again.
- **Commands:** what the console can do is one list (`console/src/commands.ts`, `features/index.ts` `COMMANDS`). A
  feature declares its commands in a `commands.ts` beside its routes, and every navigation entry is a command that
  opens its page. A command has an id, a label, one sentence that says what it does, what it takes (a
  goal, a task, an amount, words, a need, an issue or several, canceled goals, a next step, a count, an attempt, a
  review's round or a System health problem), whether it changes anything, the question its button asks first, and
  what it runs: a page to open, a described send, or something the console does itself (`does`), such as turning a
  spoken conversation on. What a command may also be given (`may`) it reads when given and runs without, and the
  service keeps what it holds: the spend limit a retry sends, a note for Plan again. A shortcut is keys pressed one
  after another (`g o`), or one key held with ⌘ or Ctrl (`mod+.`), which also runs while the person types in a
  field. A key pressed alone is text in a field, and the dialog's own while a dialog is open (`plainKey`,
  `components/rowKeys.ts`). Its label stands alone, since the palette lists it with no page around it: "Pause the goal", "Cancel the
  task". A command may also have short words for its button, whose place says what it is about: "Pause", "Cancel task"
  (`buttonLabel`). The command
  palette (`components/CommandPalette.tsx`, ⌘K or Ctrl+K) and the keyboard shortcuts hold no list of their own.
  They offer the commands whose arguments the open page gives, an admin's to an admin only, and each item of the
  needs list as the command of its first button (`features/goals/needCommands.ts`), labeled by that button and what
  the item is about. A command that is one of a goal's moves names the move (`planner/goal_moves.py` `MOVES`), and
  is offered only for a goal whose row lists that move (`offered`), so the palette offers Resume on a paused goal's
  page and never Pause. A goal's other commands are offered on every page of the goal, and the service refuses one
  that does not apply now. A caller with no button of the command's own runs it through one hook
  (`useCommandRunner`, `console/src/runCommand.ts`): the palette, after the command's question when its button asks
  first (`ConfirmDialog`), and a spoken conversation, after the planner has asked
  ([The console's Talk button](#the-consoles-talk-button)). The hook opens a page, runs a send through `useAction`
  (its `outcome` gives the caller the failure) and does what the console does itself.
  Every send a goal's, a plan's, an issue's, a task's or a System health problem's button runs is a command
  (`features/goals/goalCommands.ts`, `planCommands.ts`, `issueCommands.ts`, `features/tasks/taskCommands.ts`,
  `features/admin/healthCommands.ts`), so the palette offers them on the goal's and the task's pages. A task's
  commands are offered on its page whatever its state, and the service refuses one that does not apply. A send a
  command runs is sent only through its command. A page draws the command with `CommandButton`
  (`components/CommandButton.tsx`), which shows the command's button words and asks the command's question first. A
  dialog, a form or a menu keeps its own control and runs `described(command, given)` (`commands.ts`) in place of
  a member of the api: the Task Manager's moves do, since each says what it does in the task's state. A need's
  first button that runs a goal's, a task's or a problem's command is that command, for what the need is about.
  Where one send does two things, each is a command: a cancel that closes the plan's issues or leaves them, an
  approval that adds the new tasks to the tracker or keeps them in Muxxy, a retry on the task's models or a
  stronger one, an answer to a budget hold that raises the limit, checks the goal's budget again or ends the task,
  and a message to a task's agent, by when it reads it or the attempt it picks. A command asks with the part of
  its dialog that is always true, and the dialog on the page says the rest, such as how many tasks a cancel stops.
  A form is a command that opens the page holding it and names the sends the form runs (`names`): the form runs
  them itself, since a person fills it in. A navigation entry names its page's forms' sends, and a page with no
  entry declares its own command: New goal, the plan, the goal's settings and its issues, a task's changes to
  review and its workflow change to approve, Settings. A control in the header has no page of its own: the
  Overview names the kill switch's and the inbox's sends, and Settings names the account menu's.
  `commands.test.ts` fails a navigation entry with no command, a command with no sentence, two commands with one
  label, a command that asks with part of its question missing, a described send that no command runs or names, a
  command that names a form's sends and opens no page, and a page that calls a send a command runs.
  `needCommands.test.tsx` draws `NeedButton` for every action and fails when its first button and the need's
  command differ in label, page or send.
- **Headings and titles:** every page draws one `h1`, with `PageHeader`, and its sections use `h2` and their parts
  `h3`, with no level skipped. A page without `PageHeader` still draws its own `h1`. Each page sets its tab title with
  `usePageTitle` (`components/ui.tsx`): "Tasks · Muxxy" for a list, "<name> · Goal · Muxxy" or "<name> · Task · Muxxy"
  for one goal or task. `console/src/everyRoute.test.tsx` fails a route in the route table with no `h1`, two, a skipped
  level, or the title "Muxxy" alone.
- **Choices:** if a service can list valid values, offer that list and refuse unknown names. Mark saved values that no
  longer match. If the list can't be read, say why and allow typing.
- **Updates:** a read is described once, in its feature's `api.ts`, with `read(path, about)` (`client.ts`):
  the kinds of change that make its answer out of date, the goal or task it is about, and whether it is a task's
  or a goal's row or a list of them. A pace is only for what no event says, with why. A page shows it with
  `useData(api.member())` (`data.ts`), which keeps one copy per path for every part showing it. The console opens
  one stream of changes while someone is signed in (`changes.ts`, `shown=true`) and tells the store each event's
  kinds, task and goal; events within 150 ms are told together. The store reads again only the reads a change
  touches: same kind, and the same goal or task when both name one. A change that names a task reads that task's
  row alone, once, and every list holding it shows the new row; a list it now belongs in and lacks is read again.
  A row is replaced only by one from a read that began later. A list whose rows only the service can pick (a
  task's owner, a search) is read again on any change of its kind. A failed read keeps what was shown, says why,
  and is read again 30 seconds later. A tab out of view notes the changes and reads them when it is looked at,
  except the needs, which notify. While the stream is down, everything shown is read every 15 seconds, and after
  5 seconds down the frame says live updates are down (`components/Late.tsx`). A stream that fails is closed and
  opened again at once with a new ticket, since its ticket lasts minutes and the edge ends a stream after an
  hour; one that keeps failing waits longer each time. A stream that opens reads everything shown once. A list
  on its first read, and the lists holding a row whose own read failed, are read again whole. Only the store runs a
  described read, and only the store reads again when the tab comes back into view. `data.test.tsx` fails any
  other file that does either, and any file that tells other pages of a change with an event on `window`. A send
  is described the same way, with `send(path, init, about)`: whether its answer is a
  task's or a goal's row, which row it deleted, and what else it changes. Only `useAction` (`action.ts`) runs
  one, and `ActionButton`, `ConfirmButton`, `ActionMenu` and `InlineField` are built on it. The control is busy
  from the press until the answer is shown and the reads the send named have landed; the answer's row goes into
  every list at once, with no read. A refusal shows beside the control with the service's reason and that
  nothing changed. A send that got no answer reads again all it would change, then says to check the page
  before trying again. `data.test.tsx` fails a file that runs a described send any other way. Each event type declares in code what it changes of what a page shows, as kinds (`events/types.py` `CHANGES`,
  the kinds in `CHANGED`): a task, an issue, a goal, the plan, the needs, spend, a report, a repo, an account, the
  configuration, an outside system, the users, System health, or nothing. A type names a kind when a route a page
  reads answers differently once the event is recorded. `GET /v1/events/tail?shown=true` sends only the events
  that change something. Each line is the event's position, type, time, task and goal with `changes`, and it
  carries no payload, so a console can be told of a change it may not read. A person's own account events reach
  that person, and configuration and outside-system events reach every console (`OWN`, `EVERYONES`,
  `owners.event_clause`). Every other event reaches whoever could already read it. The console's kinds
  (`client.ts` `KINDS`) are the service's, and `tests/events/test_changes.py` fails the two when they differ. A
  run's own events (a turn, a model call, a tool call) change nothing, so they read nothing. A change heard while a
  read is in flight is followed by one more read, since the first may hold the old state (`data.ts`). Reads skip the browser's cache, which would send
  identical ones one at a time (`client.ts`). A standing older than its task's last status change
  offers no ranked move and asks nothing until the Task Manager's next pass (`moves.behind`).
- **Text:** a page draws server text about the state of work through `Said` (`components/Said.tsx`), at the reader's
  voice, with the text as written in one `Details` fold. The task read and its standing carry that text as `said`.
  `saidRules.test.ts` lists today's raw fields, unlinked names, time promises and error messages by file and code.
  It fails each new one.
- **Task timeline steps:** the Timeline tab opens on a list of the task's steps (`tasks/StepList.tsx`), with a summary of
  what Muxxy is doing now, from the task's status. Earlier tries are closed. The diagram is a second view.
- **Task timeline:** each kind of box has its own icon and color (`tasks/kinds.ts`). Teal, red, yellow and gray show how
  a step went, and blue marks Now. No kind uses them.
- **Task path:** both views take their steps from `tasks/path.ts`. A run of checks again by the wait or the base's
  repair is a step of its own, in the remedy's words. A stopped check that ends the review loop is one plain step,
  titled by the status event's `summary`, with the served sentence once. A newer commit's checks taking over reads
  "A newer commit's checks took over". A send-back for review reads "Sent back for its review" when a review
  followed, and "Sent back for its checks" when none did. The card's summary heads a stopped review loop's failure
  box (`TaskFailure.tsx`).
- **Planning task:** its steps show what the run did: reading the repository, each task it drafted, the summary and
  gaps. Then come the planner's sizing, writing pass and saved plan, whose events name the planning task. Its board
  has a card for each drafted task, with its size and its words after the writing pass (`tasks/PlanningBoard.tsx`).
  The board reads the version the run saved (`GET /v1/goals/{id}/plan/versions/{version}`), so a later version
  leaves it as it was. The timeline's cost line names the planner's sizing and writing pass apart from the runs'.
- **Failures:** never show a failed read as an empty list, or an unknown cost as zero.
- **Confirm** actions that spend, ship, stop work or can't be undone. Show the effect, the most it can spend, and any
  unfixed findings or unpublished work. If the kill switch can't be read, admins must still be able to stop
  everything.

## Security

Browsers, sandboxes and outside text are untrusted. The edge checks users, services limit their data, and each sandbox
gets only what its run needs. Local development doesn't have the VM's separate Linux users or firewall rules.

### Users

- **Sign-in:** Google must verify the email, and the planner's user list must allow it. Users need an invitation and
  an allowed domain. Removing a domain doesn't remove its users. `edge/directory.py` covers the first users.
- **Admins:** they need the `admin` role. If `MH_SYSADMINS` isn't empty, it must also name them. The edge checks admin
  paths, configuration changes and kill switch changes. The service checks the role again.
- **Removed access:** the [edge](#edge-and-sign-in) checks the user list on every request. Removing a user also tries
  to pause their goals, and remove their keys and GitHub connection. Running work can finish.
- **Sessions:** cookies are `HttpOnly`, `Secure` and `SameSite=Strict`. Changes must come from `MH_CONSOLE_ORIGIN`.
- **Paths:** the edge refuses paths that could get past role checks, event writes and service-only task calls
  (`edge/app.py`). Only the edge stops users from submitting tasks. Keep its page policy, which blocks inline scripts
  and framing.

### Credentials

| Credential | Who can read it |
|---|---|
| Deployment keys and GitHub App keys | On the VM, root and the `mh` group, including `mh-svc`. Of these, the edge can read only `MH_SERVICE_KEY` |
| `MH_SESSION_KEY` | The edge, and anyone who can read Terraform state. Never the VM, so its code can't forge sessions |
| A user's model key | In production, the VM's account. The gateway reads it from the secret store. Postgres has its ID and last four characters |
| A user's GitHub token | Code with the database and `MH_GITHUB_TOKEN_KEY`. It's encrypted in Postgres |
| A run's grant key | Its sandbox. [Harness details](#harness-details) covers the harness token, which the agent must never read |

Never put secrets in prompts, task descriptions, logs or events. Event payloads aren't redacted. Only access rules
protect them. The VM's account can manage only secrets that start with `aiapi-`.
[Goals and planning](#goals-and-planning) says whose model keys pay and whose GitHub access is used.

### Code and outside text

- **Sandboxes** have no code-host, provider, REST API or Google Cloud credential.
- **Local runs** (`MH_LOCAL_TOOLS=on`) have no sandbox: the tool runs as the person at the machine.
  [Running on one machine](#running-on-one-machine) says what limits it.
- **Code hosts:** only the control plane writes to them. App tokens cover one repo for up to an hour, and clone tokens
  are read-only. User tokens are broader. [Run lifecycle](#run-lifecycle) has the approval rules for pushes and
  merges.
- **Host Git:** the Git directory is read-only in the sandbox, and host commands turn hooks off.
- **Local repos:** pushing to one runs its hooks on the host. Only `MH_SMOKE_REPO` and repos under
  `MH_LOCAL_REPO_ROOTS` are allowed, after symlinks are followed. Production sets no roots. The Task API checks this,
  and the run service checks again before clone and push.
- **Outside text:** prompts mark issues, findings and CI output as data, not instructions (`config/prompts/`).

## Deployment

Production runs the control plane on one [Google Cloud](#google-cloud) VM and the edge on Cloud Run. Each merge to
main that has [something to deploy](#deploys) updates the platform, edge and VM after the checks. A smoke task must
pass before the version is released, unless the kill switch is on or the scheduler is draining. `deploy/README.md`
has the steps for setup, pausing the deployment and restoring a snapshot.

### Production

The **platform** Terraform stack has the network, data disk, identities and secrets. The **release** stack has the VM
and edge.

- **Linux users:** the API services and HTTP Gateway run as `mh-svc`. The worker, image builds, egress proxy, Temporal
  and migrations run as `mh`. Docker access is control of the VM, so `mh-svc` must never be in the `docker` group.
- **Network:** from outside the VM, only the edge's subnet can reach the API services. Google Cloud doesn't open the
  gateway's port. Before services restart, `host-firewall.sh` blocks new sandbox connections to the gateway and API
  services.

### Configuration and secrets

Each repo needs branch protection with required checks. Each gateway provider key needs a spend limit.

- **Settings:** check each one at startup. Use a default for a bad value only when that's safe, and report it
  (`fallback.py`). Stop if there's no default, or the default could cost money, widen access, change the model or hide
  a mistake. If you aren't sure, stop.
- **Environment:** `environment.py` declares each setting Muxxy reads from its environment once, with its default,
  and code calls the declaration (`environment.GATEWAY_URL()`) when it needs the value. `environment.for_child`
  builds a child process's environment. `tests/test_environment.py` fails any other module that reads `os.environ`.
- **Saved configuration:** [Muxxy's services](#muxxys-services) has the rules.
- **Secrets:** Terraform creates the session key, but never sees outside secrets' values. At each boot and update,
  `boot.sh` writes the VM's secrets to files. A required secret can't be missing, empty or unreadable. An optional one
  may be missing, but not unreadable. Either problem stops a boot or rolls back an update.
- **Gateway code:** the gateway has provider keys, but this repo's checks don't cover its code. The VM runs only the
  full SHA in `deploy/vm/gateway.ref`, never a branch.

### Deploys

One deploy runs at a time (`.github/workflows/deploy.yml`). It ships its own commit once that commit's checks pass,
even when newer merges land while it waits. The newest merge waits behind it and deploys next, and it replaces any
older merge still waiting to start.

A merge doesn't deploy if only `docs/`, `README.md` and `AGENTS.md` changed since the commit production runs
(`deploy/production_needs.py`). The VM and edge must both run that commit. Its deploy must have passed, and no later
one may have failed. If any of this is in doubt, the merge deploys. A deploy started by hand always runs.

1. **Check main.** Each of the five required checks must pass or be skipped at the commit. Main skips a check that
   passed on the pull request on the same files. It also skips one the change can't alter (`checks_scope.py`), if the
   commit before passed or skipped it. A check that failed or still runs there runs again, so a skip never hides a
   broken main (`main_checks.py`).
2. **Update the platform** if its plan changed and `platform_guard.py` allows it. Nobody reviews this plan, and a
   failed apply isn't rolled back. Add any new Google Cloud role the deploy needs in an earlier pull request.
3. **Build the edge image and move the VM.** The first apply changes only the VM (`-target`), and the update
   runs on it. The edge and the console move once the VM runs the commit, so the console never calls a route the
   running services lack. A VM that rolled back leaves both on the old commit.
4. **Run the smoke task** with a $0.25 limit per try and at most two tries (`smoke.py`). A failure fails the deploy,
   but doesn't roll back the VM. The task is skipped while the kill switch is on or the scheduler is draining.
5. **Publish `v<version>`.** Pull requests can change `versioning.py`, so it runs without cloud access or secrets in
   CI, and as `mh` on the VM. Both accept only a version from it.

- **Platform guard:** it refuses to delete or replace anything except IAM members and firewall rules. It keeps the
  grants the deploy account needs. It also refuses to create or update any `*_iam_policy` or `*_iam_binding`, or
  change an `attribute_condition`. Apply a refused plan by hand with `make platform`.
- **Deploy access:** GitHub has no Google Cloud key. Only this repo's main branch can sign in as `mh-deploy-sa`, which
  can give itself any role in the project. Checks, reviews, the guard and [merge approval](#run-lifecycle) protect it.
- **Outside images:** `deploy/edge.Dockerfile`, `images/harness-pi/Dockerfile` and the sample egress proxy's
  Dockerfile pin each outside image as `name:tag@sha256:<digest>`. A tag can move; the digest can't. The digest is
  the multi-platform index's, so builds work on amd64 and arm64. To update a pin, change the tag and take the new
  digest from `docker buildx imagetools inspect name:tag`. Use the top-level `Digest:` line, not a platform's.
  `tests/test_deploy.py` fails if an outside image lacks a tag or digest.
- **This repo's own checks:** `control-plane.yml` runs the tests across the runner's cores. On a pull request it
  posts the coverage of the changed lines, and fails only on a type error the change adds (`deploy/type_ratchet.py`).
  `security.yml` runs `pip-audit` and `npm audit` at high severity on a pull request that changes what is installed,
  and runs them, CodeQL and a scan of the sandbox image each night. The workflows download the Temporal CLI at a
  fixed version and check its hash. Dependabot opens weekly pull requests for minor and patch versions
  (`.github/dependabot.yml`).

### Updates and rollback

`boot.sh` installs the tools it needs without running a downloaded script. It downloads the linux amd64 release
archives of uv 0.12.5 and the Temporal CLI v1.10.0 from GitHub, checks each against a SHA-256 hash written in the
script, and unpacks them into `/usr/local/bin` (Temporal's real path is `/usr/local/temporal/bin`, with a symlink). A
wrong hash stops the boot, and the log names the file. The Ops Agent comes from Google's apt repository, with Google's
signing key in a keyring file (`signed-by=`), pinned to major version 2. If that install fails, the boot or update
logs it and goes on.

A normal deploy updates the VM by running `boot.sh` over SSH. Postgres, Temporal and running sandboxes stay up:

1. Tell System health the update started (`deploy_window started`), so a problem its restarts cause is the
   deploy's. It ends with `deploy_window ended`, saying `updated`, `rolled_back` or `failed`, and only when its
   start was sent. The update logs a failure to tell it and goes on.
2. Run `mh migrate` beside the services. Never restart the `mh-migrate` unit, because that stops the API services.
   A statement waits 5 seconds at most for a lock a running service holds, so the queries queued behind it never
   wait longer, and the migrate tries that migration again, up to 12 times (`migrations.locked`). Every try failing
   stops the update, which rolls back. The migrate sets a row rule again only on a table whose rule changed
   (`planner.row_rule_applied`): setting one takes a lock every query on the table waits behind.
   `tests/test_migrations_only_add.py` fails a migration that drops or renames what code still names, changes a
   column's type, makes a column required or adds a check, unless its `ALLOWED` list names it with why old code's
   writes still pass.
3. Rebuild changed images. Replace the gateway only if its commit, its unit or `gateway_serve.py` changed. A new
   gateway starts beside the old one, which finishes its calls.
4. Restart the event service, task service, planner, scheduler and worker, one at a time. Each must be healthy within
   60 seconds. The worker then has 60 more to show in Temporal's list of the `run-task` queue's pollers
   (`worker_polls`): one that crash-loops is active between its crashes, and never polls.

**Releases.** Each commit runs from a release of its own, `/opt/meta-harness-releases/<commit>`: a worktree of the
clone at `/opt/meta-harness`, with its own virtual environment. The units start from `/opt/meta-harness-current`, a
link to the running release. A process keeps the tree it started from until it restarts, so old code never reads a
new commit's files. An update makes the release first and moves the link once its migrations ran, before it
restarts anything, so an update that fails earlier leaves the running release as it was. A release is marked ready
only once its environment installed in full. The commit an update replaces, and rolls back to, is the one the link
names. The worker and the images unit start Python from the release's own path: Python finds its packages through
the path it was started by. Each release is in git's `safe.directory`, so System health can read its origin
remote. An update keeps the running release and the one it replaced, and removes the rest
(`deploy/vm/services.sh`). A command run by hand on the VM runs from `/opt/meta-harness-current`: the clone's own
environment is no longer updated.

**Gateway releases.** The gateway runs from a release too, `/opt/ai-api-unified-http-releases/<commit>`: a worktree
of its clone with its own environment and a copy of the launcher, so a slot never reads the meta-harness release
it started beside. It runs in one of two slots, `mh-gateway@1` and `mh-gateway@2`, and each slot's file
(`/etc/meta-harness/gateway-<slot>.env`) names its release. Each slot also listens on loopback on a port of its own,
8081 or 8082. `swap_gateway` in `services.sh` starts the idle slot and waits until its process listens on 8080 and
answers `/health` on its own port: on 8080 the kernel may hand the check to the old slot. It then enables the new
slot, and disables and stops the other one without waiting, whether it served or was restarting after a crash. A
slot still finishing an earlier swap's calls starts again once they end. The unit from before slots holds the port
alone, so the first swap stops it first and starts slot 1 once the port is free. A rollback puts the gateway back
after the other services, since it can wait minutes for running calls. It puts back the replaced release the same
way. A rollback of the first swap waits for the old unit to finish its calls while the slot serves, then checks
the clone out at the commit the old unit ran, stops the slots and starts the old unit once the port is free. An update keeps the releases the two slots name and removes the rest.

**When a deploy replaces the egress proxy.** Once the worker has restarted, `update_services` restarts `mh-egress`
when the proxy code (`samples/temporal-run-task/egress-proxy`), its unit or `samples/temporal-run-task/Makefile`
(which holds `EGRESS_ALLOW` and the image name) changed. `start_egress` in `stack.sh` then compares the running proxy
with what it would start: the image ID behind `$EGRESS_IMAGE`, `EGRESS_ALLOW` and `CONTROL_ALLOW`. A digest of them is
a label on the container. When they match, the proxy stays. When any differs, `start_egress` starts a new proxy beside
the old one, as `mh-egress-proxy-next`, and attaches it to every run's network under the name `mh-egress-proxy`. Once
it serves, the old proxy is renamed `mh-egress-proxy-retired-<time>` and the new one takes its name. Docker's DNS
follows the name. An old proxy that also answers to it as an alias is sent `SIGUSR1`, which closes its egress
listener, so a sandbox that tries it is refused and goes on to the new address. Either way a running sandbox's next
connection goes to the new proxy, and the old one keeps the connections it has open and its control listener. No task
waits for the replacement. The update then runs `stack.sh egress-retire` for the proxies retired before the worker
last started. It removes one as soon as it is stopped or has no open connection at two looks five seconds apart,
waiting up to a minute (`RETIRE_WAIT`). The worker reads the proxy's control address when it takes a run back, and it
restarted before this replacement, so the proxy this update retired stays for the next update. One still busy then
also stays, until an update finds it idle or six hours have passed since it retired. A rollback leaves a running proxy
as the update left it: an older `start_egress` would remove a proxy that differs, under every running sandbox. With
none running, the rollback starts one. The worker asks again over the moment of the rename, and takes every proxy off
a finished run's network. An update that changes none of those files leaves the proxy running. After the update, the
deploy reads the running proxy's image ID and settings and compares them with the expected ones. A difference fails
the update, the log names each setting that differs, and the rollback runs. Restarting a stopped proxy is not part of
the update.

**Rollback:** once `boot.sh` sets its rollback trap, a failed step puts back the earlier gateway commit and its
dependencies, points the link back at the earlier release and installs its units. It then restarts what the update
restarted (`deploy/vm/services.sh`). The update kept that release, so the rollback installs nothing for it. A commit
from before releases runs from the clone again, with its dependencies installed there.

- The database schema, environment file and App key files don't go back. Old code must work with them.
- A full boot has no rollback. After a rollback, the deploy still fails. VM metadata still names the failed commit, so
  a reboot before a fix starts that commit.

**VM replacement:** a new boot image or disk definition replaces the VM. A new machine type stops and resizes it. The
deploy first stops new tasks and waits for running ones, up to the longest profile's `max_minutes` plus ten. It then
continues, even if that interrupts tasks. If it can't reach the VM, it doesn't wait.

**The VM's size:** each deploy plans the VM at a size it works out first. It takes the `machine_type` input of a
manual Run workflow, else the size an admin asked for with the Scale and cost page's Restart button, else the size
the VM runs, so a merge never changes it. The release stack's `machine_type` default sizes only the first VM. The
deploy asks the VM for an admin's ask over IAP SSH (`deploy/vm/size.sh`, `mh deploy size`), which counts one of the
ask's three tries; a VM it cannot ask keeps its size. When Google Cloud cannot say what size the VM runs, the deploy
stops before it changes anything.

### Migrations and running workflows

Old and new code run together during an update, and old code uses the new schema after a rollback.

- **Migrations only add.** `mh migrate` applies each one once, in order and in its own transaction. A new column must
  allow null or have a default. Remove a column, table or event field in a later pull request, once no running code
  reads it.
- **Workflows must replay.** Use `workflow.patched("<change-id>")` to change which activities, timers, signals or
  child workflows run, or their order. In a later pull request, remove the old branch with `workflow.deprecate_patch`.
  First wait until no workflow from before the change is running. Record a history for each new path and keep the old
  ones. `tests/run_service/test_replay.py` tests them.

### Backups and recovery

The data disk has the only live copy of Postgres, Temporal's history, run workspaces and the gateway's files. Daily
snapshots are kept for 14 days, even if the disk is deleted.

- **Snapshot:** restoring a snapshot loses later changes. Follow `deploy/README.md`, and keep the old disk until the
  new one runs a whole task.
- **Database copy:** `make gcp-backup` saves and checks a copy outside the project, then prints the restore command.
  Only the current user can read it. It has no Temporal history, run workspaces or Secret Manager secrets.
  Keep `MH_GITHUB_TOKEN_KEY`, or restored GitHub connections won't work.

### Local development

`make up` and `make serve` start the control plane, except the worker. `make up` in `samples/temporal-run-task` adds
the worker, gateway and egress proxy. `make e2e` there uses a fake gateway. `make image-checks` runs this repo's
checks in a sandbox. If a check fails only there, fix the sandbox or image.

## Classes

The diagram shows the central base classes and protocols, and the tables list Muxxy's other classes and the records
they pass. Both leave out:

- code written as modules of functions: FastAPI services (`create_app`), Temporal activities and the database
  stores;
- API request models (`BaseModel`), exceptions and log formatters;
- protocols that only type an argument, though Parent names the ones a class meets;
- helpers private to one module, except `_Loop`, and fakes used in tests.

`Workflows` only types an argument, but it is listed because the supervisor reads Temporal through it.

### Base classes

- **`CodeHost`** (`code_hosts/base.py`) is the interface to the code host: repos, branches, pull requests, checks,
  merges and workflow files. `GitHub` is its one adapter, and `code_hosts.of(work)` gives it for a piece of work.
- **`Tracker`** is the interface to one issue tracker. Each adapter implements it, and Muxxy picks the adapter by goal
  or issue. `MakesEpics` and `ListsPeople` are optional. `WithOwn` combines a goal's tracker with Muxxy's own and
  forwards other calls, such as `people()`, to the goal's tracker.
- **`Remedy`** is an action the supervisor can take on a stuck task. `rules.decide` names the remedy by its ID.
  `Drive` is the base for remedies that send a task back to the queue. `Stronger` is the base for those that also
  use the complex tier.
- **`Stage`** is a step of `outbound.prepare`, which checks or changes text before it is posted. Its subclasses run in
  this order: `Redact`, `Deslop`, `Inert`, `Fit`, `Stamp`.

A solid line is inheritance. A dashed line means that a class has the protocol's methods without inheriting from it.

```mermaid
classDiagram
    direction TB
    class Tracker {
        <<protocol>>
        +list_open()
        +create_issue()
        +set_status()
    }
    class MakesEpics {
        <<protocol>>
        +create_epic()
    }
    class ListsPeople {
        <<protocol>>
        +people()
    }
    class GitHubTracker
    class JiraTracker
    class OwnTracker
    class WithOwn
    class Remedy {
        +of()
        +tries()
        +apply()
    }
    class Drive
    class Stronger
    class Stage {
        +applies()
        +run()
    }

    GitHubTracker ..|> Tracker
    JiraTracker ..|> Tracker
    OwnTracker ..|> Tracker
    WithOwn ..|> Tracker
    GitHubTracker ..|> MakesEpics
    JiraTracker ..|> MakesEpics
    WithOwn ..|> MakesEpics
    GitHubTracker ..|> ListsPeople
    JiraTracker ..|> ListsPeople
    OwnTracker ..|> ListsPeople
    Remedy <|-- Drive
    Drive <|-- Stronger
```

### Other classes

Each table covers the files directly in one package. Package and module paths start at `src/meta_harness/`, except
`images/harness-pi/server`. "Meets" means the class has the protocol's methods without inheriting from it. A class
name used more than once in the code has its module beside it.

#### Top-level modules (`src/meta_harness`)

| Class | Parent | Purpose |
|---|---|---|
| `AppConfig` | none (dataclass) | Identifies one owner's GitHub App and its key file. |
| `AsyncRetryTransport` | `httpx.AsyncBaseTransport` | Retries transient failures of async HTTP clients. |
| `Conversation` | none | Holds one spoken conversation with a model open: passes sound and frames, records its cost as it grows and ends it at a spend limit. |
| `GitHubApps` | none | Gets installation tokens and makes GitHub REST calls. |
| `Migration` | none (dataclass) | Identifies a component's database migration file. |
| `Down` | none (dataclass) | Names an outside system that is down, since when, and how that is known. |
| `Health` | `dict` | Holds every outside system's state at one reading. |
| `Policy` | none (dataclass) | Sets HTTP retry attempts, delays and the overall deadline. |
| `Seen` | none (dataclass) | Records one give-up or success of an outside system. |
| `State` | none (dataclass) | Says whether one outside system is down, since when, and when it recovered. |
| `System` | none (dataclass) | Names one outside system, what it holds up and its status page. |
| `Reporter` | `logging.Handler` | Sends reportable log records as `service_problem` events. A library line that Muxxy's code logs again with its cause (`problems.SAID_AGAIN`) is not sent. |
| `RetryTransport` | `httpx.BaseTransport` | Retries transient failures of synchronous HTTP clients. |
| `Settings` | none (dataclass) | Holds the GitHub user connection's client credentials and token key. |
| `Socket` (`inbound.py`) | none | Reads and writes a WebSocket a caller opened on a service. A caller who has gone is a value it returns. |
| `Socket` (`remote.py`) | none | Holds an open WebSocket to another system, with the two errors every call to one has. |

#### `code_hosts`

| Class | Parent | Purpose |
|---|---|---|
| `CheckRun` | none (dataclass) | Describes one check run on the code host and how it ended: passed, failed or stopped, with why. |
| `ChecksState` | none (dataclass) | Summarizes a commit's checks and names those that failed. |
| `GitHub` | none; meets `CodeHost` | Calls GitHub for one piece of work, with the access its `Work` acts as. |
| `Published` | none (dataclass) | Returns the branch, commit, files and pull request `publish` made. |
| `PullRequest` | none (dataclass) | Describes a pull request's state and commits. |
| `Release` | none (dataclass) | Describes a repo's published release: its tag, page and time. |
| `Ticket` | none (dataclass) | Holds an issue's text and checks, read for a task. |
| `WorkflowChange` | none (dataclass) | Identifies an exact change to workflow files by digest. |

#### `config`

| Class | Parent | Purpose |
|---|---|---|
| `Job` | none (dataclass) | Describes a job that models do, and what it requires. |
| `Kind` | none (dataclass) | Defines a configuration kind, its first version and its checks. |

#### `costs`

| Class | Parent | Purpose |
|---|---|---|
| `Cost` | none (dataclass) | Stores one day's cost for a source, item and other dimensions. |

#### `edge`

| Class | Parent | Purpose |
|---|---|---|
| `Directory` | none | Decides who may sign in and who is an admin. |

#### `events`

| Class | Parent | Purpose |
|---|---|---|
| `CommitSignal` | none | Wakes tail handlers when an event append commits. |
| `EventClient` | none; meets `Events`, `EventReader` | Sends and reads events through the event service. |
| `EventType` | none (dataclass) | Defines an event version's schema and retention class. |
| `NewEvent` | none (dataclass) | Carries an event to append. |

#### `outbound`

| Class | Parent | Purpose |
|---|---|---|
| `Checked` | `str` | Marks text that came through `prepare`, with its context. |
| `Context` (`outbound/__init__.py`) | none (dataclass) | Tells stages a text's destination, kind, source and provenance. |
| `Deslop` | `Stage` | Runs the writing pass on model-written text, titles included. |
| `Fit` | `Stage` | Cuts text to the destination's limit. |
| `Inert` | `Stage` | Stops GitHub mentions and issue-closing references from acting. |
| `Redact` | `Stage` | Redacts credentials when the task policy turns redaction on, or the text's `Context` asks. |
| `Result` | none (dataclass) | Returns a stage's text and what it did. |
| `StageOutcome` | none (dataclass) | Records what one stage did, for the caller's report. |
| `Stamp` | `Stage` | Adds the provenance line last. |

#### `planner`

| Class | Parent | Purpose |
|---|---|---|
| `Answered` | none (dataclass) | Returns an Overview answer, its suggested steps and cost. |
| `Cache` | none | Briefly keeps the last successful reading of goal costs. |
| `Check` (`planner/check_limits.py`) | none (dataclass) | Names a check whose time limit is too low, with its limit and its usual time. |
| `Draft` | none (dataclass) | Suggests a goal from issues that share a label. |
| `GoalsClient` | none | Calls the planner's goal endpoints. |
| `Known` | none (dataclass) | Gives the enrichment model what is known about a goal. |
| `Narratives` | none | Serves stored narratives, rewriting in the background when facts change. |
| `NewGoal` | none (dataclass) | Carries the values for creating a goal. |
| `NextSteps` | none | Serves stored next steps, rewriting in the background when facts change. |
| `Overview` | none | Keeps one Overview's report and its daily model costs. |
| `Overviews` | none | Keeps each owner's `Overview` separate, plus one over every goal. |
| `Proposal` | none (dataclass) | Returns a proposed goal statement, its additions, questions and cost. |
| `Repo` | none (dataclass) | Describes a registered repo, its tracker and its checks. |
| `Reads` | none (dataclass) | Names the planner's own reads a conversation's tools answer from: the goal list, a goal's row, its plan and the search. |
| `Session` | none (dataclass) | Holds what one conversation's tools share: what they read through, the needs Muxxy described, the tools called, the goal or task the conversation is on and whether its console runs commands. |
| `Command` | none (dataclass) | One thing the console can do, as the console told a conversation: its id, label and sentence, what it takes and may be given, whether it asks first and whether it changes anything. |
| `Console` | none (dataclass) | Holds the console's side of one conversation's commands: the commands it sent, whether the person has spoken since the last one, the question not yet answered (`Asked`) and each run the console has yet to answer. |
| `Found` | none (dataclass) | Names the goal or the task a conversation's call was about, by its kind, its id and the title on its own row. |
| `Turns` | none (dataclass) | Follows the model's replies in a conversation and says whether a turn that ended was its whole answer to what the person last said. |
| `Took` | none (dataclass) | Holds what the planner made of one call in a conversation, and nothing the call was given. It names what the call was about (`Found`), the command, which of an amount and words it carried, and why it did not run. |
| `Line` | none (dataclass) | One thing Muxxy understood in a conversation, with none of the words. It is both the `understood` frame and a row of `planner.talk_line`, and holds its sentence for the person (`says`). |
| `Sized` | none (dataclass) | Reports an issue's size, missing parts and suggested split. |
| `Sound` | none (dataclass) | Separates a plan's sound part from what is left out. |
| `SpecDraft` | none (dataclass) | Returns a goal title and statement drafted from a specification. |
| `SweepResult` | none (dataclass) | Reports what a sweep did with a goal's issues and tasks. |
| `Title` | none (dataclass) | Returns a model-written goal title and its cost. |
| `Told` | none (dataclass) | Describes the status and comment to send to an issue. |
| `TooLow` | none (dataclass) | A repo's time limits that are too low: each check once, the tasks that wait on them, the goal its need is under and the open issue that raises each. |
| `Tool` | none (dataclass) | Names one thing Muxxy can find out in a conversation: its schema and what answers a call. |
| `Who` | none (dataclass) | Identifies an issue's assignee and where the name came from. |
| `Written` (`planner/overview.py`) | none (dataclass) | Returns an Overview report and its cost. |
| `Written` (`planner/updates.py`) | none (dataclass) | Returns a goal update and its cost. |

#### `run_service`

| Class | Parent | Purpose |
|---|---|---|
| `_Loop` | none | Carries pull request, head and spend through the review loop. |
| `ActingInterceptor` | `Interceptor` | Sets the acting operator around each Temporal activity. |
| `Again` | none (dataclass) | Reports the checks run again on a commit, and the workflow runs GitHub refused. |
| `Attempt` | none (dataclass) | Records one attempted candidate and how its outcome was read. |
| `AttemptRecord` | none (dataclass) | Records a run in the run table and an event. |
| `Base` | none (dataclass) | Reports base-branch checks, including those this look reran. |
| `BaseChecksRequest` | none (dataclass) | Names the base and sandbox for running checks. |
| `BaseChecksResult` | none (dataclass) | Reports failed base checks, and whether any lack a result. |
| `BaseHealth` | none (dataclass) | Reports base checks to workflows from before `base-repair`. |
| `BaseHealthRequest` | none (dataclass) | Asks for base checks in workflows from before `base-repair`. |
| `BaseRepair` | none (dataclass) | Tells a merge the base's state and how long to wait. |
| `BaseRepairRequest` | none (dataclass) | Asks about the base before a task merges. |
| `BaseRequest` | none (dataclass) | Asks to bring base commits into a pull request's branch. |
| `BudgetHold` | none (dataclass) | Marks a running task as waiting on an operator, or not. |
| `Candidate` | none (dataclass) | Pairs a harness profile with a model for a run. |
| `ChecksRequest` | none (dataclass) | Asks for the checks on a commit, with the pull request whose head may have moved. |
| `ChecksResult` | none (dataclass) | Reports how a commit's checks ended, or that they're pending, with the base's failures and the stopped checks apart. |
| `CleanupResult` | none (dataclass) | Reports a run's grant spend after its cleanup. |
| `CommentRequest` | none (dataclass) | Asks to comment on a task's pull request. |
| `DeliverRequest` | none (dataclass) | Carries an operator's message to a run. |
| `Earlier` | none (dataclass) | Holds what a task ran again before: re-runs since a person's retry, and starts at a commit. |
| `FailedBaseCheck` | none (dataclass) | Describes a failed base check and its final output. |
| `FailedCheck` | none (dataclass) | Gives a fix run a failed check's summary and log, or the time limit that stopped it. |
| `FollowUpsRequest` | none (dataclass) | Asks which findings concern code an earlier review passed. |
| `GoalBudget` | none (dataclass) | Gives a run its goal's budget and current spend. |
| `HarnessRequest` | none (dataclass) | Carries the inputs for a harness run. |
| `HarnessResult` | none (dataclass) | Returns the harness server's outcome and usage for a run. |
| `LoopPromptRequest` | none (dataclass) | Carries what review, fix and already-done prompts are built from. |
| `MergeChecksRequest` | none (dataclass) | Asks to wait for a merge commit's checks. |
| `MergeRequest` | none (dataclass) | Asks to merge a pull request at its reviewed head. |
| `MergeResult` | none (dataclass) | Reports whether a pull request merged, or what stopped it. |
| `OperatorMessage` | none (dataclass) | Carries an operator's message or stop request to a task. |
| `PostReviewRequest` | none (dataclass) | Asks to post a review on a pull request. |
| `PreparedRun` | none (dataclass) | Returns a task's prompt and any pinned candidates. |
| `Provenance` | none (dataclass) | Identifies where an outbound post came from. |
| `PublishedRecord` | none (dataclass) | Records a task's published branch and pull request. |
| `PublishRequest` | none (dataclass) | Asks the publish activity to publish a run's work. |
| `PublishResult` | none (dataclass) | Returns the publish activity's branch and pull request. |
| `Resources` | none (dataclass) | Limits the resources of one per-run sandbox. |
| `RestartRequest` | none (dataclass) | Names the pull request and branch to close before starting over. |
| `ResumeState` | none (dataclass) | Gives a requeued task its pull request and earlier runs, and the run a retry goes on from. |
| `ReviewPolicy` | none (dataclass) | Holds the review rules and available reviewer candidates. |
| `RouteRecord` | none (dataclass) | Records a routing decision in its table and an event. |
| `RouteRequest` | none (dataclass) | Gives the router a prompt, floor, ceiling and task. |
| `RouteResult` | none (dataclass) | Returns the router's tier, candidates and confidence. |
| `RunPromptRecord` | none (dataclass) | Records one run's prompt, kind and template. |
| `RunProvenance` | none (dataclass) | Records where one run of a task came from. |
| `RunTask` | none | Runs a task as a Temporal workflow. |
| `RunTaskInput` | none (dataclass) | Starts a `RunTask` workflow, without secrets. |
| `RunTaskResult` | none (dataclass) | Returns a workflow's outcome, attempts and spend. |
| `Sandbox` | none (dataclass) | Gives a sandbox's address, token and control proxy. |
| `Section` | none (dataclass) | Holds a pull request description's summary and its source. |
| `SecurityRequest` | none (dataclass) | Names the workflow change or pull request to review. |
| `SecurityResult` | none (dataclass) | Says whether a review passed, is needed or can't give a verdict. |
| `SecurityVerdict` | none (dataclass) | Carries a security review's verdict on its exact subject. |
| `StoppedCheck` | none (dataclass) | Names a check that stopped, why, its time limit, its usual time and the step that was running. |
| `TaskOrigin` | none (dataclass) | Identifies a task's goal, issue and parent task. |
| `TaskSpec` | none (dataclass) | Gives `RunTask` a task from the task service. |
| `TaskStatusRequest` | none (dataclass) | Asks to set a task's status, reason and pull request. |
| `Verdict` | none (dataclass) | Holds a kept security review's result, findings and reviewer. |

#### `scheduler`

| Class | Parent | Purpose |
|---|---|---|
| `Admission` | none | Decides which queued tasks to start, and starts them. |
| `AdmissionResult` | none (dataclass) | Reports the tasks an admission pass changed or held. |
| `Hold` | none (dataclass) | Explains why an admission pass didn't start a task. |

#### `supervisor`

| Class | Parent | Purpose |
|---|---|---|
| `CheckFailure` | none (dataclass) | Says whose a pull request's check that did not pass is, the next step, and the cause. |
| `Decision` | none (dataclass) | Says who has a task, why, and what comes next. |
| `Facts` | none (dataclass) | Gives `rules.decide` the state of a task. |
| `PassResult` | none (dataclass) | Reports what a supervisor pass did. |
| `Reviews` | none (dataclass) | Summarizes the results of a task's reviews. |
| `Standing` | none (dataclass) | Holds a task's situation as saved by the last pass. |
| `Supervisor` | none | Checks open tasks and applies remedies to stuck ones. |
| `TemporalWorkflows` | none; meets `Workflows` | Reads the state of a task's workflow from Temporal, and cancels it when the task's pull request ended outside Muxxy. |
| `WorkflowUnreachable` | `OutsideError` | Says Temporal did not take the supervisor's cancel of a task's workflow. |
| `Workflows` | `Protocol` | Gives the supervisor the state of a task's workflow, and stops its run when its pull request ended outside Muxxy. |

#### `supervisor/remedies`

| Class | Parent | Purpose |
|---|---|---|
| `CancelForGoal` | `Remedy` | Cancels an ended goal's unstarted task, or a canceled goal's running one. |
| `Context` (`supervisor/remedies/__init__.py`) | none (dataclass) | Gives a remedy the task, decision and supervisor's clients. |
| `EndAtPullRequest` | `Remedy` | Ends a task with no running workflow to match its merged or closed pull request. |
| `EndHold` | `Remedy` | Ends a budget hold when no allowed raise can lift it. |
| `FixAgain` | `Stronger` | Repeats the review loop, with its fix runs routed to the complex tier and its first fix run told the earlier rounds. |
| `Merge` | `Drive` | Sends a task back to merge its pull request. |
| `Outcome` (`supervisor/remedies/__init__.py`) | none (dataclass) | Reports what a remedy did and what comes next. |
| `RaiseLimit` | `Remedy` | Raises a held task's spend limit within its bounds. `will_raise` is the one rule for whether it will, and `for_page` serves it. |
| `Recover` | `Remedy` | Requeues a task without a workflow, or finishes its requested cancellation. |
| `Retry` | `Drive` | Runs a task again after a failure on the system's side. |
| `RetryStronger` | `Stronger` | Runs a failed task again on the complex tier. |
| `Review` | `Drive` | Sends a task back for another review. |
| `StartOver` | `Drive` | Closes the pull request and restarts from the current default branch. |
| `StopAtPullRequest` | `Remedy` | Stops the run of a task whose pull request merged or closed outside Muxxy, so the run ends the task as that end. |
| `Wait` | `Remedy` | Leaves a task alone until the next supervisor pass. |

#### `tasks`

| Class | Parent | Purpose |
|---|---|---|
| `Caller` | none (dataclass) | Identifies a Task API caller and the actor for audit events. |
| `NewTask` | none (dataclass) | Carries the values for creating a task. |
| `TaskClient` | none; meets `TaskPages` | Calls the Task API to create, read and change tasks. |

#### `trackers`

| Class | Parent | Purpose |
|---|---|---|
| `Connections` | none | Shares Jira's HTTP client for each event loop among adapters. |
| `Issue` | none (dataclass) | Holds an issue's content and state in one common form. |
| `Marked` | none | Remembers labeled issues to avoid repeating label calls. |
| `Setting` | none (dataclass) | Describes a tracker setting in the console form. |
| `Site` | none (dataclass) | Holds the Jira site's configuration and project settings. |
| `Source` | none (dataclass) | Says which repos and tracker settings a goal uses. |
| `Supported` | none (dataclass) | Registers a tracker, its settings and its adapter builder. |
| `Trackers` | none; meets `MakesEpics`, `IssueWriter` | Sends calls to the right tracker by issue, goal or default. |

#### `images/harness-pi/server` (TypeScript)

| Class | Parent | Purpose |
|---|---|---|
| `EventLog` | none | Keeps run events in memory and notifies listeners. |
| `Harness` | none | Manages pi and the runs in its sandbox. |
| `RunRecord` | none | Records a run's actions for a fallback summary. |
