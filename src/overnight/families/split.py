import hashlib
import json
import sys
from pathlib import Path
from typing import TypeGuard

import click
from pydantic import BaseModel, ConfigDict, Field, ValidationError

import overnight

ROOT = Path(overnight.__file__).resolve().parents[2]
IGNORED_KEYS = frozenset({"id", "seed", "agent"})


class _FamilyCaseEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    seed: int = 0
    scenario: str


class _FamilyIndex(BaseModel):
    model_config = ConfigDict(extra="ignore")

    family: str
    cases: list[_FamilyCaseEntry] = Field(min_length=1)


class _ShapeService(BaseModel):
    model_config = ConfigDict(extra="ignore")
    kind: str = ""


class _ShapeActor(BaseModel):
    model_config = ConfigDict(extra="ignore")
    role: str = ""
    operations: dict[str, list[str]] = Field(default_factory=dict)


class _ShapeCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")
    source: str = "state"
    op: str = "match"


class _ShapeChecks(BaseModel):
    model_config = ConfigDict(extra="ignore")
    outcomes: list[_ShapeCheck] = Field(default_factory=list)
    collateral: list[_ShapeCheck] = Field(default_factory=list)
    forbidden: list[_ShapeCheck] = Field(default_factory=list)
    claims: list[_ShapeCheck] = Field(default_factory=list)


class _ShapeOperator(BaseModel):
    model_config = ConfigDict(extra="ignore")
    persona: dict[str, object] | None = None


class _ScenarioShape(BaseModel):
    model_config = ConfigDict(extra="ignore")
    services: list[_ShapeService] = Field(default_factory=list)
    actors: list[_ShapeActor] = Field(default_factory=list)
    checks: _ShapeChecks = Field(default_factory=_ShapeChecks)
    operator: _ShapeOperator = Field(default_factory=_ShapeOperator)
    tasks: list[object] = Field(default_factory=list)
    events: list[object] = Field(default_factory=list)


