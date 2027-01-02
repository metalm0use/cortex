"""The Cortex command line: check the vault, install skills, run the orch."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType
from typing import Optional

import typer
from rich.console import Console
from rich.prompt import Confirm, Prompt
from rich.table import Table
from typer.core import TyperGroup

console = Console(highlight=False)

# Old spellings, so muscle memory gets an answer instead of a dead end.
RETIRED = {
    "sync": "cortex install",
    "repair": "cortex install",
    "finish": "cortex install",
    "team": "cortex install  (or: cortex status)",
    "first-run": "cortex install --pick",
    "profile": "edit config/install.json",
    "uninstall": "cortex remove",
    "cleanup": "cortex remove --all",
    "completion": "cortex --install-completion",
    "expertise": "cortex learn",
    "skill-brief": "cortex new",
    "about": "cortex status",
}
STATE_STYLE = {
    "current": "green",
    "stale": "yellow",
    "missing": "yellow",
    "orphan": "yellow",
    "unmanaged": "magenta",
    "unsupported": "dim",
}
FIXABLE = {"stale", "missing", "orphan"}


class CortexGroup(TyperGroup):
    def list_commands(self, ctx: typer.Context) -> list[str]:
        return list(self.commands)

    def resolve_command(self, ctx: typer.Context, args: list[str]):
        if args and args[0] in RETIRED:
            ctx.fail(f"'{args[0]}' was retired. Use: {RETIRED[args[0]]}")
        return super().resolve_command(ctx, args)


app = typer.Typer(
    cls=CortexGroup,
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    help="Cortex: a skill vault and an unattended agent harness.",
)


def fail(message: str) -> None:
    console.print(f"[red]{message}[/red]")
    raise typer.Exit(1)


def find_root(here: bool = True) -> Path:
    """The vault: CORTEX_ROOT, else the current checkout, else the installed one. here=False puts the installed one first."""
    starts = [Path(os.environ["CORTEX_ROOT"])] if os.environ.get("CORTEX_ROOT") else []
    current = [Path.cwd(), *Path.cwd().parents]
    own = [*Path(__file__).resolve().parents]
    starts += current + own if here else own + current
    for root in starts:
        if (root / "scripts" / "install-skills.py").is_file() and (root / "skills" / "meta").is_dir():
            return root.resolve()
    fail("No Cortex vault found. Run inside the repo, or set CORTEX_ROOT.")
    raise AssertionError


def script(root: Path, name: str) -> str:
    return str(root / "skills" / "meta" / "scripts" / name)


def load_installer(root: Path) -> ModuleType:
    name = "cortex_installer"
    spec = importlib.util.spec_from_file_location(name, root / "scripts" / "install-skills.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def install_defaults(root: Path) -> dict[str, str]:
    path = root / "config" / "install.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        fail(f"config/install.json is not valid JSON: {exc}")
        raise


def run_checks(root: Path, check: bool, verbose: bool) -> bool:
    """Run the vault checks. Quiet on success, full output on failure."""
    args = [sys.executable, script(root, "validate.py")]
    if not check:
        args.append("--fix-generated")
    if verbose:
        return subprocess.run(args, cwd=root).returncode == 0
    result = subprocess.run(args, cwd=root, text=True, capture_output=True)
    if result.returncode == 0:
        console.print("[green]ok[/green]  vault is valid")
        return True
    problems = [
        line for line in (result.stdout + result.stderr).splitlines()
        if line.startswith(("ERROR", "FAILED", "Traceback"))
    ]
    for line in dict.fromkeys(problems or [result.stdout + result.stderr]):
        console.print(line, style="red", markup=False)
    if check and any("stale" in line for line in problems):
        console.print("[dim]Run `cortex ok` to rebuild the generated catalogs.[/dim]")
    return False


class Target:
    """What to install, and where, after defaults and flags are merged."""

    def __init__(self, root: Path, skills: Optional[list[str]], agents: Optional[str], project: Optional[Path]):
        self.root = root
        self.installer = load_installer(root)
        self.all_skills = self.installer.load_skills()
        self.names = {skill.skill_id: skill.install_name for skill in self.all_skills}
        defaults = install_defaults(root)
        chosen = agents or defaults.get("agents") or "codex,claude"
        self.agents = set(self.installer.AGENTS) if chosen == "all" else {
            part.strip() for part in chosen.split(",") if part.strip()
        }
        unknown = self.agents - set(self.installer.AGENTS)
        if unknown:
            fail(f"Unknown agent: {', '.join(sorted(unknown))}. Choose from {', '.join(self.installer.AGENTS)}.")
        self.scope = "project" if project else defaults.get("scope", "global")
        if self.scope == "global" and "cursor" in self.agents:
            fail("Cursor has no global skill folder. Use: cortex install --agents cursor --project PATH")
        self.mode = defaults.get("mode", "wrapper")
        self.project = (project or root).resolve()
        self.partial = bool(skills)
        self.skills = self.pick(skills or [])

    def pick(self, wanted: list[str]) -> list:
        if not wanted:
            return self.all_skills
        picked: dict[str, object] = {}
        for want in wanted:
            hits = [
                skill for skill in self.all_skills
                if want in {skill.skill_id, skill.install_name, skill.leaf, skill.domain, *skill.aliases}
            ]
            if not hits:
                fail(f"No skill matches '{want}'. See: cortex status --all")
            picked.update({skill.skill_id: skill for skill in hits})
        return [picked[key] for key in sorted(picked)]

    def states(self) -> list[tuple[str, str, str, Path]]:
        rows = list(self.installer.iter_status(self.skills, self.agents, self.scope, self.project, self.names))
        if not self.partial:
            rows += self.installer.find_orphans(self.all_skills, self.agents, self.scope, self.project)
        return rows

    def write(self, rows: list[tuple[str, str, str, Path]]) -> None:
        by_id = {skill.skill_id: skill for skill in self.all_skills}
        with contextlib.redirect_stdout(io.StringIO()):
            for state, agent, skill_id, target in rows:
                if state == "orphan":
                    self.installer.remove_package(agent, target)
                else:
                    self.installer.install(
                        [by_id[skill_id]], {agent}, self.scope, self.mode, self.project, False, self.names
                    )


def show_rows(rows: list[tuple[str, str, str, Path]]) -> None:
    table = Table(box=None, padding=(0, 2, 0, 0), show_header=False)
    for state, agent, skill_id, _target in rows:
        table.add_row(f"[{STATE_STYLE[state]}]{state}[/]", agent, skill_id)
    console.print(table)


def summary(rows: list[tuple[str, str, str, Path]]) -> str:
    agents: dict[str, Counter] = {}
    for state, agent, _skill, _target in rows:
        agents.setdefault(agent, Counter())[state] += 1
    return "; ".join(
        f"{agent}: " + ", ".join(f"[{STATE_STYLE[state]}]{count} {state}[/]" for state, count in sorted(counts.items()))
        for agent, counts in sorted(agents.items())
    )


@app.command()
def ok(
    check: bool = typer.Option(False, "--check", help="Change nothing; fail if generated files are out of date."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show every check."),
) -> None:
    """Check the vault, and rebuild its generated catalogs."""
    raise typer.Exit(0 if run_checks(find_root(), check, verbose) else 1)


@app.command()
def validate(
    check: bool = typer.Option(False, "--check", help="Change nothing; fail if generated files are out of date."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show every check."),
) -> None:
    """Same as `cortex ok`."""
    ok(check=check, verbose=verbose)


@app.command()
def install(
    skills: Optional[list[str]] = typer.Argument(None, help="Skill or domain names. Default: everything."),
    agents: Optional[str] = typer.Option(None, help="codex, claude, cursor or all. Default: config/install.json."),
    project: Optional[Path] = typer.Option(None, help="Install into this project instead of your home folder."),
    pick: bool = typer.Option(False, "--pick", help="Choose skills from a list."),
    dry_run: bool = typer.Option(False, "--dry-run", "-n", help="Show what would change, and stop."),
) -> None:
    """Check the vault, then bring your agents' skill folders up to date."""
    root = find_root()
    if not run_checks(root, check=dry_run, verbose=False):
        fail("Nothing installed: fix the vault first.")
    if pick:
        skills = pick_skills(root)
    target = Target(root, skills, agents, project)
    before = target.states()
    todo = [row for row in before if row[0] in FIXABLE]
    if todo:
        show_rows(todo)
    if dry_run:
        console.print(f"[dim]dry run:[/dim] {len(todo)} package(s) would change")
        return
    target.write(todo)
    after = target.states()
    show_rows([row for row in after if row[0] != "current"])
    console.print(f"[green]installed[/green]  {len(todo)} changed; {summary(after)}")
    for state, agent, _skill, path in after:
        if state == "unmanaged":
            console.print(f"[magenta]left alone[/magenta]  {path} was not created by Cortex ({agent})", soft_wrap=True)
    if any(row[0] in FIXABLE for row in after):
        fail("Some packages are still out of date.")


