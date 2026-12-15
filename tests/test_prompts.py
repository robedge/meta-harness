"""Every prompt Muxxy sends a model is a file in config/prompts, filled by prompts.render
(docs/technical-design.md, "Prompts in one folder")."""

import ast
import json
import sys
from pathlib import Path

import pytest

import meta_harness
from meta_harness import issue_text, prompts
from meta_harness.health import filing, summary
from meta_harness.planner import overview, planning, split_rule, voice
from meta_harness.run_service import activities, security_review
from meta_harness.run_service.prompt_activities import LOOP_TEMPLATES
from meta_harness.run_service.shared import DEFAULT_TEMPLATE

SRC = Path(meta_harness.__file__).parent

# The modules that still hold prompt text in code. A module moves its text to config/prompts and calls
# prompts.render, then leaves this list. The list only shrinks.
NOT_MOVED: set[str] = set()


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(prompts, "FOLDER", tmp_path)
    return tmp_path


def test_a_prompt_is_filled_with_exactly_the_values_its_text_uses(folder):
    (folder / "greet.txt").write_text("Say hello to $name in $repo.\n", encoding="utf-8")

    filled = prompts.render("greet", name="Ada", repo="o/r")

    assert filled == prompts.Prompt("greet", "Say hello to Ada in o/r.", filled.digest)
    assert filled.digest == prompts.digest((folder / "greet.txt").read_text(encoding="utf-8"))
    with pytest.raises(prompts.PromptError, match="it uses repo, which the code did not give"):
        prompts.render("greet", name="Ada")
    with pytest.raises(prompts.PromptError, match="the code gave extra, which it never uses"):
        prompts.render("greet", name="Ada", repo="o/r", extra="x")
    with pytest.raises(prompts.PromptError, match="There is no prompt missing"):
        prompts.render("missing")


def test_a_value_is_put_in_as_it_is(folder):
    (folder / "echo.txt").write_text("Read: $text", encoding="utf-8")

    assert prompts.render("echo", text="costs $5, see ${name}").text == "Read: costs $5, see ${name}"


def test_the_digest_changes_with_the_text_and_only_with_it(folder):
    (folder / "a.txt").write_text("One $x.", encoding="utf-8")
    first = prompts.render("a", x="1").digest
    assert prompts.render("a", x="2").digest == first
    (folder / "a.txt").write_text("Two $x.", encoding="utf-8")
    assert prompts.render("a", x="1").digest != first


def test_a_smaller_prompt_given_whole_changes_the_larger_ones_digest_with_its_file(folder):
    """A cost record names the prompt a call used by name@digest, so a change to any file the prompt is built
    from shows there: a block that is there only sometimes, or a line for each item, is a file of its own."""
    (folder / "outer.txt").write_text("Do this. $more", encoding="utf-8")
    (folder / "inner.txt").write_text("Also $x.", encoding="utf-8")
    (folder / "line.txt").write_text("- $item", encoding="utf-8")

    def built() -> prompts.Prompt:
        lines = prompts.joined("\n", [prompts.render("line", item=item) for item in ("a", "b")])
        return prompts.render("outer", more=" " + prompts.render("inner", x="that") + "\n" + lines)

    first = built()
    assert first.text == "Do this.  Also that.\n- a\n- b"
    assert first.name == "outer" and first.digest != prompts.render("outer", more="x").digest
    (folder / "inner.txt").write_text("And $x.", encoding="utf-8")
    second = built()
    assert second.digest != first.digest
    (folder / "line.txt").write_text("* $item", encoding="utf-8")
    assert built().digest != second.digest
    # A prompt given nothing but code's text keeps its file's digest.
    assert prompts.render("outer", more="x").digest == prompts.digest("Do this. $more")


def test_text_joined_from_prompts_names_each_once_and_code_text_keeps_a_prompt_as_it_is(folder):
    (folder / "one.txt").write_text("One.", encoding="utf-8")
    one = prompts.render("one")

    assert " " + one == prompts.Prompt("one", " One.", one.digest)
    assert one + "\n" == prompts.Prompt("one", "One.\n", one.digest)
    # Put into text, a prompt is its words: a planning prompt once showed a line's Prompt(...) in their place.
    assert f"- {one}" == "- One." and "\n".join(map(str, [one, one])) == "One.\nOne."
    together = prompts.joined(", ", [one, "two", one])
    assert together.text == "One., two, One." and together.uses == (one.used,) and together.name == ""
    assert prompts.joined(" ", []).text == "" and prompts.joined(" ", []).uses == ()
    # An empty prompt is false, as an empty str is, so `given or default` picks the default.
    assert not prompts.joined(" ", []) and (prompts.joined(" ", []) or "x") == "x" and one
    # A block after joined text adds its prompt to the ones the text names.
    (folder / "two.txt").write_text("Two.", encoding="utf-8")
    two = prompts.render("two")
    assert prompts.then(prompts.joined(" ", [one]), two).uses == (one.used, two.used)


