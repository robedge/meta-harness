"""The VM deployment hands each service the configuration it can read.

The worker's models.json names `harness` tier candidates, which only the
classify-only router accepts. The HTTP Gateway's completions factory refuses
them, so the gateway must read its own config/models.json. The shared
environment file therefore never sets AI_MODELS_CONFIG; the worker unit does.
"""

import json
import os
import subprocess
import sys
import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.console_source

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "deploy" / "vm" / "units"


def _checks_scripts() -> tuple[ModuleType, ModuleType]:
    """deploy/checks_scope.py and deploy/main_checks.py, imported as the workflows run them: from their folder."""
    sys.path.insert(0, str(ROOT / "deploy"))
    try:
        return importlib.import_module("checks_scope"), importlib.import_module("main_checks")
    finally:
        sys.path.remove(str(ROOT / "deploy"))


def _env_lines(unit: str) -> list[str]:
    text = (UNITS / unit).read_text()
    return [line for line in text.splitlines() if line.startswith("Environment=")]


def test_the_shared_environment_file_never_sets_the_models_config():
    boot = (ROOT / "deploy" / "vm" / "boot.sh").read_text()
    written = [line for line in boot.splitlines() if re.match(r'\s*echo "AI_MODELS_CONFIG=', line)]
    assert written == [], "AI_MODELS_CONFIG in the shared env file reaches the HTTP Gateway, which cannot read it"


def test_every_unit_runs_muxxy_from_the_running_release():
    """A unit starts from the link to the running release, so a process keeps the tree it started from."""
    for unit in UNITS.glob("*.service"):
        text = unit.read_text()
        assert "/opt/meta-harness/" not in text and "=/opt/meta-harness\n" not in text, f"{unit.name} runs the clone"
        # Python finds its packages through the path it was started by: through the link, a module it imports
        # late would come from the next release.
        assert "/opt/meta-harness-current/.venv/bin/python" not in text, f"{unit.name} starts Python through the link"


def test_the_scripts_a_deploy_runs_over_ssh_use_the_running_release():
    for script in ("drain.sh", "smoke.sh", "size.sh"):
        text = (ROOT / "deploy" / "vm" / script).read_text()
        assert "cd /opt/meta-harness-current 2>/dev/null || cd /opt/meta-harness" in text, script


def test_only_the_worker_unit_gets_the_router_models_config():
    # Relative to the worker's working directory, the release it started from.
    assert _env_lines("mh-worker.service") == ["Environment=AI_MODELS_CONFIG=config/models.json"]
    for unit in UNITS.glob("*.service"):
        if unit.name == "mh-worker.service":
            continue
        assert not any("AI_MODELS_CONFIG" in line for line in _env_lines(unit.name)), unit.name


def test_every_tier_candidate_is_a_harness_pair():
    """Why the file is the worker's alone: nothing in it is a model the gateway could call directly."""
    config = json.loads((ROOT / "config" / "models.json").read_text())
    candidates = [model for tier in config["router"]["tiers"] for model in tier["models"]]
    assert candidates and all(c.startswith("harness:") for c in candidates)


WORKFLOWS = ROOT / ".github" / "workflows"


def test_the_startup_script_reports_the_commit_the_deploy_waits_for():
    """CI waits for the guest attribute mh/boot to read "ok <commit>"; the startup script must write exactly that."""
    startup = (ROOT / "deploy" / "vm" / "startup.sh").read_text()
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    assert 'report "ok $REF"' in startup and 'report "failed $REF"' in startup
    assert "guest-attributes/mh/boot" in startup
    assert "--query-path mh/boot" in deploy
    assert '"ok ${{ github.sha }}"' in deploy and '"failed ${{ github.sha }}"' in deploy


def test_the_vm_state_lives_on_the_data_disk():
    """A deploy replaces the VM and its boot disk, so everything that must survive is under the mount."""
    startup = (ROOT / "deploy" / "vm" / "startup.sh").read_text()
    release = (ROOT / "deploy" / "terraform" / "release" / "main.tf").read_text()
    assert "/dev/disk/by-id/google-data" in startup and 'device_name = "data"' in release
    assert 'mount -o discard,defaults "$DEV" "$STATE"' in startup
    postgres = (UNITS / "mh-postgres.service").read_text()
    assert "-v /var/lib/meta-harness/postgres:/var/lib/postgresql/data" in postgres
    temporal = (UNITS / "mh-temporal.service").read_text()
    assert "--db-filename /var/lib/meta-harness/temporal.db" in temporal


# A postgres image reference: "postgres:" then a tag, so volume paths such as
# "postgres:/var/lib/postgresql/data" and the compose service key do not match.
POSTGRES_IMAGE = re.compile(r"(?<![\w/.-])postgres:(?P<tag>\w[\w.-]*)(?:@sha256:(?P<digest>[^\s\"']*))?")


def test_every_postgres_image_is_pinned_to_one_multi_platform_digest():
    """A tag can be pushed again; the digest names the one image the VM, compose and CI all run."""
    files = [
        UNITS / "mh-postgres.service",
        ROOT / "compose.yaml",
        WORKFLOWS / "control-plane.yml",
        WORKFLOWS / "e2e.yml",
    ]
    refs = [(path.name, match) for path in files for match in POSTGRES_IMAGE.finditer(path.read_text())]
    assert sorted(name for name, _ in refs) == [
        "compose.yaml",
        "control-plane.yml",
        "e2e.yml",
        "mh-postgres.service",
    ]
    for name, match in refs:
        assert match["tag"] == "16.4", (name, match[0])
        assert match["digest"] and re.fullmatch(r"[0-9a-f]{64}", match["digest"]), (name, match[0])
    assert len({match["digest"] for _, match in refs}) == 1, [match[0] for _, match in refs]


def test_every_shell_script_a_workflow_or_the_vm_runs_parses():
    """A quote left open in one step stopped every deploy until it was fixed, and only a run on main found it.
    Each workflow step that runs in bash, and each shell script in the repo, must parse."""
    import yaml

    scripts = {}
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        found = yaml.safe_load(workflow.read_text())
        for name, job in (found.get("jobs") or {}).items():
            for at, step in enumerate(job.get("steps") or []):
                shell = step.get("shell") or job.get("defaults", {}).get("run", {}).get("shell") or "bash"
                if "run" in step and shell.split()[0] == "bash":
                    # An expression is filled in before bash reads the step, so it stands for a plain word here.
                    run = re.sub(r"\$\{\{.*?\}\}", "X", step["run"], flags=re.S)
                    scripts[f"{workflow.name} {name} {step.get('name', at)}"] = run
    files = subprocess.run(["git", "ls-files", "*.sh"], cwd=ROOT, capture_output=True, text=True, check=True)
    for path in files.stdout.split():
        scripts[path] = (ROOT / path).read_text()
    assert len(scripts) > 50, "the workflows were not read"
    broken = {}
    for where, script in scripts.items():
        checked = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True)
        if checked.returncode:
            broken[where] = checked.stderr.strip()
    assert broken == {}


def _check_jobs() -> dict[str, dict]:
    """The jobs of the two check workflows by name, without the two that only say which jobs to skip."""
    import yaml

    found = {}
    for workflow in ("control-plane.yml", "e2e.yml"):
        for job in yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"].values():
            found[job["name"]] = job
    return {name: job for name, job in found.items() if "which" not in name}


def _whole(name: str) -> str | None:
    """The check a part job stands under: its result job's name, which the scope job lists and the deploy waits for.
    None for a job that is no part."""
    if name.startswith("sandbox check part "):
        return "sandbox runs this repo's checks"
    whole, part, _ = name.partition(" part (")
    return whole if part else None


def test_the_deploy_workflow_waits_for_every_check_main_runs():
    """A renamed CI job would leave the deploy waiting for a check that never comes."""
    scope, checks = _checks_scripts()
    # A pull request's own reports of what it adds unchecked never run on main, so no deploy waits for them. The
    # sandbox check's parts have one result, "sandbox runs this repo's checks", and that is the one waited for.
    on_main = {
        name
        for name, job in _check_jobs().items()
        if "github.event_name == 'pull_request'" not in job["if"] and not _whole(name)
    }
    assert set(checks.REQUIRED) == on_main
    assert set().union(*scope.SKIPS.values()) == {n for n in _check_jobs() if not _whole(n)}
    # Each part's check has its result job, under a name that does not start the part's: Muxxy finds a check's job by
    # the name before " (" (planner/check_limits.py), and a part must not find its result job too.
    for name in _check_jobs():
        if whole := _whole(name):
            assert whole in _check_jobs() and not name.startswith(f"{whole} ("), name


def test_the_deploy_workflow_signs_in_with_what_the_platform_stack_creates():
    platform = (ROOT / "deploy" / "terraform" / "platform" / "main.tf").read_text()
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    assert "workloadIdentityPools/github/providers/github" in deploy
    assert 'workload_identity_pool_provider_id = "github"' in platform
    assert 'account_id   = "mh-deploy-sa"' in platform and "mh-deploy-sa@${{ env.PROJECT }}" in deploy
    assert "projects/${{ env.PROJECT_NUMBER }}/locations/global/workloadIdentityPools" in deploy
    assert "assertion.ref=='refs/heads/main'" in platform


def test_the_release_stack_gets_the_commit_and_the_image_the_workflow_built():
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    release = (ROOT / "deploy" / "terraform" / "release" / "main.tf").read_text()
    assert '-var "commit=${{ github.sha }}" -var "edge_image=$EDGE_IMAGE"' in deploy
    assert '/mh/edge"\' "$settings"):${{ github.sha }}' in deploy
    # A deploy keeps the VM: no -replace, so running tasks survive a merge.
    assert "-replace=" not in deploy
    assert re.search(r'startup-script\s+= file\("\$\{path.module\}/../../vm/startup.sh"\)', release)


def test_the_edge_reads_every_sign_in_setting_the_release_stack_gives_it():
    """A renamed variable on either side would start the edge without sign-in, or refuse to start it."""
    release = (ROOT / "deploy" / "terraform" / "release" / "main.tf").read_text()
    edge = (ROOT / "src" / "meta_harness" / "edge" / "app.py").read_text()
    declared = (ROOT / "src" / "meta_harness" / "environment.py").read_text()
    for name in (
        "MH_GOOGLE_CLIENT_ID",
        "MH_CONSOLE_ORIGIN",
        "MH_STREAM_ORIGIN",
        "MH_CONSOLE_OPERATORS",
        "MH_SERVICE_KEY",
        "MH_SESSION_KEY",
    ):
        assert name in release, name
        # The edge reads a setting by its declaration in environment.py, which holds the variable's name.
        assert f"environment.{name}()" in edge or f'"{name}"' in edge, name
        assert f'{name} = Setting("{name}"' in declared, name
    assert "MH_EDGE_IAP_AUDIENCE" not in release


def test_the_console_address_forwards_everything_to_the_edge_and_nothing_else_signs_in():
    release = (ROOT / "deploy" / "terraform" / "release" / "main.tf").read_text()
    platform = (ROOT / "deploy" / "terraform" / "platform" / "main.tf").read_text()
    variables = (ROOT / "deploy" / "terraform" / "platform" / "variables.tf").read_text()
    assert 'variable "console_site"' in variables
    assert 'resource "google_firebase_hosting_site" "console"' in platform
    assert 'glob = "**"' in release and "service_id = google_cloud_run_v2_service.edge.name" in release
    # Firebase Hosting calls without credentials: Cloud Run is open, IAP is off, and the edge's session decides.
    assert "iap_enabled         = false" in release
    assert 'member   = "allUsers"' in release
    assert "iap_web_cloud_run_service_iam_member" not in platform


