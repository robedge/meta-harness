# Muxxy

*The Open Meta-Harness for Converting Ideas to Deployed Code, at Scale*

**You state a goal. Muxxy plans the work, writes the code, and reviews and fixes it until it can merge.**

[![control plane](https://github.com/davecthomas/meta-harness/actions/workflows/control-plane.yml/badge.svg?branch=main)](https://github.com/davecthomas/meta-harness/actions/workflows/control-plane.yml)
[![end-to-end](https://github.com/davecthomas/meta-harness/actions/workflows/e2e.yml/badge.svg?branch=main)](https://github.com/davecthomas/meta-harness/actions/workflows/e2e.yml)
[![deploy](https://github.com/davecthomas/meta-harness/actions/workflows/deploy.yml/badge.svg?branch=main)](https://github.com/davecthomas/meta-harness/actions/workflows/deploy.yml)
[![version](https://img.shields.io/github/v/release/davecthomas/meta-harness?sort=semver&label=version)](https://github.com/davecthomas/meta-harness/releases/latest)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![Node 22](https://img.shields.io/badge/node-22-5FA04E?logo=nodedotjs&logoColor=white)
![Temporal](https://img.shields.io/badge/workflows-Temporal-000000?logo=temporal&logoColor=white)
![Google Cloud](https://img.shields.io/badge/runs%20on-Google%20Cloud-4285F4?logo=googlecloud&logoColor=white)

Coding agents write code in minutes. The slow part is now the decisions around
the code: how to split a hard problem, which model to give each piece, whether
a change is good enough to merge, and what to do when a run stops. With a
coding agent in a terminal, a person makes every one of those decisions.

Muxxy makes those decisions. For each goal, it:

- **Breaks the problem down.** A planning agent reads your repos and turns the
  goal into small tasks in dependency order, each sized for one pull request.
- **Pairs each task with the right model.** A router picks the model and agent
  harness that fit the task's difficulty, and switches to a stronger one when
  a run fails.
- **Runs the work in parallel.** Each task runs in its own isolated sandbox.
- **Reviews and fixes its own work.** A second model reviews every pull
  request, and fix runs correct the findings that would make main worse.
- **Acts when a task stops.** The Task Manager takes the next step itself: it
  resolves the conflict, reruns the check or tries a stronger model.
- **Asks only for your decisions.** Approving a plan or raising a budget comes
  with a button that does it.

Muxxy is built with Muxxy. Problems found while running it become goals in
its own console.

---

## Contents

- [First principles](#first-principles)
- [Key innovations](#key-innovations)
- [What makes it different](#what-makes-it-different)
- [Features](#features)
- [How a goal becomes merged code](#how-a-goal-becomes-merged-code)
- [Architecture](#architecture)
- [Domain model](#domain-model)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Command line](#command-line)
- [Development](#development)
- [Deployment](#deployment)
- [Security](#security)
- [Versioning and releases](#versioning-and-releases)
- [Contributing](#contributing)
- [License](#license)

## First principles

Muxxy follows these rules:

1. **Every merge makes main better.** A pull request merges when main is
   better with it than without it. Quality is accretive: it comes from
   layering pull requests over time, and no single pull request has to be
   perfect.
2. **Muxxy owns a stopped task.** It takes the next step without asking, as
   far as the goal's autonomy setting allows: it resolves a conflict, reruns a
   flaky check or tries a stronger model. It never repeats a failing step
   without limit: it reruns a task at most three times, then asks you.
3. **Finished work is not redone.** A commit that passed review is not
   reviewed again, and a retry continues from the task's open pull request.
4. **The decisions that are yours stay yours.** Muxxy asks you only for a
   decision or a permission that is yours to give, and shows you only what
   helps you make it. Each decision Muxxy made is listed with the facts it
   used and its reason. You can always decide differently: the recommended
   action is one of several you can take.
5. **Every goal has a budget and every task a spend limit.** A goal stops at
   its budget plus an overage, 10% unless you change it. The Task Manager may
   raise one task's limit once, to at most twice its size, when the goal's
   budget can cover it. Past that it asks you.
6. **Muxxy works with each repo's own checks and deploy.** It reads their
   results before it runs anything itself. A change is done when the repo's
   own deploy reports it live.

The **Goal Planner** applies these rules to decide what work a goal needs.
The **Task Manager** applies them to get each task merged, and acts when a
task stops. When it needs a decision from you, it lists the actions you can
take, the recommended one first.

The rules in full are in the design's
[How Muxxy decides](docs/technical-design.md#how-muxxy-decides) section.

## Key innovations

1. **Adversarial plan review: a skeptical second model finds a plan's gaps,
   and the planner fixes them.** A wrong plan is expensive, because every task
   built on it is paid for. A model that checks its own plan tends to miss its
   own mistakes. So a planning agent drafts the work as sized,
   dependency-ordered tasks. When you turn on adversarial plan review in New
   goal, a second model looks for the plan's errors, and the planner fixes
   what it finds. New goal starts with your last choice. Both are paid model
   runs, within the planning spend limits set in configuration. You approve
   one plan, with its open questions and its spend limit beside the button.
2. **A review sorts findings by whether they make main worse.** A review that
   requires a perfect change can repeat for many rounds. So a reviewer on a
   different model from the author sorts each finding by one test, whether it
   would make main worse. A finding that would make main worse goes to a fix
   run. Any other becomes a follow-up for a later pull request, and never
   blocks this one.
3. **Muxxy fixes stopped tasks without you.** Without it, a task stopped by a
   conflict, a flaky check or a spent limit waits for a person to fix it.
   Muxxy's Task Manager checks every open task about once a minute and takes
   the first step that applies, in a fixed order: merge it when the goal
   allows, remove what blocks the merge, fix the findings, try a stronger
   model. It tries each step a bounded number of times. It asks a person only
   after those steps fail, and every ask comes with the button that does it.
4. **Checks and deploys come from the repo itself.** A repo's CI, deploy and
   security alerts already report whether a change is good. Running a second
   copy pays for the same checks twice. So Muxxy reads the repo's CI results before it runs
   anything itself. A base branch that passed the repo's checks is not checked
   again, and a failing one gets one task that fixes it. A pull request whose
   only failed checks also fail on the base goes on to review with no fix run.
   A fix run starts from the failed job's own log. A task ends when the repo's
   deploy reports the change live. A repo's security alerts become issues, one
   for each change that fixes them.
5. **Muxxy measures dollar-hours per successful task.** A price per token does
   not show what a finished change cost in money and time. So Muxxy multiplies
   every attempt's dollars by its hours, failures included, and divides by the
   number of tasks that succeeded. A router sends each task to the model and
   harness that fit its difficulty, using tiers you edit in configuration. The
   Performance page ranks that figure against measured harness and model
   pairs.

## What makes it different

A coding agent in a terminal still needs a developer at the keyboard: to break
the work down, choose the model, prompt, watch, review the diff, and fix what it
missed. Muxxy does each of those steps itself.

### Agentic planning

- **A goal becomes a plan.** Write the goal in a sentence or name a tracker
  label. A planning agent runs in a sandbox on your repos and drafts the work as
  issues in dependency order. Each issue names the paths it changes.
  It also states the outcome a reviewer checks and the commands that prove it done.
- **The planner sizes every issue first.** One too large for a single pull request is split
  into parts that run in its place, and the original closes when they finish.
- **The planner checks its own plan.** It lists the gaps that need your decision, and
  drafts a revised plan for the gaps it can settle itself, for you to accept in one
  click.
- **Change a running goal.** The goal page's **Change goal** button adds issues
  or describes a change. A described change revises the plan, and the tasks
  already running go on.

### Model routing

- **Each task gets a difficulty tier.** A classifier model reads the task and picks
  a tier. The shipped classifiers are OpenAI Decisions, Gemini Decisions and Claude
  Haiku, each from a different provider, and when one fails the next tries. The
  shipped tiers are `standard`, for a change inside one module, and `complex`, for
  cross-module changes, migrations, concurrency and security work. An issue's size
  sets the lowest tier it can get.
- **Each tier is an ordered list of candidates.** A candidate is a harness profile
  and a model, run at the tier's thinking level. For example, `standard` runs the
  lean pi profile on Claude Sonnet or GPT-5.6, and `complex` runs the careful
  profile on Claude Opus or GPT-6. A candidate that fails passes the task to the
  next. When every candidate in a tier fails, the task moves up a tier.
- **The reviewer is never the author.** Review runs on a different model from the
  one that wrote the change.
- **Attempts can run in parallel.** Run a task on several candidates at once and
  pick the best result.
- **Cost per finished task.** Failed runs count toward it. You can compare models
  and profiles on what a merged change costs, and change the tiers to match.
  Tiers, with their profiles and models, are versioned configuration you edit in
  the console.

### Trust and limits

- **Review until clean.** Findings that would make main worse go to fix runs until
  a review finds none. Other findings go on the pull request as follow-ups. After the
  merge Muxxy files them as issues, one for each area of the code, ready for a later goal.
  Checks must pass again on the merge commit before a task closes.
- **Hard spend limits.** A goal stops at its budget plus its overage, and a task at its spend limit.
  A kill switch stops everything at once.
- **Isolation.** Each run is a sandbox with no code-host credentials. Only the
  control plane can push or merge. Muxxy stops a run that writes more than its disk
  limit, 10 GB by default.
- **A full record.** Every decision is an event you can trace, whoever made it.

### What it asks of you

The planner reports in a few plain sentences, in the tone and detail you set. Each
request comes with the button that does it, such as approving
the plan or raising the budget.

## Features

- **Trackers:** issues come from GitHub Issues or Jira, and the planner writes progress and
  pull request links back to them.
- **Goals that watch a label:** a goal started with **Watch a label** takes in each open issue
  with that label, now and as new ones appear. Muxxy plans and fixes each one, and looks for
  new issues every 5 minutes. The goal's budget is per month, and the goal ends once you press
  **Stop watching** and its work is done.
- **Goals in order:** a goal saved with **Start after** waits for the goals it names. It starts
  by itself once each one is met or canceled, so its plan starts from main as they left it. An
  ended goal's Next steps panel offers **Add follow-on goal**. It fills in New goal from the
  earlier goal, and the new goal's planner gets that goal's outcome and merged pull requests.
- **Parallel work:** tasks that touch the same files run one at a time, and a task waits for the issues it
  depends on. A task holds its files until its pull request merges or closes. A run that needs a change
  that has not merged yet ends early, and its task runs again once the default branch moves.
- **The Task Manager:** checks every open task about once a minute and acts on the
  ones that have stopped.
- **Merging:** goals that allow it merge on a clean review, and the rest wait for your approval.
- **Muxxy Health:** Muxxy keeps each problem its own services logged in the last week, sorts
  it as a defect, setup, outage or work problem, and sums it up in plain words. Problems with
  one cause, such as a missing GitHub App permission or a system that stopped answering, share
  one card that says what to do. Each sweep checks whether a problem still applies, and one
  that no longer does offers no buttons. A sysadmin files a defect as an issue and starts the
  goal that fixes it with one button each, or lets Muxxy do both for high defects. Muxxy checks
  a fix 24 hours after its deploy, and a problem that comes back reopens its issue.
- **Speak instead of typing:** a microphone on a goal's description, a note for the planner
  and a message to a running agent writes what you say. Your own model key pays for it.
- **Talk with Muxxy:** press the button in the header, or ⌘. (Ctrl+. on Windows and Linux), and Muxxy says what
  needs you. Ask about a goal, a plan or a task, or say what to do, such as "Pause it". Before it
  does most things that change something, such as merging, Muxxy asks and waits for a clear yes.
  Your own OpenAI key pays for it. Settings lists what Muxxy understood, with none of your words.
- **Questions about a task:** between runs, the task's page takes a question, and Muxxy
  answers from the task's issue, pull request and recent runs.
- **Costs:** the Performance page totals model costs by model, run type, goal, repository, user,
  label and pull request outcome. Each person sees their own goals' figures
  there, and an admin sees everyone's. The sysadmin's Costs page shows every user's model
  cost by the hour or the day, and narrows to the users picked. It opens on AI costs, and
  **All** adds the Google Cloud bill, totaled by cloud service. A folded section at the
  bottom compares Muxxy's cost with other coding harnesses.
- **Scale and cost:** the sysadmin's Scale and cost page lists each machine type the VM can run
  on. For each one it shows how many runs fit at once and its cost per day, month and task. It
  also says how many tasks would have waited at the busiest moment of the last 7 days.
  **Restart with new settings** moves the VM to the size picked, and the cost charts mark each
  change of the VM's size.
- **Operator console:** live goal boards, task timelines, a streaming terminal, diffs with line comments,
  checks, reviews, versioned configuration with rollback, a command palette and keyboard shortcuts.
  Every page updates from one stream of changes. A button stays busy until the page shows its
  result, and a failure shows beside it with what to do next.

## How a goal becomes merged code

```mermaid
flowchart LR
    G[Goal] --> P[Planner drafts a plan]
    P --> A{You approve}
    A --> T[Tasks queued]
    T --> S[Scheduler admits a task]
    S --> R[Agent runs in a sandbox]
    R --> PR[Pull request]
    PR --> C[Checks]
    C --> V[Review by a second model]
    V -- findings --> F[Fix run] --> C
    V -- clean --> M[Merge]
    M --> D[Checks on the merge commit]
    D --> Done[Task closed]
```

Every step is an event in the event service. The console shows each task's
steps as they happen, with the time and money each one took.

## Architecture

The components and the calls between them. An arrow means "calls" or "writes to".

```mermaid
flowchart TB
    subgraph people["People"]
        Console["Operator console<br/>React, Mantine"]
        CLI["mh command line"]
    end

    subgraph control["Control plane"]
        Edge["Edge<br/>sign-in, roles, routing"]
        Planner["Planner<br/>goals, plans, sweeps,<br/>needs, repo and Muxxy health"]
        Supervisor["Supervisor<br/>the Task Manager"]
        Tasks["Task service<br/>Task API, performance"]
        Scheduler["Scheduler<br/>admission, kill switch"]
        Run["Run service<br/>RunTask workflow"]
        Config["Configuration<br/>versioned"]
        Events[("Event service<br/>ordered record")]
        DB[("PostgreSQL")]
        Temporal["Temporal"]
    end

    subgraph sandbox["Per-run sandbox, no code-host credentials"]
        Harness["Harness server<br/>pi coding agent"]
        Egress["Egress proxy<br/>allowlist"]
    end

    Gateway["HTTP Gateway<br/>keys, model pin, spend limit"]
    Models["Model providers"]

    subgraph repo["Each repo"]
        Host["Code host<br/>branches, pull requests"]
        CI["Its own checks and deploy"]
        Alerts["Security alerts"]
    end
    Tracker["Tracker<br/>GitHub Issues, Jira,<br/>or its own"]

    Console --> Edge
    CLI --> Edge
    Edge --> Planner & Tasks & Scheduler & Config & Events
    Planner --> Tasks
    Planner --> Tracker
    Planner --> Alerts
    Supervisor --> Tasks
    Supervisor --> Run
    Scheduler --> Tasks
    Scheduler --> Run
    Run --> Temporal
    Run --> Harness
    Run --> Host
    Run --> CI
    Harness --> Egress --> Gateway --> Models
    CI --> Host
    Planner & Supervisor & Tasks & Scheduler & Run --> Events
    Planner & Supervisor & Tasks & Scheduler & Config & Events --- DB
```

Only the control plane writes to a code host, and nothing in a sandbox holds a
credential for one. A sandbox can connect only to the HTTP Gateway, through
the egress proxy.

| Component | Role | Code |
|---|---|---|
| Event service | The ordered audit record of every decision and step | `src/meta_harness/events/` |
| Task service | Accepts and tracks tasks; serves the Task API | `src/meta_harness/tasks/` |
| Planner | Plans goals, watches labels for new issues, turns issues into tasks, writes updates, follows pull requests to their end, and runs Muxxy Health | `src/meta_harness/planner/`, `src/meta_harness/health/` |
| Supervisor (the Task Manager) | Finds stuck tasks and moves them | `src/meta_harness/supervisor/` |
| Scheduler | Admits tasks by priority, concurrency, file overlap, dependencies and budget; owns the kill switch | `src/meta_harness/scheduler/` |
| Run service | Runs each task as a Temporal workflow: route, run, publish, review, fix, merge | `src/meta_harness/run_service/` |
| Edge | Serves the console and the REST API behind sign-in, with role checks | `src/meta_harness/edge/` |
| Operator console | React and Mantine web app | `console/` |
| Harness image | The sandbox: a harness server running the pi coding agent, with every model call sent to the gateway | `images/harness-pi/` |
| Configuration | Models, harness profiles, routing tiers, task policy, repos and trackers, versioned | `config/`, `src/meta_harness/config/` |

The HTTP Gateway (from `ai-api-unified-http`) is the only model endpoint a sandbox can reach. It holds the
provider keys. It also pins each run's model and enforces each run's spend limit.

## Domain model

The records Muxxy keeps:

```mermaid
classDiagram
    direction LR
    class Goal {
        statement
        repos
        autonomy
        budget
        status
    }
    class Plan {
        version
        drafts
        gaps
        source
    }
    class PlanReview {
        reviewer
        state
        findings
    }
    class Issue {
        ref
        paths
        acceptance checks
        depends on
    }
    class Task {
        status
        tier
        spend limit
        standing
    }
    class Run {
        kind
        candidate
        dollars
        hours
    }
    class PullRequest {
        head
        checks
        merge commit
    }
    class Review {
        round
        verdict
    }
    class Finding {
        blocking
        status
    }
    class Repo {
        standing checks
        deploy check
    }
    class BaseCheck {
        commit
        command
        passed
    }
    class Event {
        position
        type
        payload
    }

    Goal "1" *-- "many" Plan : versions
    Plan "1" o-- "0..1" PlanReview : reviewed by
    Goal "1" o-- "many" Issue : holds
    Issue "1" --> "0..1" Task : becomes
    Task "1" *-- "many" Run : task, review and fix runs
    Task "1" --> "0..1" PullRequest : opens
    PullRequest "1" *-- "many" Review : rounds
    Review "1" *-- "many" Finding
    Finding --> Run : a blocking one starts a fix run
    Goal "many" --> "many" Repo : works in
    Task "many" --> "1" Repo : changes
    Repo "1" *-- "many" BaseCheck : one for a commit and check
    BaseCheck --> Task : a failing one gets a fix task
    Task ..> Event : every step
    Run ..> Event
    Goal ..> Event
```

A goal's plan becomes issues when you approve it. Each issue becomes a task.
Runs attempt the task, and a finished run opens a pull request. Each of its
reviews' findings starts a fix run or goes to a later pull request. The console,
the costs and the Task Manager read the event each step records.

## Quick start

Run the control plane and the console on your machine.

**Prerequisites:** Python 3.12 with [uv](https://docs.astral.sh/uv/), Docker, the
[Temporal CLI](https://docs.temporal.io/cli), and Node 22.19 or later.

```bash
git clone https://github.com/davecthomas/meta-harness.git
cd meta-harness
cp .env.example .env      # set your GitHub App, your sign-in identity and model keys
uv sync
make up                   # Postgres and the Temporal dev server
make serve                # migrations, the console build, and every service
```

To run on the coding tools you already have, with no model keys, start everything with one
command instead of the last two:

```bash
uv run mh local           # the database, Temporal, every service, a worker and the console
```

For GitHub it uses your own sign-in: run `gh auth login` once, and Repos, Settings offers the repositories you can
push to. No GitHub App is needed unless you set `MH_GITHUB_APPS`.

It opens the console in your browser when everything is up; `--no-open` leaves that out. To keep the console in a
window of its own, install it from the browser: "Install Muxxy" in Chrome or Edge, "Add to Dock" in Safari.

It finds Claude Code, Codex and Cursor on your machine and runs tasks and model calls on the ones that are signed
in. It needs Docker and Node. The first launch makes two containers, Postgres and Temporal, and every later
launch starts one that is not running. Configuration, AI models shows each tool's state.

Open http://127.0.0.1:8300. Locally, the console signs you in as
`MH_CONSOLE_DEV_IDENTITY` from `.env`. Create a goal from **New goal**, or from the
command line:

```bash
uv run mh goal create --help
```

`make stop` stops the services, and `make down` stops Postgres and Temporal. `make console-dev`
serves the console with hot reload at http://127.0.0.1:5173.

To run real tasks you also need a GitHub App installed on your repos (`MH_GITHUB_APPS`), an HTTP Gateway,
and the harness image built. The end-to-end check in `samples/temporal-run-task` builds the images and runs
whole tasks against a fake gateway at no cost (`make e2e` there).

## Configuration

Settings that change behavior are versioned configuration. An admin edits them on
the console's **Configuration** page, which checks them when saved. At startup, a bad setting with a safe default falls back to that default and appears in the console's list of what needs you. Any other bad setting stops its service, with an error that names it. The shipped defaults are in
`config/`:

| File | What it sets |
|---|---|
| `models.json` | Model providers and models, for the router and the gateway |
| `harness_profiles.json` | Agent harnesses: image, tools, loop limits |
| `task_policy.json` | Routing tiers and their candidates, spend limits, review rounds and reviewers, and the Task Manager's remedies |
| `planner.json` | Planning, sizing, update tone and detail, suggested fixes |
| `repos.json` | The repositories tasks may run on |
| `trackers.json` | Issue trackers and their sites |
| `system_health.json` | Muxxy Health: filing and fixing Muxxy's own defects, when a defect is high, the monthly budget and the fix goals' level |
| `other_harnesses.json` | The coding harnesses the Costs page compares Muxxy with: each one's model and seat price |
| `machine_prices.json` | The machine types the Scale and cost page models: each one's CPUs, memory and hourly price |
| `output_limits.json` | The most output tokens a run asks each model for in one reply |
| `theme_labels.json` | The labels on issues Muxxy files with no goal, such as review follow-ups and security alerts, by the paths each label covers |

The last two change by pull request; the Configuration page doesn't edit them. Code never names
a model or a harness profile: both come from configuration.

## Command line

`mh` runs every service and calls the APIs:

| Command | Does |
|---|---|
| `mh goal create`, `list`, `get`, `plan`, `updates`, `sweep`, `pause`, `resume`, `cancel` | Create and steer goals |
| `mh task create`, `list`, `get`, `cancel` | Submit and inspect tasks |
| `mh events` | Serve, append to, read and tail the event record |
| `mh planner`, `mh scheduler`, `mh tasks`, `mh run`, `mh edge` | Run each service |
| `mh migrate` | Apply every component's schema migrations |

`uv run mh <command> --help` describes each one.

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check src tests
MH_DATABASE_URL=postgresql://mh:mh@127.0.0.1:5444/mh uv run pytest -q

cd console && npm ci && npm test && npm run typecheck && npm run build
cd images/harness-pi && npm ci && npm test && npm run typecheck
```

Tests marked `db` need Postgres from `make up` and skip without it. No test calls a model provider, the
real gateway, GitHub or Google Cloud.

CI runs on every pull request:

- **control plane**: the linters and the full test suite against a real Postgres, plus the console's
  tests and build.
- **zero-cost end-to-end check**: builds the images and runs whole tasks through the RunTask workflow, the
  sandbox and the egress proxy, against a fake gateway.
- **sandbox runs this repo's checks**: this repo's own checks run inside the sandbox image, as an agent
  runs them.

A pull request that touches only the console's source or the docs skips the last two, since a change
there can't affect them.

## Deployment

Every merge to `main` deploys itself to Google Cloud through
[`.github/workflows/deploy.yml`](.github/workflows/deploy.yml), once `main`'s checks pass at that commit.
One deploy runs at a time: it ships its own commit, and the newest merge waits behind it and deploys next.
A merge deploys nothing when only documentation changed since the commit production runs. A deploy:

1. The **platform** Terraform stack (network, identities, secrets) applies when its plan changes, and a
   guard refuses any plan that would destroy what the deployment must keep.
2. The **release** stack updates the running VM to the commit in place. Services restart one at a time.
   Running sandboxes stay up, and each run reconnects once the worker is back.
3. A smoke task runs through the deployed system. A failed boot rolls the VM back, and a failed deploy
   opens an issue to fix it.

A deploy keeps the VM's machine type unless an admin picks another on the Scale and cost page or a
manual deploy names one. A new size stops and starts the VM, after running tasks get time to finish.
At boot, the VM's memory sets how many runs it holds at once.

The deployment's own settings are in a git-ignored file and a repository secret, outside the
repository. [`deploy/README.md`](deploy/README.md) covers setting up a new project, `make platform`,
`make deploy` and `make deploy-status`.

## Security

- **Only the control plane writes to the code host.** A sandbox gets a read-only clone token for its
  task's repo. Pushing, pull requests, reviews and merges go through the run service, so a prompt
  injection inside a run cannot reach GitHub.
- **Sandboxes hold no secrets.** Model calls go through the gateway on a per-run grant. Provider keys stay
  in the gateway, and outbound traffic passes through an egress proxy.
- **Images take current security fixes.** The sandbox, edge and egress proxy images upgrade their OS
  packages at build, and Dependabot opens a pull request for newer base images each week.
- **Repo details follow GitHub access.** The Repos page shows a regular user a repo's checks and last
  deploy only when their own GitHub access reaches that repo.
- **Workflow changes get a second check.** Muxxy pushes a change to a repo's workflow files only after
  a person approves that exact change, or, at the Assertive and YOLO levels, after a model other than
  the one that wrote it passes it in a security review.
- **Each person sees their own work.** The database itself lets a regular user read only their own
  goals and what belongs to them, whatever a query asks for. An admin sees everyone's.
- **Every decision is an audit record**, whoever made it.
- **Sign-in** is Google identity. A sysadmin invites each person on the Users page, as a regular
  user or an admin.
- **Every goal has a budget and every task a spend limit.**

Report a vulnerability privately through
[GitHub security advisories](https://github.com/davecthomas/meta-harness/security/advisories/new).

## Versioning and releases

Pull requests never set a version. The deploy computes each commit's version from `main`'s history:
a base in [`VERSION`](VERSION), with a minor bump for each feature and a patch bump for each fix since
([`versioning.py`](src/meta_harness/versioning.py)). A pull request's title names its kind
(`feat/…`, `fix/…`, or `chore`, `docs`, `test`, `ci`). Each successful deploy publishes a
[release](https://github.com/davecthomas/meta-harness/releases) of the version it put into production.

## Contributing

Work arrives as goals and issues, and Muxxy does much of it itself. People and agents follow
the same rules, in [`AGENTS.md`](AGENTS.md):

- Branch and open a pull request. Keep to the paths the issue names.
- Retry transient failures before reporting them, and say how to resolve every error.
- Migrations only add, and event schemas never change once merged.
- Changes to a running workflow go behind a patch, with a recorded history the replay test checks.

## License

Muxxy is licensed under the [Apache License 2.0](LICENSE). Copyright 2026 Dave Thomas; see
[`NOTICE`](NOTICE).
