"""The configuration part of the REST API.

    GET  /v1/config                       every kind: its title, description and active version; max_sandboxes;
                                          default_system_parallel
    GET  /v1/config/models                the models a tier candidate can name, for the tier form
    GET  /v1/config/classifiers           the router classifier's engines, each with its models, for the tier form
    GET  /v1/config/images                the harness images the deployment builds, for a profile's image; 422
                                          says why when they cannot be listed
    GET  /v1/config/images/programs       the programs a harness image has, ?image= (empty: the default), for a
                                          profile's bash allowlist; 422 says why when they cannot be listed
    GET  /v1/config/tools                 the tools a harness profile may name, for a profile's tools
    GET  /v1/config/{kind}                the active version, with its document
    GET  /v1/config/{kind}/versions       the version history, newest first
    PUT  /v1/config/{kind}                save a new version: {document, note}; 422 lists every reason it is refused
    POST /v1/config/{kind}/rollback       make an earlier version active again: {version, note}
    POST /v1/config/skills/read           read a skill from a git repository or from uploaded files, to look at
                                          before it is saved: nothing is saved here
    GET  /v1/config/skills/source         what a git repository offers an import, ?url=&ref=: its branches and
                                          tags, and the directories that hold a SKILL.md at ref; 422 says why
                                          when it cannot be read

The planner process serves it for every kind, until the run service has an
HTTP API of its own. Every save and rollback is a `config_changed` event with
the operator as actor, and runs the owning service's on_change.
"""

from meta_harness import errors
from typing import Any, Callable

from fastapi import APIRouter, Depends, Query
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from meta_harness import auth
from meta_harness.config import ai_models, images, programs, skills, store
from meta_harness.config.classifiers import classifier_engines
from meta_harness.config.kinds import KINDS, KNOWN_TOOLS, ConfigError, sandbox_ceiling, system_parallel
from meta_harness.config.models import completions, embedding_catalog
from meta_harness import inbound


class SaveIn(BaseModel):
    document: dict[str, Any]
    note: str | None = Field(default=None, max_length=500)


class SkillIn(BaseModel):
    """Where to read a skill from: a git repository (url, with a branch or tag and a path inside it), or its
    files, uploaded."""

    url: str | None = Field(default=None, max_length=500)
    ref: str | None = Field(default=None, max_length=200)
    path: str | None = Field(default=None, max_length=500)
    files: dict[str, str] | None = None


class RollbackIn(BaseModel):
    version: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=500)