def test_a_deploy_updates_the_running_vm_in_place_unless_terraform_replaced_it():
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    release = (ROOT / "deploy" / "terraform" / "release" / "main.tf").read_text()
    platform = (ROOT / "deploy" / "terraform" / "platform" / "main.tf").read_text()
    assert "if: steps.release_plan.outputs.boots == 'false'" in deploy
    # Whether the VM boots by itself comes from Terraform's plan: replaced, or created by the first deploy to a
    # project, when an update over SSH would run on top of its first boot.
    assert 'select(.address == "google_compute_instance.vm")' in deploy and 'index("delete") != null' in deploy
    assert '.change.actions == ["create"]' in deploy
    # A new machine type stops and starts the VM, which boots the commit: no update over SSH on top of it.
    assert ".change.before.machine_type != .change.after.machine_type" in deploy
    assert "allow_stopping_for_update = true" in release
    assert "terraform apply -input=false vm.tfplan" in deploy
    # A failed resize never leaves the VM stopped: it is started, and put back on its old type if it must be.
    assert "if: failure() && steps.apply.outcome == 'failure'" in deploy
    assert "gcloud compute instances start mh-vm" in deploy and "set-machine-type mh-vm" in deploy
    assert "--tunnel-through-iap" in deploy and "systemd-run --wait --collect" in deploy
    assert "--setenv=MH_DEPLOY_MODE=update" in deploy
    assert re.search(r'enable-oslogin\s+= "TRUE"', release)
    assert '"roles/iap.tunnelResourceAccessor"' in platform and '"roles/compute.osAdminLogin"' in platform


def test_the_update_logs_in_until_the_vm_takes_the_jobs_key_and_starts_the_update_once():
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    update = deploy.split("- name: update the running VM in place")[1].split("- name:")[0]
    login, start = update.index("--command true && break"), update.index("systemd-run --wait --collect")
    assert login < start, "the login that does nothing comes first"
    assert "for try in 1 2 3 4 5 6" in update and "could not log in to the VM in 6 tries" in update
    assert update.count("systemd-run") == 1, "the update itself is not in the retry loop"


def test_an_update_keeps_the_databases_running_and_restarts_services_one_at_a_time():
    boot = (ROOT / "deploy" / "vm" / "boot.sh").read_text()
    branch = boot[boot.index('if [ "$MODE" = boot ]; then') :]
    assert branch[branch.index("else") : branch.index("\nfi\n")] == "else\n  update_services"
    services = (ROOT / "deploy" / "vm" / "services.sh").read_text()
    start = services.index("update_services() {")
    update = services[start : services.index("\n}\n", start)]
    assert "mh-postgres" not in update.replace("systemctl start mh-postgres mh-temporal", "")
    assert "systemctl start mh-postgres mh-temporal" in update
    assert "for unit in mh-events mh-tasks mh-planner mh-scheduler mh-worker; do" in update
    assert 'restart "$unit"' in update
    # A gateway or egress restart disturbs running sandbox model calls, so each restarts only when it changed.
    assert "if changed samples/temporal-run-task/egress-proxy samples/temporal-run-task/Makefile" in update
    assert "verify_egress" in update
    assert 'if gateway_changed; then\n    swap_gateway "$GW_REL"' in update
    startup = (ROOT / "deploy" / "vm" / "startup.sh").read_text()
    assert startup.index("MH_PREVIOUS_COMMIT=$(git") < startup.index("checkout -q -f FETCH_HEAD")


def test_a_deploy_applies_the_platform_stack_before_the_release_stack_and_only_past_the_guard():
    """An infrastructure change needs no one to run Terraform: the merge applies it, platform first,
    because the release stack reads the platform's outputs."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    platform = deploy.index("working-directory: deploy/terraform/platform")
    release = deploy.index("working-directory: deploy/terraform/release")
    assert platform < release
    step = deploy[platform:release]
    assert "terraform plan -input=false -detailed-exitcode -out=platform.tfplan" in step
    # The guard reads the plan before the apply, and the apply is of that plan, not a new one.
    assert step.index("deploy/platform_guard.py") < step.index("terraform apply -input=false platform.tfplan")


def test_the_platform_stack_lets_the_deploy_account_apply_it():
    platform = (ROOT / "deploy" / "terraform" / "platform" / "main.tf").read_text()
    for role in (
        "roles/compute.networkAdmin",
        "roles/compute.securityAdmin",
        "roles/iam.serviceAccountAdmin",
        "roles/iam.workloadIdentityPoolAdmin",
        "roles/resourcemanager.projectIamAdmin",
        "roles/secretmanager.admin",
        "roles/artifactregistry.admin",
        "roles/serviceusage.serviceUsageAdmin",
        "roles/firebase.admin",
        "roles/storage.admin",
    ):
        assert f'"{role}"' in platform, role


def test_the_vm_works_out_its_run_slots_from_its_own_memory():
    """The machine type in variables.tf is the one edit a resize needs: boot writes MH_MAX_SANDBOXES from
    capacity.py's rule, and no file names a count of runs that would go stale when the machine changes."""
    boot = (ROOT / "deploy" / "vm" / "boot.sh").read_text()
    # A run that fails falls through to the check below, whose message names what to do.
    assert 'slots=$(sudo -u mh python3 -I "$MH/src/meta_harness/capacity.py" || true)' in boot
    assert 'echo "MH_MAX_SANDBOXES=$slots"' in boot
    assert not re.search(r"MH_MAX_SANDBOXES=\d", boot), "boot works the count out, it does not write one down"
    variables = (ROOT / "deploy" / "terraform" / "release" / "variables.tf").read_text()
    comment = re.search(r'variable "machine_type" \{(.*?)default', variables, re.S)[1]
    assert "capacity.py" in comment and not re.search(r"\b\d+ runs\b", comment)


def test_capacity_runs_on_the_systems_python_alone():
    """Boot runs capacity.py with the system's Python before any release is installed, so it imports nothing
    outside the standard library."""
    source = (ROOT / "src" / "meta_harness" / "capacity.py").read_text()
    imported = set(re.findall(r"^(?:from|import) (\w+)", source, re.M))
    assert imported <= {"__future__", "json", "math", "sys", "pathlib", "typing"}, imported


def test_terraform_init_is_tried_again_after_a_passing_storage_error():
    """A deploy failed once on 'Failed to get existing workspaces: querying Cloud Storage failed'."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    assert (
        deploy.count(
            'for try in 1 2 3; do terraform init -input=false -backend-config="bucket=$STATE_BUCKET" && break;'
        )
        == 2
    )


def test_each_plan_is_tried_again_when_reading_the_state_fails():
    """A deploy failed once on 'error loading state: Failed to open state file at gs://...'."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    assert deploy.count("for try in 1 2 3; do") == 6, "init and plan in both stacks, the edge's plan, the VM's size"


def test_a_deploy_blocked_by_a_failed_check_opens_an_issue_that_names_the_check():
    """A failed check on main used to open an issue saying only "The VM reported: nothing" (#116)."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    assert "id: checks" in deploy
    assert 'if [ "${{ steps.checks.outcome }}" = "failure" ]; then' in deploy
    assert "blocked: a check failed on main" in deploy and "$(cat failed-checks.txt" in deploy


def test_the_e2e_judges_a_starter_crash_after_a_completed_workflow_by_its_result():
    stack = (ROOT / "samples" / "temporal-run-task" / "stack.sh").read_text()
    assert '[ "$status" -eq 139 ] && grep -q' in stack


def test_a_deploy_that_replaces_the_vm_drains_running_tasks_first():
    """#99: so no new task starts on a VM about to go, and running ones finish, up to a ceiling."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    drain, apply = (
        deploy.index("name: drain running tasks before the VM is replaced"),
        deploy.index("name: move the VM to the commit"),
    )
    assert deploy.index("name: plan the VM's move to the commit") < drain < apply
    assert "if: steps.release_plan.outputs.replaced == 'true'" in deploy[drain:apply]
    assert "drain.sh on" in deploy[drain:apply] and "max_minutes" in deploy[drain:apply]
    assert "$GITHUB_STEP_SUMMARY" in deploy[drain:apply], "tasks interrupted past the ceiling are named"
    boot = (ROOT / "deploy" / "vm" / "boot.sh").read_text()
    assert 'drain.sh" off' in boot, "the new VM's boot ends the drain"