@pytest.mark.parametrize(
    ("text", "said"), [("", "it is empty"), ("Pay $ now.", r"a \$ in it is neither a value's name")]
)
def test_a_broken_prompt_stops_the_service_with_its_name(folder, text, said):
    (folder / "good.txt").write_text("Fine, $x.", encoding="utf-8")
    (folder / "bad.txt").write_text(text, encoding="utf-8")

    with pytest.raises(RuntimeError, match=f"config/prompts/bad.txt cannot be used: {said}"):
        prompts.check_settings()


def test_every_prompt_in_the_folder_can_be_used():
    prompts.check_settings()


def _named_in_code() -> set[str]:
    """The prompts the code renders by a name written in the call: prompts.render("name", ...)."""
    return {
        node.args[0].value
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if _is_render(node) and node.args and isinstance(node.args[0], ast.Constant)  # type: ignore[attr-defined]
    }


# Prompts the release before still renders while a deploy restarts the services. A later pull request deletes them.
FOR_THE_RELEASE_BEFORE = {
    "place-issue",
    "place-issue-input",
    "repo-task-v6",
    "fix-v4",
    "plan-goal",
}


def test_every_prompt_in_the_folder_is_one_the_code_uses():
    used = {
        activities.REPO_TEMPLATE,
        activities.PLAN_TEMPLATE,
        activities.PLAN_REVIEW_TEMPLATE,
        security_review.TEMPLATE,
        *filing.PROMPTS,
        summary.INPUT,
        DEFAULT_TEMPLATE,
        *LOOP_TEMPLATES.values(),
        *planning.PROMPTS,
        *overview.PROMPTS,
        *voice.PROMPTS,
        *split_rule.PROMPTS,
        *issue_text.PROMPTS,
        *_named_in_code(),
        *FOR_THE_RELEASE_BEFORE,
    }

    assert set(prompts.names()) == used, "a prompt no code reads is deleted: git keeps its history"


# A deploy checks the new prompts out before it restarts each service, so for those minutes the code of the release
# before fills them. A prompt keeps the values it merged with, and new text that takes other values is a new prompt
# beside it, such as name-v2.
VALUES = Path(__file__).with_name("prompt_values.json")


def test_a_merged_prompt_keeps_its_values():
    shipped = json.loads(VALUES.read_text(encoding="utf-8"))
    changed = [
        name for name, values in shipped.items() if prompts.exists(name) and sorted(prompts.needs(name)) != values
    ]
    assert not changed, (
        f"{changed}: a merged prompt now takes other values, so the release before cannot fill it during a deploy. "
        "Keep its values, and put the new text in a new prompt beside it, such as name-v2"
    )
    deleted = [name for name in shipped if not prompts.exists(name)]
    assert not deleted, (
        f"{deleted}: a merged prompt was deleted. Delete its line in {VALUES.name} too, once production runs a "
        "release that does not fill it"
    )


def test_every_new_prompt_is_in_the_snapshot():
    missing = sorted(set(prompts.names()) - json.loads(VALUES.read_text(encoding="utf-8")).keys())
    assert not missing, f"add {missing} to {VALUES.name}, so a later change to its values is caught"


# The run service's prompts where the worker of the release before read them. A deploy checks the new code out
# before it restarts the worker, so for those minutes the old worker reads them here. A later pull request deletes
# them, once production runs this release.
OLD_FOLDER = SRC / "run_service" / "prompts"


def test_no_prompt_is_kept_beside_the_code():
    beside = [str(p.relative_to(SRC)) for p in SRC.rglob("*.txt") if p.parent != OLD_FOLDER]

    assert not beside, f"prompts live in config/prompts: {beside}"


def test_the_old_workers_copies_say_what_the_folder_says():
    for old in OLD_FOLDER.glob("*.txt"):
        assert old.read_text(encoding="utf-8") == prompts.source(old.stem), f"change config/prompts/{old.name}"


