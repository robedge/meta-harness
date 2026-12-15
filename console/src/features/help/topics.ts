// What Help says, topic by topic, in reading order on its one page: what Muxxy does, then setting it up, then
// each thing a person does with it, in the order they do it. The topics for the sysadmin come last and say so.
// A topic says only what the code does today, and names each button, field and page as the screen does. A
// change to one of those, or to what Muxxy does, updates its topic here.
//
// A string may hold `code` and links: [words](#slug) to another topic, [words](/path) to a page of the console.
// HelpPage.test.tsx fails a link that leads nowhere.

export type Block =
  | { kind: "heading"; text: string }
  | { kind: "text"; text: string }
  | { kind: "steps"; items: string[] }
  | { kind: "list"; items: string[] }
  | { kind: "terms"; items: [string, string][] };

export interface Topic {
  slug: string;
  title: string;
  blocks: Block[];
}

// The topics Help once had under another name, each with the topic that covers it now: an old link opens there.
export const MOVED: Record<string, string> = {
  "the-goal": "how-it-works",
  "who-is-talking": "how-it-works",
};

export const TOPICS: Topic[] = [
  {
    slug: "why",
    title: "What Muxxy is for",
    blocks: [
      { kind: "text", text: "Coding agents write code in minutes. The slow part is the decisions around the code. How do you split a hard problem? Which model gets each piece? Is a change good enough to merge? What do you do when a run stops? With a coding agent in a terminal, you make every one of those decisions." },
      { kind: "text", text: "Muxxy makes those decisions. It breaks a goal into small tasks, each sized for one pull request. It pairs each task with a model that fits its difficulty. It runs the tasks in parallel, reviews and fixes its own work, and takes the next step when a task stops. It asks you only for the decisions that are yours, each with a button that does it." },
    ],
  },
  {
    slug: "first-principles",
    title: "First principles",
    blocks: [
      { kind: "text", text: "Every part of Muxxy follows these rules. When something Muxxy does seems wrong, check it against them." },
      {
        kind: "steps",
        items: [
          "The goal is merged work that makes main better. A task that has stopped is a fault in Muxxy, and each stop has an owner and a next step.",
          "A pull request merges when main is better with it than without it. A finding that leaves main still better with the pull request becomes a follow-up, and the pull request merges.",
          "Muxxy keeps what it has done. A review that passed still counts for the commit it read, and a retry starts where the last try stopped.",
          "Muxxy takes the obvious next step without asking, such as resolving a conflict or running a flaky check again.",
          "Muxxy repeats a failing step a limited number of times. Then it changes the step: for a failure that is the work's, a stronger model first, then you.",
          "Muxxy asks you only for a decision or a permission that is yours to give. It says what happened in two lines, with its buttons in order, best first. Each button does the whole job and says what it may spend.",
          "Muxxy shows every decision it makes, with what it saw and why it chose.",
          "You can always decide differently. Every offered action stays available, and you can pause a task or take it over.",
          "Everything that spends has a spend limit, and Muxxy stops at it.",
          "Everything shown helps you decide, with as little reading as the decision allows. The decision comes first.",
          "Muxxy works with each repo's own checks and deploy. A change is done when the repo's own deploy says it is live.",
          "When a system outside Muxxy, such as GitHub or a model provider, stops work, the work waits for that system to come back. Muxxy asks nobody and spends nothing while it waits.",
        ],
      },
    ],
  },
  {
    slug: "how-it-works",
    title: "What Muxxy does",
    blocks: [
      { kind: "text", text: "You give Muxxy a goal, such as \"Add CSV export to the reports page\". Muxxy turns it into pull requests in your repositories." },
      { kind: "heading", text: "How a goal gets done" },
      {
        kind: "steps",
        items: [
          "You [create a goal](#new-goal): what you want, and the repositories to change.",
          "A planner splits the goal into tasks, and you [read, change and approve the plan](#plans). At the YOLO level, Muxxy approves it. If the sysadmin turns off planning for existing issues, they start without a plan.",
          "Muxxy rates each task easy, standard or complex, and picks a coding model for that kind. An agent works in a sandbox and opens a pull request. A task that depends on an issue starts after that issue closes.",
          "The repository's checks run, and [a different model reviews the change](#reviews).",
          "Fix runs repair the failed checks and the problems the review found. Then the checks and the review run again.",
          "You merge the pull request. At the Assertive and YOLO [levels](#autonomy), Muxxy merges it.",
          "The goal is met when its issues are closed and its tasks have finished. At Assertive and YOLO, it can also be met without [what Muxxy set aside](#autonomy).",
        ],
      },
      { kind: "heading", text: "Words you will see" },
      {
        kind: "terms",
        items: [
          ["Goal", "What you want done. You can open your own goals and their tasks. Other users' goals stay hidden from you."],
          ["Issue", "The record of one piece of work, kept in GitHub, Jira or Muxxy."],
          ["Task", "Muxxy's work on one issue. Planning a goal and reviewing a plan are tasks too."],
          ["Run", "One session of an agent on a task, to write, review or fix code. A task can have several."],
          ["Goal Planner", "It plans goals, and it writes to you on the goal's page."],
          ["Task Manager", "It acts when a task stops, and it writes to you on the task's page."],
        ],
      },
    ],
  },
  {
    slug: "set-up",
    title: "Set up your account",
    blocks: [
      {
        kind: "steps",
        items: [
          "Ask the sysadmin to invite the email address of your Google account. They send you the link to Muxxy.",
          "Open the link and sign in with that Google account. A sign-in lasts 36 hours.",
          "For a regular user with setup left to do, the Overview opens [Set up Muxxy](/setup). If it doesn't open, press Continue setup on the Overview. A sysadmin can open it from this link. Press Connect GitHub and approve it on GitHub.",
          "Under Add your model keys, add a key for each provider it names. Paste the key and press Save.",
          "Under Choose where you work, choose your repositories. If Muxxy uses Jira, also choose your Jira project and account.",
          "Under Create your first goal, choose A label, An epic, A spec or A prompt. New goal opens with your choice. [Create a goal](#new-goal) explains each step.",
        ],
      },
      { kind: "text", text: "To stop partway, press Finish later. For a regular user, the [Overview](/) then shows Finish setup and the next step. Press Continue setup to go on. You can change your GitHub connection, keys and defaults in [Settings](/settings). It lists only repositories the sysadmin added. To change your other default repositories, open [Set up Muxxy](/setup)." },
      { kind: "heading", text: "GitHub" },
      { kind: "text", text: "Your goals use your GitHub access to copy code, push changes and open pull requests. They can change any repository your account can push to, except archived ones. At Chill and Standard, you approve each change to a workflow file before Muxxy pushes it. At Assertive and YOLO, another model checks it for security. If you connected before Muxxy asked for access to workflow files, press Reconnect GitHub in [Settings](/settings)." },
      { kind: "text", text: "You can limit your goals to some of your accounts and organizations. Pick them under Accounts and organizations Muxxy uses, or leave it empty to use them all." },
      { kind: "text", text: "If connecting GitHub is turned off, the GitHub section says so, and you skip that step. Goals then use the Muxxy GitHub App, in the repositories the sysadmin has added." },
      { kind: "heading", text: "Model keys" },
      { kind: "text", text: "You can save a key for each of Anthropic, OpenAI, Google and TypeSafe (Jev). You need at least one to create a goal. [Set up Muxxy](/setup) marks each key Not set or Optional. With one provider's key, Muxxy runs and reviews your work on two of that provider's models." },
      { kind: "text", text: "Muxxy checks a key with its provider before saving it. If the provider refuses the key or can't be reached, Muxxy doesn't save it and keeps any key you already had. After you save a key, Settings shows its last four characters. Press Replace to change it, or Remove to delete it." },
      { kind: "text", text: "Skip the key if you are a sysadmin who wants to use the deployment's keys. Skip it too if Settings has no Model keys section: the deployment's keys then pay for everyone." },
      { kind: "heading", text: "Issue tracker" },
      { kind: "text", text: "The sysadmin connects Jira once, for everyone. For GitHub issues, your goals use your GitHub connection. [Where issues come from](#issues) compares the choices." },
      { kind: "text", text: "Muxxy assigns your goals' unassigned Jira issues to your Jira account, unless the goal names another Assignee. If one person in your Jira project has your email, Settings suggests them. Press Use this account to save it, or pick yourself from the list." },
    ],
  },
  {
    slug: "issues",
    title: "Where issues come from",
    blocks: [
      { kind: "text", text: "Each goal uses one issue tracker. You choose it when you create the goal, and it stays the same after that." },
      {
        kind: "terms",
        items: [
          ["GitHub Issues", "The issues are in the goal's repositories. A pull request closes its issue when it merges to the default branch."],
          ["Jira", "The issues are in one Jira project, which you pick for each goal from the projects the sysadmin lists. As a task progresses, Muxxy updates its issue's status. It also adds comments and a link to the pull request."],
          ["None: no issue tracking", "The tasks exist only in Muxxy, and the pull requests are the only record outside it. You can choose this for a goal that starts from a spec file or your own description."],
        ],
      },
      { kind: "heading", text: "Issues that aren't ready" },
      { kind: "text", text: "The sysadmin can choose the status a Jira project's issues need before Muxxy works on them, such as Ready for Development. If any of a goal's issues are in another status, Muxxy asks you about those issues. When every issue is ready, it asks nothing." },
      {
        kind: "steps",
        items: [
          "Open the goal, then press Choose issues. From the Overview's Needs you list, press Open to get there. If the first plan is waiting for your choice, its plan page has the button too.",
          "Check the issues to include anyway. Muxxy leaves out the rest.",
          "Press the Include or Leave out button. If the goal was waiting to be planned, planning starts.",
        ],
      },
      { kind: "text", text: "The goal's page lists the issues that aren't ready, so you can include one later. The goal can finish without the ones you leave out. YOLO leaves them all out without asking." },
      { kind: "text", text: "Issues you pick by hand, issues in an approved plan and parts of a split issue can start in any status. When Muxxy creates an issue from a plan or splits one, it moves the new issue to that status. After a merge, an issue it creates for review follow-ups stays in the project's starting status. When a project names such a status, each new task needs acceptance checks and `Paths:` before it can become an issue there. When the planner finishes and issue sizing is on, Muxxy also checks each task it can size. It looks for a result a test can prove. If you add or edit a task, check its result yourself." },
      { kind: "heading", text: "What to put in an issue" },
      { kind: "text", text: "Muxxy reads the issue's text. It also looks for these optional parts. When a Jira goal has several repositories, each issue must name its repository." },
      {
        kind: "terms",
        items: [
          ["`## Acceptance checks`", "A heading with a list under it: one command in each item. They show that the work is done. If an issue has none, its task uses the repository's default checks."],
          ["`Paths:`", "The files and folders to change, with commas between them. If two tasks' paths overlap in a repository, one waits. It starts after the other opens its pull request or stops."],
          ["`Depends on:`", "The issues that must close first, such as `#12` or `PROJ-12`. In Jira, Muxxy also reads \"is blocked by\" links."],
          ["`Spend limit:`", "The task's own limit, such as `Spend limit: $5`. It replaces the limit for the issue's size."],
          ["`Repo:`", "For Jira, the repository to change, as `owner/name`. You can use a `repo:owner/name` label in its place."],
        ],
      },
      { kind: "heading", text: "Issue size" },
      { kind: "text", text: "When issue sizing is on, Muxxy sizes each issue as small, medium or large before its task starts. It holds a large issue because the work is too big for one pull request. Issues in an approved plan and parts of a split issue start whatever their size." },
      { kind: "text", text: "Muxxy tries once by default to split a held issue into smaller ones. If that fails, press Split to do it yourself, or Run as one task to keep it whole." },
      { kind: "text", text: "A split makes at most 8 issues by default. [Settings](/settings) shows the number under Most tasks from one issue." },
      { kind: "text", text: "To take a split back, press Undo split on the split issue in Board, Graph or Table. Parts already done stay done. The others close in the tracker with a comment and leave the goal. The issue then runs as one task. Muxxy tells that task which parts are done, and doesn't split the issue again by itself. While a part runs, the issue says to wait for it or cancel it." },
      { kind: "text", text: "While Muxxy splits a held issue, its Board card says so and hides Split and Run as one task. If the split hasn't happened within 2 minutes, the buttons come back with the reason. If you press one while Muxxy splits, the issue still splits only once. A Split window you already opened stays open with your drafts. It says that if Muxxy's split goes first, Create can't save them." },
    ],
  },
  {
    slug: "new-goal",
    title: "Create a goal",
    blocks: [
      { kind: "text", text: "Press [New goal](/goals/new) in the left menu. Each step opens when you finish the one before it. To change an earlier answer, press the pencil beside it." },
      { kind: "heading", text: "Step 1: What does the goal start from?" },
      {
        kind: "terms",
        items: [
          ["Issues that already exist", "Muxxy works on open issues in GitHub or Jira."],
          ["A spec or an epic", "A planner splits a document, an epic or an issue into tasks."],
          ["I'll describe it", "A planner splits your description into tasks."],
          ["Watch a label", "Muxxy takes in each open issue with the label, and plans and fixes it. See A goal that watches a label, below."],
        ],
      },
      { kind: "heading", text: "Step 2: Which repositories and issue tracker?" },
      {
        kind: "steps",
        items: [
          "Choose one or more repositories.",
          "If you can choose between [issue trackers](#issues), pick one. For issues that already exist, pick the tracker they are in.",
          "For Jira, choose the Jira project.",
          "Press Continue.",
        ],
      },
      { kind: "heading", text: "Step 3: Issues, spec or description" },
      { kind: "text", text: "The question in this step depends on step 1. After you answer it, press Continue." },
      {
        kind: "terms",
        items: [
          ["Which issues?", "Choose a label, press Pick issues, or do both. Pick issues finds an issue by its key, its number, or words in its title or description. You can paste several keys at once. It lists only the issues you type, paste or pick. An issue key you paste into the description joins the goal's issues. An issue that another open goal has stays with that goal. Muxxy writes the goal's title and description as soon as you pick issues. It does the same when you choose a label with open issues your goal can take."],
          ["Which spec?", "Choose A file in the repo, An epic or issue, or Upload a file. A file is Markdown or plain text, with up to 200,000 characters. Use an epic or issue if its description is the spec. As soon as you choose the spec, Muxxy writes the goal's title and description."],
          ["What should it do?", "Write what you want under Description. Muxxy writes the title after you press Continue."],
        ],
      },
      { kind: "text", text: "To speak instead of typing, press the microphone in the corner of Description, speak, then press it again. Muxxy adds what you said to the field. A recording stops after two minutes. Your own model key pays for it. Without a key that can turn speech into text, the microphone is dimmed, and pressing it says which keys to add. The same microphone is on Note for the planner, on the goal's Description and under Steer the run." },
      { kind: "text", text: "For existing Jira issues, you can turn on Take issues assigned to Muxxy. The goal then also takes the project's open issues that are assigned to Muxxy's Jira account." },
      { kind: "text", text: "When the task for an existing issue starts and nobody is assigned, Muxxy assigns the person in Assignee. Assignee starts as you: your Jira account from [Settings](/settings) or your GitHub login. You can pick someone else for this goal." },
      { kind: "text", text: "If Assignee is empty, the issues go to your own account. If you haven't chosen a Jira account or connected GitHub, they stay unassigned. If the tracker can't assign you in this project or these repositories, the field stays empty and says why." },
      { kind: "text", text: "For a Jira goal from a spec or your own description, keep Create an epic for this goal, and add child work items turned on. When you approve the plan, Muxxy creates one epic with the goal's label and puts every new Jira issue under it. When the goal is met, Muxxy moves the epic to Done. If you use an existing epic as the spec, the new issues go under that one." },
      { kind: "text", text: "To get the issues without the work, turn on Plan and decompose the work only. Don't build yet. When you approve the plan, Muxxy creates the issues, and the epic when there is one, then the goal stops as Planned. Nothing is built, and the epic stays open. People can schedule and edit the issues in the tracker. When you want Muxxy to build them, press Build this plan on the goal's page. Muxxy then builds the issues as they are in the tracker, without planning again." },
      { kind: "heading", text: "Watch a label" },
      { kind: "text", text: "Repositories is optional. Left empty, the goal watches every repo you can push to. Pick repos to limit it. In step 3, pick the label from the tracker's labels. In step 4, choose how much Muxxy does without asking, and set a budget per month. The budget is required. Start watching makes the goal active at once, even when no open issue has the label yet." },
      { kind: "heading", text: "Step 4: How should it run?" },
      {
        kind: "terms",
        items: [
          ["Description", "For issues or a spec, read what Muxxy wrote here and edit it. After you edit it, Muxxy keeps your text if you change your choice in step 3. For your own description, go back to step 3 to edit it."],
          ["How much Muxxy does without asking", "Choose a [level](#autonomy)."],
          ["Adversarial plan review", "In More. A second model [looks for problems in the plan](#plans). It starts on for Chill and off for the other levels."],
          ["Budget", "In More. This is optional. [Budgets and spending](#spend-limits) says what happens when it is empty."],
          ["More", "Holds the settings most goals leave alone. When it is closed, its line shows any you changed, such as the budget or plan review. Priority orders your own goals: one with a higher number starts its tasks first. Parallel tasks can lower how many of the goal's tasks run at once. If you set a budget, you can change Allowed overage. If a spec or description goal has an issue tracker, you can choose a Label for its new issues."],
        ],
      },
      { kind: "text", text: "When the goal takes only the issues assigned to Muxxy, Muxxy writes the description when you press Continue. The description says that the goal runs those issues." },
      { kind: "text", text: "To change the title, press the pencil beside it at the top of the page. Improve with AI adds detail to the description. Undo brings back your earlier text." },
      { kind: "text", text: "If similar goals are turned on, Muxxy may show open goals of yours that look like this one. If it asks whether one is the same work, choose an answer to continue." },
      { kind: "heading", text: "A goal that watches a label" },
      { kind: "text", text: "A goal that watches a label takes in each open issue with that label, as it appears. It plans and fixes each one. Its autonomy level decides who approves each plan and whether each fix merges. The goal keeps a budget for each month. It ends when you stop watching and its work is done." },
      { kind: "heading", text: "Save the goal" },
      {
        kind: "terms",
        items: [
          ["Save and plan", "Starts the planner. [The plan](#plans) then appears on the goal's page."],
          ["Save, plan, and build", "At YOLO, starts the planner. Muxxy approves the plan and starts the tasks. If you choose to plan only, the button says Save and plan."],
          ["Save and start", "Starts work on existing issues without a plan. You see this button if the sysadmin has turned off planning for them."],
          ["Save", "Stores the goal. Press Start on its page when you are ready."],
        ],
      },
      { kind: "text", text: "If your GitHub connection lacks a permission the goal needs, New goal says so under A GitHub permission is missing. Press Give the permission and approve it on GitHub." },
      { kind: "text", text: "Your next goal starts with the same repositories, Jira project and level." },
    ],
  },
  {
    slug: "autonomy",
    title: "How much Muxxy does without asking",
    blocks: [
      { kind: "text", text: "Choose a level in New goal. You can change it later on the goal's Settings tab. The sysadmin chooses which levels you can pick, and YOLO appears only after they add it." },
      {
        kind: "terms",
        items: [
          ["Chill", "You approve the plan and merge every pull request. The Task Manager asks before it retries a task, sends it back to review or starts it over. Muxxy also asks before it starts a task to fix the default branch's checks. Planning, the usual review fixes and splitting large issues run without asking. Muxxy can also raise a task's [spend limit](#spend-limits) once without asking."],
          ["Standard", "You approve the plan and merge each pull request. Muxxy retries tasks, fixes what reviews find, and resolves conflicts it meets during review."],
          ["Assertive", "You approve the plan. Muxxy does everything in Standard, and it merges a pull request once its checks and review pass."],
          ["YOLO", "Muxxy does everything in Assertive, and it approves the plan even with open questions. It also accepts the planner's suggested fixes, and it plans again when the plan can't be approved. While it does a step, the Plan page says so and hides the buttons for it. If the step hasn't happened within 2 minutes, the buttons come back."],
        ],
      },
      { kind: "heading", text: "Changes to workflow and deploy files" },
      { kind: "text", text: "A file under `.github/` or `deploy/` can run with your repository's secrets or your cloud access. These changes get a security check as well as the usual review." },
      {
        kind: "list",
        items: [
          "At Chill and Standard, you do the check. For a file under `.github/workflows/`, read the change on the task's page and press Approve and push. If nobody does within a day, the task fails. To merge a pull request that changes a file under `.github/` or `deploy/`, read it and press Merge.",
          "At Assertive and YOLO, a model other than the one that wrote the change does the check. If the change passes, Muxxy continues. If it finds a problem, one fix run starts. If the check refuses the fixed change too, a person decides, at every level. Press Approve and push for a workflow change, or Merge for the pull request. The check counts toward the task's spend limit.",
        ],
      },
      { kind: "heading", text: "Work Muxxy sets aside" },
      { kind: "text", text: "At Assertive and YOLO, Muxxy sets aside work that would otherwise wait for your decision, and it finishes the rest:" },
      {
        kind: "list",
        items: [
          "A task that has used its automatic fixes and retries, and any task that waits on it.",
          "A copy of another issue.",
          "A GitHub issue the goal's label brings in from someone who isn't an owner, member or collaborator.",
          "At YOLO, the parts of a plan with serious problems the planner couldn't fix, and anything that waits on them. If a problem affects the whole plan, the plan waits for you.",
          "A default branch that two fix tasks couldn't repair. The second one uses the strongest models.",
        ],
      },
      { kind: "text", text: "The goal's page lists this work under Set aside, below the issues, folded under its count. Click Set aside to see each issue and why. Each has a button that says what it does. Run again restarts a task that stopped. Run as written runs an issue held until someone reads it. Pressing the button also reopens the goal if it was met. If the goal finished nothing, it stays open and asks you what to do." },
      { kind: "text", text: "An issue that is missing details runs as it is. Muxxy tries to split a large issue first, and runs it whole if that fails. Muxxy skips the sysadmin's wait before fix runs." },
      { kind: "heading", text: "What stops work at every level" },
      {
        kind: "list",
        items: [
          "A goal with a budget reaches the budget plus its allowed overage, unless the [budget policy](#spend-limits) is Track spend only.",
          "GitHub needs something only a person can give, such as an approval that a branch rule requires.",
          "Muxxy isn't allowed to change a workflow file an issue needs. The issue says how to allow it.",
          "No model can review a pull request.",
          "A sysadmin presses Stop everything.",
        ],
      },
      { kind: "text", text: "At Chill and Standard, work also waits for you in these cases:" },
      {
        kind: "list",
        items: [
          "A task needs more than its spend limit, and the Task Manager can't raise it.",
          "A task has used its automatic fixes and retries.",
          "A goal's label brings in a GitHub issue from someone who isn't an owner, member or collaborator. Read it, then press Run as written. An issue you pick by hand can start.",
        ],
      },
      { kind: "text", text: "At YOLO, Muxxy asks the planner up to two times to fix serious problems still open after a plan review. Then it goes on with the rest of the plan, if it can. If the plan still can't be approved after two more planning runs, Muxxy waits for you." },
    ],
  },
  {
    slug: "plans",
    title: "Read and approve a plan",
    blocks: [
      { kind: "text", text: "The plan appears on the goal's page when the planner finishes. Tasks that change code wait until it is approved." },
      {
        kind: "steps",
        items: [
          "Read the box at the top. When the plan is ready, it says how many new tasks there are. Once each one has a size, the page also adds up their spend limits.",
          "Answer the questions under Read these before you decide, if there are any.",
          "Read the tasks. Each stage waits for tasks in earlier stages. If the stages are folded, press one to open it. Then press Show details to see a task's description and acceptance checks.",
          "If the goal already has issues, check the choice for each: Run as it is, Split or Leave out.",
          "For GitHub Issues or Jira, choose whether the new tasks become issues there. Turn the switch off to keep them only in Muxxy.",
          "Press Approve and start.",
        ],
      },
      { kind: "heading", text: "Open questions" },
      { kind: "text", text: "Some questions come with answers. The first one keeps the plan as it is. If you pick another, the planner writes the plan again, and the page shows the most that run may spend." },
      { kind: "text", text: "For other questions, press Fine as planned to keep the plan. To change it, press Change it, write what you want, and press Send to the planner. All fine as planned settles every question." },
      { kind: "text", text: "You can approve a plan while questions are open." },
      { kind: "heading", text: "Change a plan" },
      {
        kind: "list",
        items: [
          "To change tasks yourself, use Edit, Remove or Add a task. Then press Save as version, which shows the next version number. Saving cancels any plan review that is running.",
          "To ask for a new plan, press Plan again and say what to change. If planning stopped at a limit, the button says Carry on planning.",
          "To change an approved plan, press Plan again on the goal's page. Running tasks continue, and other tasks wait until you approve the new plan.",
        ],
      },
      { kind: "text", text: "After you approve the plan, an issue that joins through the goal's label waits at Chill and Standard. Press Add to plan to add it, or press Plan again. At Assertive and YOLO, it joins the work, since labeling it was your decision. An issue you pick with Add issues counts as approved." },
      { kind: "heading", text: "Adversarial review" },
      { kind: "text", text: "A model from a different family than the planner's first model looks for problems in the plan. When the review is on, it runs by itself if the planner's version can be approved and has new tasks. For a plan of only existing issues, or one you edited, press Review this plan. If the reviewer finds serious problems, the planner revises the plan and the reviewer checks it again. With the default settings, this can add three paid runs: a review, a revision and a second review." },
      { kind: "text", text: "Let the review finish, or press Approve now to skip the rest of it. If serious problems are still open after the review, you can:" },
      {
        kind: "list",
        items: [
          "Press Fix it, or Fix all if there are several. The planner then uses another paid run to fix them.",
          "Press Not a problem beside one. To dismiss them all, press None of these is a problem.",
          "Press the approve button, which says how many are still open.",
        ],
      },
      { kind: "text", text: "Review this goal's plans turns the review on or off for the goal. Review this plan runs one review, even when it is off." },
      { kind: "text", text: "When the review is off, the planner can suggest a fix for a plan. Press Accept the fix or Keep the plan as it is. The sysadmin can turn these suggestions off." },
    ],
  },
  {
    slug: "follow-work",
    title: "Follow the work",
    blocks: [
      {
        kind: "terms",
        items: [
          ["Overview", "A report on your goals, the list of what needs you, and the number of goals and tasks under way. You can also see reviews in progress and today's spending. To ask about your goals and tasks, type a question and press Ask."],
          ["Goals", "Your goals and their costs. On an open goal, Change goal lets you add issues or describe a change in words. The goal's page lists each change and the plan version that took it in. Choose Open, Met, Canceled, Ended or All. With nothing open, it shows Met. Under Canceled, check the goals to delete, or check Select all and uncheck the ones to keep. The button shows how many you checked, such as Delete 18 goals. It removes them from your lists, and Undo brings back those it deleted."],
          ["Tasks", "Your tasks. Choose List for a table. Auto and the numbered views, such as 4 up, show each task's output as it works."],
        ],
      },
      { kind: "heading", text: "What needs you" },
      { kind: "text", text: "The inbox at the top of each page counts what is waiting for you and shows the first six. Each item has the button that does what it asks. The link at the bottom opens the whole list on the [Overview](/), under Needs you, with the same buttons. The inbox also lists work waiting on an outside service and reviews running now. Those need nothing from you." },
      { kind: "text", text: "For notices while Muxxy is open in your browser, turn on Browser notifications when something needs me in [Settings](/settings)." },
      { kind: "heading", text: "A goal's page" },
      { kind: "text", text: "The Goal Planner says how the goal is going. The page has five tabs, described under [The goal's tabs](#goal-tabs). The Work tab has Board, Graph and Table views of the issues and tasks. The Settings tab changes the goal's settings." },
      { kind: "text", text: "The Goal summary heading says what the goal was created from: label names, a spec's name, an epic's key, prompt, picked issues or assigned issues. Several sources are joined with \"and\". A goal with no recorded source shows only Goal summary." },
      { kind: "text", text: "Next to Pause, a timer such as 1h 42m 08s shows how long the goal has been running. It counts up each second while the goal runs. While the goal is paused it shows the total and holds it. When the goal is met or canceled it shows Took and the time, such as Took 3h 12m. The time comes from Muxxy's records, so your computer's clock does not change it. If the records cannot give a time, no timer shows." },
      { kind: "text", text: "An issue goes in Done when its work has finished. If it has a task, the task must have ended as done. After the pull request merges, the task still waits for the checks on the merge, so the issue stays in Running. If those checks fail, the card says the task failed, or that Muxxy is fixing them. An issue with no task goes in Done when it is closed or its pull request has merged. Once its pull request has merged, a card hides Fix with AI." },
      { kind: "text", text: "Click anywhere on a Board card to open its task. A card with no task, such as a split issue, opens its issue in the tracker. Cmd-click or a middle click opens it in a new tab. A card's links and buttons do only their own action." },
      { kind: "text", text: "An issue goes in Needs attention only when Muxxy needs you for it. Its card says what is needed and has the button that does it. In Graph, those buttons are below the picture. While Muxxy fixes failed checks, the card stays in Running or In review and says so. A task that failed or was canceled, with nothing asked of you, goes in Stopped." },
      { kind: "text", text: "Board and Table name the issues each split issue became, and the issues each new one came from. In Graph, a solid arrow goes from an issue to one that waits on it. A dashed arrow goes from a split issue to each new one." },
      {
        kind: "terms",
        items: [
          ["Check for new issues now", "Looks for new issues right away. An active goal also looks by itself."],
          ["Add issues", "Lets you choose issues by hand for this goal."],
          ["Remove from goal", "In the Work tab's Table, and on a held issue's card. The issue leaves the goal, and the goal's label does not add it again. Turn on Close it as won't do to close it in the tracker too. To bring it back, use Add issues."],
          ["Pause", "Stops new tasks from starting. A coding or fix run stops after its current turn and keeps its work. Reviews, checks and merges go on. While the goal is paused, its Board names the Running column Paused. Press Resume to go on from where the work stopped."],
          ["Cancel goal", "Cancels tasks that have not started and stops those that are running. Open pull requests stay open. If you approved a plan, this also closes the open issues it created. An issue whose task has a pull request open stays open, even when canceling stops that task. To keep them all open, clear Also close the open issues this goal's plan created before you confirm. To start the goal again, press Reopen goal."],
        ],
      },
      { kind: "text", text: "When a goal ends, Next steps may suggest more work." },
      { kind: "heading", text: "A task's page" },
      { kind: "text", text: "Timeline starts with what Muxxy is doing now and what comes next. Steps lists what happened, oldest first, and marks the current step Now. A step that happened again says why. Earlier tries are closed: press one to open it. Press a step to see its times, notes and run." },
      { kind: "text", text: "Diagram shows the same steps in the columns Waiting, Run, Pull request, Review and Outcome. If the task returns to an earlier column, a new row starts. The page remembers which view you chose." },
      { kind: "text", text: "Terminal shows the agent's output, and Spend shows what the task cost. A task with a pull request also has Changes, Checks and Reviews." },
      { kind: "text", text: "While a task is running, you can message the agent under Steer the run. Send reaches it at its next turn. Send when the agent stops reaches it when it would otherwise stop. Stop after this turn ends the run." },
      { kind: "heading", text: "Task statuses" },
      {
        kind: "terms",
        items: [
          ["Queued", "It has not started. Its page says what it waits for."],
          ["Blocked", "It starts after the issues it depends on close."],
          ["Working", "Muxxy has started it, and it has no pull request yet."],
          ["In review", "Its pull request is open, and Muxxy is checking, reviewing, fixing or merging it. Its page says which."],
          ["Ready to merge", "Its pull request is ready for the merge step. If no model could review it, its page says so. Review it yourself before you merge it."],
          ["Review unresolved", "Its pull request is open, and the review loop ended before it passed. Its page says why and what comes next."],
          ["Merged", "Its pull request merged. Muxxy waits for the checks on the merge before the task ends."],
          ["Needs you", "It waits for your decision. Its page says what to do."],
          ["Waits for a person's approval", "It changed a protected file. Muxxy pushes nothing until a person approves the change."],
          ["You can dismiss findings", "A review asked for changes. Dismiss a wrong finding on its page. Then Muxxy fixes the rest."],
          ["A person is reviewing", "A person took over its review. It goes on when they give their verdict."],
          ["Taken over", "A person took the work over from the agent."],
          ["Muxxy is raising its budget", "It needs more for its next run. Muxxy raises its spend limit, and it goes on by itself."],
          ["Waits for more budget", "It waits until a person raises its spend limit or its goal's budget."],
          ["Paused", "Its goal is paused. It keeps its work, and it goes on from where it stopped when the goal resumes."],
          ["Pausing", "Its goal is paused. Its run stops after its current step and keeps its work."],
          ["Waiting on a service", "A service outside Muxxy is down. It goes on when the service is back."],
          ["Not started", "The planner made no task for the issue. Its row says what the issue is missing."],
          ["Done", "Its pull request merged, its change was already in the code, or it finished planning."],
          ["Failed", "It stopped before it finished, or a check failed or did not finish after the merge. Its page says why. A failed try that Muxxy runs again shows as an earlier try."],
          ["Canceled", "A person stopped it, its goal or issue ended, or its pull request closed without merging."],
        ],
      },
      { kind: "text", text: "In the left menu's task list, a working task's icon spins until its pull request merges. It then shows the merge icon until the task ends. A task waiting for you shows a hand." },
    ],
  },
  {
    slug: "goal-tabs",
    title: "The goal's tabs",
    blocks: [
      { kind: "text", text: "A goal's page has five tabs. Each one keeps its place and keeps updating while you look at another." },
      {
        kind: "terms",
        items: [
          ["Overview", "Where the goal was planned from, the Goal Planner's updates, the Narrative so far and what comes next."],
          ["Plan", "The plan. While the goal is Planning, you decide on the plan here. After you approve it, the tab shows the approved plan."],
          ["Work", "What is stuck, failed or set aside, how far the goal has come, and its issues as a Board, Graph or Table."],
          ["Spend", "The goal's budget and what its runs have spent."],
          ["Settings", "Where the goal's issues come from, who they are assigned to, its budget and its dates. Change a setting here."],
        ],
      },
      { kind: "text", text: "A goal that is Planning opens on Plan. An Active goal opens on Work. Any other goal opens on Overview." },
      { kind: "text", text: "The address of a tab ends in `?tab=` and the tab's name in lower case, such as `?tab=spend`. A link with it opens that tab. So do reload, Back and Forward. Choose a tab to change the address." },
      { kind: "text", text: "A red number beside a tab's name says how many things in that tab need you. Plan counts the plan's approval and its questions. Work counts failed, held or stuck tasks and issues. Spend counts the budget. The number goes away once nothing in the tab needs you." },
      { kind: "text", text: "Press Open on a goal's item in Needs you, or Raise the budget on the goal's page, to open the item's tab at the item." },
    ],
  },
  {
    slug: "reviews",
    title: "Reviews, fixes and merging",
    blocks: [
      {
        kind: "steps",
        items: [
          "Before each review, Muxxy merges the newest code from the default branch into the pull request. If there is a conflict, a fix run resolves it.",
          "Muxxy waits for the pull request's checks. If GitHub Actions jobs fail, it runs them again once by default. If a check still fails, a fix run starts. If a check stops before it finishes, Muxxy starts it again. If it stops again, Muxxy tells you, or sends a fix run when the change makes it run too long.",
          "A model other than the one that wrote the change reviews it. The review appears on the pull request.",
          "A fix run works on the problems that must be fixed. Findings marked as follow-ups can stay open when the pull request merges.",
          "Muxxy repeats these steps until the review passes or the fix rounds run out. The default is three rounds. Conflict fixes have a separate count with the same limit.",
        ],
      },
      { kind: "text", text: "If the rounds run out, the Task Manager [chooses the next step](#stuck-tasks)." },
      { kind: "heading", text: "Review a change yourself" },
      {
        kind: "steps",
        items: [
          "While an agent is reviewing, open the task and press Take over this review. The agent still finishes its review.",
          "Clear each finding you disagree with. To write one of your own, press Add a finding.",
          "To send the findings to a fix run, press Submit: changes needed. If there is nothing to fix, press Submit: no change needed.",
        ],
      },
      { kind: "text", text: "To use the agent's result, press Give the review back to the agent." },
      { kind: "text", text: "To comment on code, open Changes, press a line, write your comment and press Post comment." },
      { kind: "text", text: "The sysadmin can set a wait before fix runs. During it, open Reviews and dismiss any wrong findings. To end the wait, press Send to fix now." },
      { kind: "heading", text: "Merge a pull request" },
      { kind: "text", text: "At Chill and Standard, a pull request that passed shows Ready to merge. Press Merge on the task's page, or merge it on GitHub. At Assertive and YOLO, Muxxy merges it. Changes to workflow and deploy files also get a [security check](#autonomy)." },
      { kind: "text", text: "A pull request merges once its own checks and review pass. It does not wait for the default branch's checks. If those fail, Muxxy repairs them separately. It runs failed GitHub Actions jobs again once by default. If they fail again, Muxxy can start one task to fix them. Its issue then says whether the checks passed. Dependabot's own update jobs don't count as checks." },
      { kind: "text", text: "If the pull request has a conflict, its page may offer Resolve the conflict and merge. Muxxy resolves the conflict, then runs the checks and a new review before it merges." },
      { kind: "text", text: "After Muxxy merges, it waits up to two hours for the checks on the merge, including any deploy. If GitHub Actions jobs fail, it runs them again once by default. If a check still fails and gives details, a fix run starts. If a check already failed before the merge, the default branch's repair handles it. The fix run's changes go into a new pull request with its own checks and review. The goal's level decides who merges it." },
    ],
  },
  {
    slug: "talk",
    title: "Talk with Muxxy",
    blocks: [
      { kind: "text", text: "Press Talk with Muxxy in the header, or press `⌘.` or `Ctrl+.`. Let your browser use the microphone. Muxxy says what needs you first. Press again to end the conversation. Your own [model key](#set-up) pays for it." },
      {
        kind: "list",
        items: [
          "Ask about a goal, a plan or a task by its name. Say \"this goal\" for the one on the open page.",
          "Say what to do, such as \"Pause it\" or \"Merge the task\". For a setting or a form, Muxxy can open its page, and you fill it in.",
          "Say \"Next\" to hear the next thing that needs you. The panel under the button shows more you can say, and you can press one in place of saying it.",
          "Talk over Muxxy at any time, and it stops to listen.",
        ],
      },
      { kind: "text", text: "Before most things that change something, such as a merge, Muxxy asks and shows the question. It goes ahead only when you clearly say yes, or press the question's button. Say no, or press No, to leave it as it is. Pausing a goal happens at once, because resuming it puts it back." },
      { kind: "text", text: "When Muxxy does the wrong thing, look at What Muxxy understood in your [Settings](/settings). It lists what Muxxy took each request to mean and how it ended, with none of your words." },
    ],
  },
  {
    slug: "spend-limits",
    title: "Budgets and spending",
    blocks: [
      { kind: "text", text: "The sysadmin's budget policy decides whether budgets and task spend limits stop work. The first two sections apply when it is Stop at budgets and spend limits, the default." },
      { kind: "heading", text: "A goal's budget" },
      { kind: "text", text: "A budget covers the goal's planning, coding, review and fix runs. Smaller model calls, such as those that write titles and reports, cost extra outside the budget." },
      {
        kind: "terms",
        items: [
          ["Empty budget", "The goal has no total limit. Each task has its own spend limit. Retrying or starting over can give a task a new limit, so the goal's total can keep growing."],
          ["With a budget", "The goal stops at its budget plus Allowed overage, which starts at 10%. A $50 budget with 10% overage stops at $55. Set the overage to 0 to stop at the budget."],
          ["The highest limit", "A goal with a budget can spend at most $100, including overage, unless the sysadmin changes that amount."],
        ],
      },
      { kind: "text", text: "At its limit, the goal starts no new tasks. Its running tasks wait before their next run. To continue, press Raise budget on the goal's page. A waiting task checks the budget at least every five minutes. If it still needs more after a day, it stops." },
      { kind: "heading", text: "A task's spend limit" },
      { kind: "text", text: "The sysadmin can set a default limit for each task size, and you can set your own in [Settings](/settings). An issue can also name its own limit with a [Spend limit line](#issues). A task without a limit gets $10. One task can spend at most $100 per try, unless the sysadmin changes that amount." },
      { kind: "text", text: "When a task needs more for its next run, the Task Manager can raise its limit once by default. The new limit is at most twice the old one and within the goal's budget, if it has one. At Assertive and YOLO, while the goal's budget has room, Muxxy can raise the limit again, and to more than twice the old one. One task still can't spend more than the sysadmin allows. If that isn't enough, the task stops at Assertive and YOLO, and Muxxy takes its next step. At Chill and Standard, or when the goal's budget is used up, the task waits for you. While the Task Manager is about to raise the limit, the task's page says so and hides the first two choices below. If the Task Manager hasn't raised it within 2 minutes, they come back with the reason. End the task and Cancel task still show. On its page you can:" },
      {
        kind: "list",
        items: [
          "Press the Add button, which shows the increase and the new limit.",
          "Enter another amount and press Raise the limit and carry on.",
          "Press End the task. Its open pull request stays open.",
        ],
      },
      { kind: "text", text: "If you do nothing for a day, the task stops. If its next run needs more than one task may spend, press End the task. At every level but Chill, the Task Manager does this for you in an active goal." },
      { kind: "heading", text: "Planning limits" },
      { kind: "text", text: "When budgets stop work, each planning run has its own spend limit. Planner spending without asking limits the total for runs the planner starts by itself. Once their spending reaches the limit, no more of them start. That total goes back to zero when you ask for planning. In [Settings](/settings), you can set your own limits up to the sysadmin's." },
      { kind: "heading", text: "Track spend only" },
      { kind: "text", text: "With this policy, Muxxy records spending and lets goals pass their budgets. Each new task, including planning, may spend up to the limit for one task. Running tasks keep their limits. Planner spending without asking still limits the runs the planner starts by itself." },
      { kind: "heading", text: "Whose keys pay" },
      { kind: "text", text: "Your keys pay for your goals' planning, coding, review and fix runs. They also pay to write titles, descriptions and reports. They pay to choose the kind of coding model a task needs, and to turn what you say into text. The deployment's keys pay to compare similar goals." },
      { kind: "text", text: "If a sysadmin has no key of their own, the deployment's keys pay for their work. If users' own keys are turned off, the deployment's keys pay for everyone." },
    ],
  },
  {
    slug: "stuck-tasks",
    title: "When something goes wrong",
    blocks: [
      { kind: "heading", text: "What the Task Manager does" },
      { kind: "text", text: "By default, the Task Manager checks every open task each minute. These are its usual next steps in an active goal. The sysadmin can change or turn off some of them." },
      {
        kind: "terms",
        items: [
          ["An outage, rate limit or restart stopped a task", "For a failed task, it waits 5 minutes before the first retry. Later retries wait 30 minutes, then 2 hours. It can also run a stopped review again on the same schedule."],
          ["The Task Manager is about to retry a failed task", "The task page hides Retry and shows the line \"The Task Manager is retrying this task\". If no retry happens within 2 minutes of its due time, Retry comes back with the reason. Retry also shows when the sysadmin has turned the retry step off. A failed task has already ended, so its page has no Cancel."],
          ["The agent could not finish", "When the agent reached its turn or time limit, or changed nothing, the Task Manager retries the task once with a stronger model. If the strongest model reaches its turn or time limit before it opens a pull request, Muxxy can split the issue once. A failure only you can fix, such as a spend limit or a setting, comes to you at once, with no stronger model. So does a full disk."],
          ["The review still finds problems", "It can run one more set of fix rounds with a stronger model. If that fails, it can start the task over once. It closes the pull request and starts from the latest code."],
          ["The review passed, but a conflict stopped the review loop", "At Assertive and YOLO, it resolves the conflict and continues toward the merge. At Standard, it resolves the conflict and reviews the pull request again."],
          ["A task needs more than its spend limit", "It can [raise the limit](#spend-limits)."],
        ],
      },
      { kind: "text", text: "It can send a task back for another try up to three times. Merging a ready pull request and retrying after a Muxxy restart don't count toward the three. Starting over or pressing Retry begins a new count. A failure more than 24 hours old waits for you." },
      { kind: "text", text: "At Chill, the Task Manager asks before these steps, except for raising the limit. Muxxy can still split the issue without asking." },
      { kind: "text", text: "When a task needs you, the Task Manager's panel says why. If it shows choices, the one marked Recommended addresses what stopped the task. When a task failed because of its own work, Muxxy marks no choice. The panel's sentence says what would let the task go on. On the goal's page, the Get tasks moving button shows how many tasks it can help. Before it starts, it lists the step for each one." },
      { kind: "heading", text: "Creating or planning a goal" },
      {
        kind: "terms",
        items: [
          ["You need a model key", "Press Open Settings and save a key under Model keys. Then create the goal again."],
          ["A provider refused your key", "Paste the whole key again, or get a new one from the provider."],
          ["A key could not be checked", "Save it again. If the check still fails, look at the provider's status page."],
          ["You need to connect GitHub", "Press Connect GitHub, then create the goal again."],
          ["A repository is missing or refused", "Check that your GitHub account can push to it. In [Settings](/settings), check Accounts and organizations Muxxy uses. If connecting GitHub is off, ask the sysadmin to add the repository."],
          ["Issues that already exist is unavailable", "Ask the sysadmin to set up an issue tracker. You can still start from a spec file or a description."],
          ["Planning waits for your choice", "Some issues [aren't ready](#issues). Press Choose issues."],
          ["No issue to plan", "Add an issue, or put the goal's label on one. Then press Start. If its issues [aren't ready](#issues), include one or change its status in Jira."],
          ["A new task lacks checks, paths or a result", "Edit the task to add what is missing, or press Plan again."],
          ["The plan can't be approved", "Read the reason in the plan. Edit the tasks, or press Plan again."],
        ],
      },
      { kind: "heading", text: "An issue or task that has not started" },
      {
        kind: "terms",
        items: [
          ["The issue is too large", "Press Split, or press Run as one task to keep it whole."],
          ["The issue is incomplete", "It waits if Don't start incomplete issues is on. Add what is missing, or press Run as written. If the setting is off, its card shows what is missing, and a sized issue can start with those gaps. If issue sizing is off, the issue still needs acceptance checks or default checks."],
          ["The issue names no repository", "For Jira, add the [repository line or label](#issues)."],
          ["The issue needs you to read it", "Read it, including its raw text, then press Run as written. If its author edits it later, it waits again."],
          ["The issue isn't ready", "Press Choose issues to include it, or move it in Jira to the status its project needs."],
          ["An issue was not moved to the status its project needs", "The goal's work continues. Move the issue in Jira, or ask the sysadmin to choose another Pick-up status."],
          ["An issue was not assigned", "Assign it in the tracker. For later issues, give the account access to the project or repository. To use another Assignee, choose one when you create a goal from existing issues. If the goal has no Assignee set, you can change your Jira account or GitHub connection in [Settings](/settings)."],
          ["The issue is a copy", "Remove the copy from the goal. If you need both, press Run it too."],
          ["The issue names a file under `.github/workflows/`", "Connect GitHub again if the issue asks you to. If your goal uses the GitHub App, ask a sysadmin to give the app Workflows: read and write on GitHub. You can also remove the file from `Paths:` if the task can do the rest of the work without it."],
          ["The issue joined after the plan was approved", "Press Add to plan, or Plan again."],
          ["A task is Queued", "It may be waiting for another task to finish. If its goal is paused, press Resume on the goal's page. If the goal is out of budget, press Raise budget."],
          ["A task is Blocked", "Its page shows the issues it waits for. If one of their tasks has stopped, open that task."],
        ],
      },
      { kind: "heading", text: "A task that stopped" },
      {
        kind: "terms",
        items: [
          ["No model can use your keys", "Add a key for a provider named in the message. You can also pick another coding model in [Settings](/settings). Then retry the task."],
          ["GitHub no longer accepts your connection", "Press Reconnect GitHub in [Settings](/settings), then retry the task."],
          ["The task changed no files", "A second model checks whether the change is already in the code. If it is, the task is Done. If more work is needed, say in the issue what to change. Then press Retry."],
          ["Review unresolved", "The task's page says why its review loop stopped. If a review left findings, open Reviews to read them. Then the Task Manager's panel may offer Retry with a stronger model, Merge as it is or Start over on main. Merge as it is leaves the last findings unfixed. If a fix round changed nothing and the checks still fail, it offers Retry and Merge as it is, and never Start over. If a check stopped, Retry starts that check again. If something else stopped the loop, such as the spend limit, it offers Retry, Start over and Cancel."],
          ["GitHub won't merge the pull request", "Open the pull request and give what GitHub asks for, such as an approval. Then press Merge on the task's page."],
          ["A check failed or timed out after the merge", "Open the pull request on GitHub, then its merge commit, to find the check. Fix the cause or wait for the check to finish. Then press Retry on the task's page. If its current pull request has merged, the task is Done."],
        ],
      },
      { kind: "heading", text: "Signing in and work that is stopped" },
      {
        kind: "terms",
        items: [
          ["This account may not open the console", "Ask the sysadmin to invite your Google account. To use another account, press Sign out and sign in with it."],
          ["Your session ended", "Sign in again to go back to the page you were on."],
          ["Kill switch is on", "Ask a sysadmin to lift it. Queued tasks then start as there is room. Retry the coding tasks it stopped. If it stopped planning, use Plan again."],
          ["A deploy is in progress", "Wait for it to finish. Running tasks finish, and new tasks start after the deploy."],
        ],
      },
    ],
  },
  {
    slug: "repos",
    title: "Repos",
    blocks: [
      { kind: "text", text: "[Repos](/repos) lists repositories the sysadmin added and those used by your goals that are planning, active, stalled or out of budget. The left menu says how many have failing checks on their default branch, and lists the page's tabs under Repos. The Health tab shows:" },
      {
        kind: "list",
        items: [
          "Whether the default branch's checks pass, if Muxxy has a result. A check that stopped before it finished, such as at its time limit, shows in its own list with why it stopped. It doesn't count as failing.",
          "How long the checks usually take, if Muxxy knows.",
          "The last deploy, if Muxxy can tell. If no GitHub job in the repository has a name that says it deploys, press Name the deploy job.",
          "Your goals there that are planning, active, stalled or out of budget. The running number counts their tasks that aren't Done or Canceled, except planning tasks. The open pull requests number counts how many of those tasks have a pull request.",
        ],
      },
      { kind: "text", text: "When Muxxy finds failing checks on the default branch, it tells each task which ones. Outside Chill, the active goal that found them can start one task to fix them. At Chill, press Fix it on the goal's page to start it. At Assertive and YOLO, if a fix doesn't make GitHub's checks pass, Muxxy tries once more with the strongest models. If the checks still fail, the goal's page says why. Press Rerun checks there. Fix it shows only when a check failed in the code." },
      { kind: "heading", text: "Activity" },
      { kind: "text", text: "Under GitHub activity from Muxxy, the [Activity](/repos?tab=activity) tab shows pull requests from your goals' tasks. A sysadmin also sees those from tasks that belong to no goal. It covers tasks created in the last 91 days, in repositories the sysadmin added. Each repository has its own box, which shows up to its newest 500 pull requests. The one with the latest contribution is first. A contribution is when one of these pull requests is opened, gets a fix, merges or closes." },
      { kind: "text", text: "Each square is a pull request, with the oldest first. Its color shows its state. Point to a square for details, or press it to open its task." },
      { kind: "heading", text: "Checks and deploy job" },
      { kind: "text", text: "A task uses the repository's checks when its issue names none. The deploy job shows when a merged change is live. If nobody names one, Muxxy looks for the one check whose name says it deploys." },
      { kind: "text", text: "To set your own for your goals, open [Settings](/settings) and find Repo settings. It lists repositories the sysadmin added and any you already have settings for. Choose one, then set Checks to run and Deploy job. If yours is missing, ask the sysadmin to add it. A regular user can also press Set your own checks on Repos to open Settings." },
      { kind: "text", text: "On Repos, the sysadmin uses the Settings tab to set the defaults for everyone." },
    ],
  },
  {
    slug: "performance",
    title: "Performance",
    blocks: [
      { kind: "text", text: "[Performance](/performance) shows what model calls cost for your goals. It opens on the last 7 days. You can change the dates, choose a breakdown and filter the costs." },
      { kind: "text", text: "It shows the total, daily average and change from the days before. It also shows a month's cost at the current trend, a chart, a breakdown and the most expensive tasks." },
      { kind: "text", text: "A sysadmin sees costs for every goal and what each goal's cost is made of. They also see these figures for tasks in their own goals and tasks with no goal:" },
      {
        kind: "terms",
        items: [
          ["Dollar-hours per successful task", "Each run's cost times its length, added up and divided by how much of the work succeeded. Lower is better. The leaderboard compares this number with other coding tools and models."],
          ["Tries until merged", "The first run and each fix run. This leaves out review runs."],
          ["Merged on the first try", "The share of merged tasks that needed no fix run."],
          ["Cost per task, pull request and goal", "The median and average of each."],
        ],
      },
    ],
  },
  {
    slug: "settings",
    title: "Your settings",
    blocks: [
      { kind: "text", text: "Press your initials at the top right and choose [Settings](/settings). To save a new model key, press Save. Muxxy saves other settings when you finish each change." },
      {
        kind: "terms",
        items: [
          ["GitHub", "[Connect, reconnect or disconnect](#set-up) your account. If you disconnect, a goal that uses it stops when it next needs GitHub."],
          ["Model keys", "[Add, replace or remove](#set-up) your keys."],
          ["New goal defaults", "Your Jira project and Jira account, and the budget and level a new goal starts with. You can also choose default repositories from those the sysadmin added. You see the Jira fields when Jira is set up."],
          ["Planner, spend limits and models", "How the planner writes to you, your [spend limits](#spend-limits), and the most tasks one issue splits into. The coding models for easy, standard and complex tasks. Choose from the models the sysadmin set for coding."],
          ["Repo settings", "Your own [checks and deploy job](#repos) for repositories the sysadmin added and any you already have settings for."],
          ["Appearance and notifications", "Light, dark or your system's colors, and browser notifications."],
          ["What Muxxy understood", "What Muxxy took each of your requests to mean when you [talked with it](#talk), and how each one ended. You see this once you have talked with Muxxy."],
        ],
      },
      { kind: "text", text: "Outside a text field, press `?` to see the keyboard shortcuts. Press `⌘K` or `Ctrl+K` to search or go to a page." },
    ],
  },
  {
    slug: "sysadmin-set-up",
    title: "For the sysadmin: set up Muxxy",
    blocks: [
      { kind: "text", text: "For the pages below, press Sysadmin at the bottom of the left menu. Repos has its own entry in the left menu." },
      {
        kind: "steps",
        items: [
          "On the Settings tab of [Repos](/repos?tab=settings), press Add repository. Choose one where the Muxxy GitHub App is installed, add its default checks and [save the change](#sysadmin-configuration). This is optional when users connect their own GitHub accounts.",
          "In Configuration, open [Issue trackers](/config?kind=trackers) and choose the default for new goals. To use Jira, add its site, the projects Muxxy may use and a default project. To limit which issues Muxxy works on, choose each project's Pick-up status.",
          "Check the [AI models](#sysadmin-models).",
          "In Configuration, set the limits and levels under [Task policy](/config?kind=task_policy).",
          "[Invite users](#sysadmin-users).",
        ],
      },
      { kind: "text", text: "Everyone's goals use one Jira account. Add `MH_JIRA_EMAIL` and `MH_JIRA_TOKEN` as deployment secrets, then deploy." },
      { kind: "text", text: "Users can save their own keys when `MH_USER_KEYS` names where to store them. To let users connect GitHub, the deployment needs `MH_GITHUB_OAUTH_CLIENT_ID`, `MH_GITHUB_OAUTH_CLIENT_SECRET` and `MH_GITHUB_TOKEN_KEY`." },
    ],
  },
  {
    slug: "sysadmin-users",
    title: "For the sysadmin: users and invitations",
    blocks: [
      {
        kind: "steps",
        items: [
          "Open [Users](/sysadmin/users) from the Sysadmin menu.",
          "Check that the person's email domain is under Only allow invites to these email domains. If it isn't, add it and press Save.",
          "Enter their email address under Invite a user, choose a role and press Invite.",
          "Press Email invite on their row.",
          "Press Copy and open Gmail, or Copy and open my mail app. Paste the email into the draft and send it.",
        ],
      },
      { kind: "text", text: "To change the invitation, open the Invite email tab. Press Save to use your text for the next invite." },
      {
        kind: "terms",
        items: [
          ["Regular user", "Creates and runs their own goals."],
          ["Admin", "Can also open the sysadmin pages, save configuration and use the kill switch. When `MH_SYSADMINS` is set, it must list their account too."],
          ["End access", "The person can no longer use Muxxy. It also pauses their goals that are planning or active, and removes their model keys and GitHub connection. Before someone first signs in, the button is Remove. Muxxy asks you to confirm."],
        ],
      },
      { kind: "text", text: "The last Admin keeps that role and their access. To let someone back in, press Invite again." },
      { kind: "text", text: "[User statistics](/sysadmin) shows each user's last sign-in, goals, tasks, spending, keys and GitHub connection. The System row shows what System Health Goals spent on the deployment's keys. The tiles at the top show sandboxes in use and tasks waiting for a sandbox." },
      { kind: "text", text: "To see Muxxy as a regular user, press your initials and choose View as a regular user. To see what a new user sees first, press New user setup at the top. To return, press Back to sysadmin view." },
    ],
  },
  {
    slug: "sysadmin-models",
    title: "For the sysadmin: AI models",
    blocks: [
      { kind: "text", text: "Open [AI models](/config?kind=ai_models) in Configuration. [Save a change](#sysadmin-configuration) explains how to review and save what you edit." },
      {
        kind: "terms",
        items: [
          ["Allowed models", "The models you can use for jobs."],
          ["Models for each job", "The coding models for each kind of task, and the model that decides each task's kind. Below them are the models for planning, reviews and other jobs."],
        ],
      },
      { kind: "text", text: "Muxxy tries models in the order listed. For jobs with several models, it can use the next one when a model can't be used. For Review a plan, it picks one model. Find similar goals also uses one." },
      { kind: "text", text: "For Review a pull request, list at least two models. Muxxy skips the one that wrote the change. For Review a plan, include a model from a different family than the planner's first model." },
      { kind: "text", text: "Each user who pays with their own keys needs keys for the providers you choose." },
    ],
  },
  {
    slug: "sysadmin-configuration",
    title: "For the sysadmin: the rest of Configuration",
    blocks: [
      {
        kind: "terms",
        items: [
          ["Harness profiles", "An agent's tools, skills, limits, computer resources, allowed commands and image."],
          ["Issue trackers", "The trackers that goals can use, and the default for new goals. Each Jira project has its own issue type, status names and Pick-up status. With no Pick-up status, Muxxy works on [issues in any open status](#issues)."],
          ["Skills", "Instructions for a kind of work. After you import a skill, add it to a harness profile."],
          ["Planning", "Which goals get a plan, where its new tasks go, how the planner writes, and its spend limits. It also controls updates, suggested fixes and similar goals."],
          ["Task policy", "How many tasks run at once, and the levels and budget policy. System health tasks sets how many tasks System Health Goals run at once, in slots of their own. It also controls text checks, credential redaction, fix rounds and automatic steps. Wait before a fix run lets people dismiss findings first."],
          ["System health", "How Muxxy files and fixes its own defects. [Muxxy Health](#sysadmin-health) explains each setting."],
        ],
      },
      { kind: "text", text: "Repository defaults are on the Settings tab of [Repos](/repos?tab=settings)." },
      { kind: "heading", text: "Save a change" },
      {
        kind: "steps",
        items: [
          "Edit the values.",
          "Press Review and save.",
          "Read the changes, then press Save as version, which shows the new version number.",
        ],
      },
      { kind: "text", text: "To use an earlier version, find it in the history and press Make active. Then press Make active again to confirm. Running tasks keep most of the settings they started with. A new limit on parallel tasks applies when Muxxy next starts tasks." },
      { kind: "text", text: "These Task policy settings are under Advanced: JSON:" },
      {
        kind: "terms",
        items: [
          ["`max_goal_usd`", "The most a goal with a budget may spend."],
          ["`max_task_usd`", "The most one task may spend per try."],
          ["`max_usd_by_size`", "The default spend limits for small, medium and large tasks."],
          ["`merge_wait_minutes`", "Above 0, Muxxy repairs a default branch whose GitHub checks fail. At 0, it doesn't. Merges don't wait either way."],
        ],
      },
      { kind: "text", text: "`max_goal_usd` and `max_task_usd` are $100 if you leave them out. Each can be set up to $1,000." },
    ],
  },
  {
    slug: "sysadmin-health",
    title: "For the sysadmin: Muxxy Health",
    blocks: [
      { kind: "text", text: "[Muxxy Health](/sysadmin/health) lists each problem Muxxy's services logged in the last week, one card each. It opens on Needs attention. Choose All open, Dismissed or All to see more. Search, or filter by kind, priority, service and when it was seen." },
      { kind: "text", text: "Cards are grouped as Defects, Setup, Outages and Work. A Work problem is listed under the task or goal it names. A card starts with a plain summary and the next step. Press Technical details for the logged message, and Open logs to find it in [Logs](/sysadmin/logs)." },
      { kind: "heading", text: "Act on a problem" },
      {
        kind: "terms",
        items: [
          ["File issue", "Files the defect as an issue in the tracker and project the settings name."],
          ["File and fix it", "Files the defect's issue when it has none, then starts a System Health Goal on it, in the repository Muxxy runs from. Once the issue is filed, the button says Fix it."],
          ["Dismiss", "Choose For a day, For a week or For good, and say why. Muxxy stops suggesting a fix. The problem comes back when that time ends, or sooner if it turns high priority. Press Undo dismissal to bring it back."],
          ["Change kind", "Press More, then pick a kind. As the rules decide undoes your choice."],
        ],
      },
      { kind: "text", text: "The recommended button is filled, with the reason above it." },
      { kind: "text", text: "The card's state follows the fix: Suggested for a fix, Issue filed, Being fixed, Fix merged, then Fix verified. A fix is verified once 24 hours pass after its deploy with no new sighting. If the problem comes back, the card says Came back after its fix and its issue reopens." },
      { kind: "heading", text: "System Health Goals" },
      { kind: "text", text: "File and fix it, or Muxxy on its own, starts a goal for System health. Only a sysadmin sees these goals, under System Health Goals in the left menu. The deployment's keys pay for them. Their tasks run in their own slots, set by System health tasks in [Task policy](/config?kind=task_policy)." },
      { kind: "heading", text: "Settings" },
      { kind: "text", text: "Open [System health](/config?kind=system_health) in Configuration." },
      {
        kind: "terms",
        items: [
          ["Suggestions", "Off lists problems and files or starts nothing."],
          ["Filing an issue", "Ask me first, or File it on its own, for high defects."],
          ["Starting a fix", "Wait for me, or Start a fix for each high defect once its issue is filed."],
          ["Issue tracker, Project, Issue type, Label and Assignee", "Where each System health issue goes and who gets it."],
          ["When a defect is high", "How many times, how many tasks or goals and how many hours straight make a defect high priority. The defaults are 20 times in a day, 3 tasks or goals, or 6 hours."],
          ["Monthly budget", "The most System health spends in a month on its summaries and on fixes it starts by itself."],
          ["Level", "How much a fix goal does without asking. At Assertive and YOLO its pull requests merge on their own, as soon as they are ready."],
        ],
      },
      { kind: "text", text: "Your inbox also lists what Muxxy Health did on its own, such as an issue it filed or a goal it started. These need nothing from you. Press Mark all read to clear them." },
    ],
  },
  {
    slug: "sysadmin-operations",
    title: "For the sysadmin: logs, audit and the kill switch",
    blocks: [
      { kind: "heading", text: "Kill switch" },
      {
        kind: "steps",
        items: [
          "At the top of any page, press Stop everything. You see it while a task is running, or when Muxxy can't read the kill switch.",
          "Add a reason if you want, then press Stop everything again. Running tasks stop, and no new task starts. Open pull requests stay open.",
          "When work can continue, press Lift kill switch at the top of the page. Press Lift the kill switch to confirm.",
        ],
      },
      { kind: "text", text: "Queued tasks then start as there is room. Retry the coding tasks the kill switch stopped. If it stopped planning, use Plan again on the goal's page." },
      { kind: "heading", text: "Sysadmin pages" },
      {
        kind: "terms",
        items: [
          ["[Logs](/sysadmin/logs)", "Entries from Muxxy's services, with the newest first. Scroll down to load older entries, until the page says there are none. Choose a service, severity or time, or search for text. For a time the list doesn't offer, choose Custom and set From and To. Turn on Follow to add new entries at the top. Cloud Logging keeps logs for 30 days unless its retention was changed, so older entries can't be read. Google allows 60 log reads a minute. If the page reaches that, it says so and keeps what it loaded."],
          ["[Audit](/sysadmin/audit)", "Changes by people shows configuration saves, kill switch changes, invitations, role changes and ended access. Decisions by AI shows how tasks were assigned to models, reviewed and helped when stuck. It covers your goals and tasks with no goal."],
          ["[Deploys](/sysadmin/deploys)", "The version and commit that are running, and a link to the deploy runs."],
          ["[Reviewer findings](/sysadmin/reviewers)", "The number of problems each review model found, and how many were fixed, not fixed, dismissed or not checked again. To choose other reviewers, open [AI models](/config?kind=ai_models)."],
          ["[Muxxy Health](/sysadmin/health)", "Each problem Muxxy's services logged in the last week. [Muxxy Health](#sysadmin-health) explains it."],
          ["[Costs](/sysadmin/costs)", "What Muxxy costs: every user's AI cost and the Google Cloud bill. Choose All, AI or Cloud. All splits the total into AI and Cloud. AI has Performance's breakdowns and filters, a User filter among them. Cloud shows the bill by cloud service. If the bill can't be read, the page says why. Under the filters, it compares Muxxy with other coding harnesses, such as Claude Code, Codex and Gemini CLI. It says how much more the same work would have cost on each. A chart draws their running totals. Tick the harnesses to show. Each figure's i gives its formula. Press a section's title to fold it away."],
          ["[Google Cloud](/sysadmin/cloud)", "Links to where Muxxy runs, in the Google Cloud console."],
          ["[Privacy and terms](/sysadmin/pages)", "The public privacy policy and terms of service. Edit the text, check Preview and press Save to publish it. To bring back the original, press Use Muxxy's own text."],
        ],
      },
      { kind: "text", text: "Needs you lists a setting Muxxy replaced with its default because it couldn't use the value. Follow the fix in the item. It also lists System health's decisions. Each is a high defect to file or fix, or a problem with one of Muxxy's own systems in the last day. Errors and warnings from the logs are on [Muxxy Health](/sysadmin/health)." },
    ],
  },
];