def test_a_deploy_keeps_the_vms_size_unless_an_admin_asked_for_another():
    """A merge once could move the VM back to the release stack's default size. Each deploy now plans the VM at the
    size given to it, else the one an admin asked for on the Scale and cost page, else the one it runs."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    size, plan = deploy.index("name: work out the VM's size"), deploy.index("name: plan the VM's move to the commit")
    assert size < plan
    step = deploy[size:plan]
    assert "GIVEN: ${{ inputs.machine_type }}" in step, "the input is read from the environment, never the script"
    assert "deploy/vm/size.sh" in step and "machineType.basename()" in step
    assert "size=${GIVEN:-${asked:-$runs}}" in step
    assert deploy.count('[ -n "$MACHINE_TYPE" ] && sizing=(-var "machine_type=$MACHINE_TYPE")') == 2, "both plans"
    assert deploy.count('"${sizing[@]}" && break') == 2
    assert "machine_type:" in deploy[: deploy.index("concurrency:")], "Run workflow takes a machine type"


# The deployment's settings are local (git-ignored): the repo is public. The example stands in where the real
# file is missing, as in CI, which writes it from the MH_ENVIRONMENT secret only for a deploy.
EXAMPLE = ROOT / "deploy" / "environment.example.json"
REAL = ROOT / "deploy" / "environment.json"
SETTINGS = REAL if REAL.exists() else EXAMPLE
# Projects the deployment ran in before. Nothing may name them again.
RETIRED = ("meta-harness-prod", "57473592166")


def _deploy_files() -> list[Path]:
    """What deploys, runs or shows the deployment: everything but tests, which may use any name as data."""
    files = [ROOT / "Makefile", *WORKFLOWS.glob("*.yml")]
    for folder, patterns in (
        ("deploy", ("*.tf", "*.sh", "*.py", "*.md", "*.example", "*.json", "*.yaml", "*.service")),
        ("src", ("*.py",)),
        ("console/src", ("*.ts", "*.tsx")),
        ("docs", ("*.md",)),
    ):
        for pattern in patterns:
            files += (ROOT / folder).rglob(pattern)
    return [f for f in files if f not in (REAL, EXAMPLE) and "node_modules" not in f.parts]


def test_only_the_settings_file_names_the_project():
    """Moving the deployment is a change to deploy/environment.json alone: no stack, script, workflow, page or
    doc names a project, its number or its state bucket, and none names a project it used to run in."""
    settings = json.loads(SETTINGS.read_text())
    names = (settings["project"], settings["project_number"], settings["state_bucket"], *RETIRED)
    found = [(f.relative_to(ROOT), n) for f in _deploy_files() for n in names if n in f.read_text()]
    assert found == []


def test_the_real_settings_are_never_in_the_repo():
    """The repo is public: which project, bucket and site production is stays on the machines that deploy, and
    in the MH_ENVIRONMENT secret. The example has the same keys, so it shows the whole shape."""
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    assert "deploy/environment.json" not in tracked.splitlines()
    ignored = subprocess.run(["git", "check-ignore", "-q", "deploy/environment.json"], cwd=ROOT)
    assert ignored.returncode == 0, ".gitignore must keep deploy/environment.json out"
    assert json.loads(EXAMPLE.read_text()).keys() == json.loads(SETTINGS.read_text()).keys()
    if REAL.exists():
        values = [str(v) for k, v in json.loads(REAL.read_text()).items() if k not in ("region", "zone", "github_repo")]
        files = [ROOT / f for f in tracked.splitlines() if (ROOT / f).is_file()]
        found = [(str(f.relative_to(ROOT)), v) for f in files for v in values if v in f.read_text(errors="ignore")]
        assert found == [], "a tracked file names the deployment"
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    assert "secrets.MH_ENVIRONMENT" in deploy and "::add-mask::" in deploy


def test_the_settings_file_is_exactly_the_platform_stacks_settings():
    """It is passed to the platform stack with -var-file, so each key is a variable there, and none of
    those variables has a default that could stand in for a missing setting."""
    settings = json.loads(SETTINGS.read_text())
    variables = (ROOT / "deploy" / "terraform" / "platform" / "variables.tf").read_text()
    for key in settings:
        block = re.search(rf'variable "{key}" \{{(.*?)\n\}}', variables, re.S)
        assert block, f"{key} is not a platform variable"
        assert "default" not in block[1], f"{key} has a default"
    assert {"project", "project_number", "region", "zone", "state_bucket", "console_site"} <= settings.keys()


def test_both_stacks_take_their_state_bucket_from_the_settings_file():
    for stack in ("platform", "release"):
        main = (ROOT / "deploy" / "terraform" / stack / "main.tf").read_text()
        backend = re.search(r'backend "gcs" \{(.*?)\}', main, re.S)[1]
        assert "bucket" not in backend, stack
    release = (ROOT / "deploy" / "terraform" / "release" / "main.tf").read_text()
    assert "bucket = var.state_bucket" in release
    makefile = (ROOT / "Makefile").read_text()
    assert "-backend-config=bucket=$(STATE_BUCKET)" in makefile and "-var-file=$(CURDIR)/$(SETTINGS)" in makefile
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    assert (
        '-var-file="$GITHUB_WORKSPACE/deploy/environment.json"' in deploy
        and '-var "state_bucket=$STATE_BUCKET"' in deploy
    )


def test_the_platform_stack_checks_the_project_number_it_is_given():
    platform = (ROOT / "deploy" / "terraform" / "platform" / "main.tf").read_text()
    assert "self.number == var.project_number" in platform


def test_only_a_console_source_or_docs_change_skips_the_slow_checks():
    scope, _ = _checks_scripts()

    assert not scope.needs_slow_checks(["console/src/features/tasks/TaskPage.tsx", "console/src/theme.ts"])
    assert not scope.needs_slow_checks(["docs/technical-design.md", "README.md", "console/src/api.ts", ""])
    # A dependency, a build setting, any service or image code, a workflow: the checks run.
    for path in (
        "console/package-lock.json",
        "console/vite.config.ts",
        "src/meta_harness/planner/service.py",
        "images/harness-pi/server/harness.ts",
        "samples/temporal-run-task/stack.sh",
        ".github/workflows/e2e.yml",
        "config/models.json",
        "tests/test_edge.py",
    ):
        assert scope.needs_slow_checks(["console/src/api.ts", path]), path
    assert scope.needs_slow_checks([]), "with nothing to go on, the checks run"


def test_a_change_to_the_consoles_source_alone_runs_only_the_console_check():
    """A string's wording took a five-minute Python suite (2026-11-29): no Python file had changed."""
    scope, _ = _checks_scripts()

    assert scope.scope(["console/src/features/config/SkillsView.tsx"]) == "console"
    assert scope.scope(["console/src/api.ts", "docs/technical-design.md", "README.md"]) == "console"
    assert scope.scope(["docs/technical-design.md"]) == "docs"
    # AGENTS.md is read by a Python test, and any other file may change what one tests: they run.
    assert scope.scope(["console/src/api.ts", "AGENTS.md"]) == "skip"
    assert scope.scope(["console/src/api.ts", "src/meta_harness/planner/service.py"]) == "run"
    assert scope.scope(["console/package.json"]) == "run"
    assert scope.scope([]) == "run"
    assert "console web app" not in scope.SKIPS["console"] and "control plane tests" in scope.SKIPS["console"]
    assert set(scope.SKIPS["skip"]) == {"zero-cost end-to-end check", "sandbox runs this repo's checks"}
    workflow = (ROOT / ".github" / "workflows" / "control-plane.yml").read_text()
    console_job = workflow.split("  console-parts:", 1)[1].split("\n  console:", 1)[0]
    # Every test that reads the console's source runs there (tests/test_console_source_mark.py), and none skips.
    assert "uv run pytest -q -rs -n auto -m console_source tests | tee pytest.out" in console_job, "the scan moves"
    assert console_job.count("if: needs.scope.outputs.scope == 'console' && matrix.part == 'browser'") == 2
    assert 'if grep "SKIPPED" pytest.out; then' in console_job and "set -o pipefail" in console_job


def test_each_check_skips_only_when_the_scope_job_names_it():
    """With no list, when the scope job fails or times out, `'[]'` stands in and the check runs."""
    for name, job in _check_jobs().items():
        listed = _whole(name) or name
        quoted = listed.replace("'", "''")
        skips = f"!contains(fromJSON(needs.scope.outputs.skip || '[]'), '{quoted}') }}}}"
        assert job["if"] in (
            f"${{{{ !cancelled() && {skips}",
            f"${{{{ github.event_name == 'pull_request' && {skips}",
        ), name
        assert "scope" in job["needs"], name
    for workflow in ("control-plane.yml", "e2e.yml"):
        text = (WORKFLOWS / workflow).read_text()
        assert 'run: python3 deploy/checks_scope.py "$GITHUB_EVENT_NAME" "$GITHUB_SHA" >>"$GITHUB_OUTPUT"' in text
        assert "skip: ${{ steps.scope.outputs.skip }}" in text and "fetch-depth: 2" in text


def test_the_job_with_the_deploy_identity_runs_no_file_from_src():
    """A task's pull request can change src/, and merges on a review. The deploy job signs in to Google Cloud
    as the deploy account, so the version is worked out in a job with no identity and checked before use."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    version_job, deploy_job = (
        deploy.split("\n  production:\n")[0].split("\n  version:\n")[1],
        deploy.split("\n  deploy:\n")[1],
    )
    assert "python3 src/" not in deploy_job and "uv run" not in deploy_job
    assert "needs: [version, production]" in deploy_job
    production = deploy.split("\n  production:\n")[1].split("\n  deploy:\n")[0]
    assert "python3 src/" not in production and "uv run" not in production
    assert "MH_VERSION: ${{ needs.version.outputs.version }}" in deploy_job
    assert '[[ "$MH_VERSION" =~ ^[0-9]+\\.[0-9]+\\.[0-9]+$ ]]' in deploy_job, "the whole answer is checked before use"
    assert "needs.version.outputs" not in deploy_job.split("steps:", 1)[1], "never written into a script"
    assert "contents: read" in version_job and "id-token" not in version_job
    assert 'TF_VAR_operators: ""' in version_job, "the workflow's secrets do not reach the version job"
    assert "persist-credentials: false" in version_job


def test_the_boot_script_does_not_run_the_version_file_as_root():
    boot = (ROOT / "deploy" / "vm" / "boot.sh").read_text()
    assert 'sudo -u mh python3 "$MH/src/meta_harness/versioning.py"' in boot
    assert 'echo "MH_VERSION=$(' not in boot, "what the file prints is checked before it is written to the environment"


def test_the_vm_runs_the_gateway_image_this_repo_names_by_version_and_digest():
    """The gateway starts with the provider keys, and nothing here checks its code: it runs the image an
    operator-merged file names, by digest, so a release republished under its tag could not change what runs."""
    services = (ROOT / "deploy" / "vm" / "services.sh").read_text()
    repo = re.search(r"^GATEWAY_IMAGE_REPO=(\S+)$", services, re.M).group(1)
    ref = (ROOT / "deploy" / "vm" / "gateway.ref").read_text().strip()
    assert re.fullmatch(re.escape(repo) + r":[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64}", ref)
    boot = (ROOT / "deploy" / "vm" / "boot.sh").read_text()
    assert "GW_REL=$(tr -d '[:space:]' <\"$MH/deploy/vm/gateway.ref\")" in boot
    assert 'if ! gateway_image "$GW_REL" || ! [[ "$GW_REL" =~ :[0-9]+\\.[0-9]+\\.[0-9]+@sha256:[0-9a-f]{64}$ ]]' in boot
    assert repo not in boot, "the image's name is services.sh's"
    smoke = (ROOT / "deploy" / "gateway_image.sh").read_text()
    assert repo not in smoke, "the smoke check reads the image's name from gateway.ref"


def test_the_gateway_runs_in_its_image_as_mh_svc_with_no_capabilities():
    """Root runs only the docker client; mh-svc stays outside the docker group (VL-14400)."""
    unit = (UNITS / "mh-gateway@.service").read_text()
    assert "\nUser=" not in unit
    run = re.search(r"^ExecStart=(.*?[^\\])$", unit, re.M | re.S).group(1)
    for flag in (
        "--init",
        "--network host",
        "--user ${GATEWAY_USER}",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--env-file /etc/meta-harness/env",
        "--volume /etc/meta-harness/gateway-%i-serve.py:/opt/mh-gateway-serve.py:ro",
        "--entrypoint /venv/bin/python ${GATEWAY_RELEASE} -P /opt/mh-gateway-serve.py",
    ):
        assert flag in run, flag
    services = (ROOT / "deploy" / "vm" / "services.sh").read_text()
    assert '"$GATEWAY_SLOTS/gateway-$new-serve.py"' in services
    assert "GATEWAY_USER=%s:%s" in services


def test_the_smoke_check_starts_the_image_as_the_unit_does():
    """What CI checks is what the VM runs: the same flags, the same launcher and entry point."""
    smoke = (ROOT / "deploy" / "gateway_image.sh").read_text()
    for flag in (
        "--init",
        "--network host",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        ':/opt/mh-gateway-serve.py:ro"',
        '--entrypoint /venv/bin/python "$ref" -P /opt/mh-gateway-serve.py 8080',
    ):
        assert flag in smoke, flag
    workflow = (ROOT / ".github" / "workflows" / "gateway-image.yml").read_text()
    for path in ("deploy/vm/gateway.ref", "deploy/vm/gateway_serve.py", "deploy/vm/units/mh-gateway@.service"):
        assert f"      - {path}\n" in workflow, f"a change to {path} runs the smoke check"


def test_the_smoke_check_covers_every_gateway_route_muxxy_names():
    """A route Muxxy calls that a new gateway image dropped fails the image's check, not production. The routes are
    read from every module that calls the gateway, so a new call there fails this test until the check covers it."""
    from meta_harness import ai

    named: set[str] = set()
    for path in (ROOT / "src" / "meta_harness").rglob("*.py"):
        text = path.read_text()
        if "GATEWAY_URL()" not in text:
            continue
        for line in text.splitlines():
            if not re.search(r"@(app|router)\.", line):
                named |= {re.sub(r"\{[^}]*\}", "{}", p) for p in re.findall(r'f?"(/v1/[^"\s]+)"', line)}
    assert ai.STRUCTURED in named and "/v1/run-grants" in named, "the scan reads the modules that call the gateway"
    smoke = (ROOT / "deploy" / "gateway_image.sh").read_text()
    block = smoke[smoke.index("ROUTES=(") : smoke.index(")\nSMOKE=")]
    checked = {re.sub(r"\{[^}]*\}", "{}", r.strip().strip("'")) for r in block.splitlines()[1:] if r.strip()}
    # Talk's WebSocket is not in the gateway's OpenAPI document; its capabilities route stands for it.
    assert named - {ai.SPOKEN} <= checked, named - {ai.SPOKEN} - checked


def _secret_functions(tmp_path, gcloud: str) -> str:
    """A script holding boot.sh's secret functions, with a stand-in gcloud and no waits between tries."""
    boot = (ROOT / "deploy" / "vm" / "boot.sh").read_text()
    functions = boot[boot.index("SECRET_WAITS=(") : boot.index("umask 077")]
    stub = tmp_path / "bin" / "gcloud"
    stub.parent.mkdir()
    stub.write_text("#!/bin/bash\n" + gcloud)
    stub.chmod(0o755)
    return (
        f'set -eEuo pipefail\nPATH="{stub.parent}:$PATH"\nPROJECT=p\nlog() {{ echo "[boot] $*"; }}\n'
        + functions
        + "SECRET_WAITS=(0 0 0 0 0)\n"
    )