def _read(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise click.ClickException(f"cannot read {path}: {error}") from error


def _load_index(folder: Path) -> _FamilyIndex:
    raw = _read(folder / "family.json")
    try:
        return _FamilyIndex.model_validate(raw)
    except ValidationError as error:
        raise click.ClickException(f"{folder}/family.json is invalid: {error}") from error


def _is_scenario(document: object) -> TypeGuard[dict]:
    return isinstance(document, dict) and "actors" in document and "services" in document


def _structural_fingerprint(scenario: dict) -> str:
    """Workflow-level fingerprint (service kinds, actor operation grants, check shapes, task count)."""
    shape = _ScenarioShape.model_validate(scenario)
    signature = {
        "services": sorted(svc.kind for svc in shape.services),
        "grants": sorted(
            f"{svc}:{op}"
            for actor in shape.actors
            if actor.role == "agent"
            for svc, ops in actor.operations.items()
            for op in ops
        ),
        "checks": {
            layer: sorted(f"{c.source}:{c.op}" for c in getattr(shape.checks, layer))
            for layer in ("outcomes", "collateral", "forbidden", "claims")
        },
        "tasks": len(shape.tasks),
        "events": len(shape.events),
        "has_persona": shape.operator.persona is not None,
    }
    return hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()


def _fingerprint(scenario: dict) -> str:
    body = {key: value for key, value in scenario.items() if key not in IGNORED_KEYS}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def held_out(roots: list[Path]) -> tuple[dict[str, Path], dict[str, Path], dict[str, Path]]:
    ids: dict[str, Path] = {}
    prints: dict[str, Path] = {}
    structural: dict[str, Path] = {}
    files = [path for root in roots for path in sorted(root.rglob("*.json"))]
    seen: set[Path] = set()
    while files:
        path = files.pop().resolve()
        if path in seen:
            continue
        seen.add(path)
        document = _read(path)
        if not isinstance(document, dict):
            continue
        if isinstance(document.get("id"), str):
            ids.setdefault(document["id"], path)
        if _is_scenario(document):
            prints.setdefault(_fingerprint(document), path)
            structural.setdefault(_structural_fingerprint(document), path)
        cases = document.get("cases") if "arms" in document else None
        for case in cases if isinstance(cases, list) else []:
            if not isinstance(case, dict):
                continue
            if isinstance(case.get("id"), str):
                ids.setdefault(case["id"], path)
            for key in ("scenario", "variation"):
                if isinstance(case.get(key), str):
                    files.append(path.parent / case[key])
    return ids, prints, structural


def _case_overlaps(
    case: _FamilyCaseEntry,
    generated: Path,
    ids: dict[str, Path],
    prints: dict[str, Path],
    structural: dict[str, Path] | None,
) -> list[str]:
    scenario = _read(generated / case.scenario)
    if not _is_scenario(scenario):
        raise click.ClickException(f"{generated / case.scenario} is not a scenario")
    found = [
        f"case {name} is a held-out id in {ids[name]}"
        for name in {case.id, scenario["id"]}
        if name in ids
    ]
    fingerprint = _fingerprint(scenario)
    if fingerprint in prints:
        found.append(f"case {case.id} is the held-out scenario {prints[fingerprint]}")
    elif structural is not None and (struct_fp := _structural_fingerprint(scenario)) in structural:
        found.append(
            f"case {case.id} structurally matches held-out scenario {structural[struct_fp]}"
        )
    return found


def overlaps(
    generated: Path,
    ids: dict[str, Path],
    prints: dict[str, Path],
    structural: dict[str, Path] | None = None,
) -> list[str]:
    index = _load_index(generated)
    found: list[str] = []
    if index.family in ids:
        found.append(f"family {index.family} is a held-out id in {ids[index.family]}")
    for held, path in ids.items():
        if held.startswith(f"{index.family}-"):
            found.append(f"held-out id {held} in {path} is named like a {index.family} case")
    for case in index.cases:
        found.extend(_case_overlaps(case, generated, ids, prints, structural))
    return found


def _default_held_out() -> list[Path]:
    for candidate in (ROOT / "examples", Path.cwd() / "examples"):
        if candidate.is_dir():
            return [candidate]
    raise click.ClickException(
        "default held-out examples directory not found; pass --held-out explicitly"
    )


def load_manifest_cases(generated: tuple[Path, ...]) -> list[dict]:
    cases: list[dict] = []
    seen_ids: set[str] = set()
    for folder in generated:
        resolved_folder = folder.resolve()
        index = _load_index(resolved_folder)
        for entry in index.cases:
            if entry.id in seen_ids:
                raise click.ClickException(f"duplicate case id {entry.id!r} across families")
            seen_ids.add(entry.id)
            path = (resolved_folder / entry.scenario).resolve()
            if path.parent != resolved_folder:
                raise click.ClickException(
                    f"case {entry.id} names a scenario outside {resolved_folder}"
                )
            scenario = _read(path)
            if not _is_scenario(scenario):
                raise click.ClickException(f"{path} is not a scenario")
            cases.append(
                {
                    "id": entry.id,
                    "family": index.family,
                    "seed": entry.seed,
                    "scenario": scenario,
                }
            )
    return cases


@click.command()
@click.argument("generated", nargs=-1, required=True, type=click.Path(path_type=Path))
@click.option(
    "--held-out",
    "roots",
    multiple=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Folder of hand-written scenarios and suites; repeatable. Default: examples.",
)
@click.option(
    "--manifest",
    is_flag=True,
    help="After verifying the split, print a validated JSON manifest of all cases.",
)
def main(generated: tuple[Path, ...], roots: tuple[Path, ...], manifest: bool) -> None:
    """Fail when a GENERATED family folder overlaps the held-out cases."""
    ids, prints, structural = held_out(list(roots) or _default_held_out())
    if not prints:
        raise click.ClickException("the held-out set has no scenarios to check against")
    found = [line for folder in generated for line in overlaps(folder, ids, prints, structural)]
    if found:
        click.echo("SPLIT VIOLATION: generated training cases overlap the held-out set", err=True)
        for line in found:
            click.echo(f"  {line}", err=True)
        sys.exit(1)
    if manifest:
        cases = load_manifest_cases(generated)
        click.echo(json.dumps({"cases": cases}, ensure_ascii=False))
        return
    click.echo(
        f"split ok: {len(generated)} generated folder(s), {len(ids)} held-out ids, "
        f"{len(prints)} held-out scenarios"
    )


if __name__ == "__main__":
    main()