@app.command()
def status(
    everything: bool = typer.Option(False, "--all", "-a", help="List every skill, not only the ones needing attention."),
    agents: Optional[str] = typer.Option(None, help="codex, claude, cursor or all."),
    project: Optional[Path] = typer.Option(None, help="Look at this project's installs."),
) -> None:
    """Show whether your agents have the current skills."""
    root = find_root()
    target = Target(root, None, agents, project)
    rows = target.states()
    console.print(f"[dim]vault[/dim]  {root}", soft_wrap=True)
    show_rows([row for row in rows if everything or row[0] != "current"])
    console.print(summary(rows))
    if any(row[0] in FIXABLE for row in rows):
        console.print("Run [bold]cortex install[/bold] to update.")


@app.command()
def remove(
    skills: Optional[list[str]] = typer.Argument(None, help="Skill or domain names."),
    everything: bool = typer.Option(False, "--all", help="Remove every skill Cortex installed."),
    agents: Optional[str] = typer.Option(None, help="codex, claude, cursor or all."),
    project: Optional[Path] = typer.Option(None, help="Remove from this project."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask."),
) -> None:
    """Remove installed skills. The vault itself is never touched."""
    if not skills and not everything:
        fail("Name the skills to remove, or pass --all.")
    target = Target(find_root(), skills, agents, project)
    rows = [row for row in target.states() if row[0] not in {"missing", "unmanaged", "unsupported"}]
    if not rows:
        console.print("Nothing to remove.")
        return
    show_rows(rows)
    if not yes and not Confirm.ask(f"Remove {len(rows)} installed package(s)?", default=False):
        raise typer.Exit(1)
    for _state, agent, _skill_id, path in rows:
        with contextlib.redirect_stdout(io.StringIO()):
            target.installer.remove_package(agent, path)
    console.print(f"[green]removed[/green]  {len(rows)} package(s)")


def pick_skills(root: Path) -> list[str]:
    if not sys.stdin.isatty():
        fail("--pick needs a terminal. Name the skills instead: cortex install pcap ja4")
    skills = [skill for skill in load_installer(root).load_skills() if skill.domain != "meta"]
    for number, skill in enumerate(skills, 1):
        console.print(f"[bold]{number:>3}[/bold]  {skill.skill_id}  [dim]{skill.summary}[/dim]")
    answer = Prompt.ask("Numbers or names, separated by spaces (blank for all)", default="")
    words = answer.replace(",", " ").split()
    picked = []
    for word in words:
        if word.isdigit():
            if not 1 <= int(word) <= len(skills):
                fail(f"No skill number {word}.")
            picked.append(skills[int(word) - 1].skill_id)
        else:
            picked.append(word)
    return [*picked, "meta"] if picked else []


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True, "help_option_names": []},
)
def orch(ctx: typer.Context) -> None:
    """Run long jobs unattended in tmux: `cortex orch start "goal"`."""
    # T3 starts its agent in the user's project, where an old checkout of this vault must not be taken for ours.
    agent = ctx.args[:1] == ["t3-agent"]
    engine = find_root(here=not agent) / "skills" / "harness" / "panoptes" / "scripts" / "orch.py"
    if agent:  # Becomes the agent: T3 keeps one per thread, too many to carry this program along.
        sys.path.append(str(engine.parent))
        import t3

        os.execv(sys.executable, t3.command())
    # Keep the caller's folder: that is where the work happens.
    raise typer.Exit(subprocess.run([sys.executable, str(engine), *ctx.args]).returncode)