def _bash(script: str):
    import subprocess

    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)


def test_a_secret_read_that_fails_at_first_is_tried_again_before_the_boot_gives_up(tmp_path):
    count = tmp_path / "count"
    flaky = f'n=$(cat {count} 2>/dev/null || echo 0); echo $((n + 1)) >{count}; [ "$n" -ge 2 ] || {{ echo "UNAVAILABLE" >&2; exit 1; }}; echo sk-value'
    ran = _bash(_secret_functions(tmp_path, flaky) + 'key=$(secret ANTHROPIC_API_KEY)\necho "KEY=$key"\n')

    assert ran.returncode == 0 and ran.stdout == "KEY=sk-value\n"
    assert ran.stderr.count("reading the secret ANTHROPIC_API_KEY failed") == 2 and "try 2 of 5" in ran.stderr


def test_a_secret_that_stays_unreadable_or_is_empty_stops_the_boot_naming_it_and_writes_no_key(tmp_path):
    for gcloud in ('echo "PERMISSION_DENIED" >&2; exit 1', "exit 0"):
        ran = _bash(_secret_functions(tmp_path, gcloud) + 'key=$(secret OPENAI_API_KEY)\necho "OPENAI_API_KEY=$key"\n')

        assert ran.returncode != 0 and "OPENAI_API_KEY=" not in ran.stdout, "no empty key is written"
        assert "the secret OPENAI_API_KEY could not be read or is empty" in ran.stderr
        assert "gcloud secrets versions add OPENAI_API_KEY" in ran.stderr, "the message says what to do"
        (tmp_path / "bin" / "gcloud").unlink()
        (tmp_path / "bin").rmdir()


def test_an_optional_secret_is_nothing_when_missing_and_stops_the_boot_when_it_exists_but_cannot_be_read(tmp_path):
    missing = _bash(
        _secret_functions(tmp_path, 'echo "ERROR: NOT_FOUND: Secret not found or has no versions" >&2; exit 1')
        + 'email=$(optional_secret MH_JIRA_EMAIL)\necho "email=[$email]"\n'
    )
    assert missing.returncode == 0 and missing.stdout == "email=[]\n" and missing.stderr == ""

    (tmp_path / "bin" / "gcloud").unlink()
    (tmp_path / "bin").rmdir()
    outage = _bash(
        _secret_functions(tmp_path, 'echo "UNAVAILABLE" >&2; exit 1')
        + 'email=$(optional_secret MH_JIRA_EMAIL)\necho "email=[$email]"\n'
    )
    assert outage.returncode != 0 and "email=" not in outage.stdout
    assert "the optional secret MH_JIRA_EMAIL exists but could not be read" in outage.stderr


def test_the_boot_script_reads_no_secret_where_a_failure_would_go_unnoticed():
    """echo "NAME=$(secret NAME)" and a read in a loop's word list both succeed whatever the read did."""
    import re

    boot = (ROOT / "deploy" / "vm" / "boot.sh").read_text()
    code = [line for line in boot.splitlines() if not line.lstrip().startswith("#")]
    assert not [line for line in code if re.search(r"echo .*\$\((optional_)?secret ", line)]
    assert not [line for line in code if re.search(r"for .* in .*\$\((optional_)?secret ", line)]
    assert not [line for line in code if re.search(r"^\s*(optional_)?secret \S+ *[>|]", line)]


def test_a_newer_merge_never_cancels_the_checks_the_deploy_of_an_earlier_one_waits_for():
    """Two merges minutes apart: the first commit's checks were cancelled by the second, its deploy read the
    cancelled check as failed, stopped, and opened a 'deploy blocked' issue. On main each commit's checks are
    a concurrency group of their own; a pull request's still replace one another."""
    for name in ("control-plane.yml", "e2e.yml"):
        workflow = (WORKFLOWS / name).read_text()
        assert "-${{ github.event_name == 'pull_request' && github.ref || github.sha }}" in workflow, name
        assert "-${{ github.ref }}\n" not in workflow, name


class _GitHub:
    """GitHub's answers about one merged commit, `merge`, the commit before it, `before`, and the pull request's last
    one, `head`. A check is named by its first word, and one left out did not run. One that ran twice names both
    endings, oldest first: "failure success". GitHub lists the newest first."""

    def __init__(self, **checks: dict[str, str]) -> None:
        self.checks = checks
        self.trees = {"merge": "t1", "head": "t1"}
        self.pulls = [{"merged_at": "2026-12-13T20:00:00Z", "head": {"sha": "head"}}]

    def __call__(self, path: str) -> object:
        where = path.removeprefix("repos/o/r/")
        if where == "commits/merge/pulls":
            return self.pulls
        if where.startswith("git/commits/"):
            return {"tree": {"sha": self.trees[where.removeprefix("git/commits/")]}}
        commit = re.fullmatch(r"commits/(\w+)/check-runs\?per_page=100", where).group(1)
        ran = [(first, how) for first, ways in self.checks.get(commit, {}).items() for how in ways.split()]
        return {"check_runs": [_run(first, how, number) for number, (first, how) in enumerate(ran)][::-1]}


CHECKS = {
    "control": "control plane tests",
    "console": "console web app",
    "e2e": "zero-cost end-to-end check",
    "harness": "harness server tests",
    "sandbox": "sandbox runs this repo's checks",
}


def _run(first: str, how: str, number: int = 0) -> dict:
    """A check's run that ended this way, or that is still `running`."""
    name, done = CHECKS.get(first, first), how != "running"
    ended = {"status": "completed", "conclusion": how} if done else {"status": "in_progress", "conclusion": None}
    return {"id": number, "name": name, **ended, "html_url": f"https://x/{first}"}


def _all(how: str, **but: str) -> dict[str, str]:
    return {**dict.fromkeys(CHECKS, how), **but}


def _settled(github: _GitHub, unaltered: str = "run") -> set[str]:
    scope, checks = _checks_scripts()
    found = checks.settled("o/r", "merge", "before", scope.SKIPS[unaltered], github)
    return {first for first, name in CHECKS.items() if name in found}


def test_main_skips_each_check_that_passed_on_the_pull_request_on_the_same_files():
    """Main ran for thirteen minutes after each merge, on exactly the files that had just passed."""
    assert _settled(_GitHub(head=_all("success"))) == set(CHECKS)
    # One that did not pass there runs, however it ended. Of two runs, the newest counts.
    for how in ("failure", "cancelled", "neutral", "skipped", "running", "success failure", "success running"):
        assert _settled(_GitHub(head=_all("success", e2e=how))) == set(CHECKS) - {"e2e"}, how
    assert _settled(_GitHub(head=_all("cancelled success", e2e="failure success"))) == set(CHECKS)
    # Main moved under the pull request, or nobody merged one: the files were never tested together.
    moved, by_hand = _GitHub(head=_all("success")), _GitHub(head=_all("success"))
    moved.trees["head"] = "t2"
    by_hand.pulls = [{"merged_at": None, "head": {"sha": "head"}}]
    assert _settled(moved) == _settled(by_hand) == set()


def test_main_skips_what_the_change_cannot_alter_only_when_the_commit_before_passed_it():
    """A console change merged after one that broke the control plane must not make main look healthy."""
    not_the_consoles = set(CHECKS) - {"console"}
    console_only = {**_all("skipped"), "console": "success"}
    assert _settled(_GitHub(head=console_only, before=_all("success")), "console") == set(CHECKS)
    # A check skipped on main is one main passes, so a run of such merges skips them all.
    assert _settled(_GitHub(head=console_only, before=_all("skipped")), "console") == set(CHECKS)
    for how in ("failure", "running", "cancelled"):
        github = _GitHub(head=console_only, before=_all("success", control=how))
        assert _settled(github, "console") == set(CHECKS) - {"control"}, how
    # With main moved under it, the console's own check runs and the rest still cannot have changed.
    moved = _GitHub(head=console_only, before=_all("success"))
    moved.trees["head"] = "t2"
    assert _settled(moved, "console") == not_the_consoles
    assert _settled(_GitHub(head=_all("skipped"), before=_all("success")), "docs") == set(CHECKS)
    # A change to code is never excused by the commit before it.
    assert _settled(_GitHub(head=_all("failure"), before=_all("success"))) == set()


def test_every_check_runs_when_github_cannot_be_read(monkeypatch):
    _, checks = _checks_scripts()
    waits: list[float] = []
    monkeypatch.setattr(checks.time, "sleep", waits.append)

    def down(*args: object, **kwargs: object) -> None:
        raise subprocess.CalledProcessError(1, "gh", stderr="HTTP 503")

    monkeypatch.setattr(checks.subprocess, "run", down)
    assert checks.settled("o/r", "merge", "before", checks.REQUIRED) == []
    assert waits == [2.0, 4.0, 8.0], "a read that fails is tried again before it counts"


@pytest.mark.parametrize(
    "event, skip", [("push", ["console web app"]), ("pull_request", ["sandbox runs this repo's checks"])]
)
def test_the_scope_job_prints_the_scope_and_the_jobs_to_skip(monkeypatch, event, skip):
    scope, checks = _checks_scripts()
    asked = []
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(scope, "git", lambda *args: "before\n" if args[0] == "rev-parse" else "src/a.py\n")
    monkeypatch.setattr(checks, "settled", lambda *args: asked.append(args) or ["console web app"])
    printed = scope.outputs(event, "merge")
    assert printed.splitlines() == ["scope=run", f"skip={json.dumps(skip)}"], "two outputs, one line each"
    unaltered = (["sandbox runs this repo's checks"],)
    assert asked == ([("o/r", "merge", "before", *unaltered)] if event == "push" else []), "a pull request asks nothing"


def test_the_deploy_waits_until_main_has_passed_or_skipped_every_check(monkeypatch, tmp_path):
    _, checks = _checks_scripts()
    monkeypatch.chdir(tmp_path)
    github = _GitHub(merge={})
    # What main says at each look: nothing yet, a check still running, then each one passed or skipped.
    # A check that failed and is running again has not failed.
    looks = iter([_all("skipped", e2e="failure running"), _all("skipped", e2e="failure success")])

    def pause(seconds: float) -> None:
        assert seconds == checks.LOOK_SECONDS
        github.checks["merge"] = next(looks)

    assert checks.wait("o/r", "merge", github, pause) == 0
    assert next(looks, None) is None and not checks.FAILED_CHECKS.exists()

    # A check that ended any other way stops the deploy, and the issue it opens names it and links its run.
    for how in ("failure", "cancelled", "timed_out", "neutral"):
        github.checks["merge"] = {**_all("success", control=how, e2e="running"), "deploy to Google Cloud": "failure"}
        assert checks.wait("o/r", "merge", github, pause) == 1
        assert checks.FAILED_CHECKS.read_text() == f"- control plane tests: {how}, https://x/control\n"