def _ai_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The names a module calls ai.ask through: the names it gives the ai module, and those it gives ask itself."""
    modules, asks = {"ai"}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname for a in node.names if a.name == "meta_harness.ai" and a.asname}
        elif isinstance(node, ast.ImportFrom) and node.module == "meta_harness":
            modules |= {a.asname or a.name for a in node.names if a.name == "ai"}
        elif isinstance(node, ast.ImportFrom) and node.module == "meta_harness.ai":
            asks |= {a.asname or a.name for a in node.names if a.name == "ask"}
    return modules, asks


def _asks(tree: ast.Module) -> list[ast.Call]:
    """Every call to ai.ask in a module, under whatever name it imports it."""
    modules, asks = _ai_names(tree)
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "ask"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in modules
            )
            or (isinstance(node.func, ast.Name) and node.func.id in asks)
        )
    ]


def _is_prompt_type(node: ast.AST | None) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "Prompt"
        and isinstance(node.value, ast.Name)
        and (node.value.id == "prompts")
    )


def _rendered(tree: ast.Module) -> set[str]:
    """The names a module assigns only from prompts.render, and the parameters typed prompts.Prompt, which the type
    check holds to one: a name assigned anything else as well is not one."""
    rendered: set[str] = set()
    other: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and _is_prompt_type(node.annotation):
            rendered.add(node.arg)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_prompt_type(node.returns):
            rendered.add(node.name)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = {t.id for t in targets if isinstance(t, ast.Name)}
            plain = not isinstance(node, ast.AugAssign) and node.value is not None and _is_render(node.value)
            (rendered if plain else other).update(names)
    return rendered - other


# What a module may put after a rendered prompt and still pass a rendered prompt (prompts.then): the charter and
# the writing rules, as each module imports them.
FOLLOWED_BY = {"charter", "writing_rules", "rules"}


def _is_render(node: ast.AST, rendered: set[str] = frozenset()) -> bool:
    """Whether the node is what prompts.render returned: the call, a name assigned only from one, or one with the
    charter or the writing rules after it."""
    if isinstance(node, ast.Name):
        return node.id in rendered
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        # A function of the module that returns a prompts.Prompt, which the type check holds it to.
        return node.func.id in rendered
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    owner = node.func.value.id if isinstance(node.func.value, ast.Name) else ""
    if node.func.attr == "render" and owner == "prompts":
        return True
    return node.func.attr == "after" and owner in FOLLOWED_BY and bool(node.args) and _is_render(node.args[0], rendered)


def _prompt_args(call: ast.Call) -> list[ast.AST]:
    """The system prompt and the prompt an ai.ask call passes: its fourth and fifth arguments. Arguments it
    spreads with * or ** count as prompts, since no one can read which they are."""
    named = [k.value for k in call.keywords if k.arg in ("system", "prompt") or k.arg is None]
    spread = [a for a in call.args if isinstance(a, ast.Starred)]
    return [*call.args[3:5], *named, *spread]


def _breaks(rel: str) -> list[str]:
    """The ai.ask calls of a module that pass text prompts.render did not return, and whether it renders none."""
    tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
    rendered = _rendered(tree)
    found = [
        f"{rel}:{call.lineno}" for call in _asks(tree) for arg in _prompt_args(call) if not _is_render(arg, rendered)
    ]
    if not any(_is_render(node) for node in ast.walk(tree)):
        found.append(f"{rel}: renders no prompt")
    return found


def _modules() -> list[str]:
    return sorted(str(p.relative_to(SRC)) for p in SRC.rglob("*.py") if p.name != "ai.py")


def test_a_model_is_asked_only_with_a_prompt_from_the_folder():
    """A module outside NOT_MOVED passes ai.ask the Prompt prompts.render returned, whole, so the call records
    which prompt it used (docs/technical-design.md, "Prompts in one folder")."""
    callers = [rel for rel in _modules() if rel not in NOT_MOVED and _asks(ast.parse((SRC / rel).read_text()))]

    broken = [line for rel in callers for line in _breaks(rel)]

    assert not broken, f"put the prompt's text in config/prompts and pass ai.ask what prompts.render returns: {broken}"


def test_a_module_that_moved_its_prompts_leaves_the_list():
    gone = sorted(rel for rel in NOT_MOVED if not (SRC / rel).is_file())
    moved = sorted(rel for rel in NOT_MOVED if (SRC / rel).is_file() and not _breaks(rel))

    assert not gone, f"take these off NOT_MOVED, they are gone: {gone}"
    assert not moved, f"take these off NOT_MOVED, their prompts are in config/prompts: {moved}"


@pytest.mark.parametrize(
    ("code", "breaks"),
    [
        ("p = prompts.render('a')\nai.ask(w, 'j', m, p, prompts.render('b'), S)", False),
        ("from meta_harness import ai as model\nmodel.ask(w, 'j', m, 's', 'p', S)", True),
        ("from meta_harness.ai import ask\nask(w, 'j', m, 's', 'p', S)", True),
        ("p = prompts.render('a')\np = f'x {y}'\nai.ask(w, 'j', m, p, p, S)", True),
        ("p = prompts.render('a')\nai.ask(w, 'j', m, p, p, S, **extra)", True),
        ("p = prompts.render('a')\nai.ask(w, 'j', *args)", True),
        (
            "p = prompts.render('a')\nai.ask(w, 'j', m, writing_rules.after(charter.after(p)), prompts.render('b'), S)",
            False,
        ),
        ("ai.ask(w, 'j', m, charter.after(prompts.render('a')), prompts.render('b'), S)", False),
        ("ai.ask(w, 'j', m, charter.after('s'), prompts.render('b'), S)", True),
        ("ai.ask(w, 'j', m, other.after(prompts.render('a')), prompts.render('b'), S)", True),
        ("def f(s: prompts.Prompt, p: prompts.Prompt):\n    ai.ask(w, 'j', m, charter.after(s), p, S)", False),
        ("def f(s: prompts.Prompt, p: str):\n    ai.ask(w, 'j', m, s, p, S)", True),
        ("def s() -> prompts.Prompt: ...\nai.ask(w, 'j', m, charter.after(s()), prompts.render('b'), S)", False),
        ("def s() -> str: ...\nai.ask(w, 'j', m, s(), prompts.render('b'), S)", True),
    ],
)
def test_the_rule_reads_every_way_a_module_can_ask_a_model(tmp_path, monkeypatch, code, breaks):
    """The charter and the writing rules may follow a rendered prompt (prompts.then); nothing else may change it."""
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path)
    (tmp_path / "m.py").write_text(code, encoding="utf-8")

    assert bool([b for b in _breaks("m.py") if "renders no prompt" not in b]) is breaks


@pytest.mark.parametrize(("template", "runs"), [(DEFAULT_TEMPLATE, True), ("plan-v1", False), ("../x", False)])
async def test_a_run_named_by_its_prompt_runs_only_one_that_needs_no_values(template, runs):
    from temporalio.exceptions import ApplicationError
    from temporalio.testing import ActivityEnvironment

    from meta_harness.run_service.shared import RunTaskInput

    request = RunTaskInput(template=template)
    if runs:
        prepared = await ActivityEnvironment().run(activities.prepare, request)
        assert prepared.prompt == prompts.render(template).text
        return
    with pytest.raises(ApplicationError) as refused:
        await ActivityEnvironment().run(activities.prepare, request)
    assert refused.value.type == "UnknownTemplate" and refused.value.non_retryable


def test_the_charter_or_the_rules_after_a_rendered_prompt_keep_its_name_and_digest():
    rendered = prompts.Prompt("a", "Say hello.", "d1")

    assert prompts.then(rendered, "Rules.") == prompts.Prompt("a", "Say hello.\n\nRules.", "d1")
    assert prompts.then(rendered, "") is rendered
    assert prompts.then("Say hello.", "Rules.") == "Say hello.\n\nRules."
    # A prompt after it, such as whom a narrative is for, is a file of its own: the digest takes it in.
    reader = prompts.Prompt("reader", "For a manager.", "d2")
    after = prompts.then(rendered, reader)
    assert after.name == "a" and after.text == "Say hello.\n\nFor a manager." and after.digest != "d1"


# The modules that take the text of what prompts.render returned, and why. A run's prompt is kept whole by its
# run_prompt or run_guidance event, so its parts need no digest; a measure of a prompt's words takes them too.
# Everywhere else a smaller prompt goes into a larger one whole, so the larger one's digest covers its file.
TEXT_TAKEN = {
    "planner/next_steps.py": "a digest of the prompt's words, for its cache",
    "planner/plan_review.py": "the plan review run's prompt",
    "planner/planning.py": "the planning run's prompt",
    "planner/specs.py": "a part of the planning run's prompt",
    "planner/stuck_causes.py": "a part of the planning run's prompt",
    "health/filing.py": "the prompt's length, to fit its parts",
    "run_service/activities.py": "a run's prompt",
    "run_service/base_checks.py": "a part of a review run's prompt",
    "run_service/earlier_rounds.py": "a part of a fix run's prompt",
    "run_service/guidance.py": "a part of a run's system prompt",
    "run_service/security_review.py": "the security review run's prompt",
}


def _texts_taken(rel: str) -> list[str]:
    """Where a module takes the text of what prompts.render returned."""
    tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
    return [
        f"{rel}:{node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "text" and _is_render(node.value)
    ]


def test_a_smaller_prompt_goes_into_a_larger_one_whole():
    taken = [line for rel in _modules() if rel not in TEXT_TAKEN for line in _texts_taken(rel)]

    assert not taken, (
        "give the larger prompt the Prompt prompts.render returned, or prompts.joined for several, so its digest "
        f"covers the smaller one's file: {taken}"
    )


def test_a_module_that_takes_no_prompts_text_leaves_the_list():
    assert not [rel for rel in TEXT_TAKEN if not (SRC / rel).is_file() or not _texts_taken(rel)]