def router(
    pool: Callable[[], ConnectionPool],
    operator: Callable[..., str],
    events: Any,
    extra_check: Callable[[str, dict[str, Any]], list[str]] | None = None,
    on_change: Callable[[str, dict[str, Any]], None] | None = None,
) -> APIRouter:
    """The configuration API. extra_check adds the owning service's own reasons to refuse a document, such as
    the planner's: a repo an open goal names cannot leave the registry. on_change is what the owning service does
    once a version is active, with its kind and document, such as the planner's: a setting the save fixed leaves
    what needs the operator at once."""
    api = APIRouter()

    def refuse_extra(kind: str, document: dict[str, Any]) -> None:
        reasons = extra_check(kind, document) if extra_check else []
        if reasons:
            raise inbound.Refused(reasons)

    def kind_or_404(kind: str) -> str:
        if kind not in KINDS:
            raise errors.NotThere(
                f"no configuration kind `{kind}`; the kinds are {', '.join(f'`{name}`' for name in KINDS)}"
            )
        return kind

    def changed(kind: str, saved: dict[str, Any], who: str) -> None:
        events.emit(
            "config_changed",
            {
                "kind": kind,
                "version": saved["version"],
                "origin": saved["origin"],
                "note": saved["note"],
                "rolled_back_from": saved["rolled_back_from"],
            },
            actor=who,
        )
        if on_change:
            on_change(kind, saved["document"])

    # Reading configuration is a sysadmin's, as changing it is: it names every repo, the trackers' site and
    # projects, and who saved each version. A user reads what they need from /v1/me/defaults, /v1/trackers
    # and /v1/limits.
    @api.get("/v1/config", dependencies=[Depends(auth.admin_only)])
    def kinds(who: str = Depends(operator)) -> dict:
        with pool().connection() as conn:
            items = []
            for name, kind in KINDS.items():
                current = store.active(conn, name)
                items.append(
                    {
                        "kind": name,
                        "title": kind.title,
                        "description": kind.description,
                        "version": current["version"],
                        "edited_by": current["edited_by"],
                        "created_at": current["created_at"],
                    }
                )
        try:
            ceiling = sandbox_ceiling()
        except ConfigError:
            ceiling = None
        return {
            "kinds": items,
            "source": "db" if store.from_database() else "file",
            "max_sandboxes": ceiling,
            # The slots a task policy that names no system_parallel keeps for System health, by the scheduler's
            # rule. The console shows it for such a policy and keeps no default of its own.
            "default_system_parallel": system_parallel({}),
        }

    @api.get("/v1/config/models")
    def models(who: str = Depends(operator)) -> dict:
        """Every priced completions model a tier candidate can name, as <engine>:<model>."""
        return {"models": completions()}

    @api.get("/v1/config/local-tools")
    def local_tools(fresh: bool = Query(default=False), who: str = Depends(operator)) -> dict:
        """The coding tools installed on this machine: whether this deployment uses them (`enabled`), and each
        with its state, what to do when it is not ready, and the models it offers (local_clis/). fresh: check
        each tool again now, not from what was last found."""
        from meta_harness.local_clis import models as tool_models
        from meta_harness.local_clis import tools

        if not tools.enabled():
            return {"enabled": False, "tools": []}
        return {"enabled": True, "tools": tool_models.listed(fresh)}

    @api.post("/v1/config/local-tools/check")
    def check_local_tools(who: str = Depends(operator)) -> dict:
        """Checks each installed tool again now, after the person installed one or signed in, and answers as
        the list above does. It changes nothing Muxxy keeps."""
        return local_tools(fresh=True, who=who)

    @api.get("/v1/config/embedding-models")
    def embedding_models(who: str = Depends(operator)) -> dict:
        """Every priced embedding model, as <engine>:<model>: what compares a new goal with the open ones."""
        return {"models": embedding_catalog()}

    @api.get("/v1/config/images")
    def harness_images(who: str = Depends(operator)) -> dict:
        """The harness images the deployment builds (meta_harness.config.images), and the default's name."""
        try:
            return {"images": images.built(), "default": images.DEFAULT_IMAGE}
        except images.ImagesUnreadable as err:
            raise errors.YoursToFix(str(err)) from err

    @api.get("/v1/config/images/programs")
    def image_programs(image: str | None = Query(default=None, max_length=300), who: str = Depends(operator)) -> dict:
        """The programs a harness image has (meta_harness.config.programs), for a profile's bash allowlist."""
        try:
            return programs.listed(image)
        except programs.ProgramsUnreadable as err:
            raise errors.YoursToFix(str(err)) from err

    @api.get("/v1/config/tools")
    def profile_tools(who: str = Depends(operator)) -> dict:
        """The tools a harness profile may name: the ones the save takes (kinds.KNOWN_TOOLS)."""
        return {"tools": sorted(KNOWN_TOOLS)}

    @api.get("/v1/config/ai-models", dependencies=[Depends(auth.admin_only)])
    def every_model(who: str = Depends(operator)) -> dict:
        """Every model Muxxy uses, by job, as the services read them now (ai_models.py)."""
        return ai_models.page()

    @api.get("/v1/config/classifiers")
    def classifiers(who: str = Depends(operator)) -> dict:
        """Every engine the router's classifier can name, with the models each offers."""
        return {"engines": classifier_engines()}

    @api.post("/v1/config/skills/read", dependencies=[Depends(auth.admin_only)])
    def read_skill(body: SkillIn, who: str = Depends(operator)) -> dict:
        """A skill as an import would take it, for an admin to read before saving: its name, description,
        source and every file. Saving is a new version of the skills kind (PUT /v1/config/skills)."""
        if body.files is not None:
            name, skill = skills.from_files(body.files, {"kind": "upload", "by": who})
        elif body.url:
            name, skill = skills.from_git(body.url.strip(), (body.ref or "").strip() or None, body.path)
        else:
            raise skills.SkillError("give a git url, or the skill's files")
        if name in skills.locked():
            raise skills.SkillError(
                f"{name} is locked: it ships with Muxxy and nothing imported may take its name. "
                f"Give the imported skill another name, or change {name} with a pull request to "
                f"config/skills/{name}/"
            )
        return {"name": name, "skill": skill}

    @api.get("/v1/config/skills/source", dependencies=[Depends(auth.admin_only)])
    def skill_source(
        url: str = Query(max_length=500),
        ref: str | None = Query(default=None, max_length=200),
        who: str = Depends(operator),
    ) -> dict:
        """A git repository's branches, tags and default branch, and its directories that hold a SKILL.md at ref
        (the default branch when empty), for the import form to offer. Reads the repository as it is now."""
        return skills.git_source(url.strip(), (ref or "").strip() or None)

    @api.get("/v1/config/{kind}", dependencies=[Depends(auth.admin_only)])
    def read(kind: str, who: str = Depends(operator)) -> dict:
        with pool().connection() as conn:
            return store.active(conn, kind_or_404(kind))

    @api.get("/v1/config/{kind}/versions", dependencies=[Depends(auth.admin_only)])
    def history(kind: str, who: str = Depends(operator)) -> dict:
        with pool().connection() as conn:
            store.active(conn, kind_or_404(kind))
            return {"versions": store.versions(conn, kind)}

    @api.put("/v1/config/{kind}", dependencies=[Depends(auth.admin_only)])
    def save(kind: str, body: SaveIn, who: str = Depends(operator)) -> dict:
        refuse_extra(kind_or_404(kind), body.document)
        try:
            with pool().connection() as conn:
                saved = store.save(conn, kind_or_404(kind), body.document, who, body.note)
        except ConfigError as err:
            raise inbound.Refused(err.reasons) from err
        changed(kind, saved, who)
        return saved

    @api.post("/v1/config/{kind}/rollback", dependencies=[Depends(auth.admin_only)])
    def rollback(kind: str, body: RollbackIn, who: str = Depends(operator)) -> dict:
        try:
            with pool().connection() as conn:
                saved = store.rollback(conn, kind_or_404(kind), body.version, who, body.note)
        except LookupError as err:
            raise errors.NotThere(str(err)) from err
        except ConfigError as err:
            raise inbound.Refused(err.reasons) from err
        changed(kind, saved, who)
        return saved

    return api