def test_the_deploy_keeps_looking_while_github_does_not_answer_and_gives_up_in_time(monkeypatch, tmp_path):
    _, checks = _checks_scripts()
    monkeypatch.chdir(tmp_path)
    answers = iter([checks.Unread("down"), {"check_runs": [_run(first, "success") for first in CHECKS]}])

    def once_down(path: str) -> object:
        if isinstance(answer := next(answers), Exception):
            raise answer
        return answer

    assert checks.wait("o/r", "merge", once_down, lambda _: None) == 0
    waited: list[float] = []
    assert checks.wait("o/r", "merge", _GitHub(merge=_all("running")), waited.append) == 1
    assert sum(waited) == (checks.LOOKS - 1) * checks.LOOK_SECONDS
    assert checks.FAILED_CHECKS.read_text() == "The checks did not finish in 30 minutes.\n"


def test_a_waiting_deploy_ships_its_own_commit_when_main_moves_on():
    """Each deploy once canceled itself when main had a newer commit. With merges landing faster than main's checks
    finished, every deploy stopped, and twelve in a row shipped nothing. Now the running deploy waits for its own
    checks and ships, and the concurrency group keeps the newest merge waiting behind it."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    assert "gh run cancel" not in deploy and "actions: write" not in deploy
    wait = deploy.split("- name: wait for main's checks to pass at this commit")[1].split("- name:")[0]
    assert "commits/main" not in wait, "the wait reads only its own commit's checks"
    assert "group: deploy\n  cancel-in-progress: false" in deploy, "a running deploy is never canceled"


def test_every_platform_default_passes_its_own_validation():
    """`terraform validate` does not apply a variable's validation to its default, so a default that fails its
    own rule passed CI and stopped the deploy: "muxxy" is 5 letters, and the site rule wanted 6."""
    text = (ROOT / "deploy" / "terraform" / "platform" / "variables.tf").read_text()
    checked = 0
    for name, body in re.findall(r'variable "([\w]+)" \{(.*?)\n\}', text, re.S):
        rule = re.search(r'regex\("((?:[^"\\]|\\.)*)"', body)
        default = re.search(r"default\s*=\s*(\[[^\]]*\]|\"[^\"]*\")", body)
        if not rule or not default:
            continue
        pattern = rule.group(1).replace("\\\\", "\\")
        values = re.findall(r'"([^"]*)"', default.group(1))
        for value in values:
            assert re.fullmatch(pattern, value), f"{name}'s default {value!r} fails its own validation {pattern}"
            checked += 1
    assert checked >= 3, "the site names' defaults are checked"
    # A name of five letters is a site name Firebase accepts.
    site = re.search(r'variable "console_next_site" \{.*?regex\("([^"]+)"', text, re.S).group(1).replace("\\\\", "\\")
    assert re.fullmatch(site, "muxxy") and not re.fullmatch(site, "muxx")


def test_no_plan_prints_who_may_use_the_console() -> None:
    """The lists of people are sensitive, variable and output alike: the deploy's plan is in a public log."""
    platform = ROOT / "deploy/terraform/platform"
    for name, text in (
        ("variable", (platform / "variables.tf").read_text()),
        ("output", (platform / "outputs.tf").read_text()),
    ):
        for who in ("operators", "admins"):
            block = re.search(rf'{name} "{who}" \{{(.*?)\n\}}', text, re.DOTALL)
            assert block, f"the platform stack has no {name} {who}"
            assert re.search(r"sensitive\s*=\s*true", block.group(1)), f"the {name} {who} is not sensitive"


def test_the_sandbox_checks_parts_run_everything_the_one_command_runs():
    """The sandbox check runs in parts, side by side, to cut a pull request's wait. Between them they run what
    `make image-checks` runs as one command, and the check the deploy waits for passes only when all did."""
    workflow = (ROOT / ".github" / "workflows" / "e2e.yml").read_text()
    whole = re.search(
        r"^IMAGE_CHECKS \?= (.+)$", (ROOT / "samples/temporal-run-task/Makefile").read_text(), re.M
    ).group(1)
    parts = dict(re.findall(r"- part: (\S+)\n\s+checks: (.+)", workflow))
    assert set(parts) == {"python-a", "python-b", "console"}
    python, console = whole.split(" && cd console && ", 1)
    assert parts["console"] == f"cd console && {console}"
    # The two Python parts: the first names some test folders, the second ignores exactly those and runs the rest.
    # Across cores, as a task's agent runs them: run one at a time, the check never met the run that filled the
    # sandbox's database.
    named = parts["python-a"].split("uv run pytest -q -n auto ", 1)[1].split()
    assert named and all((ROOT / folder).is_dir() for folder in named)
    ignored = " ".join(f"--ignore={folder}" for folder in named)
    assert parts["python-b"] == f"uv sync && uv run pytest -q -n auto {ignored}"
    assert parts["python-a"].replace(" " + " ".join(named), "") == python
    # One check, under its old name, stands for all the parts.
    result = workflow.split("  image-checks:", 1)[1].split("\n  harness-server:", 1)[0]
    assert "name: sandbox runs this repo's checks" in result and "needs: [scope, image-check-parts]" in result
    assert '[ "$PARTS" = success ]' in result


def _matrix(workflow: str, job: str) -> list[dict]:
    """A job's matrix rows, as the workflow file lists them."""
    import yaml

    return yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"][job]["strategy"]["matrix"]["include"]


def test_the_control_plane_tests_split_the_suite_where_the_sandbox_check_does():
    """Two parts side by side: the first names the folders the sandbox check's first Python part names, and the second
    ignores exactly those, so a new folder runs in it without a change here."""
    sandbox = dict(re.findall(r"- part: (\S+)\n\s+checks: (.+)", (WORKFLOWS / "e2e.yml").read_text()))
    named = sandbox["python-a"].split("uv run pytest -q -n auto ", 1)[1].split()
    first, rest = _matrix("control-plane.yml", "test-parts")
    assert first["tests"].split() == named
    assert rest["tests"] == " ".join(f"--ignore={folder}" for folder in named)
    assert {first["data"], rest["data"]} == {"planner", "rest"}


def test_the_coverage_report_runs_no_test_and_reads_what_the_test_parts_recorded():
    """The suite ran twice, once under coverage, and the coverage run set how long a pull request waited: 11 to 20
    minutes, cut off twice at its limit. Now the test parts record coverage on a pull request, with the core that adds
    almost nothing to a run, and the report only combines it."""
    import yaml

    jobs = yaml.safe_load((WORKFLOWS / "control-plane.yml").read_text())["jobs"]
    parts, report = jobs["test-parts"], jobs["quality"]
    assert parts["env"]["COVERAGE_CORE"] == "sysmon"
    run = next(
        step for step in parts["steps"] if step.get("name") == "make test, with every database test required to run"
    )
    assert (
        run["env"]["COVER"]
        == "${{ github.event_name == 'pull_request' && '--cov=src/meta_harness --cov-report=' || '' }}"
    )
    assert "uv run pytest -q -rs -n auto $COVER $TESTS | tee pytest.out" in run["run"]
    upload = next(step for step in parts["steps"] if "upload-artifact" in step.get("uses", ""))
    assert upload["with"]["include-hidden-files"] is True and upload["with"]["name"] == "coverage-${{ matrix.data }}"
    assert report["needs"] == ["scope", "test-parts"]
    script = "\n".join(step.get("run", "") for step in report["steps"])
    assert "pytest" not in script and "uv run coverage combine .coverage.*" in script
    download = next(step for step in report["steps"] if "download-artifact" in step.get("uses", ""))
    assert download["with"] == {"pattern": "coverage-*", "merge-multiple": True}


def test_the_end_to_end_parts_run_every_step_once():
    """The end-to-end check runs in parts side by side. Between them they run every step of e2e.sh, each once."""
    script = (ROOT / "samples/temporal-run-task/e2e.sh").read_text()
    steps = re.search(r'^STEPS="(.+)"$', script, re.M).group(1).split()
    assert re.findall(r"^if wanted ([\w-]+); then$", script, re.M) == steps
    parted = [step for row in _matrix("e2e.yml", "e2e-parts") for step in row["steps"].split()]
    assert sorted(parted) == sorted(steps)
    result = (WORKFLOWS / "e2e.yml").read_text().split("\n  e2e:\n", 1)[1].split("\n  # The checks a task", 1)[0]
    assert "name: zero-cost end-to-end check" in result and "needs: [scope, e2e-parts]" in result
    assert '[ "$PARTS" = success ]' in result


def test_the_e2e_script_refuses_a_step_it_does_not_have(tmp_path):
    script = ROOT / "samples/temporal-run-task/e2e.sh"
    refused = subprocess.run(
        ["bash", str(script)], env={"PATH": "/usr/bin:/bin", "GATEWAY": "fake", "E2E_STEPS": "run no-such-step"},
        capture_output=True, text=True, check=False, cwd=tmp_path,
    )  # fmt: skip
    assert refused.returncode == 2 and "e2e.sh has no step no-such-step" in refused.stdout


def test_the_console_parts_run_every_check_the_one_job_ran():
    """The console's check runs in parts side by side, the unit tests cut in two by vitest's --shard."""
    checks = " && ".join(row["checks"] for row in _matrix("control-plane.yml", "console-parts"))
    for command in (
        "npm run typecheck",
        "npm test -- --shard=1/2",
        "npm test -- --shard=2/2",
        "npm run build",
        "npx playwright install --with-deps chromium",
        'npm run test:browser -- --grep-invert "color contrast"',
    ):
        assert command in checks, command
    result = (WORKFLOWS / "control-plane.yml").read_text().split("\n  console:\n", 1)[1]
    assert "name: console web app" in result and "needs: [scope, console-parts]" in result


def test_the_sandbox_check_runs_only_for_a_change_to_what_it_proves():
    """It took 9 to 12 minutes on every pull request. It proves the image and the sandbox can run this repo's checks,
    so only a change to those, or to what installs or runs the checks, runs it."""
    scope, _ = _checks_scripts()
    for path in (
        "images/harness-pi/Dockerfile",
        "samples/temporal-run-task/stack.sh",
        "src/meta_harness/run_service/sandbox.py",
        "src/meta_harness/run_service/egress_check.py",
        "uv.lock",
        "pyproject.toml",
        "console/package-lock.json",
        "console/vite.config.ts",
        "tests/conftest.py",
        ".github/workflows/e2e.yml",
    ):
        assert scope.touches_the_sandbox(["src/meta_harness/said.py", path]), path
        assert "sandbox runs this repo's checks" not in scope.skips(["src/meta_harness/said.py", path]), path
    assert scope.touches_the_sandbox([]), "with nothing to go on, the check runs"
    for paths in (["src/meta_harness/said.py"], ["tests/supervisor/test_rules.py", "console/src/api.ts"]):
        assert not scope.touches_the_sandbox(paths)
        assert scope.skips(paths) == ["sandbox runs this repo's checks"]
    # A scope that skips it already lists it once.
    assert scope.skips(["console/src/api.ts", "AGENTS.md"]) == list(scope.SKIPS["skip"])