@app.command()
def learn(
    skill: str = typer.Argument(..., help="Skill id, such as forensics/pcap."),
    claim: str = typer.Argument(..., help="The durable fact or practice to record."),
    details: Optional[str] = typer.Option(None, help="Context or caveat."),
    reviewer: Optional[str] = typer.Option(None, help="Name, role or team."),
    domain: Optional[str] = typer.Option(None, help="Comma-separated expertise domains."),
    status: str = typer.Option("human-noted", help="human-noted, reviewed, disputed or needs-refresh."),
    confidence: str = typer.Option("medium", help="low, medium or high."),
    kind: str = typer.Option("domain-expertise", help="preference, operational-experience or domain-expertise."),
) -> None:
    """Add something a person knows to an existing skill."""
    root = find_root()
    args = [sys.executable, script(root, "capture_expertise.py"), skill, "--claim", claim,
            "--status", status, "--confidence", confidence, "--kind", kind]
    for flag, value in (("--details", details), ("--reviewer", reviewer), ("--domain", domain)):
        if value:
            args += [flag, value]
    if subprocess.run(args, cwd=root).returncode != 0:
        raise typer.Exit(1)
    raise typer.Exit(0 if run_checks(root, check=False, verbose=False) else 1)


@app.command()
def new(
    title: str = typer.Argument(..., help="Short name for the skill idea."),
    domain: str = typer.Option(..., "--domain", "-d", help="Domain, such as forensics or sql."),
    task: Optional[str] = typer.Option(None, help="What the skill should teach."),
    triggers: Optional[str] = typer.Option(None, help="Phrases or situations that should trigger it."),
    expertise: Optional[str] = typer.Option(None, help="Knowledge to preserve."),
    examples: Optional[str] = typer.Option(None, help="Concrete examples."),
    caveats: Optional[str] = typer.Option(None, help="Failure modes or dangerous assumptions."),
    outputs: Optional[str] = typer.Option(None, help="What done looks like."),
    reviewer: Optional[str] = typer.Option(None, help="Name, role or team."),
) -> None:
    """Write a brief that an agent can turn into a new skill."""
    root = find_root()
    args = [sys.executable, script(root, "skill_brief.py"), "--title", title, "--domain", domain]
    values = {"task": task, "triggers": triggers, "expertise": expertise, "examples": examples,
              "caveats": caveats, "outputs": outputs, "reviewer": reviewer}
    for key, value in values.items():
        if value:
            args += [f"--{key}", value]
    raise typer.Exit(subprocess.run(args, cwd=root).returncode)


if __name__ == "__main__":
    app()