def test_the_vm_and_ci_keep_a_runs_sandbox_off_this_machines_own_services():
    """VL-14401: a sandbox on its run's internal network could reach the gateway and the control-plane services
    at the network's gateway address. One script holds the rule; the VM's boot and CI's end-to-end check run it,
    and the egress check proves it from inside a sandbox."""
    script = (ROOT / "deploy/vm/host-firewall.sh").read_text()
    assert "-i br-+" in script and "--dst-type LOCAL --limit-iface-in" in script and "-j DROP" in script
    assert "8080,8301:8304" in script and "iptables -C" in script, "the rule is added once, however often boot runs"
    boot = (ROOT / "deploy/vm/boot.sh").read_text()
    assert boot.index("host-firewall.sh") < boot.index("systemctl enable mh-postgres"), (
        "the rule is in place before a service starts"
    )
    e2e = (ROOT / ".github/workflows/e2e.yml").read_text()
    assert e2e.index("deploy/vm/host-firewall.sh") < e2e.index("run: make e2e")
    check = (ROOT / "src/meta_harness/run_service/egress_check.py").read_text()
    assert "guarded_ports()" in check and "host-firewall.sh" in check


def test_only_the_units_that_run_containers_run_as_the_docker_user():
    """VL-14400: access to Docker is control of the VM. The services that answer requests run as mh-svc, which
    boot.sh keeps out of the docker group; Temporal, which listens on 127.0.0.1 alone, and the migration job
    stay as they were. The gateway's unit runs only the docker client, as root, and the gateway in its container
    runs as mh-svc."""
    users = {}
    for unit in sorted(UNITS.glob("*.service")):
        named = [line.split("=", 1)[1] for line in unit.read_text().splitlines() if line.startswith("User=")]
        users[unit.stem] = named[0] if named else "root"
    assert {name for name, user in users.items() if user == "mh"} == {
        "mh-worker", "mh-images", "mh-egress", "mh-temporal", "mh-migrate",
    }  # fmt: skip
    assert {name for name, user in users.items() if user == "mh-svc"} == {
        "mh-planner", "mh-tasks", "mh-events", "mh-scheduler",
    }  # fmt: skip
    assert users["mh-postgres"] == "root" and len(users) == 11
    assert users["mh-gateway@"] == "root"
    assert "--user ${GATEWAY_USER}" in (UNITS / "mh-gateway@.service").read_text()
    services = (ROOT / "deploy/vm/services.sh").read_text()
    assert '"$(id -u mh-svc)" "$(id -g mh-svc)"' in services, "the container's user is mh-svc"
    boot = (ROOT / "deploy/vm/boot.sh").read_text()
    assert "usermod -aG mh mh-svc" in boot and "usermod -aG docker mh\n" in boot
    assert "docker mh-svc" not in boot.replace("gpasswd -d mh-svc docker", ""), "nothing adds mh-svc to docker"
    assert "grep -qx docker" in boot, "a boot stops when mh-svc is in the docker group"


def test_the_planner_reads_an_images_programs_from_the_file_the_image_builder_writes():
    """The planner has no Docker, so mh-images writes the list after each build and both read one directory."""
    images = (UNITS / "mh-images.service").read_text()
    assert "-m meta_harness.config.programs" in images
    boot = (ROOT / "deploy/vm/boot.sh").read_text()
    assert 'echo "MH_IMAGE_PROGRAMS_DIR=$STATE/programs"' in boot and '"$STATE/programs"' in boot


def test_the_gateway_writes_its_cost_log_and_artifacts_where_its_user_may_write():
    """Both default to the gateway's checkout, which mh-svc may not write: each call's cost then failed to write.
    The paths are in the unit, since an update restarts the gateway only when its unit or its code changed."""
    unit = (UNITS / "mh-gateway@.service").read_text().splitlines()
    assert "Environment=HTTP_COST_LOG_PATH=/var/lib/meta-harness/gateway/cost-events.jsonl" in unit
    assert "Environment=HTTP_ARTIFACT_DIR=/var/lib/meta-harness/gateway/artifacts" in unit
    boot = (ROOT / "deploy/vm/boot.sh").read_text()
    made = boot.index('install -d -o mh-svc -g mh -m 750 "$STATE/gateway"')
    assert boot.index("useradd --system --create-home --shell /usr/sbin/nologin mh-svc") < made, "its owner exists"
    assert made < boot.index('log "systemd units"'), "the directory is there before the gateway restarts"


def _guard():
    spec = importlib.util.spec_from_file_location("platform_guard", ROOT / "deploy" / "platform_guard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _change(address, actions, before=None, after=None):
    return {
        "address": address,
        "type": address.split(".")[0],
        "change": {"actions": actions, "before": before, "after": after},
    }


def test_guard_refuses_authoritative_grants_condition_edits_and_unlisted_deletes():
    guard = _guard()
    binding = _change("google_project_iam_binding.x", ["create"], None, {"role": "roles/owner"})
    assert guard.refusals({"resource_changes": [binding]})
    provider = _change(
        "google_iam_workload_identity_pool_provider.github",
        ["update"],
        {"attribute_condition": "a"},
        {"attribute_condition": "b"},
    )
    assert guard.refusals({"resource_changes": [provider]})
    assert guard.refusals({"resource_changes": [_change("google_storage_bucket.b", ["delete"], {})]})
    firewall = _change("google_compute_firewall.edge", ["delete"], {"name": "x"})
    assert guard.refusals({"resource_changes": [firewall]}) == []


def _production_needs():
    spec = importlib.util.spec_from_file_location("production_needs", ROOT / "deploy" / "production_needs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


A, B = "a" * 40, "b" * 40


def _runs(*ended: tuple[str, str]) -> list[dict]:
    """Deploy runs, oldest first, each a commit and how its run ended."""
    return [
        {"head_sha": sha, "conclusion": how, "created_at": f"2026-12-01T10:{minute:02}:00Z"}
        for minute, (sha, how) in enumerate(ended)
    ]


def test_a_canceled_run_stops_its_jobs():
    """With always(), a job runs on after its run is canceled, and the next version's checks wait for it."""
    for name in ("control-plane.yml", "e2e.yml"):
        workflow = (ROOT / ".github" / "workflows" / name).read_text()
        kept = re.findall(r"^ +if: .*always\(\).*$", workflow, re.M)
        assert not kept, f"{name}: {kept}"
        assert "cancel-in-progress: true" in workflow


def test_only_docs_the_deployment_never_reads_count_as_documentation():
    only_docs = _production_needs().only_docs
    assert only_docs(["docs/technical-design.md", "README.md", "AGENTS.md"])
    assert not only_docs([]) and not only_docs(["", " "])
    for path in (
        "config/skills/no-ai-slop2/SKILL.md",
        "deploy/README.md",
        "console/README.md",
        "src/meta_harness/cli.py",
        ".github/workflows/deploy.yml",
    ):
        assert not only_docs(["docs/technical-design.md", path]), path


def test_nothing_deploys_when_only_documentation_changed_since_the_commit_production_runs():
    module = _production_needs()
    answer, why = module.needed(f"ok {A}", f"host/mh/edge:{A}", _runs((A, "success")), lambda _: ["docs/a.md"])
    assert not answer and A[:8] in why
    # A deploy that was canceled while it waited, or a documentation merge's own skipped one, changed nothing.
    runs = _runs((A, "success"), (B, "cancelled"), (B, "success"))
    assert not module.needed(f"ok {A}", f"host/mh/edge:{A}", runs, lambda _: ["docs/a.md"])[0]


def test_a_documentation_merge_deploys_the_code_whose_deploy_it_replaced():
    changed = lambda since: ["docs/a.md", "src/meta_harness/cli.py"] if since == A else ["docs/a.md"]  # noqa: E731
    runs = _runs((A, "success"), (B, "cancelled"))
    answer, why = _production_needs().needed(f"ok {A}", f"host/mh/edge:{A}", runs, changed)
    assert answer and "more than documentation" in why


def test_it_deploys_whenever_what_production_runs_is_in_doubt():
    module = _production_needs()
    edge, passed = f"host/mh/edge:{A}", _runs((A, "success"))

    def deploys(boot: str, image: str, runs: list[dict], paths: list[str] | None = ["docs/a.md"]) -> bool:  # noqa: B006
        return module.needed(boot, image, runs, lambda _: paths)[0]

    assert not deploys(f"ok {A}", edge, passed), "the case each of these changes"
    for boot in ("", f"failed {A} worker", "ok", "ok main", A):
        assert deploys(boot, edge, passed), f"the VM says {boot!r}"
    for image in ("", "host/mh/edge", f"host/mh/edge:{B}"):
        assert deploys(f"ok {A}", image, passed), f"the edge runs {image!r}"
    # Its deploy never passed, as when its smoke task failed, or a later one failed partway.
    assert deploys(f"ok {A}", edge, []) and deploys(f"ok {A}", edge, _runs((A, "failure")))
    for how in ("failure", "timed_out", "startup_failure"):
        assert deploys(f"ok {A}", edge, _runs((A, "success"), (B, how))), how
    assert not deploys(f"ok {A}", edge, _runs((B, "failure"), (A, "success"))), "a failure a later deploy fixed"
    assert deploys(f"ok {A}", edge, passed, None), "not an ancestor, or not in the history"


def test_a_file_moved_into_the_docs_is_a_change_to_where_it_was(tmp_path, monkeypatch):
    module = _production_needs()

    def git(*args: str) -> str:
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", *who, *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q")
    (tmp_path / "src").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "src" / "notes.md").write_text("the same words\n" * 20)
    git("add", ".")
    git("commit", "-qm", "one")
    first = git("rev-parse", "HEAD")
    git("mv", "src/notes.md", "docs/notes.md")
    git("commit", "-qm", "two")
    head = git("rev-parse", "HEAD")
    monkeypatch.chdir(tmp_path)
    changed = module.changed_since(first, head)
    assert sorted(changed) == ["docs/notes.md", "src/notes.md"] and not module.only_docs(changed)
    assert module.changed_since(head, first) is None, "the commit production runs is newer than this one"
    assert module.changed_since(A, head) is None, "a commit this history does not hold"


def test_the_answer_is_to_deploy_when_it_cannot_be_worked_out():
    script = [sys.executable, str(ROOT / "deploy" / "production_needs.py"), "needed", A]
    for runs in ("not json", '{"message": "error"}', '[{"head_sha": 1}]', "[null]", ""):
        env = {**os.environ, "BOOT": f"ok {A}", "IMAGE": f"host/mh/edge:{A}", "RUNS": runs}
        said = subprocess.run(script, env=env, capture_output=True, text=True, check=True).stdout
        assert said.startswith("needed=true\nwhy="), runs


def test_a_merge_skips_its_deploy_only_on_an_explicit_answer_and_a_deploy_by_hand_never_does():
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    production = deploy.split("\n  production:\n")[1].split("\n  deploy:\n")[0]
    job = deploy.split("\n  deploy:\n")[1]
    guard = "if: ${{ !cancelled() && needs.version.result == 'success' && needs.production.outputs.needed != 'false' }}"
    assert guard in job.split("\n    steps:", 1)[0]
    # Only a push whose own changes are documentation asks production. Any other has no answer, and deploys.
    assert '[ "${{ github.event_name }}" = "push" ]' in production and "docs=false" in production
    asks = production.split("- name: read where production is")[1]
    assert asks.count("if: steps.merge.outputs.docs == 'true'") == 4 == asks.count("continue-on-error: true")
    assert "--no-renames" in production and "fetch-depth: 0" in production
    # It only reads, with no one's sign-in list, and leaves nothing to write with.
    assert (
        "contents: read" in production
        and "actions: read" in production
        and "write" not in re.sub("id-token: write", "", production.split("    steps:")[0].split("permissions:")[1])
    )
    assert 'TF_VAR_operators: ""' in production and "persist-credentials: false" in production
    assert "terraform" not in production and "compute ssh" not in production
    # What it compares is what the deploy writes: the VM's report and the edge's image.
    assert "--query-path mh/boot" in production and "gcloud run services describe mh-edge" in production
    assert re.search(r'edge\s+= "mh-edge"', (ROOT / "deploy/terraform/release/main.tf").read_text())
    assert '/mh/edge"' in deploy and '"$settings"):${{ github.sha }}"' in deploy, "the edge image's tag is its commit"


def test_every_deploy_waits_for_mains_checks():
    """The code a documentation merge deploys included, whose own deploy it replaced: main says whether it passes."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    step = deploy.split("- name: wait for main's checks to pass at this commit")[1].split("      - ")[0]
    assert 'run: python3 deploy/main_checks.py "$GITHUB_SHA"' in step and "if:" not in step
    assert "id: checks" in step and "checks: read" in deploy


def test_only_the_job_that_deploys_is_named_for_it():
    """A task takes the one check whose name says it deploys for the one that says its change is live."""
    from meta_harness.planner import repos

    names = re.findall(r"^    name: (.+)$", (WORKFLOWS / "deploy.yml").read_text(), re.M)
    assert "what production needs" in names
    assert repos.found_deploy_check(names) == "deploy to Google Cloud"


# A stand-in for docker that keeps the egress proxy containers and the per-run networks in a JSON file, and
# logs each run, rename, rm and network connect. A container's open connections come from its "open" field.
_DOCKER = r"""#!/usr/bin/env python3
import json, os, re, sys

path = os.path.join(os.environ["DOCKER_STATE"], "state.json")
state = json.load(open(path)) if os.path.exists(path) else {"containers": {}, "networks": [], "calls": []}
containers = state["containers"]
args = sys.argv[1:]


def flag(name):
    return [args[i + 1] for i, a in enumerate(args) if a == name]


def matches(name, c):
    for f in flag("--filter"):
        key, _, value = f.partition("=")
        if key == "name" and not re.search(value, name):
            return False
        if key == "label" and value not in c["labels"]:
            return False
    return "--all" in args or c["running"]


out, code = "", 0
if args[0] == "image":
    out = open(os.path.join(os.environ["DOCKER_STATE"], "image_id")).read()
elif args[0] == "ps":
    found = [n for n, c in containers.items() if matches(n, c)]
    out = "".join((n if "--format" in args else containers[n]["id"]) + "\n" for n in found)
elif args[0] == "inspect":
    name = args[-1]
    label = re.search(r'"(meta-harness[^"]+)"', " ".join(args))
    if name not in containers:
        code = 1
    elif "{{.State.Running}}" in args:
        out = str(containers[name]["running"]).lower() + "\n"
    else:
        out = containers[name]["labels"].get(label.group(1) if label else "", "") + "\n"
elif args[0] == "rm":
    for name in [a for a in args[1:] if not a.startswith("-")]:
        for n, c in list(containers.items()):
            if name in (n, c["id"]):
                del containers[n]
                state["calls"].append(f"rm {n}")
elif args[0] == "run":
    name = flag("--name")[0]
    labels = dict(l.partition("=")[::2] for l in flag("--label"))
    containers[name] = {"id": f"id{len(state['calls'])}", "labels": labels, "running": True, "open": 0}
    state["calls"].append(f"run {name}")
elif args[0] == "rename":
    containers[args[2]] = containers.pop(args[1])
    state["calls"].append(f"rename {args[1]} {args[2]}")
elif args[0] == "network":
    if args[1] == "ls":
        out = "".join(n + "\n" for n in state["networks"])
    elif args[1] == "connect" and args[-2] in state.get("gone", []):
        sys.stderr.write(f"Error response from daemon: network {args[-2]} not found\n")
        code = 1
    elif args[1] == "connect":
        state["calls"].append(f"connect {args[-2]} {args[-1]} as {flag('--alias')[0]}")
    elif args[1] == "inspect" and args[2] in state.get("gone", []):
        code = 1
elif args[0] in ("kill", "update"):
    state["calls"].append(f"{args[0]} {' '.join(args[1:])}")
elif args[0] == "logs":
    out = "control listener\n"
elif args[0] == "port":
    out = "127.0.0.1:49153\n"
elif args[0] == "exec":
    # The IPv4 table holds the connections, in several states; the IPv6 table holds only a listener.
    states = ["01", "08", "04"]
    count = containers[args[1]]["open"] if args[-1] == "/proc/net/tcp" else 0
    rows = "".join(f"   {i}: 0100007F:0C38 0100007F:D431 {states[i % 3]} 0\n" for i in range(count))
    rows += "   9: 00000000:1F90 00000000:0000 0A 0\n   10: 0100007F:0C38 0100007F:D432 06 0\n"
    out = "  sl  local_address rem_address   st tx_queue\n" + rows
json.dump(state, open(path, "w"))
sys.stdout.write(out)
sys.exit(code)
"""


def _stack(tmp_path: Path, *command: str, image_id: str = "sha256:a", allow: str = "github.com:443") -> str:
    """Runs stack.sh COMMAND against the stand-in docker; returns what it logged."""
    state = tmp_path / "state"
    bindir = tmp_path / "bin"
    if not bindir.exists():
        bindir.mkdir()
        state.mkdir()
        (bindir / "docker").write_text(_DOCKER)
        (bindir / "docker").chmod(0o755)
    (state / "image_id").write_text(image_id + "\n")
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "DOCKER_STATE": str(state),
        "EGRESS_IMAGE": "mh-egress-proxy:dev",
        "EGRESS_ALLOW": allow,
        "WAIT_SECONDS": "2",
        "RETIRE_RECHECK_SECONDS": "0",
    }
    run = subprocess.run(
        ["bash", str(ROOT / "samples" / "temporal-run-task" / "stack.sh"), *command],
        env=env,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout


def _docker_state(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "state" / "state.json").read_text())


def _set_docker_state(tmp_path: Path, change) -> None:
    state = _docker_state(tmp_path)
    change(state)
    (tmp_path / "state" / "state.json").write_text(json.dumps(state))


def test_start_egress_keeps_a_proxy_with_the_same_image_and_allowlist(tmp_path):
    _stack(tmp_path, "egress")
    _stack(tmp_path, "egress")
    assert _docker_state(tmp_path)["calls"] == [
        "run mh-egress-proxy-next",
        "rename mh-egress-proxy-next mh-egress-proxy",
    ], "nothing replaced it"


def test_a_new_proxy_starts_beside_the_old_one_and_takes_its_name_on_every_run_network(tmp_path):
    """Running sandboxes keep reaching the proxy at the name they were given, and the old proxy keeps its open
    connections, so a replacement cuts no run."""
    _stack(tmp_path, "egress", allow="github.com:443,pypi.org:443")
    _set_docker_state(tmp_path, lambda s: s.update(networks=["mh-run-a", "mh-run-b"], calls=[]))
    _stack(tmp_path, "egress")

    calls = _docker_state(tmp_path)["calls"]
    retired = next(c.split()[2] for c in calls if c.startswith("rename mh-egress-proxy "))
    assert retired.startswith("mh-egress-proxy-retired-")
    assert calls == [
        "run mh-egress-proxy-next",
        "connect mh-run-a mh-egress-proxy-next as mh-egress-proxy",
        "connect mh-run-b mh-egress-proxy-next as mh-egress-proxy",
        f"rename mh-egress-proxy {retired}",
        "rename mh-egress-proxy-next mh-egress-proxy",
        f"update --restart no {retired}",
        f"kill --signal USR1 {retired}",
        "connect mh-run-a mh-egress-proxy as mh-egress-proxy",
        "connect mh-run-b mh-egress-proxy as mh-egress-proxy",
    ], "nothing is removed: the old proxy runs on beside the new one, taking no new connection"
    _stack(tmp_path, "egress", image_id="sha256:b")
    assert (
        sum(c.startswith("rename mh-egress-proxy mh-egress-proxy-retired-") for c in _docker_state(tmp_path)["calls"])
        == 2
    )


def test_a_proxy_from_before_retires_has_its_name_taken_and_is_sent_no_signal(tmp_path):
    """The proxy running when this shipped had no alias and does not know SIGUSR1, whose default ends it."""
    _stack(tmp_path, "egress", allow="pypi.org:443")
    _set_docker_state(
        tmp_path, lambda s: s["containers"]["mh-egress-proxy"]["labels"].pop("meta-harness.egress-retire")
    )
    _stack(tmp_path, "egress")

    calls = _docker_state(tmp_path)["calls"]
    assert any(c.startswith("update --restart no mh-egress-proxy-retired-") for c in calls)
    assert not any(c.startswith("kill") for c in calls)


def test_a_run_network_gone_during_the_replacement_does_not_stop_it(tmp_path):
    """A run that ends takes its network away between the list and the connect."""
    _stack(tmp_path, "egress", allow="pypi.org:443")
    _set_docker_state(tmp_path, lambda s: s.update(networks=["mh-run-gone", "mh-run-a"], gone=["mh-run-gone"]))
    _stack(tmp_path, "egress")

    calls = _docker_state(tmp_path)["calls"]
    assert "rename mh-egress-proxy-next mh-egress-proxy" in calls
    assert "connect mh-run-a mh-egress-proxy as mh-egress-proxy" in calls


def test_a_new_proxy_a_failed_start_left_is_retired_and_not_cut(tmp_path):
    """It may already serve sandboxes on the networks it joined."""
    _stack(tmp_path, "egress", allow="pypi.org:443")
    _set_docker_state(
        tmp_path,
        lambda s: s["containers"].update(
            {
                "mh-egress-proxy-next": {
                    "id": "stale",
                    "labels": {"meta-harness.egress-retire": "usr1"},
                    "running": True,
                    "open": 1,
                }
            }
        ),
    )
    _stack(tmp_path, "egress")

    calls = _docker_state(tmp_path)["calls"]
    assert "rm mh-egress-proxy-next" not in calls
    stale = next(c.split()[2] for c in calls if c.startswith("rename mh-egress-proxy-next mh-egress-proxy-retired-"))
    assert f"kill --signal USR1 {stale}" in calls


def test_a_new_proxy_a_start_left_between_the_renames_takes_the_name(tmp_path):
    """The start failed after it renamed the old proxy away: the new one is the only one serving sandboxes."""
    _stack(tmp_path, "egress", allow="pypi.org:443")

    def left_between(s):
        s["containers"]["mh-egress-proxy-next"] = s["containers"].pop("mh-egress-proxy")

    _set_docker_state(tmp_path, left_between)
    _stack(tmp_path, "egress", allow="pypi.org:443")

    calls = _docker_state(tmp_path)["calls"]
    assert "rename mh-egress-proxy-next mh-egress-proxy" in calls
    assert not any(c.startswith("kill") for c in calls), "no signal to the one serving"
    assert "using the egress proxy already running" in _stack(tmp_path, "egress", allow="pypi.org:443")


def test_a_proxy_retired_after_the_worker_started_stays_while_that_worker_runs(tmp_path):
    """The worker reads the proxy's control address when it takes a run back: one retired after the worker
    started may still be the one it reads through."""
    _stack(tmp_path, "egress", allow="pypi.org:443")
    _stack(tmp_path, "egress")
    retired = next(n for n in _docker_state(tmp_path)["containers"] if "-retired-" in n)
    since = int(retired.split("-retired-")[1].split("-")[0])

    out = _stack(tmp_path, "egress-retire", "0", str(since))
    assert f"kept the retired egress proxy {retired}" in out
    assert retired in _docker_state(tmp_path)["containers"]

    out = _stack(tmp_path, "egress-retire", "0", str(since + 1))
    assert f"removed the retired egress proxy {retired}" in out


def test_a_stopped_retired_proxy_is_removed_at_once(tmp_path):
    """After a reboot a retired proxy stays stopped (its restart policy is off) and holds nothing."""
    _stack(tmp_path, "egress", allow="pypi.org:443")
    _stack(tmp_path, "egress")
    retired = next(n for n in _docker_state(tmp_path)["containers"] if "-retired-" in n)
    _set_docker_state(tmp_path, lambda s: s["containers"][retired].update(running=False, open=0))

    assert f"removed the retired egress proxy {retired} (open connections: stopped)" in _stack(
        tmp_path, "egress-retire"
    )


def test_a_retired_proxy_is_removed_once_its_connections_end(tmp_path):
    _stack(tmp_path, "egress", allow="pypi.org:443")
    _stack(tmp_path, "egress")
    retired = next(n for n in _docker_state(tmp_path)["containers"] if "-retired-" in n)
    _set_docker_state(tmp_path, lambda s: s["containers"][retired].update(open=2))

    assert "1 retired egress proxies still have open connections" in _stack(tmp_path, "egress-retire")
    assert retired in _docker_state(tmp_path)["containers"]

    _set_docker_state(tmp_path, lambda s: s["containers"][retired].update(open=0))
    assert f"removed the retired egress proxy {retired} (open connections: 0)" in _stack(tmp_path, "egress-retire")
    assert list(_docker_state(tmp_path)["containers"]) == ["mh-egress-proxy"]


def test_a_retired_proxy_still_busy_hours_later_is_removed_anyway(tmp_path):
    _stack(tmp_path, "egress", allow="pypi.org:443")
    _stack(tmp_path, "egress")
    retired = next(n for n in _docker_state(tmp_path)["containers"] if "-retired-" in n)
    since = int(retired.split("-retired-")[1].split("-")[0])
    old = f"mh-egress-proxy-retired-{since - 21601}-7"
    _set_docker_state(tmp_path, lambda s: s["containers"].update({old: {**s["containers"].pop(retired), "open": 3}}))

    assert f"removed the retired egress proxy {old} (open connections: 3)" in _stack(tmp_path, "egress-retire")


def test_a_stopped_egress_proxy_starts_again_by_its_restart_policy():
    stack = (ROOT / "samples" / "temporal-run-task" / "stack.sh").read_text()
    body = stack[stack.index("start_egress() {") :].split("\n}\n")[0]
    assert "--restart unless-stopped" in body


def test_stop_egress_removes_every_proxy_so_a_stopped_local_stack_stays_stopped():
    stack = (ROOT / "samples" / "temporal-run-task" / "stack.sh").read_text()
    body = stack[stack.index("stop_egress() {") :].split("\n}\n")[0]
    assert "proxies=$(egress_proxies)" in body and "docker rm --force $proxies" in body


def test_the_gateway_restart_waits_for_running_calls_and_systemd_waits_longer():
    """uvicorn waits 600 seconds for running model calls; systemd must not kill it before that."""
    unit = (UNITS / "mh-gateway@.service").read_text()
    assert "/opt/mh-gateway-serve.py 8080 600 --own 808%i\n" in unit
    assert "TimeoutStopSec=660" in unit
    graceful = int(re.search(r"gateway-serve.py 8080 (\d+)", unit).group(1))
    docker_stop = int(re.search(r"^ExecStop=/usr/bin/docker stop --time (\d+) mh-gateway-%i$", unit, re.M).group(1))
    stop = int(re.search(r"^TimeoutStopSec=(\d+)$", unit, re.M).group(1))
    assert graceful < docker_stop < stop, "docker waits longer than uvicorn does, and systemd longer than docker"


PINNED_DOCKERFILES = (
    ROOT / "deploy" / "edge.Dockerfile",
    ROOT / "images" / "harness-pi" / "Dockerfile",
    ROOT / "samples" / "temporal-run-task" / "egress-proxy" / "Dockerfile",
)
PINNED_IMAGE = re.compile(r"^[a-z0-9][a-z0-9._/:-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*@sha256:[0-9a-f]{64}$")


def _outside_images(dockerfile: Path) -> list[str]:
    """Each image a FROM or COPY --from= line pulls from a registry, leaving out the file's own stage names."""
    stages: set[str] = set()
    images: list[str] = []
    for line in dockerfile.read_text().splitlines():
        words = line.split()
        if len(words) >= 2 and words[0].upper() == "FROM":
            source = next(word for word in words[1:] if not word.startswith("--"))
            if source not in stages:
                images.append(source)
            if len(words) >= 4 and words[-2].upper() == "AS":
                stages.add(words[-1])
        elif words and words[0].upper() == "COPY":
            for word in words[1:]:
                if word.startswith("--from="):
                    source = word.removeprefix("--from=")
                    if source not in stages and not source.isdigit():
                        images.append(source)
    return images


def test_every_outside_image_is_pinned_by_tag_and_digest():
    """A tag can be moved to another image; the index digest cannot, and still builds on amd64 and arm64."""
    for dockerfile in PINNED_DOCKERFILES:
        images = _outside_images(dockerfile)
        assert images, dockerfile
        for image in images:
            assert PINNED_IMAGE.match(image), f"{dockerfile.relative_to(ROOT)}: {image} needs name:tag@sha256:<64 hex>"


def test_local_stage_names_are_not_taken_for_outside_images(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM ghcr.io/astral-sh/uv:0.12.5 AS uv\nFROM uv AS again\nFROM node:22\n"
        "COPY --from=uv /uv /bin/\nCOPY --from=0 /x /y\nCOPY --from=python:3.12 /a /b\n"
    )
    images = _outside_images(dockerfile)
    assert images == ["ghcr.io/astral-sh/uv:0.12.5", "node:22", "python:3.12"]
    assert not any(PINNED_IMAGE.match(image) for image in images)


def _boot_lines() -> list[str]:
    text = (ROOT / "deploy" / "vm" / "boot.sh").read_text()
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def test_boot_pipes_no_download_into_a_shell():
    for line in _boot_lines():
        assert not re.search(r"\|\s*(env\s+\S+=\S+\s+)*(sudo\s+)?(ba|z)?sh\b", line), line


def test_boot_runs_no_downloaded_install_script():
    text = "\n".join(_boot_lines())
    assert "install.sh" not in text
    assert "cli.sh" not in text
    assert "add-ops-agent-repo" not in text and "add-google-cloud-ops-agent-repo" not in text
    assert not re.search(r"\b(ba)?sh\s+/tmp/", text)


def test_boot_checks_the_uv_and_temporal_archives_before_unpacking():
    text = "\n".join(_boot_lines())
    assert "sha256sum --check" in text
    for name, var in (("uv", "UV_SHA256"), ("temporal", "TEMPORAL_SHA256")):
        assert re.search(rf"^{var}=[0-9a-f]{{64}}$", text, re.M), var
        fetch = text.index(f'"${var}"')
        unpack = text.index(f'tar -xzf "$TOOLS_TMP/{name}.tar.gz"')
        assert fetch < unpack


def test_boot_installs_the_ops_agent_from_the_signed_repository():
    text = "\n".join(_boot_lines())
    assert "signed-by=" in text
    assert "google-cloud-ops-agent=2.*" in text


def test_the_edge_image_runs_as_a_non_root_user():
    lines = [ln.strip() for ln in (ROOT / "deploy" / "edge.Dockerfile").read_text().splitlines()]
    start = max(i for i, ln in enumerate(lines) if ln.startswith("FROM "))
    stage = lines[start:]
    users = [i for i, ln in enumerate(stage) if ln.startswith("USER ")]
    assert users, "the last stage sets no USER"
    user = stage[users[-1]].split()[1].split(":")[0]
    assert user not in ("root", "0")
    last_copy = max(i for i, ln in enumerate(stage) if ln.startswith("COPY "))
    cmd = next(i for i, ln in enumerate(stage) if ln.startswith("CMD "))
    assert last_copy < users[-1] < cmd


def test_the_edge_image_copies_every_fixture_the_console_imports_from_the_python_tests() -> None:
    """The console's build type-checks its tests, so a fixture they import from tests/ must be in the image:
    three new ones were left out, and the deploy of 3e452803 failed at the build (2026-12-05)."""
    import fnmatch
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    copied = re.findall(r"^COPY tests/(\S+) /tests/", (root / "deploy" / "edge.Dockerfile").read_text(), re.M)
    imported = set()
    for source in (root / "console" / "src").rglob("*.ts*"):
        imported.update(re.findall(r'from "(?:\.\./)+tests/([\w.-]+\.json)"', source.read_text()))
    assert imported, "the console imports shared fixtures"
    left_out = sorted(name for name in imported if not any(fnmatch.fnmatch(name, pattern) for pattern in copied))
    assert not left_out, f"deploy/edge.Dockerfile copies none of these into /tests: {left_out}"


def test_a_stopping_worker_lets_its_activities_finish_and_systemd_waits_longer():
    """A deploy stops the worker on every merge: its activities get time to finish before they are cut short."""
    from meta_harness.run_service import worker

    unit = (UNITS / "mh-worker.service").read_text()
    stop = int(re.search(r"^TimeoutStopSec=(\d+)$", unit, re.M).group(1))
    assert stop >= worker.GRACEFUL_STOP.total_seconds() + 20, "time after the drain to send the worker's events"


def test_rebuilding_the_images_restarts_neither_the_proxy_nor_the_worker():
    """systemd restarts a unit that Requires one being restarted: the proxy and the worker only want theirs, so a
    rebuild of the sandbox images leaves the runs' proxy and the worker running."""
    egress = (UNITS / "mh-egress.service").read_text()
    work = (UNITS / "mh-worker.service").read_text()
    requires = {line for unit in (egress, work) for line in unit.splitlines() if line.startswith("Requires=")}
    assert not any("mh-images" in line or "mh-egress" in line for line in requires)
    assert "Wants=mh-images.service" in egress and "Wants=mh-egress.service" in work


def test_the_vm_moves_to_the_commit_before_the_edge_and_the_console():
    """An edge or a console that moved first called routes the old services lacked."""
    deploy = (WORKFLOWS / "deploy.yml").read_text()
    plan = deploy.index("terraform plan -input=false -target=google_compute_instance.vm -out=vm.tfplan")
    booted = deploy.index("name: wait for the VM to boot the commit")
    edge = deploy.index("name: move the edge and the console to the commit")
    assert plan < deploy.index("terraform apply -input=false vm.tfplan") < booted < edge
    assert "terraform apply -input=false release.tfplan" in deploy[edge:]
    release = (ROOT / "deploy" / "terraform" / "release" / "main.tf").read_text()
    vm = release.split('resource "google_compute_instance" "vm"')[1].split("\nresource ")[0]
    assert "cloud_run" not in vm and "firebase" not in vm, "the VM's own apply leaves the edge and the console"


def test_a_moved_file_is_listed_under_its_old_path_too(monkeypatch):
    scope, _ = _checks_scripts()
    asked = []
    monkeypatch.setattr(scope, "git", lambda *args: asked.append(args) or "docs/a.md\n")
    assert scope.outputs("pull_request", "merge").startswith("scope=docs\n")
    assert asked == [("diff", "--name-only", "--no-renames", "HEAD^1", "HEAD")]


def test_a_file_moved_into_docs_or_the_console_still_runs_the_checks():
    module, _ = _checks_scripts()
    assert module.scope(["src/a.py", "docs/a.py"]) == "run"
    assert module.scope(["src/a.py", "console/src/a.ts"]) == "run"
